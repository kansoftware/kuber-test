"""Тесты подкоманды teardown (rt_ops.teardown) и обёртки teardown.sh.

Сценарии идут in-process через ``cli.run(["teardown", …], runtime)`` с
FakeCluster (kubectl и launcher) и виртуальными часами. Конфиг — только
фиктивный cluster.env во временном каталоге (RT_CONFIG); логи
launcher'а пишутся во временный LOG_DIR.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from rt_ops import cli
from rt_ops.constants import TEARDOWN_SELECTOR
from rt_ops.runtime import Completed, Runtime

REPO = Path(__file__).resolve().parents[1]
TEARDOWN_SH = REPO / "scripts" / "teardown.sh"
ROOT = Path("/srv/rt")
HOST = "203.0.113.10"
LOG_NAME = "rt-launcher-20261219T160000Z.log"
PREV_NAME = "rt-launcher-20261219T160000Z-previous.log"

CLUSTER_ENV = """\
CONTROL_HOST=stub-cp
CONTROL_IP=203.0.113.10
WORKER1_HOST=stub-w1
WORKER1_IP=203.0.113.21
WORKER2_HOST=stub-w2
WORKER2_IP=203.0.113.22
SSH_USER=stub
NFS_PATH=/srv/rt-shared
NFS_NET=203.0.113.0/24
"""


def write_cluster_env(directory: Path) -> Path:
    """Фиктивный cluster.env (права 0644, как требует clusterenv)."""
    path = directory / "cluster.env"
    path.write_text(CLUSTER_ENV)
    path.chmod(0o644)
    return path


class TeardownCase(unittest.TestCase):
    """Общая подготовка: временные LOG_DIR и cluster.env."""

    def setUp(self) -> None:
        """Временный каталог, cluster.env и env прогона."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.logs = self.tmp / "logs"
        self.logs.mkdir()
        self.env = {
            "RT_CONFIG": str(write_cluster_env(self.tmp)),
            "LOG_DIR": str(self.logs),
        }

    def run_td(
        self,
        cluster: ops_fakes.FakeCluster | None,
        *args: str,
        **env: str,
    ) -> tuple[int, Runtime]:
        """cli.run(["teardown", *args]) с env self.env + env."""
        rt = ops_fakes.make_runtime(
            cluster, env={**self.env, **env}, repo_root=ROOT
        )
        return cli.run(["teardown", *args], rt), rt

    @staticmethod
    def cluster(**st: Any) -> ops_fakes.FakeCluster:  # noqa: ANN401
        """FakeCluster с переопределениями состояния st."""
        return ops_fakes.FakeCluster(**st)

    @staticmethod
    def out(rt: Runtime) -> str:
        """Весь stdout прогона."""
        return rt.stdout.getvalue()  # type: ignore[attr-defined, no-any-return]

    @staticmethod
    def err(rt: Runtime) -> str:
        """Весь stderr прогона."""
        return rt.stderr.getvalue()  # type: ignore[attr-defined, no-any-return]


