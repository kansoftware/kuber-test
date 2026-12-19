"""Модульные тесты rt_demo.worker (под-worker стенда).

Проверяются: разбор команд шины, регистрация и heartbeat в Redis,
перерегистрация после очистки шины, команды ping/touch и слушатель
rt:commands, TCP-ответ и сервер, остановка, основной цикл run(),
обработка SIGTERM в main() и чтение параметров из окружения.
Redis заменён FakeRedis, общая папка — временным каталогом.
"""

import json
import logging
import os
import select
import signal
import socket
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from fakes import FakeRedis
from rt_demo import common
from rt_demo import worker as wmod

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule() -> None:
    """Глушит логгер rt_demo на время тестов модуля (assertLogs работает)."""
    # Ожидаемые предупреждения (шина down) не засоряют вывод тестов;
    # assertLogs при этом продолжает работать.
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule() -> None:
    """Возвращает логгер rt_demo в исходное состояние."""
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


def events(r: FakeRedis, type_: str | None = None) -> list[dict[str, Any]]:
    """Возвращает события rt:events из FakeRedis (фильтр по type_)."""
    out = [json.loads(m) for ch, m in r.published if ch == "rt:events"]
    if type_:
        out = [e for e in out if e["type"] == type_]
    return out


class WorkerTestBase(unittest.TestCase):
    """Общая заготовка: Worker rt-worker-001 на FakeRedis и временной папке."""

    def setUp(self) -> None:
        """Создаёт временную общую папку, FakeRedis и Worker."""
        self._tmp = tempfile.TemporaryDirectory()
        self.shared = self._tmp.name
        self.r = FakeRedis()
        self.w = wmod.Worker(
            name="rt-worker-001",
            pod="pod-a",
            node="node-1",
            shared_dir=self.shared,
            redis=self.r,
        )

    def tearDown(self) -> None:
        """Удаляет временную общую папку."""
        self._tmp.cleanup()

    def read(self, *parts: str) -> list[str]:
        """Возвращает строки файла из общей папки (путь из частей parts)."""
        with open(os.path.join(self.shared, *parts), encoding="utf-8") as f:
            return f.read().splitlines()


class ParseCommandTest(unittest.TestCase):
    """Разбор команд шины: parse_command()."""

    def test_json(self) -> None:
        """JSON {"cmd": ...} (str и bytes) даёт имя команды."""
        self.assertEqual(wmod.parse_command('{"cmd": "ping"}'), "ping")
        self.assertEqual(wmod.parse_command(b'{"cmd": "touch"}'), "touch")

    def test_plain(self) -> None:
        """Голая строка команды принимается без пробелов по краям."""
        self.assertEqual(wmod.parse_command("ping"), "ping")
        self.assertEqual(wmod.parse_command(" touch \n"), "touch")

    def test_unknown(self) -> None:
        """Неизвестные, нестроковые и некорректные команды дают None."""
        self.assertIsNone(wmod.parse_command('{"cmd": "rm -rf"}'))
        self.assertIsNone(wmod.parse_command("hello"))
        self.assertIsNone(wmod.parse_command('{"x": 1}'))
        self.assertIsNone(wmod.parse_command("[1,2]"))
        self.assertIsNone(wmod.parse_command(None))


