"""Модульные тесты rt_demo.config.Config.

Проверяются значения по умолчанию, переопределение через переменные
окружения, валидация некорректных значений (ValueError с именем
переменной) и неизменяемость конфигурации.
"""

import unittest
from typing import Any, cast

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from rt_demo import config
from rt_demo.config import Config


class DefaultsTest(unittest.TestCase):
    """Значения конфигурации по умолчанию."""

    def test_defaults_from_empty_env(self) -> None:
        """Пустое окружение даёт все значения по умолчанию."""
        cfg = Config.from_env({})
        self.assertEqual(cfg.namespace, "rt-system")
        self.assertEqual(cfg.image, "rt-demo:1.0")
        self.assertEqual(cfg.total_workers, 30)
        self.assertEqual(cfg.batch_size, 5)
        self.assertEqual(cfg.batch_delay_sec, 0.5)
        self.assertEqual(cfg.port_workers, 3)
        self.assertEqual(cfg.redis_host, "redis-bus")
        self.assertEqual(cfg.redis_port, 6379)
        self.assertEqual(cfg.shared_dir, "/shared")
        self.assertEqual(cfg.base_port, 10000)
        self.assertEqual(cfg.pvc_name, "rt-shared")

    def test_default_constructor_matches_empty_env(self) -> None:
        """Config() равен Config.from_env({})."""
        self.assertEqual(Config(), Config.from_env({}))

    def test_from_env_defaults_to_os_environ(self) -> None:
        """Без аргумента from_env() читает os.environ."""
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"TOTAL_WORKERS": "7"}):
            self.assertEqual(Config.from_env().total_workers, 7)


class OverridesTest(unittest.TestCase):
    """Переопределение параметров переменными окружения."""

    def test_all_overrides(self) -> None:
        """Каждая переменная окружения переопределяет своё поле."""
        env = {
            "NAMESPACE": "ns2",
            "IMAGE": "img:2",
            "TOTAL_WORKERS": "12",
            "BATCH_SIZE": "4",
            "BATCH_DELAY_SEC": "1.25",
            "PORT_WORKERS": "2",
            "REDIS_HOST": "bus",
            "REDIS_PORT": "6380",
            "SHARED_DIR": "/data",
            "BASE_PORT": "11000",
            "PVC_NAME": "other-pvc",
        }
        cfg = Config.from_env(env)
        self.assertEqual(cfg.namespace, "ns2")
        self.assertEqual(cfg.image, "img:2")
        self.assertEqual(cfg.total_workers, 12)
        self.assertEqual(cfg.batch_size, 4)
        self.assertEqual(cfg.batch_delay_sec, 1.25)
        self.assertEqual(cfg.port_workers, 2)
        self.assertEqual(cfg.redis_host, "bus")
        self.assertEqual(cfg.redis_port, 6380)
        self.assertEqual(cfg.shared_dir, "/data")
        self.assertEqual(cfg.base_port, 11000)
        self.assertEqual(cfg.pvc_name, "other-pvc")

    def test_whitespace_is_stripped(self) -> None:
        """Пробелы вокруг чисел отбрасываются."""
        cfg = Config.from_env(
            {"TOTAL_WORKERS": " 8 ", "BATCH_DELAY_SEC": " 2 "}
        )
        self.assertEqual(cfg.total_workers, 8)
        self.assertEqual(cfg.batch_delay_sec, 2.0)

    def test_empty_string_means_default(self) -> None:
        """Пустая строка означает значение по умолчанию."""
        cfg = Config.from_env({"TOTAL_WORKERS": "", "NAMESPACE": ""})
        self.assertEqual(cfg.total_workers, 30)
        self.assertEqual(cfg.namespace, "rt-system")

    def test_zero_is_allowed(self) -> None:
        """Ноль допустим для числа worker'ов, портов и паузы."""
        cfg = Config.from_env(
            {"TOTAL_WORKERS": "0", "PORT_WORKERS": "0", "BATCH_DELAY_SEC": "0"}
        )
        self.assertEqual(cfg.total_workers, 0)
        self.assertEqual(cfg.port_workers, 0)
        self.assertEqual(cfg.batch_delay_sec, 0.0)


