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

import _path  # noqa: F401
from fakes import FakeRedis
from rt_demo import worker as wmod

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule():
    # Ожидаемые предупреждения (шина down) не засоряют вывод тестов;
    # assertLogs при этом продолжает работать.
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule():
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


def events(r, type_=None):
    out = [json.loads(m) for ch, m in r.published if ch == "rt:events"]
    if type_:
        out = [e for e in out if e["type"] == type_]
    return out


class WorkerTestBase(unittest.TestCase):
    def setUp(self):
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

    def tearDown(self):
        self._tmp.cleanup()

    def read(self, *parts):
        with open(os.path.join(self.shared, *parts), encoding="utf-8") as f:
            return f.read().splitlines()


class ParseCommandTest(unittest.TestCase):
    def test_json(self):
        self.assertEqual(wmod.parse_command('{"cmd": "ping"}'), "ping")
        self.assertEqual(wmod.parse_command(b'{"cmd": "touch"}'), "touch")

    def test_plain(self):
        self.assertEqual(wmod.parse_command("ping"), "ping")
        self.assertEqual(wmod.parse_command(" touch \n"), "touch")

    def test_unknown(self):
        self.assertIsNone(wmod.parse_command('{"cmd": "rm -rf"}'))
        self.assertIsNone(wmod.parse_command("hello"))
        self.assertIsNone(wmod.parse_command('{"x": 1}'))
        self.assertIsNone(wmod.parse_command("[1,2]"))
        self.assertIsNone(wmod.parse_command(None))


class StartTest(WorkerTestBase):
    def test_register(self):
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

    def test_start_bus_down_then_registers_on_heartbeat(self):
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
    def test_heartbeat(self):
        self.w.start()
        self.w.heartbeat()
        self.w.heartbeat()
        ts = float(self.r.get("rt:hb:rt-worker-001"))
        self.assertAlmostEqual(ts, time.time(), delta=5)
        self.assertEqual(self.r.expiry["rt:hb:rt-worker-001"], 15)
        lines = self.read("workers", "rt-worker-001.log")
        self.assertEqual(len(lines), 2)
        self.assertIn("heartbeat", lines[0])
        self.assertIn("pod=pod-a", lines[0])

    def test_heartbeat_survives_bus_down(self):
        self.w.start()
        self.r.down = True
        self.w.heartbeat()  # не бросает
        self.assertEqual(len(self.read("workers", "rt-worker-001.log")), 1)


class ReRegisterTest(WorkerTestBase):
    """I1: после удаления rt:* (повторный bus-initializer / рестарт Redis) worker возвращается."""

    def test_reregister_after_wipe(self):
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

    def test_reregister_after_rt_keys_deleted_by_bus_init(self):
        from rt_demo import bus_init

        self.w.start()
        bus_init.reset_bus(self.r)
        self.w.heartbeat()
        self.assertEqual(self.r.scard("rt:workers"), 1)
        self.assertIn("pod", self.r.hgetall("rt:worker:rt-worker-001"))

    def test_reregister_after_outage_and_wipe(self):
        self.w.start()
        self.r.down = True
        self.w.heartbeat()
        self.assertFalse(self.w.registered)
        self.r.down = False
        self.r.flushall()
        self.w.heartbeat()
        self.assertEqual(self.r.smembers("rt:workers"), {"rt-worker-001"})

    def test_no_duplicate_started_while_registered(self):
        self.w.start()
        for _ in range(3):
            self.w.heartbeat()
        self.assertEqual(len(events(self.r, "started")), 1)

    def test_started_field_stable(self):
        self.w.start()
        first = self.r.hgetall("rt:worker:rt-worker-001")["started"]
        self.r.flushall()
        self.w.heartbeat()
        self.assertEqual(
            self.r.hgetall("rt:worker:rt-worker-001")["started"], first
        )


class CommandTest(WorkerTestBase):
    def test_ping(self):
        self.w.start()
        self.w.handle_command('{"cmd": "ping"}')
        pong = events(self.r, "pong")
        self.assertEqual(len(pong), 1)
        self.assertEqual(pong[0]["worker"], "rt-worker-001")
        self.assertEqual(pong[0]["node"], "node-1")

    def test_touch(self):
        self.w.start()
        self.w.handle_command("touch")
        path = os.path.join(self.shared, "workers", "rt-worker-001.touch")
        self.assertTrue(os.path.isfile(path))
        with open(path) as f:
            self.assertIn("pod=pod-a", f.read())
        self.assertEqual(len(events(self.r, "touched")), 1)

    def test_unknown_ignored(self):
        self.w.start()
        n = len(self.r.published)
        self.w.handle_command('{"cmd": "explode"}')
        self.assertEqual(len(self.r.published), n)

    def test_listener_thread(self):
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

    def test_listener_reconnects(self):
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
    def test_response_ok(self):
        self.w.start()
        self.w.heartbeat()
        self.w.handle_command("touch")
        self.assertEqual(
            self.w.tcp_response(),
            "RT-SYSTEM-OK: Hello from rt-worker-001 pod=pod-a node=node-1 bus=ok shared_files=2\n",
        )

    def test_response_down_no_dir(self):
        r = FakeRedis()
        r.down = True
        w = wmod.Worker(
            name="w",
            pod="p",
            node="n",
            shared_dir=os.path.join(self.shared, "missing"),
            redis=r,
        )
        self.assertEqual(
            w.tcp_response(),
            "RT-SYSTEM-OK: Hello from w pod=p node=n bus=down shared_files=0\n",
        )


class TcpServerTest(WorkerTestBase):
    def test_responds_on_connect(self):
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

    def test_reply_not_lost_when_client_sends_data(self):
        """`echo | nc`: клиент шлёт "\\n" до чтения; ответ не должен теряться из-за RST."""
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
                    # Дать серверу время ответить и (в старой версии) закрыть сокет
                    # с непрочитанным "\n" -> RST. nc по POLLERR/ECONNRESET теряет
                    # ответ; Python-recv отдал бы буфер, поэтому проверяем сам RST.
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
    def test_shutdown(self):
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

    def test_shutdown_bus_down(self):
        self.w.start()
        self.r.down = True
        self.w.shutdown()  # не бросает
        self.assertIn("stopping", self.read("events.log")[-1])


class RunTest(WorkerTestBase):
    def test_run_until_stop(self):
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
    """M1: обработчик сигнала не вызывает stop.set() синхронно в главном потоке."""

    def test_sigterm_stops_main(self):
        from unittest import mock

        captured = {}
        stop_seen = threading.Event()

        def fake_run(worker, stop, port):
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
                mock.patch.object(wmod.common, "setup_logging"),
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
    def test_env(self):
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

    def test_defaults(self):
        w, port = wmod.worker_from_env(
            {}, redis_factory=lambda cfg: FakeRedis()
        )
        self.assertEqual(port, 0)
        self.assertEqual(w.pod, "-")
        self.assertTrue(w.name)

    def test_bad_port(self):
        with self.assertRaises(ValueError):
            wmod.worker_from_env(
                {"LISTEN_PORT": "abc"}, redis_factory=lambda cfg: FakeRedis()
            )


if __name__ == "__main__":
    unittest.main()
