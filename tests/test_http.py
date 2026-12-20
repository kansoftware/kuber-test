"""Тесты HTTP-слоя launcher'а: create_app() через test_client Flask.

Проверяются карта маршрутов и методов (405 для чужого метода), JSON-тела
ошибок (400/403/404/405/409/500/502/503), обязательный заголовок
X-RT-Demo у изменяющих запросов, 202/409 у /api/bootstrap, 503 у
/api/bus/broadcast при недоступной шине, /healthz и HTML-дашборд.

Flask на хосте не установлен, поэтому тесты пропускаются там и
выполняются в образе rt-demo (где есть python3-flask):
``docker run --rm -v "$PWD:/src" -w /src rt-demo:1.0 python3 -m unittest
discover -s tests``.
"""

import importlib.util
import logging
import tempfile
import threading
import unittest
from typing import Any
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from fakes import FakeClock, FakeK8s, FakeRedis, JsonDict
from rt_demo import launcher
from rt_demo import manifests as m
from rt_demo.config import Config

HAVE_FLASK = importlib.util.find_spec("flask") is not None
CSRF = {"X-RT-Demo": "1"}

# Изменяющие маршруты: (метод, путь, JSON-тело).
MUTATING: list[tuple[str, str, JsonDict | None]] = [
    ("POST", "/api/bootstrap", None),
    ("POST", "/api/workers", {"count": 1}),
    ("DELETE", "/api/workers/rt-worker-001", None),
    ("POST", "/api/pods/rt-worker-001-x/delete", None),
    ("POST", "/api/bus/broadcast", {"cmd": "ping"}),
    ("POST", "/api/teardown", None),
]

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule() -> None:
    """Глушит логгер rt_demo на время тестов модуля."""
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule() -> None:
    """Возвращает логгер rt_demo в исходное состояние."""
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


