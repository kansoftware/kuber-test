"""Процесс worker'а rt-demo.

Содержимое модуля:

* :func:`parse_command` — разбор команды из канала rt:commands;
* :class:`Worker` — состояние и действия worker'а (регистрация,
  heartbeat, команды, TCP-ответ из кэша, остановка);
* :func:`make_tcp_server` — TCP-сервер, отвечающий строкой RT-SYSTEM-OK
  (общий дедлайн TCP_DRAIN_TIMEOUT на подключение, не больше
  TCP_MAX_HANDLERS одновременных подключений);
* :func:`run` — основной цикл; :func:`worker_from_env` — создание
  worker'а из окружения; :func:`main` — точка входа процесса.

Окружение: WORKER_NAME, LISTEN_PORT (0 — без TCP-сервера),
POD_NAME/NODE_NAME (downward API), REDIS_HOST/REDIS_PORT/SHARED_DIR
(через Config).

- старт: SADD rt:workers, HSET rt:worker:<name>, PUBLISH started,
  строка в events.log;
- каждые 5 с: SET rt:hb:<name> <ts> EX 15 + строка в workers/<name>.log,
  затем обновление кэша TCP-ответа (PING шины и число файлов workers/);
- подписка на rt:commands: ping -> PUBLISH pong;
  touch -> файл workers/<name>.touch;
- LISTEN_PORT>0: TCP-сервер отвечает строкой RT-SYSTEM-OK сразу при
  подключении (bus и shared_files — из кэша, обработчик не обращается
  к Redis и NFS); подключение обслуживается не дольше 2 с,
  одновременно — не больше 16 (лишние закрываются сразу);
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
from types import FrameType
from typing import Any

from rt_demo import common
from rt_demo.config import Config

log = logging.getLogger("rt_demo.worker")

HEARTBEAT_SEC = 5
HEARTBEAT_TTL_SEC = 15
RETRY_SEC = 2.0
KNOWN_COMMANDS = ("ping", "touch")


def parse_command(payload: Any) -> str | None:
    """Возвращает имя известной команды из сообщения или None.

    Принимаются JSON ``{"cmd": "ping"|"touch"}`` и простая строка
    "ping"/"touch" (str или bytes); всё остальное даёт None.
    """
    if payload is None:
        return None
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    text = str(payload).strip()
    cmd: Any = text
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
    """Worker rt-demo: регистрация на шине, heartbeat, команды, TCP-ответ.

    Ошибки шины не пробрасываются наружу: worker продолжает писать в
    общую папку и повторяет регистрацию на следующем heartbeat.
    """

    def __init__(
        self,
        name: str,
        pod: str,
        node: str,
        shared_dir: str,
        redis: common.RedisLike,
    ) -> None:
        """Создаёт worker'а; redis — клиент шины (соединение ленивое)."""
        self.name = name
        self.pod = pod
        self.node = node
        self.shared_dir = shared_dir
        self.redis = redis
        self.registered = False
        self.heartbeat_sec: float = HEARTBEAT_SEC
        self.retry_sec: float = RETRY_SEC
        self.started_iso = common.iso_now()
        # Кэш для TCP-ответа: обновляется refresh_status() из start() и
        # heartbeat(), а обработчик TCP читает только его — зависший NFS
        # или Redis не задерживает ответ и не занимает слоты сервера.
        self._status_lock = threading.Lock()
        self._bus_cached = False
        self._files_cached = 0

    # --- пути и строки -------------------------------------------------
    @property
    def workers_dir(self) -> str:
        """Каталог <shared>/workers с логами и touch-файлами worker'ов."""
        return os.path.join(self.shared_dir, "workers")

    @property
    def events_log(self) -> str:
        """Общий журнал событий <shared>/events.log."""
        return os.path.join(self.shared_dir, "events.log")

    @property
    def worker_log(self) -> str:
        """Личный лог heartbeat'ов worker'а workers/<name>.log."""
        return os.path.join(self.workers_dir, f"{self.name}.log")

    @property
    def touch_file(self) -> str:
        """Файл, создаваемый командой touch: workers/<name>.touch."""
        return os.path.join(self.workers_dir, f"{self.name}.touch")

    def _line(self, event: str) -> str:
        """Строка лога общей папки с данными этого worker'а."""
        return common.format_line(
            event, worker=self.name, pod=self.pod, node=self.node
        )

    def _event(self, type_: str) -> str:
        """JSON-событие шины с данными этого worker'а."""
        return common.event_message(
            type_, worker=self.name, pod=self.pod, node=self.node
        )

    def _write(self, path: str, event: str) -> None:
        """Дописывает событие в файл; ошибку записи только логирует."""
        try:
            common.append_line(path, self._line(event))
        except OSError as exc:
            log.warning("не удалось записать %s: %s", path, exc)

    # --- жизненный цикл ------------------------------------------------
    def register(self) -> bool:
        """Регистрирует worker'а на шине (идемпотентно); True при успехе.

        Ошибки шины не пробрасываются. Вызывается при старте и на каждом
        heartbeat: после рестарта Redis или повторного bus-initializer
        (удаление rt:*) worker сам восстанавливает SADD/HSET. Событие
        started публикуется, только если worker отсутствовал в rt:workers.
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
        except Exception as exc:  # шина недоступна — повторим позже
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
        """Готовит каталог, пишет started в events.log и регистрируется.

        Возвращает результат :meth:`register`.
        """
        try:
            os.makedirs(self.workers_dir, exist_ok=True)
        except OSError as exc:
            log.warning("не удалось создать %s: %s", self.workers_dir, exc)
        self._write(self.events_log, "started")
        ok = self.register()
        self.refresh_status()
        return ok

    def heartbeat(self) -> None:
        """Пишет heartbeat в лог и (при доступной шине) ключ rt:hb:<name>.

        В конце обновляет кэш TCP-ответа (:meth:`refresh_status`).
        """
        self._write(self.worker_log, "heartbeat")
        try:
            if not self.register():
                return
            try:
                self.redis.set(
                    common.hb_key(self.name),
                    str(time.time()),
                    ex=HEARTBEAT_TTL_SEC,
                )
            except Exception as exc:  # шина down — файл уже записан
                log.warning("heartbeat в шину не записан: %s", exc)
        finally:
            self.refresh_status()

    def shutdown(self) -> None:
        """Снимает worker'а с шины и пишет stopping в events.log."""
        try:
            self.redis.publish(common.EVENTS_CHANNEL, self._event("stopping"))
            self.redis.srem(common.WORKERS_SET, self.name)
            # heartbeat убираем сразу, чтобы дашборд не показывал pod
            # живым ещё 15 с
            self.redis.delete(common.hb_key(self.name))
        except Exception as exc:  # шина недоступна — снимаемся только в файле
            log.warning("шина недоступна при остановке: %s", exc)
        self._write(self.events_log, "stopping")
        log.info("остановлен: %s", self.name)

    # --- команды -------------------------------------------------------
    def handle_command(self, payload: Any) -> None:
        """Выполняет команду из rt:commands (ping или touch).

        Неизвестные команды и ошибки выполнения только логируются.
        """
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
        except Exception as exc:  # команда не должна ронять поток подписки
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
            except Exception as exc:  # шина недоступна — переподключение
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
                    except Exception:  # закрытие при сбое шины — не важно
                        pass

    # --- TCP-ответ -----------------------------------------------------
    def bus_ok(self) -> bool:
        """Возвращает True, если шина отвечает на PING."""
        try:
            return bool(self.redis.ping())
        except Exception:  # любая ошибка соединения = шина down
            return False

    def shared_files(self) -> int:
        """Возвращает число файлов в workers/ (0, если каталог недоступен)."""
        try:
            return len(os.listdir(self.workers_dir))
        except OSError:
            return 0

    def refresh_status(self) -> None:
        """Обновляет кэш TCP-ответа: состояние шины и число файлов.

        Вызывается из start() и heartbeat() (основной цикл), а не из
        обработчика TCP: PING и listdir могут зависнуть вместе с шиной
        или NFS.
        """
        bus = self.bus_ok()
        files = self.shared_files()
        with self._status_lock:
            self._bus_cached = bus
            self._files_cached = files

    def tcp_response(self) -> str:
        """Строка ответа TCP-клиенту (с переводом строки).

        Берёт только кэш :meth:`refresh_status` — не обращается ни к
        Redis, ни к общей папке. До первого обновления: bus=down,
        shared_files=0.
        """
        with self._status_lock:
            bus = "ok" if self._bus_cached else "down"
            files = self._files_cached
        return (
            f"RT-SYSTEM-OK: Hello from {self.name} "
            f"pod={self.pod} node={self.node} "
            f"bus={bus} shared_files={files}\n"
        )