class StartTest(WorkerTestBase):
    """Запуск worker'а: start()."""

    def test_register(self) -> None:
        """start() регистрирует worker'а, публикует started и пишет лог."""
        self.assertTrue(self.w.start())
        self.assertEqual(self.r.smembers("rt:workers"), {"rt-worker-001"})
        h = self.r.hgetall("rt:worker:rt-worker-001")
        self.assertEqual(h["pod"], "pod-a")
        self.assertEqual(h["node"], "node-1")
        self.assertIn("started", h)
        ev = events(self.r, "started")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["worker"], "rt-worker-001")
        self.assertEqual(ev[0]["pod"], "pod-a")
        self.assertEqual(ev[0]["node"], "node-1")
        self.assertIn("ts", ev[0])
        lines = self.read("events.log")
        self.assertEqual(len(lines), 1)
        for part in ("rt-worker-001", "pod=pod-a", "node=node-1", "started"):
            self.assertIn(part, lines[0])
        self.assertTrue(os.path.isdir(os.path.join(self.shared, "workers")))

    def test_start_bus_down_then_registers_on_heartbeat(self) -> None:
        """Без шины start() пишет лог, а регистрация проходит на heartbeat."""
        self.r.down = True
        self.assertFalse(self.w.start())
        self.assertEqual(
            len(self.read("events.log")), 1
        )  # строка всё равно пишется
        self.w.heartbeat()
        self.assertEqual(len(self.read("workers", "rt-worker-001.log")), 1)
        self.r.down = False
        self.w.heartbeat()
        self.assertEqual(self.r.smembers("rt:workers"), {"rt-worker-001"})
        self.assertEqual(len(events(self.r, "started")), 1)
        self.assertIsNotNone(self.r.get("rt:hb:rt-worker-001"))
        self.assertEqual(
            len(self.read("events.log")), 1
        )  # started в лог один раз


class HeartbeatTest(WorkerTestBase):
    """Периодический heartbeat()."""

    def test_heartbeat(self) -> None:
        """Метод heartbeat пишет rt:hb с TTL 15 с и строку в лог worker'а."""
        self.w.start()
        self.w.heartbeat()
        self.w.heartbeat()
        raw = self.r.get("rt:hb:rt-worker-001")
        assert raw is not None, "heartbeat-ключ не записан"
        ts = float(raw)
        self.assertAlmostEqual(ts, time.time(), delta=5)
        self.assertEqual(self.r.expiry["rt:hb:rt-worker-001"], 15)
        lines = self.read("workers", "rt-worker-001.log")
        self.assertEqual(len(lines), 2)
        self.assertIn("heartbeat", lines[0])
        self.assertIn("pod=pod-a", lines[0])

    def test_heartbeat_survives_bus_down(self) -> None:
        """Метод heartbeat без шины не бросает и всё равно пишет лог."""
        self.w.start()
        self.r.down = True
        self.w.heartbeat()  # не бросает
        self.assertEqual(len(self.read("workers", "rt-worker-001.log")), 1)


class ReRegisterTest(WorkerTestBase):
    """I1: worker перерегистрируется после очистки rt:* на шине.

    Очистка происходит при повторном bus-initializer или рестарте Redis.
    """

    def test_reregister_after_wipe(self) -> None:
        """После flushall heartbeat заново регистрирует worker'а."""
        self.w.start()
        self.w.heartbeat()
        self.r.flushall()
        with self.assertLogs("rt_demo.worker", level="INFO") as cm:
            self.w.heartbeat()
        self.assertTrue(any("перерегистрирован" in m for m in cm.output))
        self.assertEqual(self.r.smembers("rt:workers"), {"rt-worker-001"})
        h = self.r.hgetall("rt:worker:rt-worker-001")
        self.assertEqual((h["pod"], h["node"]), ("pod-a", "node-1"))
        self.assertIsNotNone(self.r.get("rt:hb:rt-worker-001"))
        self.assertEqual(
            len(events(self.r, "started")), 2
        )  # появление снова видно на шине

    def test_reregister_after_rt_keys_deleted_by_bus_init(self) -> None:
        """После reset_bus() heartbeat заново регистрирует worker'а."""
        from rt_demo import bus_init

        self.w.start()
        bus_init.reset_bus(self.r)
        self.w.heartbeat()
        self.assertEqual(self.r.scard("rt:workers"), 1)
        self.assertIn("pod", self.r.hgetall("rt:worker:rt-worker-001"))

    def test_reregister_after_outage_and_wipe(self) -> None:
        """После сбоя шины и очистки worker регистрируется снова."""
        self.w.start()
        self.r.down = True
        self.w.heartbeat()
        self.assertFalse(self.w.registered)
        self.r.down = False
        self.r.flushall()
        self.w.heartbeat()
        self.assertEqual(self.r.smembers("rt:workers"), {"rt-worker-001"})

    def test_no_duplicate_started_while_registered(self) -> None:
        """Пока регистрация жива, started не публикуется повторно."""
        self.w.start()
        for _ in range(3):
            self.w.heartbeat()
        self.assertEqual(len(events(self.r, "started")), 1)

    def test_started_field_stable(self) -> None:
        """Поле started в хэше не меняется при перерегистрации."""
        self.w.start()
        first = self.r.hgetall("rt:worker:rt-worker-001")["started"]
        self.r.flushall()
        self.w.heartbeat()
        self.assertEqual(
            self.r.hgetall("rt:worker:rt-worker-001")["started"], first
        )