class LogsTest(TeardownCase):
    """Шаг 0: логи launcher'а в LOG_DIR."""

    def test_logs_saved_by_utcnow(self) -> None:
        """Файл rt-launcher-<UTC>.log с логами; --previous нет — файла нет."""
        code, rt = self.run_td(self.cluster())
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(sorted(os.listdir(self.logs)), [LOG_NAME])
        text = (self.logs / LOG_NAME).read_text()
        self.assertIn(
            "2026-12-19T16:00:01.000000000Z launcher: bootstrap done\n", text
        )
        self.assertIn(
            f"\n==> Сохранение логов launcher'а в {self.logs}/{LOG_NAME}\n"
            "  сохранено строк: 2\n",
            self.out(rt),
        )
        self.assertNotIn("логи предыдущего контейнера", self.out(rt))
        self.assertEqual(self.err(rt), "")

    def test_previous_logs_saved(self) -> None:
        """Есть предыдущий контейнер — его логи в *-previous.log."""
        code, rt = self.run_td(self.cluster(previous=True))
        self.assertEqual(code, 0)
        self.assertIn("launcher: упал", (self.logs / PREV_NAME).read_text())
        self.assertIn(
            f"  логи предыдущего контейнера: {self.logs}/{PREV_NAME}\n",
            self.out(rt),
        )

    def test_logs_written_as_utf8_regardless_of_locale(self) -> None:
        """Логи пишутся в UTF-8 даже при ASCII-локали (U+FFFD, кириллица)."""

        def ascii_locale(encoding: str | None, stacklevel: int = 2) -> str:
            # Кодировка по умолчанию (локаль) — ASCII; явная — как есть.
            return "ascii" if encoding in (None, "locale") else str(encoding)

        c = self.cluster()
        orig = c._kubectl

        def logs_with_unicode(a: list[str]) -> Completed:
            res = orig(a)
            if a[:1] == ["logs"] and "--previous" not in a:
                return Completed(res.rc, "старт \ufffd\n", res.err)
            return res

        with (
            mock.patch.object(c, "_kubectl", logs_with_unicode),
            mock.patch("io.text_encoding", ascii_locale),
        ):
            code, rt = self.run_td(c)
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(
            (self.logs / LOG_NAME).read_bytes(),
            "старт \ufffd\n".encode(),
        )
        self.assertIn("  сохранено строк: 1\n", self.out(rt))

    def test_logs_fail_warns_and_continues(self) -> None:
        """Сбой kubectl logs — предупреждение, файла нет, teardown идёт."""
        code, rt = self.run_td(self.cluster(logs_fail=True))
        self.assertEqual(code, 0)
        self.assertEqual(os.listdir(self.logs), [])
        self.assertIn(
            "ПРЕДУПРЕЖДЕНИЕ: не удалось сохранить логи launcher'а в "
            f"{self.logs}/{LOG_NAME}\n",
            self.err(rt),
        )
        self.assertIn("POST /api/teardown", self.out(rt))
        self.assertIn("==> Готово", self.out(rt))

    def test_log_dir_not_writable_warns(self) -> None:
        """Каталог LOG_DIR не существует — предупреждение, exit 0."""
        missing = self.tmp / "нет"
        code, rt = self.run_td(self.cluster(), LOG_DIR=str(missing))
        self.assertEqual(code, 0)
        self.assertIn(
            "ПРЕДУПРЕЖДЕНИЕ: не удалось сохранить логи launcher'а в "
            f"{missing}/{LOG_NAME}\n",
            self.err(rt),
        )

    def test_log_dir_default_tmp(self) -> None:
        """LOG_DIR не задан — /tmp (путь в выводе)."""
        c = self.cluster(logs_fail=True)
        env = dict(self.env)
        del env["LOG_DIR"]
        rt = ops_fakes.make_runtime(c, env=env, repo_root=ROOT)
        self.assertEqual(cli.run(["teardown"], rt), 0)
        self.assertIn(f"в /tmp/{LOG_NAME}", self.out(rt))


