"""Модульные тесты rt_demo.dashboard.render (HTML-панель launcher'а).

Проверяются наличие ключевых элементов страницы (автообновление, поды,
worker'ы, события, кнопки API), экранирование всех значений status
(защита от XSS) и отображение пустого status.
"""

import unittest
from typing import Any

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from rt_demo import dashboard

EVIL = '<script>alert("x")</script>'


def sample(**over: Any) -> dict[str, Any]:
    """Возвращает образцовый status launcher'а; over заменяет поля."""
    st = {
        "namespace": "rt-system",
        "bootstrap": {
            "phase": "done",
            "error": None,
            "runs": 1,
            "started_at": "t0",
            "finished_at": "t1",
        },
        "pods": [
            {
                "name": "rt-worker-001-abc",
                "node": "astra-worker1",
                "phase": "Running",
                "restarts": 1,
                "role": "worker",
            },
            {
                "name": "rt-launcher-x",
                "node": "n",
                "phase": "Running",
                "restarts": 0,
                "role": "launcher",
            },
        ],
        "worker_deployments": ["rt-worker-001", "rt-worker-002"],
        "workers_alive": ["rt-worker-001"],
        "bus": "ok",
        "k8s_error": None,
        "events": [
            {
                "type": "pong",
                "worker": "rt-worker-001",
                "ts": 1700000000,
                "seq": 7,
            }
        ],
        "shared": {
            "dir": "/shared",
            "files": [
                {
                    "path": "events.log",
                    "size": 10,
                    "mtime": 1700000000,
                    "dir": False,
                }
            ],
            "truncated": False,
            "error": None,
            "available": True,
            "age": 1.0,
            "unavailable": None,
        },
    }
    st.update(over)
    return st


class DashboardTest(unittest.TestCase):
    """HTML-страница панели: dashboard.render()."""

    def test_basic_content(self) -> None:
        """Страница содержит автообновление, поды, worker'ов и события."""
        html = dashboard.render(sample())
        self.assertIn(
            '<noscript><meta http-equiv="refresh" content="3"></noscript>',
            html,
        )
        # вне <noscript> meta refresh нет — обновляет JS-таймер
        self.assertEqual(html.count('http-equiv="refresh"'), 1)
        self.assertIn("setInterval(", html)
        self.assertIn(", 3000)", html)
        self.assertIn("document.activeElement", html)
        self.assertIn("inFlight", html)
        self.assertIn("rt-worker-001-abc", html)
        self.assertIn("astra-worker1", html)
        self.assertIn("events.log", html)
        self.assertIn("pong", html)
        # служебный seq не попадает в «Прочее»
        self.assertNotIn("seq", html)
        self.assertIn("/api/bus/broadcast", html)
        self.assertIn("/api/teardown", html)
        self.assertIn("/api/bootstrap", html)
        self.assertIn("/api/workers", html)
        self.assertIn("1 из 2", html)
        # у launcher'а нет кнопки удаления
        self.assertNotIn('data-pod="rt-launcher-x"', html)
        self.assertIn('data-pod="rt-worker-001-abc"', html)

    def test_escaping(self) -> None:
        """Все значения из status экранируются (нет XSS)."""
        st = sample(
            namespace=EVIL,
            bus=EVIL,
            k8s_error=EVIL,
            bootstrap={"phase": EVIL, "error": EVIL, "runs": EVIL},
            pods=[
                {
                    "name": EVIL,
                    "node": EVIL,
                    "phase": EVIL,
                    "restarts": EVIL,
                    "role": EVIL,
                }
            ],
            workers_alive=[EVIL],
            events=[
                {
                    "type": EVIL,
                    "worker": EVIL,
                    "pod": EVIL,
                    "node": EVIL,
                    "ts": EVIL,
                    "extra": EVIL,
                }
            ],
            shared={
                "dir": EVIL,
                "files": [{"path": EVIL, "size": EVIL, "mtime": EVIL}],
                "error": EVIL,
                "available": False,
                "unavailable": EVIL,
            },
        )
        html = dashboard.render(st)
        self.assertNotIn(EVIL, html)
        self.assertNotIn('alert("x")', html)
        self.assertIn("&lt;script&gt;", html)

    def test_shared_unavailable(self) -> None:
        """Недоступная общая папка (NFS не отвечает) видна на странице."""
        ok = dashboard.render(sample())
        self.assertNotIn("Общая папка недоступна", ok)
        shared = dict(sample()["shared"])
        shared.update(
            available=False,
            age=42.0,
            unavailable="NFS не отвечает: последнее успешное чтение 42 с",
        )
        html = dashboard.render(sample(shared=shared))
        self.assertIn("Общая папка недоступна", html)
        self.assertIn("NFS не отвечает", html)
        self.assertIn("42 с", html)
        # последний известный список всё ещё показан
        self.assertIn("events.log", html)

    def test_fetch_sends_csrf_header(self) -> None:
        """Все запросы дашборда несут заголовок X-RT-Demo: 1 (I1)."""
        html = dashboard.render(sample())
        self.assertIn("'X-RT-Demo': '1'", html)
        self.assertEqual(html.count("fetch("), 1)

    def test_empty_status(self) -> None:
        """Пустой status отображается как «нет данных»."""
        html = dashboard.render({})
        self.assertIn("нет данных", html)


if __name__ == "__main__":
    unittest.main()