class CommandTest(WorkerTestBase):
    """Обработка команд шины и слушатель rt:commands."""

    def test_ping(self) -> None:
        """Команда ping публикует pong с именем worker'а и узлом."""
        self.w.start()
        self.w.handle_command('{"cmd": "ping"}')
        pong = events(self.r, "pong")
        self.assertEqual(len(pong), 1)
        self.assertEqual(pong[0]["worker"], "rt-worker-001")
        self.assertEqual(pong[0]["node"], "node-1")

    def test_touch(self) -> None:
        """Команда touch создаёт файл .touch и публикует touched."""
        self.w.start()
        self.w.handle_command("touch")
        path = os.path.join(self.shared, "workers", "rt-worker-001.touch")
        self.assertTrue(os.path.isfile(path))
        with open(path) as f:
            self.assertIn("pod=pod-a", f.read())
        self.assertEqual(len(events(self.r, "touched")), 1)

    def test_unknown_ignored(self) -> None:
        """Неизвестная команда ничего не публикует."""
        self.w.start()
        n = len(self.r.published)
        self.w.handle_command('{"cmd": "explode"}')
        self.assertEqual(len(self.r.published), n)

    def test_listener_thread(self) -> None:
        """Слушатель rt:commands выполняет ping из канала."""
        self.w.start()
        stop = threading.Event()
        t = threading.Thread(
            target=self.w.listen_commands, args=(stop,), daemon=True
        )
        t.start()
        deadline = time.time() + 2
        while (
            not self.r._subscribers.get("rt:commands")
            and time.time() < deadline
        ):
            time.sleep(0.01)
        self.r.publish("rt:commands", json.dumps({"cmd": "ping"}))
        while not events(self.r, "pong") and time.time() < deadline:
            time.sleep(0.01)
        stop.set()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(events(self.r, "pong")), 1)

    def test_listener_reconnects(self) -> None:
        """Слушатель переподключается после недоступности шины."""
        self.w.retry_sec = 0.05
        self.r.down = True
        stop = threading.Event()
        t = threading.Thread(
            target=self.w.listen_commands, args=(stop,), daemon=True
        )
        t.start()
        time.sleep(0.05)
        self.r.down = False
        deadline = time.time() + 2
        while (
            not self.r._subscribers.get("rt:commands")
            and time.time() < deadline
        ):
            time.sleep(0.01)
        self.r.publish("rt:commands", "ping")
        while not events(self.r, "pong") and time.time() < deadline:
            time.sleep(0.01)
        stop.set()
        t.join(2)
        self.assertEqual(len(events(self.r, "pong")), 1)