class ApiTest(TeardownCase):
    """Шаг 1: POST /api/teardown, повторы при 409 и fallback."""

    def test_normal_path_commands(self) -> None:
        """Полный порядок команд и POST с CSRF-заголовком, таймаут 90."""
        c = self.cluster()
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        k8s = ROOT / "k8s"
        self.assertEqual(
            c.kubectl_calls(),
            [
                "get namespace rt-system",
                "logs deploy/rt-launcher --all-containers --timestamps",
                "logs deploy/rt-launcher --all-containers --timestamps"
                " --previous",
                f"delete deploy,svc,job -l {TEARDOWN_SELECTOR}"
                " --ignore-not-found --wait=false",
                f"delete -f {k8s}/30-launcher.yaml -f {k8s}/20-rbac.yaml"
                f" -f {k8s}/40-networkpolicy.yaml --ignore-not-found"
                " --wait=false",
                "delete pvc rt-shared --ignore-not-found --wait=false",
                "get pods --no-headers",
                f"delete -f {k8s}/00-namespace.yaml --ignore-not-found"
                " --timeout=180s",
            ],
        )
        self.assertEqual(c.posts(), ["/api/teardown"])
        method, path, headers, _body = c.requests[0]
        self.assertEqual(headers.get("X-RT-Demo"), "1")
        self.assertEqual(c.request_timeouts, [90])
        self.assertIn(
            "\n==> Удаление объектов демо через launcher: POST /api/teardown\n"
            '{"deleted": {}}\n',
            self.out(rt),
        )
        self.assertIn(
            "\n==> Удаление launcher'а, RBAC, NetworkPolicy и PVC\n",
            self.out(rt),
        )
        self.assertIn(
            "\n==> Ожидание удаления pod'ов (до 180 с)\n"
            "\n==> Удаление namespace rt-system\n",
            self.out(rt),
        )
        self.assertTrue(self.out(rt).endswith("\n==> Готово\n"))
        self.assertEqual(self.err(rt), "")

    def test_409_retries_then_fallback(self) -> None:
        """409 TEARDOWN_RETRIES раз — повторы через 5 с, затем kubectl."""
        c = self.cluster(teardown_codes=[409, 409, 409])
        code, rt = self.run_td(c, TEARDOWN_RETRIES="3")
        self.assertEqual(code, 0)
        self.assertEqual(c.posts(), ["/api/teardown"] * 3)
        self.assertEqual(c.clock.sleeps[:2], [5, 5])
        out = self.out(rt)
        self.assertIn(
            '{"error": "bootstrap ещё выполняется"}\n'
            "  bootstrap ещё выполняется (HTTP 409) — повтор через 5 с"
            " (1/3)\n",
            out,
        )
        self.assertIn("повтор через 5 с (2/3)\n", out)
        self.assertNotIn("(3/3)", out)
        self.assertEqual(
            self.err(rt),
            "ПРЕДУПРЕЖДЕНИЕ: launcher недоступен или вернул ошибку "
            "(HTTP '409') — удаляю объекты через kubectl по меткам\n",
        )
        self.assertIn(
            f"delete deploy,svc,job -l {TEARDOWN_SELECTOR}"
            " --ignore-not-found --wait=false",
            c.kubectl_calls(),
        )

    def test_409_then_success(self) -> None:
        """409, затем 200 — без предупреждения."""
        c = self.cluster(teardown_codes=[409, 200])
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertEqual(c.posts(), ["/api/teardown"] * 2)
        self.assertIn("(1/3)", self.out(rt))
        self.assertEqual(self.err(rt), "")

    def test_default_retries_three(self) -> None:
        """По умолчанию TEARDOWN_RETRIES=3."""
        c = self.cluster(teardown_codes=[409] * 5)
        code, _rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertEqual(len(c.posts()), 3)

    def test_launcher_down_fallback(self) -> None:
        """Нет ответа — HTTP '000' и удаление по меткам."""
        c = self.cluster(launcher_down=True)
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertIn(
            "ПРЕДУПРЕЖДЕНИЕ: launcher недоступен или вернул ошибку "
            "(HTTP '000') — удаляю объекты через kubectl по меткам\n",
            self.err(rt),
        )
        self.assertIn(
            "==> Удаление объектов демо через launcher: POST /api/teardown\n"
            "\n",
            self.out(rt),
        )
        self.assertIn(
            f"delete deploy,svc,job -l {TEARDOWN_SELECTOR}"
            " --ignore-not-found --wait=false",
            c.kubectl_calls(),
        )

    def test_500_no_retry(self) -> None:
        """Другая ошибка (500) — сразу fallback, без повторов."""
        c = self.cluster(teardown_codes=[500])
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertEqual(len(c.posts()), 1)
        self.assertIn("(HTTP '500')", self.err(rt))


