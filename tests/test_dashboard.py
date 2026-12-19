import unittest

import _path  # noqa: F401
from rt_demo import dashboard

EVIL = '<script>alert("x")</script>'


def sample(**over):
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
            {"type": "pong", "worker": "rt-worker-001", "ts": 1700000000}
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
        },
    }
    st.update(over)
    return st


class DashboardTest(unittest.TestCase):
    def test_basic_content(self):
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
        self.assertIn("/api/bus/broadcast", html)
        self.assertIn("/api/teardown", html)
        self.assertIn("/api/bootstrap", html)
        self.assertIn("/api/workers", html)
        self.assertIn("1 из 2", html)
        # у launcher'а нет кнопки удаления
        self.assertNotIn('data-pod="rt-launcher-x"', html)
        self.assertIn('data-pod="rt-worker-001-abc"', html)

    def test_escaping(self):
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
            },
        )
        html = dashboard.render(st)
        self.assertNotIn(EVIL, html)
        self.assertNotIn('alert("x")', html)
        self.assertIn("&lt;script&gt;", html)

    def test_empty_status(self):
        html = dashboard.render({})
        self.assertIn("нет данных", html)


if __name__ == "__main__":
    unittest.main()