class StatusTest(WorkerTestBase):
    """Текст TCP-ответа worker'а: tcp_response()."""

    def test_response_ok(self) -> None:
        """Ответ содержит pod, node, bus=ok и число файлов папки."""
        self.w.start()
        self.w.heartbeat()
        self.w.handle_command("touch")
        # touch-файл попадёт в ответ только после обновления кэша
        self.assertIn("shared_files=1\n", self.w.tcp_response())
        self.w.heartbeat()
        self.assertEqual(
            self.w.tcp_response(),
            "RT-SYSTEM-OK: Hello from rt-worker-001 pod=pod-a node=node-1"
            " bus=ok shared_files=2\n",
        )

    def test_response_before_refresh(self) -> None:
        """До первого обновления кэша: bus=down, shared_files=0."""
        self.assertEqual(
            self.w.tcp_response(),
            "RT-SYSTEM-OK: Hello from rt-worker-001 pod=pod-a node=node-1"
            " bus=down shared_files=0\n",
        )

    def test_response_uses_cache_only(self) -> None:
        """tcp_response() не обращается ни к Redis, ни к общей папке."""
        self.w.start()
        self.w.heartbeat()
        expected = self.w.tcp_response()
        with (
            mock.patch.object(
                self.r, "ping", side_effect=AssertionError("ping")
            ),
            mock.patch.object(
                os, "listdir", side_effect=AssertionError("listdir")
            ),
        ):
            self.assertEqual(self.w.tcp_response(), expected)
        self.assertIn("bus=ok shared_files=1\n", expected)

    def test_heartbeat_refreshes_bus_down(self) -> None:
        """Heartbeat при упавшей шине обновляет кэш: bus=down."""
        self.w.start()
        self.assertIn(" bus=ok ", self.w.tcp_response())
        self.r.down = True
        self.w.heartbeat()
        self.assertIn(" bus=down ", self.w.tcp_response())
        self.r.down = False
        self.w.heartbeat()
        self.assertIn(" bus=ok ", self.w.tcp_response())

    def test_response_down_no_dir(self) -> None:
        """Без шины и папки ответ: bus=down, shared_files=0."""
        r = FakeRedis()
        r.down = True
        w = wmod.Worker(
            name="w",
            pod="p",
            node="n",
            shared_dir=os.path.join(self.shared, "missing"),
            redis=r,
        )
        w.refresh_status()
        self.assertEqual(
            w.tcp_response(),
            "RT-SYSTEM-OK: Hello from w pod=p node=n bus=down"
            " shared_files=0\n",
        )


