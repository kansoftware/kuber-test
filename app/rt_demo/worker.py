"""Процесс worker'а rt-demo.

env: WORKER_NAME, LISTEN_PORT (0 — без TCP-сервера), POD_NAME/NODE_NAME (downward API),
REDIS_HOST/REDIS_PORT/SHARED_DIR (через Config).

- старт: SADD rt:workers, HSET rt:worker:<name>, PUBLISH started, строка в events.log;
- каждые 5 с: SET rt:hb:<name> <ts> EX 15 + строка в workers/<name>.log;
- подписка на rt:commands: ping -> PUBLISH pong; touch -> файл workers/<name>.touch;
- LISTEN_PORT>0: TCP-сервер отвечает строкой RT-SYSTEM-OK сразу при подключении;
- SIGTERM: PUBLISH stopping, SREM, строка в events.log, выход 0.

Недоступность Redis не роняет процесс: запись в общую папку продолжается,
регистрация на шине и подписка повторяются, пока шина не вернётся.
"""

import json
import logging
import os
import signal
import socket
import socketserver
import sys
import threading
import time
from collections.abc import Callable, Mapping

from rt_demo import common
from rt_demo.config import Config

log = logging.getLogger("rt_demo.worker")

HEARTBEAT_SEC = 5
HEARTBEAT_TTL_SEC = 15
RETRY_SEC = 2.0
KNOWN_COMMANDS = ("ping", "touch")


def parse_command(payload) -> str | None:
    """JSON {"cmd": "ping"|"touch"} или строка "ping"/"touch"; иначе None."""
    if payload is None:
        return None
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    text = str(payload).strip()
    cmd = text
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        cmd = data.get("cmd") if isinstance(data, dict) else None
    if isinstance(cmd, str) and cmd.strip() in KNOWN_COMMANDS:
        return cmd.strip()
    return None