@unittest.skipUnless(HAVE_FLASK, "flask не установлен (тесты идут в образе)")
class HttpTest(unittest.TestCase):
    """HTTP API launcher'а поверх FakeK8s и FakeRedis."""

    def setUp(self) -> None:
        """Создаёт Launcher на фейках и тестовый клиент Flask."""
        cfg = Config(
            total_workers=3,
            batch_size=3,
            port_workers=1,
            shared_dir=tempfile.mkdtemp(),
        )
        self.k8s = FakeK8s(launcher.K8sApiError)
        # Шина развёрнута (без записи в k8s.calls): иначе /api/workers -> 409.
        self.k8s.objects[("Deployment", m.REDIS_NAME)] = m.redis_deployment(
            cfg
        )
        self.redis = FakeRedis()
        self.clock = FakeClock()
        self.la = launcher.Launcher(
            self.k8s,
            cfg,
            lambda: self.redis,
            sleep=self.clock.sleep,
            clock=self.clock.time,
        )
        self.app = launcher.create_app(self.la)
        self.app.testing = True
        self.client = self.app.test_client()

    def call(
        self,
        method: str,
        path: str,
        body: JsonDict | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Выполняет запрос method path с JSON-телом body."""
        kw: dict[str, Any] = {"headers": headers or {}}
        if body is not None:
            kw["json"] = body
        return self.client.open(path, method=method, **kw)

    def assert_json_error(self, resp: Any, code: int) -> str:
        """Проверяет код и JSON-тело {"error": str}; возвращает текст."""
        self.assertEqual(resp.status_code, code, resp.get_data(as_text=True))
        self.assertEqual(resp.mimetype, "application/json")
        data = resp.get_json()
        self.assertIsInstance(data, dict)
        self.assertIsInstance(data.get("error"), str)
        return str(data["error"])

    # --- маршруты

    def test_route_map(self) -> None:
        """Набор маршрутов и методов совпадает с документированным API."""
        got = {
            (rule.rule, method)
            for rule in self.app.url_map.iter_rules()
            if rule.endpoint != "static"
            for method in rule.methods - {"HEAD", "OPTIONS"}
        }
        self.assertEqual(
            got,
            {
                ("/healthz", "GET"),
                ("/api/status", "GET"),
                ("/", "GET"),
                ("/api/bootstrap", "POST"),
                ("/api/workers", "POST"),
                ("/api/workers/<name>", "DELETE"),
                ("/api/pods/<name>/delete", "POST"),
                ("/api/bus/broadcast", "POST"),
                ("/api/teardown", "POST"),
            },
        )

    def test_wrong_method_405_json(self) -> None:
        """Чужой метод -> 405 JSON с заголовком Allow (без X-RT-Demo)."""
        for method, path in (
            ("GET", "/api/teardown"),
            ("POST", "/api/status"),
            ("GET", "/api/workers/rt-worker-001"),
            ("DELETE", "/healthz"),
        ):
            with self.subTest(method=method, path=path):
                resp = self.call(method, path)
                self.assert_json_error(resp, 405)
                self.assertIn("Allow", resp.headers)

    def test_unknown_route_404_json(self) -> None:
        """Неизвестный путь -> 404 JSON (и для POST без заголовка)."""
        self.assert_json_error(self.call("GET", "/nope"), 404)
        self.assert_json_error(self.call("POST", "/api/nope"), 404)

    def test_healthz(self) -> None:
        """/healthz отвечает ok текстом."""
        resp = self.call("GET", "/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_data(as_text=True), "ok")

    def test_index_html(self) -> None:
        """/ отдаёт HTML-дашборд с заголовком X-RT-Demo в fetch."""
        resp = self.call("GET", "/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.mimetype, "text/html")
        html = resp.get_data(as_text=True)
        self.assertIn("<html", html)
        self.assertIn("'X-RT-Demo': '1'", html)

    def test_status_json(self) -> None:
        """/api/status — JSON статуса с полем shared.available."""
        resp = self.call("GET", "/api/status")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["namespace"], "rt-system")
        self.assertIn("available", data["shared"])
        self.assertEqual(data["events_epoch"], self.la.events.epoch)

    # --- CSRF-заголовок

    def test_mutating_without_header_403(self) -> None:
        """Изменяющие запросы без X-RT-Demo: 1 -> 403 и ничего не делают."""
        for method, path, body in MUTATING:
            variants: list[dict[str, str]] = [{}, {"X-RT-Demo": "0"}]
            for headers in variants:
                with self.subTest(method=method, path=path, h=headers):
                    resp = self.call(method, path, body, headers)
                    err = self.assert_json_error(resp, 403)
                    self.assertIn("X-RT-Demo", err)
        self.assertEqual(self.k8s.calls, [])
        self.assertEqual(self.redis.published, [])
        self.assertEqual(self.la.bootstrap_status()["runs"], 0)

    def test_mutating_with_header_passes(self) -> None:
        """С заголовком запрос доходит до обработчика."""
        resp = self.call("POST", "/api/workers", {"count": 2}, CSRF)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            resp.get_json()["created"], ["rt-worker-001", "rt-worker-002"]
        )
        resp = self.call("POST", "/api/teardown", None, CSRF)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(
            "rt-worker-001", resp.get_json()["deleted"]["Deployment"]
        )

    # --- ошибки бизнес-логики

    def test_bad_request_400(self) -> None:
        """Некорректные count, имя worker'а, cmd -> 400 JSON."""
        for count in ("²", "x", -1, 201, None):
            with self.subTest(count=count):
                self.assert_json_error(
                    self.call("POST", "/api/workers", {"count": count}, CSRF),
                    400,
                )
        self.assert_json_error(
            self.call("DELETE", "/api/workers/redis-bus", None, CSRF), 400
        )
        self.assert_json_error(
            self.call("POST", "/api/bus/broadcast", {"cmd": "rm"}, CSRF), 400
        )

    def test_not_found_404(self) -> None:
        """Нет worker'а или pod'а -> 404 JSON."""
        self.assert_json_error(
            self.call("DELETE", "/api/workers/rt-worker-009", None, CSRF), 404
        )
        self.assert_json_error(
            self.call("POST", "/api/pods/rt-worker-009-x/delete", None, CSRF),
            404,
        )

    def test_k8s_error_502(self) -> None:
        """K8sApiError -> 502 с префиксом Kubernetes API."""
        self.k8s.fail_create[("Deployment", "rt-worker-001")] = 403
        err = self.assert_json_error(
            self.call("POST", "/api/workers", {"count": 1}, CSRF), 502
        )
        self.assertTrue(err.startswith("Kubernetes API: 403"), err)

    def test_unexpected_error_500_json(self) -> None:
        """Непредусмотренное исключение -> JSON 500, а не HTML Flask."""
        with (
            mock.patch.object(
                self.la, "teardown", side_effect=RuntimeError("бум")
            ),
            self.assertLogs("rt_demo.launcher", logging.ERROR) as logs,
        ):
            err = self.assert_json_error(
                self.call("POST", "/api/teardown", None, CSRF), 500
            )
        # в логе — текст исключения и traceback
        self.assertIsNotNone(logs.records[-1].exc_info)
        self.assertIn("бум", logs.output[-1])
        # текст исключения не раскрывается клиенту, но пишется в лог
        self.assertEqual(err, launcher.INTERNAL_ERROR_MESSAGE)
        self.assertNotIn("бум", err)
        with mock.patch.object(self.la, "status", side_effect=KeyError("k")):
            self.assert_json_error(self.call("GET", "/api/status"), 500)

    def test_broadcast_503_when_bus_down(self) -> None:
        """Шина недоступна -> 503 JSON; доступна -> 200 и receivers."""
        resp = self.call("POST", "/api/bus/broadcast", {"cmd": "ping"}, CSRF)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["cmd"], "ping")
        self.redis.down = True
        err = self.assert_json_error(
            self.call("POST", "/api/bus/broadcast", {"cmd": "ping"}, CSRF),
            503,
        )
        self.assertEqual(
            err,
            "шина недоступна: fake redis is down. Если шина не развёрнута, "
            "выполните POST /api/bootstrap",
        )

    def test_workers_409_after_teardown(self) -> None:
        """После teardown /api/workers -> 409 с подсказкой, ничего не создано.

        Фаза bootstrap в /api/status — torn-down.
        """
        self.assertEqual(
            self.call("POST", "/api/teardown", None, CSRF).status_code, 200
        )
        self.k8s.calls.clear()
        err = self.assert_json_error(
            self.call("POST", "/api/workers", {"count": 5}, CSRF), 409
        )
        self.assertEqual(
            err, "шина не развёрнута, выполните POST /api/bootstrap"
        )
        self.assertEqual(
            [c for c in self.k8s.calls if c[0] in ("create", "replace")], []
        )
        self.assertEqual(self.k8s.names("Deployment"), [])
        st = self.call("GET", "/api/status").get_json()
        self.assertEqual(st["bootstrap"]["phase"], "torn-down")
        self.assertEqual(st["events_seq"], 0)
        # уменьшение (создавать никого не нужно) без шины разрешено
        resp = self.call("POST", "/api/workers", {"count": 0}, CSRF)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["created"], [])

    def test_bootstrap_202_then_409(self) -> None:
        """/api/bootstrap: 202 при старте, 409 пока идёт, 202 после."""
        gate = threading.Event()
        entered = threading.Event()

        def slow(cancel: threading.Event | None = None) -> None:
            """Заменяет bootstrap: ждёт gate и завершается фазой done."""
            entered.set()
            gate.wait(5)
            self.la._finish("done", None)

        with mock.patch.object(self.la, "bootstrap", slow):
            resp = self.call("POST", "/api/bootstrap", None, CSRF)
            self.assertEqual(resp.status_code, 202)
            self.assertEqual(resp.get_json(), {"started": True})
            self.assertTrue(entered.wait(5))
            self.assert_json_error(
                self.call("POST", "/api/bootstrap", None, CSRF), 409
            )
            gate.set()
            thread = self.la._boot_thread
            assert thread is not None
            thread.join(5)
            resp = self.call("POST", "/api/bootstrap", None, CSRF)
            self.assertEqual(resp.status_code, 202)
            thread = self.la._boot_thread
            assert thread is not None
            thread.join(5)

    def test_teardown_conflict_409(self) -> None:
        """Teardown, не дождавшийся bootstrap'а, -> 409 JSON."""
        with mock.patch.object(
            self.la,
            "teardown",
            side_effect=launcher.ConflictError("bootstrap ещё выполняется"),
        ):
            err = self.assert_json_error(
                self.call("POST", "/api/teardown", None, CSRF), 409
            )
        self.assertIn("bootstrap", err)


if __name__ == "__main__":
    unittest.main()