class ValidationTest(unittest.TestCase):
    """Отклонение некорректных значений окружения."""

    def test_garbage_int(self) -> None:
        """Нечисловое целое -> ValueError с именем переменной."""
        for key in (
            "TOTAL_WORKERS",
            "BATCH_SIZE",
            "PORT_WORKERS",
            "REDIS_PORT",
            "BASE_PORT",
        ):
            with self.subTest(key=key):
                with self.assertRaises(ValueError) as ctx:
                    Config.from_env({key: "abc"})
                self.assertIn(key, str(ctx.exception))

    def test_total_workers_above_max(self) -> None:
        """TOTAL_WORKERS больше MAX_WORKERS -> ValueError."""
        self.assertEqual(config.MAX_WORKERS, 200)
        cfg = Config.from_env({"TOTAL_WORKERS": "200"})
        self.assertEqual(cfg.total_workers, 200)
        with self.assertRaises(ValueError) as ctx:
            Config.from_env({"TOTAL_WORKERS": "201"})
        self.assertIn("TOTAL_WORKERS", str(ctx.exception))

    def test_port_workers_above_total(self) -> None:
        """PORT_WORKERS больше TOTAL_WORKERS -> ValueError."""
        cfg = Config.from_env({"TOTAL_WORKERS": "2", "PORT_WORKERS": "2"})
        self.assertEqual(cfg.port_workers, 2)
        with self.assertRaises(ValueError) as ctx:
            Config.from_env({"TOTAL_WORKERS": "2", "PORT_WORKERS": "3"})
        self.assertIn("PORT_WORKERS", str(ctx.exception))

    def test_node_port_range(self) -> None:
        """Порты worker'ов BASE_PORT+1..+PORT_WORKERS — в NodePort."""
        cfg = Config.from_env({})
        self.assertEqual(
            (cfg.node_port_min, cfg.node_port_max), (10000, 20000)
        )
        # Ровно на верхней границе — допустимо.
        ok = Config.from_env({"BASE_PORT": "19997", "PORT_WORKERS": "3"})
        self.assertEqual(ok.base_port, 19997)
        bad_envs: list[dict[str, str]] = [
            {"BASE_PORT": "19998", "PORT_WORKERS": "3"},
            {"BASE_PORT": "8000"},
            {"NODE_PORT_MIN": "10002"},
            {"NODE_PORT_MIN": "30000", "NODE_PORT_MAX": "32767"},
        ]
        for env in bad_envs:
            with self.subTest(env=env):
                with self.assertRaises(ValueError) as ctx:
                    Config.from_env(env)
                self.assertIn("BASE_PORT", str(ctx.exception))
        # Без портовых worker'ов диапазон не проверяется.
        cfg0 = Config.from_env({"BASE_PORT": "1", "PORT_WORKERS": "0"})
        self.assertEqual(cfg0.base_port, 1)
        moved = Config.from_env(
            {
                "NODE_PORT_MIN": "30000",
                "NODE_PORT_MAX": "32767",
                "BASE_PORT": "30000",
            }
        )
        self.assertEqual(moved.node_port_min, 30000)

    def test_node_port_bounds(self) -> None:
        """NODE_PORT_MIN <= NODE_PORT_MAX, оба в 1..65535."""
        bad_envs: list[dict[str, str]] = [
            {"NODE_PORT_MIN": "0"},
            {"NODE_PORT_MAX": "65536"},
            {"NODE_PORT_MIN": "20001", "NODE_PORT_MAX": "20000"},
            {"NODE_PORT_MAX": "abc"},
        ]
        for env in bad_envs:
            with self.subTest(env=env):
                with self.assertRaises(ValueError) as ctx:
                    Config.from_env(env)
                self.assertIn("NODE_PORT", str(ctx.exception))

    def test_redis_port_range(self) -> None:
        """REDIS_PORT вне 1..65535 -> ValueError."""
        self.assertEqual(
            Config.from_env({"REDIS_PORT": "65535"}).redis_port, 65535
        )
        for value in ("0", "65536"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError) as ctx:
                    Config.from_env({"REDIS_PORT": value})
                self.assertIn("REDIS_PORT", str(ctx.exception))

    def test_constructor_validates(self) -> None:
        """Прямой вызов Config(...) проверяет те же ограничения."""
        with self.assertRaises(ValueError):
            Config(total_workers=1, port_workers=2)

    def test_float_for_int_rejected(self) -> None:
        """Дробное значение для целого поля отклоняется."""
        with self.assertRaises(ValueError):
            Config.from_env({"TOTAL_WORKERS": "3.5"})

    def test_negative_int(self) -> None:
        """Отрицательное целое отклоняется."""
        with self.assertRaises(ValueError):
            Config.from_env({"TOTAL_WORKERS": "-1"})

    def test_garbage_float(self) -> None:
        """Нечисловая пауза -> ValueError с именем переменной."""
        with self.assertRaises(ValueError) as ctx:
            Config.from_env({"BATCH_DELAY_SEC": "soon"})
        self.assertIn("BATCH_DELAY_SEC", str(ctx.exception))

    def test_negative_float(self) -> None:
        """Отрицательная пауза отклоняется."""
        with self.assertRaises(ValueError):
            Config.from_env({"BATCH_DELAY_SEC": "-0.1"})

    def test_nan_and_inf_rejected(self) -> None:
        """Значения nan и inf для паузы отклоняются."""
        for value in ("nan", "inf"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    Config.from_env({"BATCH_DELAY_SEC": value})

    def test_batch_size_must_be_positive(self) -> None:
        """BATCH_SIZE=0 отклоняется."""
        with self.assertRaises(ValueError):
            Config.from_env({"BATCH_SIZE": "0"})

    def test_ports_must_be_positive(self) -> None:
        """Нулевые REDIS_PORT и BASE_PORT отклоняются."""
        for key in ("REDIS_PORT", "BASE_PORT"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    Config.from_env({key: "0"})


class FrozenTest(unittest.TestCase):
    """Неизменяемость Config."""

    def test_frozen(self) -> None:
        """Присваивание полю Config бросает FrozenInstanceError."""
        import dataclasses

        cfg = Config()
        with self.assertRaises(dataclasses.FrozenInstanceError):
            # Присваивание запрещено и для mypy (read-only), поэтому
            # обращаемся через Any: проверяем именно поведение в рантайме.
            cast(Any, cfg).namespace = "x"


if __name__ == "__main__":
    unittest.main()
