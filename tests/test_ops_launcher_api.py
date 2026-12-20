"""Тесты rt_ops.launcher_api: UrllibTransport и LauncherClient.

UrllibTransport проверяется на loopback ThreadingHTTPServer (127.0.0.1,
порт выбирает ОС) — единственное место в тестах rt_ops с настоящим
сокетом. LauncherClient дополнительно проверяется с записывающим
фейковым Transport.
"""

import json
import os
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from rt_ops import runtime
from rt_ops.launcher_api import LauncherClient, UrllibTransport, succeeded
from rt_ops.runtime import HttpResult


class _Handler(BaseHTTPRequestHandler):
    """Обработчик loopback-сервера: ответ выбирается по пути."""

    seen: ClassVar[list[dict[str, Any]]] = []
    release: ClassVar[threading.Event] = threading.Event()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Не печатать журнал запросов в stderr тестов."""

    def _reply(self, code: int, body: str) -> None:
        """Отправляет ответ code с телом body."""
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self) -> None:
        """Записывает запрос и отвечает по пути."""
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else None
        self.seen.append(
            {
                "method": self.command,
                "path": self.path,
                "csrf": self.headers.get("X-RT-Demo"),
                "ctype": self.headers.get("Content-Type"),
                "body": body,
            }
        )
        if self.path == "/healthz":
            self._reply(200, '{"ok": true}')
        elif self.path == "/api/status":
            self._reply(200, '{"events_seq": 3, "bus": "ok"}')
        elif self.path == "/bad-json":
            self._reply(200, "<html>не JSON</html>")
        elif self.path == "/list-json":
            self._reply(200, "[1, 2]")
        elif self.path == "/conflict":
            self._reply(409, '{"error": "bootstrap уже выполняется"}')
        elif self.path == "/unavailable":
            self._reply(503, '{"error": "шина недоступна"}')
        elif self.path == "/drop":
            # Разрыв соединения без ответа.
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        elif self.path == "/slow":
            self.release.wait(5)
            try:
                self._reply(200, "{}")
            except OSError:
                pass  # клиент уже ушёл по таймауту
        else:
            self._reply(404, '{"error": "not found"}')

    def do_GET(self) -> None:  # noqa: N802  # имя задано BaseHTTPRequestHandler
        """GET-запрос."""
        self._handle()

    def do_POST(self) -> None:  # noqa: N802  # имя задано BaseHTTPRequestHandler
        """POST-запрос."""
        self._handle()


def _is_proxy_var(name: str) -> bool:
    """Переменная окружения, влияющая на выбор прокси urllib."""
    return name.lower().endswith("_proxy")


class LoopbackTest(unittest.TestCase):
    """UrllibTransport и LauncherClient против настоящего HTTP-сервера."""

    server: ThreadingHTTPServer
    base: str
    env_patch: Any

    @classmethod
    def setUpClass(cls) -> None:
        """Запускает сервер на 127.0.0.1 в отдельном потоке.

        Переменные прокси окружения разработчика убираются, no_proxy=*:
        urllib обращается к loopback-серверу напрямую.
        """
        env = {k: v for k, v in os.environ.items() if not _is_proxy_var(k)}
        env.update(no_proxy="*", NO_PROXY="*")
        cls.env_patch = mock.patch.dict(os.environ, env, clear=True)
        cls.env_patch.start()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.daemon_threads = True
        port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{port}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        """Останавливает сервер."""
        _Handler.release.set()
        cls.server.shutdown()
        cls.server.server_close()
        cls.env_patch.stop()

    def setUp(self) -> None:
        """Очищает журнал запросов сервера."""
        _Handler.seen.clear()

    def client(self) -> LauncherClient:
        """Клиент к loopback-серверу на настоящем транспорте."""
        return LauncherClient(self.base, UrllibTransport())

    def test_runtime_uses_same_transport(self) -> None:
        """Одна реализация: launcher_api ре-экспортирует runtime'овскую."""
        self.assertIs(UrllibTransport, runtime.UrllibTransport)
        self.assertIsInstance(
            runtime.Runtime.real().transport, UrllibTransport
        )

    def test_post_sends_csrf_and_json(self) -> None:
        """POST: X-RT-Demo: 1, Content-Type JSON, тело — json или {}."""
        res = self.client().post("/api/workers", {"count": 10})
        self.assertEqual(res.status, 404)
        self.client().post("/api/bootstrap")
        first, second = _Handler.seen
        self.assertEqual(first["method"], "POST")
        self.assertEqual(first["csrf"], "1")
        self.assertEqual(first["ctype"], "application/json")
        self.assertEqual(json.loads(first["body"]), {"count": 10})
        self.assertEqual(second["csrf"], "1")
        self.assertEqual(second["body"], "{}")

    def test_2xx(self) -> None:
        """2xx — статус и тело; healthz True; status — словарь."""
        c = self.client()
        self.assertTrue(c.healthz())
        self.assertEqual(c.status(), {"events_seq": 3, "bus": "ok"})
        res = UrllibTransport().request(
            "GET", self.base + "/healthz", {}, None, 5
        )
        self.assertEqual(res, HttpResult(200, '{"ok": true}'))
        self.assertTrue(succeeded(res))
        get = _Handler.seen[0]
        self.assertEqual(get["method"], "GET")
        self.assertIsNone(get["csrf"])

    def test_409(self) -> None:
        """409 — код и тело ошибки, не исключение."""
        res = self.client().post("/conflict")
        self.assertEqual(res.status, 409)
        self.assertIn("bootstrap уже выполняется", res.body)
        self.assertFalse(succeeded(res))

    def test_503(self) -> None:
        """503 — код и тело; status() по такому пути был бы None."""
        res = self.client().post("/unavailable")
        self.assertEqual(res, HttpResult(503, '{"error": "шина недоступна"}'))
        self.assertFalse(succeeded(res))

    def test_connection_drop(self) -> None:
        """Разрыв соединения без ответа — status None."""
        res = self.client().post("/drop")
        self.assertEqual(res, HttpResult(None, ""))
        self.assertFalse(succeeded(res))

    def test_invalid_json(self) -> None:
        """Невалидный JSON или не объект — status() возвращает None."""
        c = self.client()
        self.assertIsNone(c.get_json("/bad-json"))
        self.assertIsNone(c.get_json("/list-json"))
        self.assertIsNone(c.get_json("/conflict"))
        self.assertEqual(
            c.get_json("/api/status"), {"events_seq": 3, "bus": "ok"}
        )

    def test_timeout(self) -> None:
        """Таймаут — status None."""
        _Handler.release.clear()
        try:
            res = UrllibTransport().request(
                "GET", self.base + "/slow", {}, None, 0.2
            )
        finally:
            _Handler.release.set()
        self.assertEqual(res, HttpResult(None, ""))

    def test_refused(self) -> None:
        """Соединение отклонено (URLError) — None; healthz False."""
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        c = LauncherClient(f"http://127.0.0.1:{port}", UrllibTransport())
        self.assertFalse(c.healthz())
        self.assertIsNone(c.status())
        self.assertEqual(c.post("/api/teardown"), HttpResult(None, ""))