class Worker:
    def __init__(self, name: str, pod: str, node: str, shared_dir: str, redis):
        self.name = name
        self.pod = pod
        self.node = node
        self.shared_dir = shared_dir
        self.redis = redis
        self.registered = False
        self.heartbeat_sec: float = HEARTBEAT_SEC
        self.retry_sec: float = RETRY_SEC
        self.started_iso = common.iso_now()

    # --- пути и строки -------------------------------------------------
    @property
    def workers_dir(self) -> str:
        return os.path.join(self.shared_dir, "workers")

    @property
    def events_log(self) -> str:
        return os.path.join(self.shared_dir, "events.log")

    @property
    def worker_log(self) -> str:
        return os.path.join(self.workers_dir, f"{self.name}.log")

    @property
    def touch_file(self) -> str:
        return os.path.join(self.workers_dir, f"{self.name}.touch")

    def _line(self, event: str) -> str:
        return common.format_line(
            event, worker=self.name, pod=self.pod, node=self.node
        )

    def _event(self, type_: str) -> str:
        return common.event_message(
            type_, worker=self.name, pod=self.pod, node=self.node
        )

    def _write(self, path: str, event: str) -> None:
        try:
            common.append_line(path, self._line(event))
        except OSError as exc:
            log.warning("не удалось записать %s: %s", path, exc)

    # --- жизненный цикл ------------------------------------------------
    def register(self) -> bool:
        """Идемпотентная регистрация на шине; True при успехе. Ошибки шины не пробрасываются.

        Вызывается при старте и на каждом heartbeat: после рестарта Redis или повторного
        bus-initializer (удаление rt:*) worker сам восстанавливает SADD/HSET.
        Событие started публикуется, только если worker отсутствовал в rt:workers.
        """
        try:
            added = self.redis.sadd(common.WORKERS_SET, self.name)
            self.redis.hset(
                common.worker_key(self.name),
                mapping={
                    "pod": self.pod,
                    "node": self.node,
                    "started": self.started_iso,
                },
            )
            if added:
                self.redis.publish(
                    common.EVENTS_CHANNEL, self._event("started")
                )
        except Exception as exc:  # noqa: BLE001
            self.registered = False
            log.warning("шина недоступна, регистрация отложена: %s", exc)
            return False
        if added:
            log.info(
                "%s на шине: %s pod=%s node=%s",
                "перерегистрирован" if self.registered else "зарегистрирован",
                self.name,
                self.pod,
                self.node,
            )
        self.registered = True
        return True

    def start(self) -> bool:
        try:
            os.makedirs(self.workers_dir, exist_ok=True)
        except OSError as exc:
            log.warning("не удалось создать %s: %s", self.workers_dir, exc)
        self._write(self.events_log, "started")
        return self.register()

    def heartbeat(self) -> None:
        self._write(self.worker_log, "heartbeat")
        if not self.register():
            return
        try:
            self.redis.set(
                common.hb_key(self.name),
                str(time.time()),
                ex=HEARTBEAT_TTL_SEC,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("heartbeat в шину не записан: %s", exc)

    def shutdown(self) -> None:
        try:
            self.redis.publish(common.EVENTS_CHANNEL, self._event("stopping"))
            self.redis.srem(common.WORKERS_SET, self.name)
            # heartbeat убираем сразу, чтобы дашборд не показывал pod живым ещё 15 с
            self.redis.delete(common.hb_key(self.name))
        except Exception as exc:  # noqa: BLE001
            log.warning("шина недоступна при остановке: %s", exc)
        self._write(self.events_log, "stopping")
        log.info("остановлен: %s", self.name)

    # --- команды -------------------------------------------------------
    def handle_command(self, payload) -> None:
        cmd = parse_command(payload)
        if cmd is None:
            log.info("неизвестная команда проигнорирована: %r", payload)
            return
        log.info("команда: %s", cmd)
        try:
            if cmd == "ping":
                self.redis.publish(common.EVENTS_CHANNEL, self._event("pong"))
            elif cmd == "touch":
                os.makedirs(self.workers_dir, exist_ok=True)
                with open(self.touch_file, "w", encoding="utf-8") as f:
                    f.write(self._line("touch") + "\n")
                self.redis.publish(
                    common.EVENTS_CHANNEL, self._event("touched")
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("ошибка выполнения команды %s: %s", cmd, exc)

    def listen_commands(self, stop: threading.Event) -> None:
        """Цикл подписки на rt:commands с переподключением; выходит по stop."""
        while not stop.is_set():
            pubsub = None
            try:
                pubsub = self.redis.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(common.COMMANDS_CHANNEL)
                log.info("подписан на %s", common.COMMANDS_CHANNEL)
                while not stop.is_set():
                    msg = pubsub.get_message(timeout=1.0)
                    if msg and msg.get("type") == "message":
                        self.handle_command(msg.get("data"))
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "подписка прервана, повтор через %.1f с: %s",
                    self.retry_sec,
                    exc,
                )
                stop.wait(self.retry_sec)
            finally:
                if pubsub is not None:
                    try:
                        pubsub.close()
                    except Exception:  # noqa: BLE001
                        pass

    # --- TCP-ответ -----------------------------------------------------
    def bus_ok(self) -> bool:
        try:
            return bool(self.redis.ping())
        except Exception:  # noqa: BLE001
            return False

    def shared_files(self) -> int:
        try:
            return len(os.listdir(self.workers_dir))
        except OSError:
            return 0

    def tcp_response(self) -> str:
        bus = "ok" if self.bus_ok() else "down"
        return (
            f"RT-SYSTEM-OK: Hello from {self.name} pod={self.pod} node={self.node} "
            f"bus={bus} shared_files={self.shared_files()}\n"
        )


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def make_tcp_server(
    worker: Worker, port: int, host: str = "0.0.0.0"
) -> socketserver.TCPServer:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                self.request.sendall(worker.tcp_response().encode("utf-8"))
                self.request.shutdown(socket.SHUT_WR)
            except OSError as exc:
                log.info("TCP-клиент %s: %s", self.client_address, exc)
                return
            # Дочитать вход клиента до EOF (например, "\n" от `echo | nc`):
            # если закрыть сокет с непрочитанными данными, ядро пошлёт RST
            # вместо FIN и клиент может потерять уже отправленный ответ.
            try:
                self.request.settimeout(2.0)
                while self.request.recv(4096):
                    pass
            except OSError:
                pass

    return _Server((host, port), Handler)


def run(worker: Worker, stop: threading.Event, listen_port: int = 0) -> None:
    """Основной цикл: старт, подписка, TCP-сервер, heartbeat до stop, затем остановка."""
    worker.start()
    threading.Thread(
        target=worker.listen_commands,
        args=(stop,),
        name="commands",
        daemon=True,
    ).start()
    server = None
    if listen_port > 0:
        server = make_tcp_server(worker, listen_port)
        threading.Thread(
            target=server.serve_forever, name="tcp", daemon=True
        ).start()
        log.info("TCP-сервер слушает порт %d", listen_port)
    try:
        while not stop.is_set():
            worker.heartbeat()
            stop.wait(worker.heartbeat_sec)
        log.info("получен сигнал остановки, останавливаюсь")
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        worker.shutdown()


def _listen_port(env: Mapping[str, str]) -> int:
    raw = (env.get("LISTEN_PORT") or "").strip()
    if not raw:
        return 0
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(
            f"LISTEN_PORT: ожидается целое число, получено {raw!r}"
        ) from None
    if not 0 <= port <= 65535:
        raise ValueError(f"LISTEN_PORT: вне диапазона 0..65535: {port}")
    return port


def worker_from_env(
    env: Mapping[str, str] | None = None,
    redis_factory: Callable = common.connect_redis,
):
    if env is None:
        env = os.environ
    cfg = Config.from_env(env)
    name = (env.get("WORKER_NAME") or "").strip() or socket.gethostname()
    pod = (env.get("POD_NAME") or "").strip() or "-"
    node = (env.get("NODE_NAME") or "").strip() or "-"
    port = _listen_port(env)
    return Worker(name, pod, node, cfg.shared_dir, redis_factory(cfg)), port


def main() -> int:
    common.setup_logging("rt_demo.worker")
    worker, port = worker_from_env()
    log.info(
        "worker %s pod=%s node=%s port=%d shared=%s",
        worker.name,
        worker.pod,
        worker.node,
        port,
        worker.shared_dir,
    )
    stop = threading.Event()

    def _on_signal(signum, _frame):
        # Обработчик выполняется в главном потоке, который может держать внутренний
        # Lock Event'а (внутри stop.wait). Прямой stop.set() или logging здесь
        # могут взять тот же нереентерабельный Lock -> самоблокировка. Поэтому
        # set() выполняет отдельный поток; главный поток отпустит Lock в wait().
        threading.Thread(
            target=stop.set, name=f"signal-{signum}", daemon=True
        ).start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    run(worker, stop, port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
