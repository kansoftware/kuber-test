"""Тесты rt_ops.status: ready_problems (ready_state) и summary_lines."""

import unittest
from typing import Any

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
from rt_ops.status import (
    Problem,
    alive_names,
    only_alive_missing,
    ready_problems,
    summary_lines,
)


def ready(**over: Any) -> dict[str, Any]:
    """Статус «всё готово» (30 worker'ов) с переопределениями."""
    w = [f"rt-worker-{k:03d}" for k in range(1, 31)]
    s: dict[str, Any] = {
        "total_workers": 30,
        "bootstrap": {"phase": "done", "running": False},
        "bus": "ok",
        "worker_deployments": w,
        "workers_alive": w,
    }
    s.update(over)
    return s


class ReadyProblemsTest(unittest.TestCase):
    """Каждая ветка ready_state, порядок и тексты."""

    def test_ready(self) -> None:
        """Всё выполнено — пусто."""
        self.assertEqual(ready_problems(ready(), 1), [])

    def test_unavailable(self) -> None:
        """Статус недоступен — одна проблема, остальное не проверяется."""
        self.assertEqual(
            ready_problems(None, 0),
            [Problem("unavailable", "статус launcher'а недоступен")],
        )

    def test_running(self) -> None:
        """Bootstrap выполняется — фаза не проверяется."""
        s = ready(bootstrap={"phase": "bus", "running": True})
        self.assertEqual(
            ready_problems(s, 1),
            [Problem("running", "bootstrap выполняется (фаза bus)")],
        )

    def test_phase(self) -> None:
        """Фаза не done; bootstrap нет — фаза None."""
        self.assertEqual(
            ready_problems(ready(bootstrap={"phase": "torn-down"}), 1),
            [Problem("phase", "фаза bootstrap: torn-down (нужна done)")],
        )
        self.assertEqual(
            ready_problems(ready(bootstrap=None), 1),
            [Problem("phase", "фаза bootstrap: None (нужна done)")],
        )

    def test_bus_ready(self) -> None:
        """redis-bus не Ready."""
        self.assertEqual(
            ready_problems(ready(), 0),
            [Problem("bus_ready", "redis-bus не Ready")],
        )

    def test_bus(self) -> None:
        """Шина не ok; нет ключа — None."""
        self.assertEqual(
            ready_problems(ready(bus="down: connection refused"), 1),
            [Problem("bus", "шина: down: connection refused")],
        )
        s = ready()
        del s["bus"]
        self.assertEqual(ready_problems(s, 1), [Problem("bus", "шина: None")])

    def test_deps(self) -> None:
        """Deployment'ов не total."""
        s = ready(worker_deployments=["a"] * 31)
        self.assertEqual(
            ready_problems(s, 1),
            [Problem("deps", "worker Deployment'ов: 31 (нужно 30)")],
        )

    def test_alive(self) -> None:
        """Живых меньше total; больше — не проблема."""
        self.assertEqual(
            ready_problems(ready(workers_alive=["a"] * 7), 1),
            [Problem("alive", "живых по heartbeat: 7 (нужно >= 30)")],
        )
        self.assertEqual(
            ready_problems(ready(workers_alive=["a"] * 31), 1), []
        )

    def test_all_in_order(self) -> None:
        """Шина down после teardown: все условия по порядку."""
        s = {
            "total_workers": 30,
            "bootstrap": {"phase": "torn-down", "running": False},
            "bus": "down: connection refused",
            "worker_deployments": [],
            "workers_alive": [],
        }
        probs = ready_problems(s, 0)
        self.assertEqual(
            [p.kind for p in probs],
            ["phase", "bus_ready", "bus", "deps", "alive"],
        )
        self.assertEqual(
            [p.text for p in probs],
            [
                "фаза bootstrap: torn-down (нужна done)",
                "redis-bus не Ready",
                "шина: down: connection refused",
                "worker Deployment'ов: 0 (нужно 30)",
                "живых по heartbeat: 0 (нужно >= 30)",
            ],
        )

    def test_null_fields(self) -> None:
        """total/списки None — 0; при total 0 deps и alive в порядке."""
        s = {
            "bootstrap": {"phase": "done"},
            "bus": "ok",
            "total_workers": None,
            "worker_deployments": None,
            "workers_alive": None,
        }
        self.assertEqual(ready_problems(s, 1), [])

    def test_only_alive_missing(self) -> None:
        """Только alive — pod'ы стартуют; иначе нет."""
        alive = Problem("alive", "живых по heartbeat: 7 (нужно >= 30)")
        self.assertTrue(only_alive_missing([alive]))
        self.assertFalse(only_alive_missing([]))
        self.assertFalse(only_alive_missing([Problem("deps", "x"), alive]))


class AliveNamesTest(unittest.TestCase):
    """alive_names: сортированы, без повторов; None — пусто."""

    def test_names(self) -> None:
        """Как alive_names в demo.sh."""
        self.assertEqual(
            alive_names({"workers_alive": ["b", "a", "b"]}), ["a", "b"]
        )
        self.assertEqual(alive_names({"workers_alive": None}), [])
        self.assertEqual(alive_names(None), [])


class SummaryLinesTest(unittest.TestCase):
    """summary_lines повторяет status_summary (print Python)."""

    def test_full(self) -> None:
        """Все поля; dict/None печатаются как в Python."""
        s = {
            "bootstrap": {"phase": "done", "running": False},
            "bus": "ok",
            "worker_deployments": ["a", "b"],
            "total_workers": 30,
            "workers_alive": ["a"],
            "pods": [
                {"phase": "Running", "node": "node-a", "role": "worker"},
                {"phase": "Running", "node": None, "role": "worker"},
                {"phase": "Pending", "node": "node-b", "role": "launcher"},
            ],
            "shared": {
                "dir": "/shared",
                "files": ["x"],
                "available": False,
                "unavailable": "stale",
            },
            "k8s_error": "Forbidden",
        }
        self.assertEqual(
            summary_lines(s),
            [
                "bootstrap: done",
                "шина: ok",
                "worker Deployment'ов: 2 из 30",
                "живых worker'ов (heartbeat): 1",
                "pod'ов: 3 {'Running': 2, 'Pending': 1}",
                "worker'ы по узлам: {'node-a': 1, '-': 1}",
                "файлов в /shared : 1",
                "общая папка недоступна: stale",
                "ошибка K8s: Forbidden",
            ],
        )

    def test_minimal(self) -> None:
        """Пустой статус: bootstrap без phase печатается целиком."""
        self.assertEqual(
            summary_lines({"bootstrap": {"running": True}}),
            [
                "bootstrap: {'running': True}",
                "шина: None",
                "worker Deployment'ов: 0 из None",
                "живых worker'ов (heartbeat): 0",
                "pod'ов: 0 {}",
                "worker'ы по узлам: {}",
                "файлов в None : 0",
            ],
        )
        self.assertEqual(summary_lines({})[0], "bootstrap: {}")


if __name__ == "__main__":
    unittest.main()
