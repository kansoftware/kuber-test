"""Smoke-тесты точки входа scripts/rt-ops.py через subprocess.

Проверяются коды выхода при запуске из произвольного каталога (cwd=/)
и то, что импорт rt_ops.constants под ``python3 -E`` не тянет
зависимости образа (redis, kubernetes, flask).
"""

import os
import subprocess
import sys
import unittest

import _path  # noqa: F401  # импорт ради побочного эффекта: пути в sys.path

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
RT_OPS = os.path.join(REPO, "scripts", "rt-ops.py")


def run_py(*args: str) -> subprocess.CompletedProcess[str]:
    """Запускает python3 -E с аргументами из cwd=/ и пустым окружением."""
    return subprocess.run(
        [sys.executable, "-E", *args],
        cwd="/",
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


class RtOpsEntryTest(unittest.TestCase):
    """scripts/rt-ops.py как отдельный процесс."""

    def test_unknown_subcommand_exit_2(self) -> None:
        """Неизвестная подкоманда — код 2 и ОШИБКА в stderr."""
        res = run_py(RT_OPS, "bogus")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("ОШИБКА: неизвестная подкоманда: bogus", res.stderr)
        self.assertEqual(res.stdout, "")

    def test_help_from_root_cwd(self) -> None:
        """--help работает из cwd=/ (пути считаются от __file__)."""
        res = run_py(RT_OPS, "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("teardown", res.stdout)

    def test_constants_import_is_light(self) -> None:
        """Импорт rt_ops.constants не загружает redis/kubernetes/flask."""
        code = (
            "import sys\n"
            f"sys.path[:0] = [{os.path.join(REPO, 'app')!r}, "
            f"{os.path.join(REPO, 'scripts')!r}]\n"
            "import rt_ops.constants\n"
            "bad = sorted(m for m in ('redis', 'kubernetes', 'flask')"
            " if m in sys.modules)\n"
            "print(','.join(bad))\n"
        )
        res = run_py("-c", code)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