class TcpServerTest(WorkerTestBase):
    """TCP-сервер worker'а: make_tcp_server()."""

    def test_responds_on_connect(self) -> None:
        """Сервер отдаёт строку статуса сразу при подключении."""
        self.w.start()
        srv = wmod.make_tcp_server(self.w, 0, host="127.0.0.1")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
                data = b""
                while True:
                    chunk = s.recv(4096)
                    if not chunk:
                        break
                    data += chunk
            self.assertTrue(
                data.decode().startswith(
                    "RT-SYSTEM-OK: Hello from rt-worker-001 "
                )
            )
            self.assertTrue(data.endswith(b"\n"))
        finally:
            srv.shutdown()
            srv.server_close()

    def _serve(self, **kw: Any) -> tuple[Any, int]:
        """Запускает TCP-сервер worker'а в фоне; (сервер, порт).

        kw передаются в make_tcp_server; остановка — в cleanup теста.
        """
        srv = wmod.make_tcp_server(self.w, 0, host="127.0.0.1", **kw)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        def stop() -> None:
            """Останавливает и закрывает сервер."""
            srv.shutdown()
            srv.server_close()

        self.addCleanup(stop)
        return srv, srv.server_address[1]

    @staticmethod
    def _read_all(s: socket.socket) -> bytes:
        """Читает из сокета s до EOF."""
        data = b""
        while True:
            chunk = s.recv(4096)
            if not chunk:
                return data
            data += chunk

    def test_trickling_client_cut_by_deadline(self) -> None:
        """Клиент, шлющий по байту, отключается по общему дедлайну (M4).

        Тайм-аут на каждый recv сбрасывался бы каждым байтом; дедлайн
        считается на всё дочитывание целиком.
        """
        self.w.start()
        _, port = self._serve(drain_timeout=0.3)
        with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
            start = time.monotonic()
            cut = False
            try:
                while time.monotonic() - start < 3.0:
                    s.sendall(b"x")
                    time.sleep(0.05)
            except OSError:
                cut = True
            elapsed = time.monotonic() - start
        self.assertTrue(cut, "сервер не закрыл соединение медленного клиента")
        self.assertLess(elapsed, 2.0)

    def test_connection_cap(self) -> None:
        """Сверх max_handlers соединения закрываются сразу (M4)."""
        self.w.start()
        _, port = self._serve(max_handlers=1, drain_timeout=5.0)
        holder = socket.create_connection(("127.0.0.1", port), timeout=3)
        try:
            # Ответ получен -> обработчик holder'а занят дочитыванием.
            first = holder.recv(4096)
            self.assertTrue(first.startswith(b"RT-SYSTEM-OK"))
            with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
                try:
                    rejected = self._read_all(s)
                except ConnectionResetError:
                    rejected = b""
            self.assertEqual(rejected, b"")
        finally:
            holder.close()
        # Слот освобождается после закрытия holder'а.
        deadline = time.monotonic() + 3
        while True:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
                try:
                    data = self._read_all(s)
                except ConnectionResetError:
                    data = b""
            if data.startswith(b"RT-SYSTEM-OK") or (
                time.monotonic() > deadline
            ):
                break
            time.sleep(0.05)
        self.assertTrue(data.startswith(b"RT-SYSTEM-OK"))

    def test_reply_not_lost_when_client_sends_data(self) -> None:
        r"""Ответ не теряется, если клиент шлёт "\n" до чтения (`echo | nc`).

        Иначе сервер закрыл бы сокет с непрочитанными данными -> RST.
        """
        self.w.start()
        expected = self.w.tcp_response().encode("utf-8")
        srv = wmod.make_tcp_server(self.w, 0, host="127.0.0.1")
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            for i in range(30):
                with socket.create_connection(
                    ("127.0.0.1", port), timeout=3
                ) as s:
                    s.sendall(b"\n")
                    # Дать серверу время ответить и (в старой версии)
                    # закрыть сокет с непрочитанным "\n" -> RST. nc по
                    # POLLERR/ECONNRESET теряет ответ; Python-recv отдал бы
                    # буфер, поэтому проверяем сам RST.
                    time.sleep(0.01)
                    p = select.poll()
                    p.register(
                        s, select.POLLIN | select.POLLERR | select.POLLHUP
                    )
                    revents = 0
                    for _fd, ev in p.poll(0):
                        revents |= ev
                    self.assertFalse(
                        revents & select.POLLERR, f"RST на итерации {i}"
                    )
                    self.assertEqual(
                        s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR),
                        0,
                        f"ошибка сокета на итерации {i}",
                    )
                    s.shutdown(socket.SHUT_WR)
                    data = b""
                    while True:
                        chunk = s.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                self.assertEqual(data, expected, f"итерация {i}")
        finally:
            srv.shutdown()
            srv.server_close()


class ShutdownTest(WorkerTestBase):
    """Остановка worker'а: shutdown()."""

    def test_shutdown(self) -> None:
        """Метод shutdown снимает регистрацию, шлёт stopping, пишет лог."""
        self.w.start()
        self.w.heartbeat()
        self.w.shutdown()
        self.assertEqual(self.r.smembers("rt:workers"), set())
        self.assertIsNone(self.r.get("rt:hb:rt-worker-001"))
        st = events(self.r, "stopping")
        self.assertEqual(len(st), 1)
        self.assertEqual(st[0]["pod"], "pod-a")
        lines = self.read("events.log")
        self.assertEqual(len(lines), 2)
        self.assertIn("stopping", lines[1])

    def test_shutdown_bus_down(self) -> None:
        """Метод shutdown без шины не бросает и пишет stopping в лог."""
        self.w.start()
        self.r.down = True
        self.w.shutdown()  # не бросает
        self.assertIn("stopping", self.read("events.log")[-1])


