"""Smoke-тесты точки входа scripts/rt-ops.py через subprocess.

Проверяются коды выхода при запуске из произвольного каталога (cwd=/)
и то, что импорт rt_ops.constants под ``python3 -E`` не тянет
зависимости образа (redis, kubernetes, flask).
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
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

    def test_broken_pipe_is_quiet_141(self) -> None:
        """Закрытый stdout (``| head -c1``) — код 141 без traceback."""
        r, w = os.pipe()
        os.close(r)
        try:
            res = subprocess.run(
                [sys.executable, "-E", RT_OPS, "--help"],
                cwd="/",
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                stdout=w,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            os.close(w)
        self.assertEqual(res.returncode, 141, res.stderr)
        self.assertEqual(res.stderr, "")


SCRIPTS = os.path.join(REPO, "scripts")
WRAPPERS = ("demo", "deploy", "teardown")
ROOT_SCRIPTS = frozenset({"setup-nfs.sh", "load-image.sh", "build-image.sh"})
SYS_PATH = "/usr/bin:/bin"
# Обязательные переменные cluster.env каждой подкоманды: по ним видно,
# что обёртка вызвала именно свою подкоманду.
REQUIRED = {
    "demo": ["LAUNCHER_HOST", "NODE_IP"],
    "deploy": ["LAUNCHER_HOST", "NFS_SERVER", "NFS_PATH"],
    "teardown": ["LAUNCHER_HOST"],
}


class WrapperSmokeTest(unittest.TestCase):
    """scripts/{demo,deploy,teardown}.sh как отдельные процессы."""

    def setUp(self) -> None:
        """Создаёт tmp-HOME и kubectl-ловушку, пишущую вызовы в файл."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.trap_dir = os.path.join(self.tmp, "trap")
        os.mkdir(self.trap_dir)
        self.trap_log = os.path.join(self.tmp, "kubectl.log")
        trap = os.path.join(self.trap_dir, "kubectl")
        with open(trap, "w", encoding="utf-8") as fh:
            fh.write(f'#!/bin/sh\necho "$@" >> {self.trap_log}\nexit 0\n')
        os.chmod(trap, 0o755)

    def run_wrapper(
        self, name: str, *args: str, extra: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        """Запускает scripts/<name>.sh из cwd=/ с явным минимальным env."""
        env = {"PATH": f"{self.trap_dir}:{SYS_PATH}", "HOME": self.tmp}
        env.update(extra or {})
        return subprocess.run(
            [os.path.join(SCRIPTS, f"{name}.sh"), *args],
            cwd="/",
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def assert_trap_unused(self) -> None:
        """Ловушка kubectl ни разу не вызывалась."""
        self.assertFalse(os.path.exists(self.trap_log))

    def test_teardown_help(self) -> None:
        """teardown.sh --help — код 0, справка в stdout."""
        res = self.run_wrapper("teardown", "--help")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--all", res.stdout)
        self.assert_trap_unused()

    def test_demo_deploy_help(self) -> None:
        """demo.sh/deploy.sh --help — код 0: обёртка передаёт "$@"."""
        missing = os.path.join(self.tmp, "no-such-cluster.env")
        heads = {
            "demo": "Пошаговый сценарий демонстрации rt-demo",
            "deploy": "Развёртывание демо rt-demo",
        }
        for name, head in heads.items():
            with self.subTest(wrapper=name):
                res = self.run_wrapper(
                    name, "--help", extra={"RT_CONFIG": missing}
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertTrue(res.stdout.startswith(head), res.stdout)
                self.assertEqual(res.stderr, "")
                self.assert_trap_unused()

    def test_missing_config_exit_1(self) -> None:
        """RT_CONFIG на несуществующий файл — код 1 и подсказка cp."""
        missing = os.path.join(self.tmp, "no-such-cluster.env")
        for name in WRAPPERS:
            with self.subTest(wrapper=name):
                res = self.run_wrapper(name, extra={"RT_CONFIG": missing})
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertIn(
                    "(cp cluster.env.example cluster.env)", res.stderr
                )
                self.assertIn(missing, res.stderr)
                self.assertEqual(
                    re.findall(r"не задано (\w+)", res.stderr),
                    REQUIRED[name],
                )
                self.assert_trap_unused()

    def test_teardown_bogus_exit_2(self) -> None:
        """teardown.sh --bogus — код 2, ОШИБКА в stderr."""
        res = self.run_wrapper("teardown", "--bogus")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("ОШИБКА: неизвестный аргумент: --bogus", res.stderr)
        self.assert_trap_unused()

    def test_no_python3_exit_1(self) -> None:
        """Без python3 в PATH обёртка выходит с кодом 1 и сообщением."""
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        bash = shutil.which("bash", path=SYS_PATH)
        assert bash is not None
        os.symlink(bash, os.path.join(bin_dir, "bash"))
        self.assertIsNone(shutil.which("python3", path=bin_dir))
        for name in WRAPPERS:
            with self.subTest(wrapper=name):
                res = self.run_wrapper(name, "--help", extra={"PATH": bin_dir})
                self.assertEqual(res.returncode, 1, res.stderr)
                self.assertIn(
                    "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)",
                    res.stderr,
                )
                self.assertEqual(res.stdout, "")


class WrapperSourceTest(unittest.TestCase):
    """Обёртки scripts/*.sh (кроме root-скриптов) — без curl/nc/heredoc."""

    def test_no_curl_nc_heredoc(self) -> None:
        """В обёртках нет curl, nc и heredoc (в т.ч. heredoc-Python)."""
        names = sorted(
            n
            for n in os.listdir(SCRIPTS)
            if n.endswith(".sh") and n not in ROOT_SCRIPTS
        )
        self.assertEqual(names, [f"{w}.sh" for w in WRAPPERS])
        bad = re.compile(r"\bcurl\b|\bnc\b|<<")
        for name in names:
            with self.subTest(script=name):
                path = os.path.join(SCRIPTS, name)
                with open(path, encoding="utf-8") as fh:
                    hits = [
                        line
                        for line in fh
                        if not line.lstrip().startswith("#")
                        and bad.search(line)
                    ]
                self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