class WaitAndDeleteTest(TeardownCase):
    """Шаги 2–3: удаление объектов и ожидание pod'ов и namespace."""

    def test_wait_pods(self) -> None:
        """Pod'ы исчезают за два опроса — сообщения и паузы по 3 с."""
        c = self.cluster(pods_left=[2, 1])
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertIn(
            "  осталось pod'ов: 2\n  осталось pod'ов: 1\n", self.out(rt)
        )
        self.assertEqual(c.clock.sleeps, [3, 3])

    def test_wait_pods_timeout(self) -> None:
        """Время вышло — предупреждение и get pods -o wide в stderr."""
        c = self.cluster(pods_left=[3])
        code, rt = self.run_td(c, WAIT_TIMEOUT="0")
        self.assertEqual(code, 0)
        self.assertIn(
            "ПРЕДУПРЕЖДЕНИЕ: за 0 с осталось pod'ов: 3\n"
            "[stub kubectl] get pods -o wide\n",
            self.err(rt),
        )
        self.assertIn("--timeout=0s", " ".join(c.kubectl_calls()))

    def test_namespace_delete_slow_warns(self) -> None:
        """Удаление namespace не уложилось — предупреждение, exit 0."""
        c = self.cluster(fail={f"delete -f {ROOT}/k8s/00-namespace": 1})
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertIn(
            "ПРЕДУПРЕЖДЕНИЕ: namespace rt-system удаляется дольше 180 с; "
            "проверьте: kubectl get ns rt-system\n",
            self.err(rt),
        )
        self.assertIn("==> Готово", self.out(rt))

    def test_failed_delete_exits_with_its_code(self) -> None:
        """Ошибка kubectl delete (bash: set -e) — выход с её кодом."""
        c = self.cluster(fail={"delete deploy,svc,job": 5})
        code, rt = self.run_td(c)
        self.assertEqual(code, 5)
        self.assertNotIn("Готово", self.out(rt))
        self.assertNotIn("ОШИБКА", self.err(rt))
        self.assertIn("delete deploy,svc,job", self.err(rt))

    def test_namespace_missing(self) -> None:
        """Namespace нет — сообщение, ни логов, ни POST; PV оставлен."""
        c = self.cluster(namespace=False)
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertEqual(c.posts(), [])
        self.assertEqual(c.kubectl_calls(), ["get namespace rt-system"])
        self.assertEqual(
            self.out(rt),
            "Namespace rt-system не найден — объекты демо уже удалены\n"
            "\n"
            "PV rt-shared-pv оставлен. Удалить: scripts/teardown.sh --all\n"
            "  или: kubectl delete pv rt-shared-pv  (данные в /srv/rt-shared"
            " сохраняются)\n"
            "\n==> Готово\n",
        )

    def test_all_deletes_pv(self) -> None:
        """--all — удаление PV rt-shared-pv."""
        c = self.cluster(namespace=False)
        code, rt = self.run_td(c, "--all")
        self.assertEqual(code, 0)
        self.assertEqual(
            c.kubectl_calls(),
            [
                "get namespace rt-system",
                "delete pv rt-shared-pv --ignore-not-found",
            ],
        )
        self.assertIn(
            "\n==> Удаление PV rt-shared-pv (данные в /srv/rt-shared "
            "сохраняются)\n",
            self.out(rt),
        )
        self.assertNotIn("оставлен", self.out(rt))

    def test_all_pv_delete_failure(self) -> None:
        """--all: ошибка удаления PV — выход с её кодом."""
        c = self.cluster(namespace=False, fail={"delete pv": 3})
        code, _rt = self.run_td(c, "--all")
        self.assertEqual(code, 3)

    def test_nfs_path_placeholder(self) -> None:
        """NFS_PATH не задан — в тексте «NFS_PATH»."""
        (self.tmp / "cluster.env").write_text("CONTROL_IP=203.0.113.10\n")
        c = self.cluster(namespace=False)
        code, rt = self.run_td(c)
        self.assertEqual(code, 0)
        self.assertIn("(данные в NFS_PATH сохраняются)", self.out(rt))