# Общий дедлайн на обслуживание одного TCP-подключения, секунды.
TCP_DRAIN_TIMEOUT = 2.0
# Наибольшее число одновременно обслуживаемых TCP-подключений.
TCP_MAX_HANDLERS = 16


class _Server(socketserver.ThreadingTCPServer):
    """Многопоточный TCP-сервер с ограничением числа обработчиков.

    Одновременно обслуживается не больше max_handlers подключений
    (BoundedSemaphore); лишние закрываются сразу, без нового потока,
    поэтому поток медленных клиентов не плодит потоки без предела.
    """

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        handler: type[socketserver.BaseRequestHandler],
        max_handlers: int,
    ) -> None:
        """Создаёт сервер на address с не более max_handlers потоков."""
        self._slots = threading.BoundedSemaphore(max(1, max_handlers))
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        """Запускает обработчик в потоке или сразу закрывает подключение."""
        if not self._slots.acquire(blocking=False):
            log.info("TCP-клиент %s: занято, закрываю", client_address)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            # Поток не запустился — слот не освободит никто, кроме нас.
            self._slots.release()
            raise

    def process_request_thread(
        self, request: Any, client_address: Any
    ) -> None:
        """Обслуживает подключение в потоке и освобождает слот."""
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_tcp_server(
    worker: Worker,
    port: int,
    host: str = "0.0.0.0",
    drain_timeout: float = TCP_DRAIN_TIMEOUT,
    max_handlers: int = TCP_MAX_HANDLERS,
) -> socketserver.TCPServer:
    """Создаёт (не запускает) TCP-сервер worker'а на host:port.

    Сервер сразу при подключении отправляет :meth:`Worker.tcp_response`
    и закрывает запись. port=0 — свободный порт (для тестов).
    drain_timeout — общий дедлайн на всё подключение (отправка ответа и
    дочитывание входа): клиент, присылающий по байту, не удержит поток
    дольше. max_handlers — предел одновременных подключений.
    """

    class Handler(socketserver.BaseRequestHandler):
        """Обработчик одного TCP-подключения."""

        def handle(self) -> None:
            """Отправляет ответ и дочитывает вход клиента до EOF."""
            deadline = time.monotonic() + drain_timeout
            try:
                self.request.settimeout(drain_timeout)
                self.request.sendall(worker.tcp_response().encode("utf-8"))
                self.request.shutdown(socket.SHUT_WR)
            except OSError as exc:
                log.info("TCP-клиент %s: %s", self.client_address, exc)
                return
            # Дочитать вход клиента до EOF (например, "\n" от `echo | nc`):
            # если закрыть сокет с непрочитанными данными, ядро пошлёт RST
            # вместо FIN и клиент может потерять уже отправленный ответ.
            # Тайм-аут каждого recv — остаток общего дедлайна, иначе
            # медленный клиент продлевал бы его каждым байтом.
            try:
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        log.info(
                            "TCP-клиент %s: дедлайн %.1f с, закрываю",
                            self.client_address,
                            drain_timeout,
                        )
                        return
                    self.request.settimeout(left)
                    if not self.request.recv(4096):
                        return
            except OSError:
                pass

    return _Server((host, port), Handler, max_handlers)