class RunTest(WorkerTestBase):
    """Основной цикл worker'а: run()."""

    def test_run_until_stop(self) -> None:
        """Функция run шлёт heartbeat до stop и затем корректно завершается."""
        stop = threading.Event()
        self.w.heartbeat_sec = 0.02
        t = threading.Thread(
            target=wmod.run, args=(self.w, stop, 0), daemon=True
        )
        t.start()
        time.sleep(0.15)
        stop.set()
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(
            len(self.read("workers", "rt-worker-001.log")), 2
        )
        self.assertEqual(len(events(self.r, "started")), 1)
        self.assertEqual(len(events(self.r, "stopping")), 1)
        self.assertEqual(self.r.smembers("rt:workers"), set())


class SignalTest(unittest.TestCase):
    """M1: обработчик сигнала не зовёт stop.set() синхронно в main-потоке."""

    def test_sigterm_stops_main(self) -> None:
        """SIGTERM останавливает main() через stop-событие, код 0."""
        from unittest import mock

        captured: dict[str, threading.Event] = {}
        stop_seen = threading.Event()

        def fake_run(
            worker: wmod.Worker, stop: threading.Event, port: int
        ) -> None:
            """Подменяет run(): шлёт себе SIGTERM и ждёт stop."""
            captured["stop"] = stop
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertTrue(stop.wait(2))
            stop_seen.set()

        old_term = signal.getsignal(signal.SIGTERM)
        old_int = signal.getsignal(signal.SIGINT)
        try:
            with (
                tempfile.TemporaryDirectory() as d,
                mock.patch.object(wmod, "run", fake_run),
                # wmod.common — тот же объект модуля, что rt_demo.common.
                mock.patch.object(common, "setup_logging"),
                mock.patch.object(
                    wmod,
                    "worker_from_env",
                    return_value=(
                        wmod.Worker("w", "p", "n", d, FakeRedis()),
                        0,
                    ),
                ),
            ):
                self.assertEqual(wmod.main(), 0)
        finally:
            signal.signal(signal.SIGTERM, old_term)
            signal.signal(signal.SIGINT, old_int)
        self.assertTrue(stop_seen.is_set())


class FromEnvTest(unittest.TestCase):
    """Создание worker'а из окружения: worker_from_env()."""

    def test_env(self) -> None:
        """Имя, порт, pod, node и папка берутся из окружения."""
        r = FakeRedis()
        w, port = wmod.worker_from_env(
            {
                "WORKER_NAME": "rt-worker-002",
                "LISTEN_PORT": "10002",
                "POD_NAME": "p2",
                "NODE_NAME": "n2",
                "SHARED_DIR": "/tmp/x",
            },
            redis_factory=lambda cfg: r,
        )
        self.assertEqual(
            (w.name, w.pod, w.node, w.shared_dir),
            ("rt-worker-002", "p2", "n2", "/tmp/x"),
        )
        self.assertEqual(port, 10002)

    def test_defaults(self) -> None:
        """Пустое окружение: порт 0, pod «-», непустое имя."""
        w, port = wmod.worker_from_env(
            {}, redis_factory=lambda cfg: FakeRedis()
        )
        self.assertEqual(port, 0)
        self.assertEqual(w.pod, "-")
        self.assertTrue(w.name)

    def test_bad_port(self) -> None:
        """Нечисловой LISTEN_PORT -> ValueError."""
        with self.assertRaises(ValueError):
            wmod.worker_from_env(
                {"LISTEN_PORT": "abc"}, redis_factory=lambda cfg: FakeRedis()
            )


if __name__ == "__main__":
    unittest.main()