class ConfigTest(TeardownCase):
    """Аргументы, справка и конфиг до обращения к кластеру."""

    def test_help_without_config(self) -> None:
        """--help/-h без конфига — 0, шапка целиком."""
        for arg in ("-h", "--help"):
            with self.subTest(arg):
                code, rt = self.run_td(
                    None, arg, RT_CONFIG=str(self.tmp / "нет.env")
                )
                self.assertEqual(code, 0)
                self.assertIn("Удаление демо rt-demo.", self.out(rt))
                self.assertIn("LOG_DIR (каталог для логов", self.out(rt))
                self.assertNotIn("set -euo", self.out(rt))
                self.assertEqual(self.err(rt), "")

    def test_unknown_argument(self) -> None:
        """Неизвестный аргумент — код 2, до конфига и кластера."""
        code, rt = self.run_td(None, "--bogus")
        self.assertEqual(code, 2)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: неизвестный аргумент: --bogus (допустимо: --all)\n",
        )

    def test_args_in_order(self) -> None:
        """Аргументы по порядку: --all -h — справка; -x -h — ошибка."""
        code, _rt = self.run_td(None, "--all", "-h")
        self.assertEqual(code, 0)
        code, _rt = self.run_td(None, "-x", "-h")
        self.assertEqual(code, 2)

    def test_no_config(self) -> None:
        """Нет конфига — 1 с подсказкой cp, без kubectl и HTTP."""
        code, rt = self.run_td(None, RT_CONFIG=str(self.tmp / "нет.env"))
        self.assertEqual(code, 1)
        self.assertIn("ОШИБКА: не задано LAUNCHER_HOST", self.err(rt))
        self.assertIn("cp cluster.env.example cluster.env", self.err(rt))

    def test_launcher_host_from_env(self) -> None:
        """LAUNCHER_HOST из env важнее файла."""
        c = self.cluster()
        code, _rt = self.run_td(c, LAUNCHER_HOST="10.9.9.9")
        self.assertEqual(code, 0)
        self.assertEqual(c.posts(), ["/api/teardown"])
        self.assertEqual(
            c.request_urls, ["http://10.9.9.9:10080/api/teardown"]
        )

    def test_bad_wait_timeout(self) -> None:
        """WAIT_TIMEOUT не целое — ошибка до обращения к кластеру."""
        code, rt = self.run_td(None, WAIT_TIMEOUT="3m")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: WAIT_TIMEOUT должно быть целым числом секунд, "
            "получено '3m'\n",
        )
        code, rt = self.run_td(None, TEARDOWN_RETRIES="x")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: TEARDOWN_RETRIES должно быть целым числом, "
            "получено 'x'\n",
        )

    def test_no_kubectl(self) -> None:
        """Нет kubectl в PATH — ОШИБКА, код 1."""
        c = ops_fakes.FakeCluster(tools=())
        code, rt = self.run_td(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), "ОШИБКА: kubectl не найден в PATH\n")
        self.assertEqual(c.commands, [])


class WrapperTest(unittest.TestCase):
    """scripts/teardown.sh — тонкая обёртка над rt-ops.py teardown."""

    def run_sh(
        self, *args: str, path: str
    ) -> subprocess.CompletedProcess[str]:
        """Запускает teardown.sh через bash из cwd=/ с PATH=path."""
        return subprocess.run(
            ["/bin/bash", str(TEARDOWN_SH), *args],
            cwd="/",
            env={"PATH": path},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_executable(self) -> None:
        """Обёртка исполняемая и ссылается на rt-ops.py teardown."""
        self.assertTrue(os.access(TEARDOWN_SH, os.X_OK))
        self.assertIn('rt-ops.py" teardown "$@"', TEARDOWN_SH.read_text())

    def test_help(self) -> None:
        """--help проходит до python и печатает справку, код 0."""
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        res = self.run_sh("--help", path=path)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("LOG_DIR", res.stdout)

    def test_unknown_argument(self) -> None:
        """Неизвестный аргумент — код 2."""
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        res = self.run_sh("--bogus", path=path)
        self.assertEqual(res.returncode, 2, res.stderr)

    def test_no_python3(self) -> None:
        """Нет python3 в PATH — ОШИБКА и код 1."""
        res = self.run_sh(path="/nonexistent")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(
            res.stderr,
            "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)\n",
        )


if __name__ == "__main__":
    unittest.main()