class _RecTransport:
    """Transport, записывающий запросы и отвечающий заданным результатом."""

    def __init__(self, result: HttpResult) -> None:
        """Все запросы получат result."""
        self.result = result
        self.calls: list[tuple[str, str, dict[str, str], str | None, float]]
        self.calls = []

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """Записывает запрос."""
        self.calls.append((method, url, headers, body, timeout))
        return self.result


class LauncherClientTest(unittest.TestCase):
    """URL, таймауты и разбор ответов LauncherClient."""

    def test_for_host(self) -> None:
        """for_host: http://HOST:10080."""
        t = _RecTransport(HttpResult(200, "{}"))
        c = LauncherClient.for_host("203.0.113.10", t)
        self.assertEqual(c.base, "http://203.0.113.10:10080")

    def test_timeouts_and_urls(self) -> None:
        """Таймауты: healthz 5 с, status 15 с, post 60 с по умолчанию."""
        t = _RecTransport(HttpResult(200, "{}"))
        c = LauncherClient("http://h:10080", t)
        c.healthz()
        c.status()
        c.post("/api/teardown", timeout=90)
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        self.assertEqual(
            [(m, u, to) for m, u, _h, _b, to in t.calls],
            [
                ("GET", "http://h:10080/healthz", 5),
                ("GET", "http://h:10080/api/status", 15),
                ("POST", "http://h:10080/api/teardown", 90),
                ("POST", "http://h:10080/api/bus/broadcast", 60),
            ],
        )
        self.assertEqual(t.calls[3][3], '{"cmd": "ping"}')
        for _m, _u, headers, _b, _t in t.calls[2:]:
            self.assertEqual(headers["X-RT-Demo"], "1")

    def test_http_error_status(self) -> None:
        """status() при HTTP >= 400 — None (как curl -f); healthz False."""
        c = LauncherClient(
            "http://h:10080", _RecTransport(HttpResult(500, "{}"))
        )
        self.assertIsNone(c.status())
        self.assertFalse(c.healthz())

    def test_succeeded(self) -> None:
        """succeeded: только 2xx."""
        self.assertTrue(succeeded(HttpResult(202, "")))
        self.assertFalse(succeeded(HttpResult(302, "")))
        self.assertFalse(succeeded(HttpResult(None, "")))