def run(worker: Worker, stop: threading.Event, listen_port: int = 0) -> None:
    """Основной цикл worker'а до установки stop.

    Старт, поток подписки на команды, TCP-сервер (если listen_port > 0),
    heartbeat каждые heartbeat_sec; в конце — остановка сервера и
    :meth:`Worker.shutdown`.
    """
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
    """Возвращает LISTEN_PORT из env (0, если не задан).

    Бросает ValueError для нецелого значения или вне 0..65535.
    """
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
    redis_factory: Callable[[Config], common.RedisLike] = (
        common.connect_redis
    ),
) -> tuple[Worker, int]:
    """Создаёт Worker по окружению; возвращает (worker, порт TCP).

    Имя по умолчанию — hostname, pod и node по умолчанию — "-".
    """
    if env is None:
        env = os.environ
    cfg = Config.from_env(env)
    name = (env.get("WORKER_NAME") or "").strip() or socket.gethostname()
    pod = (env.get("POD_NAME") or "").strip() or "-"
    node = (env.get("NODE_NAME") or "").strip() or "-"
    port = _listen_port(env)
    return Worker(name, pod, node, cfg.shared_dir, redis_factory(cfg)), port


def main() -> int:
    """Точка входа процесса worker'а; возвращает код выхода."""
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

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        """Обрабатывает SIGTERM/SIGINT: просит основной цикл остановиться."""
        # Обработчик выполняется в главном потоке, который может держать
        # внутренний Lock Event'а (внутри stop.wait). Прямой stop.set() или
        # logging здесь могут взять тот же нереентерабельный Lock ->
        # самоблокировка. Поэтому set() выполняет отдельный поток; главный
        # поток отпустит Lock в wait().
        threading.Thread(
            target=stop.set, name=f"signal-{signum}", daemon=True
        ).start()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    run(worker, stop, port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
