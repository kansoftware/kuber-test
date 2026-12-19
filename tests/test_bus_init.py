"""Модульные тесты rt_demo.bus_init (Job bus-initializer).

Проверяются: ожидание PING шины с повторами и таймаутом (wait_for_bus),
очистка ключей rt:* с флагом готовности и событием bus-ready (reset_bus),
подготовка общей папки (prepare_shared) и коды возврата main().
Redis заменён FakeRedis, время — FakeClock (без реального ожидания).
"""

import json
import logging
import os
import tempfile
import unittest

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from fakes import FakeClock, FakeConnectionError, FakeRedis
from rt_demo import bus_init

_RT_LOG = logging.getLogger("rt_demo")


def setUpModule() -> None:
    """Глушит логгер rt_demo на время тестов модуля."""
    # Ожидаемые ошибки (таймаут PING) не засоряют вывод тестов.
    _RT_LOG.addHandler(logging.NullHandler())
    _RT_LOG.propagate = False


def tearDownModule() -> None:
    """Возвращает логгер rt_demo в исходное состояние."""
    _RT_LOG.handlers[:] = [
        h for h in _RT_LOG.handlers if not isinstance(h, logging.NullHandler)
    ]
    _RT_LOG.propagate = True


class FlakyRedis(FakeRedis):
    """PING падает первые `fails` раз."""

    def __init__(self, fails: int) -> None:
        """Создаёт шину, PING которой падает первые fails раз."""
        super().__init__()
        self.fails = fails
        self.pings = 0

    def ping(self) -> bool:
        """Считает вызовы и бросает ошибку первые fails раз."""
        self.pings += 1
        if self.pings <= self.fails:
            raise FakeConnectionError("not yet")
        return True


class WaitForBusTest(unittest.TestCase):
    """Ожидание готовности Redis: wait_for_bus()."""

    def test_returns_after_retries(self) -> None:
        """Повторяет PING с интервалом, пока шина не ответит."""
        r = FlakyRedis(fails=3)
        clock = FakeClock()
        bus_init.wait_for_bus(
            r, timeout=120, interval=2, sleep=clock.sleep, clock=clock.time
        )
        self.assertEqual(r.pings, 4)
        self.assertEqual(clock.sleeps, [2, 2, 2])

    def test_timeout_raises(self) -> None:
        """Бросает TimeoutError, если шина не ответила за timeout."""
        r = FakeRedis()
        r.down = True
        clock = FakeClock()
        with self.assertRaises(TimeoutError):
            bus_init.wait_for_bus(
                r, timeout=120, interval=2, sleep=clock.sleep, clock=clock.time
            )
        self.assertGreaterEqual(clock.now, 120)
        self.assertLessEqual(clock.now, 122)

    def test_immediate_success_no_sleep(self) -> None:
        """Не спит, если шина ответила с первого раза."""
        clock = FakeClock()
        bus_init.wait_for_bus(FakeRedis(), sleep=clock.sleep, clock=clock.time)
        self.assertEqual(clock.sleeps, [])


class ResetBusTest(unittest.TestCase):
    """Сброс шины: reset_bus()."""

    def test_deletes_rt_keys_sets_ready_publishes(self) -> None:
        """Удаляет только rt:*, ставит rt:bus:ready и публикует bus-ready."""
        r = FakeRedis()
        r.set("rt:hb:rt-worker-001", "1")
        r.sadd("rt:workers", "rt-worker-001")
        r.hset("rt:worker:rt-worker-001", mapping={"pod": "p"})
        r.set("other", "keep")
        deleted = bus_init.reset_bus(r)
        self.assertEqual(deleted, 3)
        self.assertEqual(r.keys("rt:*"), ["rt:bus:ready"])
        self.assertEqual(r.get("rt:bus:ready"), "1")
        self.assertEqual(r.get("other"), "keep")
        self.assertEqual(len(r.published), 1)
        channel, msg = r.published[0]
        self.assertEqual(channel, "rt:events")
        self.assertEqual(json.loads(msg)["type"], "bus-ready")


class PrepareSharedTest(unittest.TestCase):
    """Подготовка общей папки: prepare_shared()."""

    def test_creates_dirs_and_log_line(self) -> None:
        """Создаёт workers/ и пишет строку в events.log."""
        with tempfile.TemporaryDirectory() as d:
            bus_init.prepare_shared(d, pod="bi-1", node="n1")
            self.assertTrue(os.path.isdir(os.path.join(d, "workers")))
            with open(os.path.join(d, "events.log")) as f:
                lines = f.read().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn("bus initialized", lines[0])
            self.assertIn("pod=bi-1", lines[0])
            self.assertIn("node=n1", lines[0])

    def test_idempotent_appends(self) -> None:
        """Повторный запуск дописывает строку, не затирая файл."""
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "workers"))
            with open(os.path.join(d, "events.log"), "w") as f:
                f.write("old\n")
            bus_init.prepare_shared(d, pod="p", node="n")
            with open(os.path.join(d, "events.log")) as f:
                lines = f.read().splitlines()
            self.assertEqual(lines[0], "old")
            self.assertEqual(len(lines), 2)


class MainTest(unittest.TestCase):
    """Точка входа bus-initializer: main()."""

    def _env(self, d: str) -> dict[str, str]:
        """Возвращает окружение контейнера с общей папкой d."""
        return {"SHARED_DIR": d, "POD_NAME": "bi-1", "NODE_NAME": "n1"}

    def test_main_success(self) -> None:
        """При доступной шине чистит rt:*, готовит папку, код 0."""
        r = FakeRedis()
        r.set("rt:old", "x")
        with tempfile.TemporaryDirectory() as d:
            code = bus_init.main(env=self._env(d), redis_factory=lambda cfg: r)
            self.assertEqual(code, 0)
            self.assertTrue(os.path.isfile(os.path.join(d, "events.log")))
        self.assertIsNone(r.get("rt:old"))
        self.assertEqual(r.get("rt:bus:ready"), "1")

    def test_main_timeout_exit_1(self) -> None:
        """Без шины по таймауту — код 1, общая папка не трогается."""
        r = FakeRedis()
        r.down = True
        clock = FakeClock()
        with tempfile.TemporaryDirectory() as d:
            code = bus_init.main(
                env=self._env(d),
                redis_factory=lambda cfg: r,
                sleep=clock.sleep,
                clock=clock.time,
            )
            self.assertEqual(code, 1)
            self.assertFalse(os.path.exists(os.path.join(d, "events.log")))


if __name__ == "__main__":
    unittest.main()