class FakeClusterLauncherTest(unittest.TestCase):
    """Фейковый launcher ops_fakes.FakeCluster ведёт себя как stub-curl."""

    def client(
        self, **st: Any
    ) -> tuple[LauncherClient, ops_fakes.FakeCluster]:
        """Клиент к FakeCluster с переопределениями состояния st."""
        cluster = ops_fakes.FakeCluster(**st)
        return LauncherClient.for_host("stub", cluster), cluster

    def test_ready_status(self) -> None:
        """«Всё готово»: 30 worker'ов, epoch e1, событий нет."""
        c, cluster = self.client()
        self.assertTrue(c.healthz())
        s = c.status()
        assert s is not None
        self.assertEqual(len(s["workers_alive"]), 30)
        self.assertEqual((s["events_seq"], s["events_epoch"]), (0, "e1"))
        self.assertEqual(cluster.requests[0][:2], ("GET", "/healthz"))

    def test_status_fail_and_skip(self) -> None:
        """status_fail — нет ответа; status_skip откладывает сбой."""
        c, _ = self.client(status_fail=1, status_skip=1)
        self.assertIsNotNone(c.status())
        self.assertIsNone(c.status())
        self.assertIsNotNone(c.status())

    def test_alive_lag(self) -> None:
        """alive_lag ответов — alive_low живых, потом все."""
        c, _ = self.client(alive_lag=1, alive_low=7)
        s1, s2 = c.status(), c.status()
        assert s1 is not None and s2 is not None
        self.assertEqual(len(s1["workers_alive"]), 7)
        self.assertEqual(len(s2["workers_alive"]), 30)

    def test_bootstrap(self) -> None:
        """Bootstrap: 202; bootstrap_works=False — состояние не меняется."""
        down = {
            "phase": "torn-down",
            "bus": "down",
            "redis_ready": 0,
            "deps": 0,
            "alive": 0,
        }
        c, cluster = self.client(**down)
        self.assertEqual(c.post("/api/bootstrap").status, 202)
        self.assertEqual(cluster.st["bus"], "ok")
        c, cluster = self.client(bootstrap_works=False, **down)
        c.post("/api/bootstrap")
        self.assertEqual(cluster.st["bus"], "down")
        self.assertEqual(cluster.st["bootstrap_calls"], 1)
        self.assertEqual(cluster.posts(), ["/api/bootstrap"])

    def test_workers(self) -> None:
        """Масштабирование; alive_cap; без шины рост — 409."""
        c, cluster = self.client(alive_cap=19)
        self.assertEqual(c.post("/api/workers", {"count": 20}).status, 200)
        self.assertEqual((cluster.st["deps"], cluster.st["alive"]), (20, 19))
        c, cluster = self.client(redis_ready=0, deps=10)
        self.assertEqual(c.post("/api/workers", {"count": 5}).status, 200)
        res = c.post("/api/workers", {"count": 20})
        self.assertEqual(res.status, 409)
        self.assertIn("выполните POST /api/bootstrap", res.body)

    def test_delete_pod(self) -> None:
        """Удаление: stopping старого pod'а, started нового; варианты."""
        c, cluster = self.client(bus_gone_after_delete=True)
        c.post("/api/pods/rt-worker-001-g1/delete")
        evs = cluster.st["events"]
        self.assertEqual(
            [(e["type"], e["pod"], e["seq"]) for e in evs],
            [
                ("stopping", "rt-worker-001-g1", 1),
                ("started", "rt-worker-001-g2", 2),
            ],
        )
        self.assertEqual(cluster.st["redis_ready"], 0)
        c, cluster = self.client(started_from_old=True)
        c.post("/api/pods/x/delete")
        self.assertEqual(cluster.st["events"][1]["pod"], "rt-worker-001-g1")
        c, cluster = self.client(pod_events=False)
        c.post("/api/pods/x/delete")
        self.assertEqual(cluster.st["events"], [])

    def test_broadcast(self) -> None:
        """Ответы живых, extra_reply/no_reply, код ошибки."""
        c, cluster = self.client(
            alive=3, extra_reply=["rt-worker-021"], no_reply=["rt-worker-002"]
        )
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        self.assertEqual(
            [(e["type"], e["worker"]) for e in cluster.st["events"]],
            [
                ("pong", "rt-worker-001"),
                ("pong", "rt-worker-003"),
                ("pong", "rt-worker-021"),
            ],
        )
        c.post("/api/bus/broadcast", {"cmd": "touch"})
        self.assertEqual(cluster.st["events"][-1]["type"], "touched")
        c, _ = self.client(broadcast_code=503)
        res = c.post("/api/bus/broadcast", {"cmd": "ping"})
        self.assertEqual(res.status, 503)
        self.assertIn("выполните POST /api/bootstrap", res.body)

    def test_restarts_on_broadcast(self) -> None:
        """restart_on_broadcast — seq с нуля, epoch e2; keep_seq — e3."""
        c, cluster = self.client(
            **ops_fakes.old_events(), restart_on_broadcast=True
        )
        self.assertEqual(cluster.st["seq"], 62)
        self.assertEqual(len(cluster.st["events"]), 50)
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        s = c.status()
        assert s is not None
        self.assertEqual((s["events_epoch"], s["events_seq"]), ("e2", 30))
        c, cluster = self.client(
            **ops_fakes.old_events(), restart_keep_seq=True
        )
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        s = c.status()
        assert s is not None
        self.assertEqual((s["events_epoch"], s["events_seq"]), ("e3", 87))

    def test_buffer_and_ts(self) -> None:
        """Буфер — 50 последних; ts — по часам FakeCluster."""
        c, cluster = self.client()
        cluster.clock.sleep(5)
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        c.post("/api/bus/broadcast", {"cmd": "ping"})
        evs = cluster.st["events"]
        self.assertEqual((len(evs), evs[0]["seq"]), (50, 11))
        self.assertEqual(evs[0]["ts"], ops_fakes.TS0 + 5)

    def test_other_paths(self) -> None:
        """Teardown — 200; неизвестный путь — 404; launcher_down — None."""
        c, cluster = self.client()
        self.assertEqual(c.post("/api/teardown").status, 200)
        self.assertEqual(c.post("/nope").status, 404)
        cluster.st["launcher_down"] = True
        self.assertFalse(c.healthz())
        self.assertEqual(cluster.requests[0][2]["X-RT-Demo"], "1")


if __name__ == "__main__":
    unittest.main()
