"""Тесты подкоманды deploy (rt_ops.deploy) и обёртки scripts/deploy.sh.

Сценарии идут in-process через ``cli.run(["deploy", …], runtime)`` с
FakeCluster (kubectl и launcher) и виртуальными часами. repo_root —
временный каталог с копией k8s/, cluster.env не используется: адреса
передаются через env, RT_CONFIG указывает на несуществующий файл.
"""

import importlib
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from rt_ops import cli, deploy
from rt_ops.runtime import Runtime

REPO = Path(__file__).resolve().parents[1]
DEPLOY_SH = REPO / "scripts" / "deploy.sh"
SERVER = "10.0.0.5"
NFS_PATH = "/srv/rt-shared"
URL = f"http://{SERVER}:10080/api/bootstrap"

HINT_LAUNCHER = (
    "Диагностика:\n"
    "  kubectl -n rt-system get pods -o wide\n"
    "  kubectl -n rt-system describe pod -l app=rt-launcher\n"
    "  kubectl -n rt-system logs deploy/rt-launcher\n"
)
JOB_DIAG = (
    "Диагностика:\n"
    "  kubectl -n rt-system describe job bus-initializer\n"
    "  kubectl -n rt-system logs job/bus-initializer\n"
    "  kubectl -n rt-system logs deploy/rt-launcher\n"
)
YAML_WARNING = (
    "ПРЕДУПРЕЖДЕНИЕ: не удалось прочитать TOTAL_WORKERS из "
    "k8s/30-launcher.yaml (нет PyYAML, ошибка разбора YAML или значения "
    "нет в файле) — жду 30 worker'ов (по умолчанию launcher'а)\n"
)
FINAL = f"""
==> Pod'ы в rt-system
[stub kubectl] get pods -o wide

==> Готово
Дашборд: http://{SERVER}:10080/
  Внимание: Chrome/Edge/Firefox блокируют порт 10080 (ERR_UNSAFE_PORT). \
curl работает напрямую.
  Обход для браузера (любой из вариантов):
    kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher \
8080:8080
      и открыть http://<адрес этой машины>:8080/
    Chrome/Chromium: запуск с --explicitly-allowed-ports=10080
    Firefox: about:config → network.security.ports.banned.override = 10080
Pod'ы worker'ов могут ещё несколько секунд переходить в Running — \
дашборд обновляется сам.
Сценарий демонстрации: scripts/demo.sh
"""


class DeployCase(unittest.TestCase):
    """Общая подготовка: tmp-репозиторий с копией k8s/ и env стенда."""

    def setUp(self) -> None:
        """Создаёт tmp-репозиторий с k8s/ и базовое окружение."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.k8s = self.root / "k8s"
        shutil.copytree(REPO / "k8s", self.k8s)
        self.env: dict[str, str] = {
            "RT_CONFIG": str(self.root / "нет-такого.env"),
            "CONTROL_IP": SERVER,
            "NFS_PATH": NFS_PATH,
            "TOTAL_WORKERS": "30",
        }

    def cluster(self, **st: Any) -> ops_fakes.FakeCluster:  # noqa: ANN401
        """FakeCluster с переопределениями состояния st."""
        return ops_fakes.FakeCluster(**st)

    def run_deploy(
        self,
        cluster: ops_fakes.FakeCluster | None,
        *args: str,
        **env: str,
    ) -> tuple[int, Runtime]:
        """cli.run(["deploy", *args]) с env self.env + env."""
        rt = ops_fakes.make_runtime(
            cluster, env={**self.env, **env}, repo_root=self.root
        )
        return cli.run(["deploy", *args], rt), rt

    @staticmethod
    def out(rt: Runtime) -> str:
        """Всё, что напечатано в stdout."""
        return rt.stdout.getvalue()  # type: ignore[attr-defined, no-any-return]

    @staticmethod
    def err(rt: Runtime) -> str:
        """Всё, что напечатано в stderr."""
        return rt.stderr.getvalue()  # type: ignore[attr-defined, no-any-return]

    def set_template(self, text: str) -> None:
        """Подменяет k8s/10-shared-storage.yaml."""
        (self.k8s / "10-shared-storage.yaml").write_text(text, "utf-8")


class SuccessTest(DeployCase):
    """Успешное развёртывание: порядок команд и тексты."""

    def test_full_run(self) -> None:
        """Всё готово: код 0, команды по порядку, тексты как в bash."""
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(self.err(rt), "")
        k = str(self.k8s)
        self.assertEqual(
            c.kubectl_calls(),
            [
                "version --request-timeout=10s",
                "get namespace rt-system -o jsonpath={.status.phase}",
                "get pv rt-shared-pv -o jsonpath={.status.phase}",
                f"apply -f {k}/00-namespace.yaml",
                "apply -f -",
                f"apply -f {k}/20-rbac.yaml -f {k}/30-launcher.yaml"
                f" -f {k}/40-networkpolicy.yaml",
                "rollout status deploy/rt-launcher --timeout=180s",
                "get job bus-initializer",
                "wait --for=condition=complete job/bus-initializer"
                " --timeout=30s",
                "get deploy -l rt-demo/role=worker --no-headers",
                "get pods -o wide",
            ],
        )
        # -n rt-system только у namespaced-команд.
        namespaced = [a[1:3] == ["-n", "rt-system"] for a in c.commands]
        self.assertEqual(
            namespaced,
            [False] * 6 + [True] * 5,
        )
        self.assertEqual(
            self.out(rt),
            "\n==> Предварительные проверки\n"
            "kubectl: кластер доступен\n"
            "Напоминание: образ rt-demo:1.0 должен быть импортирован на все"
            " узлы (sudo scripts/load-image.sh),\n"
            "а NFS настроен (sudo scripts/setup-nfs.sh). Проверить"
            " containerd без root нельзя:\n"
            "если pod'ы окажутся в ErrImageNeverPull или зависнут в"
            " ContainerCreating — см. README.\n"
            f"\n==> Применение k8s/: PV с подстановкой NFS {SERVER}:"
            f"{NFS_PATH}, остальное как есть\n"
            "[stub kubectl] applied\n"
            "[stub kubectl] applied\n"
            "[stub kubectl] applied\n"
            "\n==> Ожидание rollout deploy/rt-launcher\n"
            "[stub kubectl] rollout status deploy/rt-launcher"
            " --timeout=180s\n"
            "\n==> Ожидание создания Job bus-initializer (launcher создаёт"
            " его после запуска redis-bus)\n"
            "Job bus-initializer создан\n"
            "\n==> Ожидание завершения Job bus-initializer\n"
            "Job bus-initializer: Complete\n"
            "\n==> Ожидание создания 30 Deployment'ов worker'ов\n"
            "  worker Deployment'ов: 30 / 30\n" + FINAL,
        )
        self.assertEqual(c.requests, [])

    def test_pv_via_stdin_with_values(self) -> None:
        """PV/PVC — через stdin с подставленными значениями."""
        c = self.cluster()
        code, _rt = self.run_deploy(c)
        self.assertEqual(code, 0)
        i = c.kubectl_calls().index("apply -f -")
        stdin = c.stdins[i]
        assert stdin is not None
        template = (self.k8s / "10-shared-storage.yaml").read_text("utf-8")
        self.assertEqual(
            stdin,
            template.replace("__NFS_SERVER__", SERVER).replace(
                "__NFS_PATH__", NFS_PATH
            ),
        )
        self.assertIn(f"    server: {SERVER}\n", stdin)
        self.assertIn(f"    path: {NFS_PATH}\n", stdin)
        # Шаблон на диске не меняется.
        self.assertIn("server: __NFS_SERVER__", template)
        # Прочие команды stdin не получают.
        self.assertEqual(sum(s is not None for s in c.stdins), 1)

    def test_stdin_trailing_newlines_like_here_string(self) -> None:
        """Хвостовые переводы строк — один, как $(…) + <<<."""
        self.set_template(
            "kind: PersistentVolume\nspec:\n  nfs:\n"
            "    server: __NFS_SERVER__\n    path: __NFS_PATH__\n\n\n"
        )
        c = self.cluster()
        code, _rt = self.run_deploy(c)
        self.assertEqual(code, 0)
        stdin = c.stdins[c.kubectl_calls().index("apply -f -")]
        self.assertEqual(
            stdin,
            f"kind: PersistentVolume\nspec:\n  nfs:\n"
            f"    server: {SERVER}\n    path: {NFS_PATH}\n",
        )

    def test_extra_manifests_sorted_and_storage_excluded(self) -> None:
        """В общий apply идут все *.yaml, кроме 00 и 10, по порядку."""
        (self.k8s / "35-extra.yaml").write_text("kind: X\n", "utf-8")
        (self.k8s / "notes.txt").write_text("x\n", "utf-8")
        c = self.cluster()
        code, _rt = self.run_deploy(c)
        self.assertEqual(code, 0)
        k = str(self.k8s)
        self.assertIn(
            f"apply -f {k}/20-rbac.yaml -f {k}/30-launcher.yaml"
            f" -f {k}/35-extra.yaml -f {k}/40-networkpolicy.yaml",
            c.kubectl_calls(),
        )

    def test_nfs_server_env_overrides_control_ip(self) -> None:
        """NFS_SERVER и LAUNCHER_HOST из env важнее CONTROL_IP."""
        c = self.cluster()
        code, rt = self.run_deploy(
            c, NFS_SERVER="10.0.0.9", LAUNCHER_HOST="10.0.0.7"
        )
        self.assertEqual(code, 0)
        stdin = c.stdins[c.kubectl_calls().index("apply -f -")]
        assert stdin is not None
        self.assertIn("server: 10.0.0.9\n", stdin)
        self.assertIn("Дашборд: http://10.0.0.7:10080/\n", self.out(rt))

    def test_workers_wait_until_enough(self) -> None:
        """Счётчик Deployment'ов опрашивается с паузой 3 с."""
        c = self.cluster(deps=10)
        clock = c.clock
        orig_sleep = clock.sleep

        def sleep(sec: float) -> None:
            orig_sleep(sec)
            c.st["deps"] = 30

        with mock.patch.object(clock, "sleep", sleep):
            code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        self.assertIn(
            "  worker Deployment'ов: 10 / 30\n"
            "  worker Deployment'ов: 30 / 30\n",
            self.out(rt),
        )
        self.assertEqual(clock.sleeps, [3])

    def test_zero_workers(self) -> None:
        """TOTAL_WORKERS=0: ждать нечего, 0 / 0."""
        c = self.cluster(deps=0)
        code, rt = self.run_deploy(c, TOTAL_WORKERS="0")
        self.assertEqual(code, 0)
        self.assertIn("  worker Deployment'ов: 0 / 0\n", self.out(rt))


class TotalWorkersTest(DeployCase):
    """TOTAL_WORKERS: env, YAML (PyYAML опционален), проверка формата."""

    def total_line(self, rt: Runtime) -> str:
        """Строка заголовка ожидания worker'ов."""
        for line in self.out(rt).splitlines():
            if line.startswith("==> Ожидание создания ") and "worker" in line:
                return line
        return ""

    def test_from_env(self) -> None:
        """Значение из env, YAML не читается."""
        with mock.patch.dict(sys.modules, {"yaml": None}):
            code, rt = self.run_deploy(
                self.cluster(deps=12), TOTAL_WORKERS="12"
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            self.total_line(rt),
            "==> Ожидание создания 12 Deployment'ов worker'ов",
        )
        self.assertNotIn("ПРЕДУПРЕЖДЕНИЕ", self.err(rt))

    def test_leading_zeros(self) -> None:
        """Ведущие нули — десятичное число (10#)."""
        code, rt = self.run_deploy(self.cluster(deps=30), TOTAL_WORKERS="010")
        self.assertEqual(code, 0)
        self.assertIn("Ожидание создания 10 Deployment'ов", self.out(rt))

    def test_leading_zeros_limit(self) -> None:
        """0200 — это 200, ровно предел."""
        code, rt = self.run_deploy(
            self.cluster(deps=200), TOTAL_WORKERS="0200"
        )
        self.assertEqual(code, 0, self.err(rt))

    def test_garbage_before_cluster(self) -> None:
        """Мусор — exit 1 до обращения к кластеру."""
        for value in ("abc", "-1", "1.5", " 5", "５"):
            with self.subTest(value=value):
                code, rt = self.run_deploy(None, TOTAL_WORKERS=value)
                self.assertEqual(code, 1)
                self.assertEqual(
                    self.err(rt),
                    "ОШИБКА: TOTAL_WORKERS должно быть целым числом 0..200,"
                    f" получено '{value}'\n",
                )

    def test_over_limit(self) -> None:
        """> 200 — exit 1 с пределом из rt_demo.config."""
        code, rt = self.run_deploy(None, TOTAL_WORKERS="0201")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: TOTAL_WORKERS=201 больше предела 200"
            " (rt_demo.config.MAX_WORKERS)\n",
        )

    def fake_yaml(self, docs: Any) -> types.ModuleType:  # noqa: ANN401
        """Модуль yaml, у которого safe_load_all возвращает docs.

        Прочитанный текст файлов копится в self.yaml_seen.
        """
        mod = types.ModuleType("yaml")
        seen: list[str] = []
        self.yaml_seen = seen

        def safe_load_all(f: Any) -> Any:  # noqa: ANN401
            seen.append(f.read())
            if isinstance(docs, Exception):
                raise docs
            return iter(docs)

        mod.safe_load_all = safe_load_all  # type: ignore[attr-defined]
        return mod

    @staticmethod
    def launcher(env: Any, name: str = "rt-launcher") -> dict[str, Any]:  # noqa: ANN401
        """Документ Deployment launcher'а с env контейнера launcher."""
        return {
            "kind": "Deployment",
            "metadata": {"name": name},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "sidecar",
                                "env": [
                                    {"name": "TOTAL_WORKERS", "value": "99"}
                                ],
                            },
                            {"name": "launcher", "env": env},
                        ]
                    }
                }
            },
        }

    def run_yaml(self, docs: Any) -> tuple[int, Runtime]:  # noqa: ANN401
        """Deploy без TOTAL_WORKERS в env с подменённым модулем yaml."""
        del self.env["TOTAL_WORKERS"]
        mod = self.fake_yaml(docs)
        with mock.patch.dict(sys.modules, {"yaml": mod}):
            result = self.run_deploy(self.cluster())
        return result

    def test_from_yaml(self) -> None:
        """Значение env TOTAL_WORKERS контейнера launcher из YAML."""
        docs = [
            None,
            {"kind": "Namespace"},
            self.launcher([{"name": "TOTAL_WORKERS", "value": "99"}], "x"),
            self.launcher(
                [
                    {"name": "A", "value": "1"},
                    {"value": " 12 ", "name": "TOTAL_WORKERS"},
                ]
            ),
        ]
        code, rt = self.run_yaml(docs)
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(self.err(rt), "")
        self.assertIn("Ожидание создания 12 Deployment'ов", self.out(rt))
        launcher_yaml = (self.k8s / "30-launcher.yaml").read_text("utf-8")
        self.assertEqual(self.yaml_seen, [launcher_yaml])

    def test_yaml_int_value(self) -> None:
        """Значение-число тоже подходит (str(value))."""
        code, rt = self.run_yaml(
            [self.launcher([{"name": "TOTAL_WORKERS", "value": 7}])]
        )
        self.assertEqual(code, 0)
        self.assertIn("Ожидание создания 7 Deployment'ов", self.out(rt))

    def test_yaml_garbage_value(self) -> None:
        """Мусор из YAML проверяется так же, как из env."""
        code, rt = self.run_yaml(
            [self.launcher([{"name": "TOTAL_WORKERS", "value": "x1"}])]
        )
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: TOTAL_WORKERS должно быть целым числом 0..200,"
            " получено 'x1'\n",
        )

    def test_yaml_problems_warn_and_default(self) -> None:
        """Нет значения, нет value, ошибка разбора — предупреждение и 30."""
        cases: dict[str, Any] = {
            "нет значения": [self.launcher([{"name": "OTHER", "value": 1}])],
            "нет value": [self.launcher([{"name": "TOTAL_WORKERS"}])],
            "пустое значение": [
                self.launcher([{"name": "TOTAL_WORKERS", "value": "  "}])
            ],
            "ошибка разбора": ValueError("bad yaml"),
            "env не список словарей": [self.launcher(["TOTAL_WORKERS"])],
            "пустой файл": [],
        }
        for name, docs in cases.items():
            with self.subTest(name):
                self.setUp()
                code, rt = self.run_yaml(docs)
                self.assertEqual(code, 0, self.err(rt))
                self.assertEqual(self.err(rt), YAML_WARNING)
                self.assertIn(
                    "Ожидание создания 30 Deployment'ов", self.out(rt)
                )

    def test_without_pyyaml(self) -> None:
        """PyYAML нет — предупреждение и 30."""
        del self.env["TOTAL_WORKERS"]
        with mock.patch.dict(sys.modules, {"yaml": None}):
            code, rt = self.run_deploy(self.cluster())
        self.assertEqual(code, 0)
        self.assertEqual(self.err(rt), YAML_WARNING)
        self.assertIn("Ожидание создания 30 Deployment'ов", self.out(rt))

    def test_missing_launcher_yaml(self) -> None:
        """Файла нет — предупреждение и 30 (ошибка открытия)."""
        del self.env["TOTAL_WORKERS"]
        (self.k8s / "30-launcher.yaml").unlink()
        code, rt = self.run_deploy(self.cluster())
        self.assertEqual(code, 0)
        self.assertTrue(self.err(rt).startswith(YAML_WARNING))

    def test_empty_env_reads_yaml(self) -> None:
        """Пустой TOTAL_WORKERS в env — как не заданный."""
        mod = self.fake_yaml(
            [self.launcher([{"name": "TOTAL_WORKERS", "value": "4"}])]
        )
        with mock.patch.dict(sys.modules, {"yaml": mod}):
            code, rt = self.run_deploy(self.cluster(), TOTAL_WORKERS="")
        self.assertEqual(code, 0)
        self.assertIn("Ожидание создания 4 Deployment'ов", self.out(rt))

    def test_real_pyyaml_reads_repo_manifest(self) -> None:
        """С настоящим PyYAML из k8s/30-launcher.yaml читается 30."""
        try:
            importlib.import_module("yaml")
        except ImportError:
            self.skipTest("PyYAML не установлен")
        del self.env["TOTAL_WORKERS"]
        code, rt = self.run_deploy(self.cluster())
        self.assertEqual(code, 0)
        self.assertEqual(self.err(rt), "")
        self.assertIn("Ожидание создания 30 Deployment'ов", self.out(rt))

    def test_yaml_total_workers_unit(self) -> None:
        """yaml_total_workers: значение или "" при любой проблеме."""
        path = self.k8s / "30-launcher.yaml"
        mod = self.fake_yaml(
            [self.launcher([{"name": "TOTAL_WORKERS", "value": 5}])]
        )
        with mock.patch.dict(sys.modules, {"yaml": mod}):
            self.assertEqual(deploy.yaml_total_workers(path), "5")
        with mock.patch.dict(sys.modules, {"yaml": None}):
            self.assertEqual(deploy.yaml_total_workers(path), "")


class ConfigTest(DeployCase):
    """Конфиг загружается и проверяется до обращения к кластеру."""

    def test_missing_config_no_cluster_calls(self) -> None:
        """Нет cluster.env и адресов — exit 1, ни kubectl, ни HTTP."""
        del self.env["CONTROL_IP"]
        code, rt = self.run_deploy(None)  # runner/transport падают
        self.assertEqual(code, 1)
        path = self.env["RT_CONFIG"]
        err = self.err(rt)
        self.assertTrue(
            err.startswith(
                f"ОШИБКА: не задано LAUNCHER_HOST (файл {path} не найден); "
            ),
            err,
        )
        self.assertIn("cp cluster.env.example cluster.env", err)
        self.assertIn("ОШИБКА: не задано NFS_SERVER (", err)
        self.assertEqual(self.out(rt), "")

    def test_config_file_used(self) -> None:
        """Адреса из cluster.env (RT_CONFIG), если их нет в env."""
        cfg = self.root / "cluster.env"
        cfg.write_text(
            f"CONTROL_IP={SERVER}\nNFS_PATH=/srv/from-file\n", "utf-8"
        )
        cfg.chmod(0o600)
        del self.env["CONTROL_IP"]
        del self.env["NFS_PATH"]
        self.env["RT_CONFIG"] = str(cfg)
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        stdin = c.stdins[c.kubectl_calls().index("apply -f -")]
        assert stdin is not None
        self.assertIn("path: /srv/from-file\n", stdin)

    def test_invalid_value_no_cluster_calls(self) -> None:
        """Неверный формат NFS_PATH — exit 1 до kubectl."""
        code, rt = self.run_deploy(None, NFS_PATH="/srv/../etc")
        self.assertEqual(code, 1)
        self.assertIn(
            "ОШИБКА: неверный формат NFS_PATH='/srv/../etc'", self.err(rt)
        )

    def test_invalid_timeout_no_cluster_calls(self) -> None:
        """Нецелый таймаут — exit 1 до kubectl."""
        for name in (
            "JOB_APPEAR_TIMEOUT",
            "JOB_TIMEOUT",
            "WORKERS_TIMEOUT",
            "BOOTSTRAP_GRACE",
        ):
            with self.subTest(name):
                code, rt = self.run_deploy(None, **{name: "5m"})
                self.assertEqual(code, 1)
                self.assertEqual(
                    self.err(rt),
                    f"ОШИБКА: {name} должно быть целым числом секунд,"
                    " получено '5m'\n",
                )

    def test_help_and_unknown_argument(self) -> None:
        """-h/--help — код 0 без конфига; неизвестный аргумент — 2."""
        del self.env["CONTROL_IP"]
        for arg in ("-h", "--help"):
            with self.subTest(arg):
                code, rt = self.run_deploy(None, arg)
                self.assertEqual(code, 0)
                self.assertIn("scripts/deploy.sh", self.out(rt))
                self.assertIn("BOOTSTRAP_GRACE", self.out(rt))
                self.assertEqual(self.err(rt), "")
        code, rt = self.run_deploy(None, "--all")
        self.assertEqual(code, 2)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: неизвестный аргумент: --all (допустимо: -h, --help)\n",
        )


class PreflightTest(DeployCase):
    """Предварительные проверки и состояние namespace/PV."""

    def test_no_kubectl(self) -> None:
        """Нет kubectl в PATH — exit 1, команд не было."""
        c = self.cluster()
        c.tools = set()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), "ОШИБКА: kubectl не найден в PATH\n")
        self.assertEqual(c.commands, [])
        self.assertEqual(self.out(rt), "\n==> Предварительные проверки\n")

    def test_no_k8s_dir(self) -> None:
        """Нет каталога k8s/ — exit 1."""
        shutil.rmtree(self.k8s)
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            f"ОШИБКА: нет каталога с манифестами: {self.k8s}\n",
        )
        self.assertEqual(c.commands, [])

    def test_cluster_unreachable(self) -> None:
        """Команда kubectl version не прошла — exit 1, вывод kubectl скрыт."""
        c = self.cluster(fail={"version": 1})
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: кластер недоступен через kubectl (проверьте"
            " ~/.kube/config и доступность API-сервера)\n",
        )
        self.assertEqual(c.kubectl_calls(), ["version --request-timeout=10s"])

    def test_namespace_terminating(self) -> None:
        """Namespace Terminating — exit 1 с подсказкой, apply нет."""
        c = self.cluster(ns_phase="Terminating")
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: namespace rt-system ещё удаляется (Terminating) после"
            " teardown. Дождитесь окончания:\n"
            "  kubectl wait --for=delete namespace/rt-system --timeout=300s\n"
            "и запустите scripts/deploy.sh снова\n",
        )
        self.assertFalse(any(s.startswith("apply") for s in c.kubectl_calls()))

    def test_namespace_missing_is_fine(self) -> None:
        """Namespace нет (ошибка get) — развёртывание продолжается."""
        c = self.cluster(namespace=False)
        code, _rt = self.run_deploy(c)
        self.assertEqual(code, 0)

    def test_pv_released_patch(self) -> None:
        """PV Released — patch claimRef до apply."""
        c = self.cluster(pv_phase="Released")
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0)
        calls = c.kubectl_calls()
        patch = (
            'patch pv rt-shared-pv --type=merge -p {"spec":{"claimRef":null}}'
        )
        i = calls.index(patch)
        self.assertLess(i, calls.index("apply -f -"))
        self.assertEqual(c.commands[i][:2], ["kubectl", "patch"])
        self.assertIn(
            "\n==> PV rt-shared-pv в состоянии Released — снимаю старую"
            " привязку (claimRef)\n",
            self.out(rt),
        )

    def test_pv_bound_or_missing_no_patch(self) -> None:
        """PV Bound или его нет — patch не нужен."""
        for phase in ("Bound", None):
            with self.subTest(phase=phase):
                c = self.cluster(pv_phase=phase)
                code, _rt = self.run_deploy(c)
                self.assertEqual(code, 0)
                self.assertFalse(
                    any(s.startswith("patch") for s in c.kubectl_calls())
                )

    def test_patch_failure_exits_with_its_code(self) -> None:
        """Ошибка patch — выход с её кодом (set -e), без ОШИБКА."""
        c = self.cluster(pv_phase="Released", fail={"patch": 5})
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 5)
        self.assertNotIn("ОШИБКА", self.err(rt))
        self.assertIn("[stub kubectl] patch", self.err(rt))
        self.assertFalse(any(s.startswith("apply") for s in c.kubectl_calls()))


class TemplateTest(DeployCase):
    """Проверка шаблона k8s/10-shared-storage.yaml."""

    BAD = (
        "ОШИБКА: k8s/10-shared-storage.yaml: ожидаются ровно строки"
        " 'server: __NFS_SERVER__'\n"
        "  и 'path: __NFS_PATH__' и никаких других плейсхолдеров __NFS_*"
        " вне комментариев\n"
    )
    GOOD = "  nfs:\n    server: __NFS_SERVER__\n    path: __NFS_PATH__\n"

    def check_bad(self, text: str) -> None:
        """Шаблон text отклоняется до любого apply."""
        self.set_template(text)
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), self.BAD)
        self.assertFalse(any(s.startswith("apply") for s in c.kubectl_calls()))

    def test_no_server(self) -> None:
        """Нет строки server — ошибка."""
        self.check_bad("  nfs:\n    path: __NFS_PATH__\n")

    def test_two_servers(self) -> None:
        """Две строки server — ошибка."""
        self.check_bad(self.GOOD + "    server: __NFS_SERVER__\n")

    def test_two_paths(self) -> None:
        """Две строки path — ошибка."""
        self.check_bad(self.GOOD + "    path: __NFS_PATH__\n")

    def test_extra_placeholder(self) -> None:
        """Лишний __NFS_* вне комментария — ошибка."""
        self.check_bad(self.GOOD + "    x: __NFS_OPTS__\n")

    def test_placeholder_with_trailing_text(self) -> None:
        """server: __NFS_SERVER__x — поле не совпадает, ошибка."""
        self.check_bad("    server: __NFS_SERVER__x\n    path: __NFS_PATH__\n")

    def test_crlf_template_rejected(self) -> None:
        """CRLF-шаблон через deploy.run — ошибка (CR не нормализуется)."""
        (self.k8s / "10-shared-storage.yaml").write_bytes(
            self.GOOD.replace("\n", "\r\n").encode("utf-8")
        )
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), self.BAD)
        self.assertFalse(any(s.startswith("apply") for s in c.kubectl_calls()))

    def test_missing_template(self) -> None:
        """Нет файла шаблона — та же ошибка."""
        (self.k8s / "10-shared-storage.yaml").unlink()
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), self.BAD)

    def test_non_utf8_template(self) -> None:
        """Шаблон не в UTF-8 — та же ОШИБКА, а не traceback."""
        (self.k8s / "10-shared-storage.yaml").write_bytes(
            self.GOOD.encode("utf-8") + b"# \xff\n"
        )
        c = self.cluster()
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(self.err(rt), self.BAD)

    def test_placeholder_in_comment_ok(self) -> None:
        """__NFS_* в комментариях (в т. ч. с отступом) допустимы."""
        self.set_template(
            "# __NFS_SERVER__ и __NFS_PATH__\n  \t# __NFS_X__\n" + self.GOOD
        )
        code, rt = self.run_deploy(self.cluster())
        self.assertEqual(code, 0, self.err(rt))

    def test_extra_fields_after_placeholder_ok(self) -> None:
        """Как в awk: важны первые два поля строки."""
        self.set_template(
            "  nfs:\n\tserver:   __NFS_SERVER__  extra\n"
            "    path: __NFS_PATH__ # комментарий\n"
        )
        code, rt = self.run_deploy(self.cluster())
        self.assertEqual(code, 0, self.err(rt))

    def test_check_template_unit(self) -> None:
        """check_template: подсчёт как в awk (строки, а не вхождения)."""
        self.assertTrue(deploy.check_template(self.GOOD))
        # Два плейсхолдера на строке server считаются одной строкой.
        self.assertFalse(
            deploy.check_template(
                "server: __NFS_SERVER__ __NFS_X__\npath: __NFS_PATH__\n"
                "y: __NFS_Y__\n"
            )
        )
        self.assertTrue(
            deploy.check_template(
                "server: __NFS_SERVER__ __NFS_X__\npath: __NFS_PATH__\n"
            )
        )
        # CR не пробел для awk: поле "__NFS_SERVER__\r" не совпадает.
        self.assertFalse(
            deploy.check_template(
                "server: __NFS_SERVER__\r\npath: __NFS_PATH__\r\n"
            )
        )

    def test_substituted_unit(self) -> None:
        """substituted: точное сравнение первых двух полей."""
        ok = f"  server: {SERVER}\n  path: {NFS_PATH}\n"
        self.assertTrue(deploy.substituted(ok, SERVER, NFS_PATH))
        self.assertFalse(deploy.substituted(ok, "10.0.0", NFS_PATH))
        self.assertFalse(deploy.substituted(ok, SERVER, "/srv"))
        self.assertFalse(deploy.substituted("", SERVER, NFS_PATH))

    def test_substitution_check_failure(self) -> None:
        """Подстановка не прошла проверку — exit 1, apply нет."""
        c = self.cluster()
        with mock.patch.object(deploy, "substituted", return_value=False):
            code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: не удалось подставить NFS_SERVER/NFS_PATH в"
            " k8s/10-shared-storage.yaml\n",
        )
        self.assertFalse(any(s.startswith("apply") for s in c.kubectl_calls()))


class ApplyAndRolloutTest(DeployCase):
    """Ошибки apply и rollout."""

    def test_apply_failure_exits_with_its_code(self) -> None:
        """Ошибка kubectl apply -f - — выход с её кодом, дальше нет."""
        c = self.cluster(fail={"apply -f -": 3})
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 3)
        self.assertNotIn("ОШИБКА", self.err(rt))
        self.assertEqual(c.kubectl_calls()[-1], "apply -f -")

    def test_namespace_apply_failure(self) -> None:
        """Ошибка apply namespace — выход с её кодом."""
        c = self.cluster(fail={"apply -f /": 4})
        code, _rt = self.run_deploy(c)
        self.assertEqual(code, 4)
        self.assertTrue(c.kubectl_calls()[-1].endswith("00-namespace.yaml"))

    def test_rollout_failure(self) -> None:
        """Команда rollout не дождалась — подсказка и exit 1."""
        c = self.cluster(fail={"rollout status": 1})
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "[stub kubectl] rollout status deploy/rt-launcher"
            " --timeout=180s: ошибка\n"
            + HINT_LAUNCHER
            + "ОШИБКА: launcher не стал готов за 180 с\n",
        )
        self.assertFalse(
            any("bus-initializer" in s for s in c.kubectl_calls())
        )

    def test_final_get_pods_failure(self) -> None:
        """Ошибка последнего get pods — выход с её кодом."""
        c = self.cluster(fail={"get pods -o wide": 6})
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 6)
        self.assertNotIn("==> Готово", self.out(rt))


class JobAppearTest(DeployCase):
    """Ожидание Job bus-initializer и POST /api/bootstrap."""

    def test_job_appears_later_without_bootstrap(self) -> None:
        """Job появился до BOOTSTRAP_GRACE — POST не нужен."""
        c = self.cluster(job_at=10)
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(c.requests, [])
        self.assertEqual(c.kubectl_calls().count("get job bus-initializer"), 6)

    def test_bootstrap_after_grace_2xx(self) -> None:
        """Job нет — после BOOTSTRAP_GRACE POST bootstrap (202)."""
        c = self.cluster(job_at=None)
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(c.posts(), ["/api/bootstrap"])
        _m, _p, headers, _b = c.requests[0]
        self.assertEqual(headers.get("X-RT-Demo"), "1")
        self.assertEqual(c.request_times, [20])
        self.assertIn(
            f"Job не появился за 20 с — запускаю bootstrap: POST {URL}\n"
            "  bootstrap запущен (HTTP 202)\n"
            "Job bus-initializer создан\n",
            self.out(rt),
        )
        self.assertEqual(self.err(rt), "")

    def test_bootstrap_grace_from_env_and_timeout(self) -> None:
        """BOOTSTRAP_GRACE из env; таймаут запроса — 10 с."""
        c = self.cluster(job_at=None)
        timeouts: list[float] = []
        orig = c.request

        def request(
            method: str,
            url: str,
            headers: dict[str, str],
            body: str | None,
            timeout: float,
        ) -> Any:  # noqa: ANN401
            timeouts.append(timeout)
            self.assertEqual(url, URL)
            return orig(method, url, headers, body, timeout)

        with mock.patch.object(c, "request", request):
            code, rt = self.run_deploy(c, BOOTSTRAP_GRACE="5")
        self.assertEqual(code, 0, self.err(rt))
        self.assertEqual(c.request_times, [6])
        self.assertEqual(timeouts, [10])
        self.assertIn("Job не появился за 5 с", self.out(rt))

    def check_bootstrap_fails(
        self,
        out_line: str,
        err_line: str,
        **st: Any,  # noqa: ANN401
    ) -> None:
        """POST не создал Job: одна попытка, затем таймаут появления."""
        c = self.cluster(job_at=None, **st)
        code, rt = self.run_deploy(c, JOB_APPEAR_TIMEOUT="30")
        self.assertEqual(code, 1)
        self.assertEqual(c.posts(), ["/api/bootstrap"])
        self.assertIn(
            f"Job не появился за 20 с — запускаю bootstrap: POST {URL}\n"
            + out_line,
            self.out(rt),
        )
        self.assertEqual(
            self.err(rt),
            err_line
            + HINT_LAUNCHER
            + "  Если объекты демо удалялись через API (teardown),"
            " запустите bootstrap:\n"
            f"    curl -X POST -H 'X-RT-Demo: 1' {URL}\n"
            "ОШИБКА: Job bus-initializer не появился за 30 с\n",
        )
        self.assertNotIn("Job bus-initializer создан", self.out(rt))
        self.assertGreaterEqual(c.clock.monotonic(), 30)
        self.assertLess(c.clock.monotonic(), 33)

    def test_bootstrap_409(self) -> None:
        """409 — bootstrap уже идёт, ждём дальше."""
        self.check_bootstrap_fails(
            "  bootstrap уже выполняется (HTTP 409)\n",
            "",
            bootstrap_code=409,
        )

    def test_bootstrap_no_answer(self) -> None:
        """Нет ответа — код 000, как у curl -w '%{http_code}'."""
        self.check_bootstrap_fails(
            "",
            "  не удалось вызвать API (HTTP '000'); продолжаю ждать\n",
            launcher_down=True,
        )

    def test_bootstrap_http_error(self) -> None:
        """Другой код — сообщение с кодом, ждём дальше."""
        self.check_bootstrap_fails(
            "",
            "  не удалось вызвать API (HTTP '500'); продолжаю ждать\n",
            bootstrap_code=500,
        )

    def test_appear_timeout_before_grace(self) -> None:
        """Таймаут меньше BOOTSTRAP_GRACE — POST не вызывается."""
        c = self.cluster(job_at=None)
        code, rt = self.run_deploy(c, JOB_APPEAR_TIMEOUT="4")
        self.assertEqual(code, 1)
        self.assertEqual(c.requests, [])
        self.assertTrue(
            self.err(rt).endswith(
                "ОШИБКА: Job bus-initializer не появился за 4 с\n"
            )
        )
        self.assertEqual(c.clock.sleeps, [2, 2])


class JobCompleteTest(DeployCase):
    """Ожидание завершения Job и worker'ов."""

    def test_job_completes_later(self) -> None:
        """Команда wait прерывается, Job ещё идёт — повтор с паузой 2 с."""
        c = self.cluster(job_done_at=31)
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 0, self.err(rt))
        # wait 30 с (неуспех) + пауза 2 с; в 32 с — успех.
        self.assertEqual(self.out(rt).count("  ...Job ещё выполняется\n"), 1)
        self.assertIn("Job bus-initializer: Complete\n", self.out(rt))

    def test_job_failed(self) -> None:
        """Job Failed — диагностика и exit 1."""
        c = self.cluster(job_done_at=None, job_failed=True)
        code, rt = self.run_deploy(c)
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            JOB_DIAG
            + "ОШИБКА: Job bus-initializer завершился с ошибкой (Failed)\n",
        )
        self.assertIn(
            "get job bus-initializer -o jsonpath="
            '{.status.conditions[?(@.type=="Failed")].status}',
            c.kubectl_calls(),
        )

    def test_job_timeout(self) -> None:
        """Job не завершился за JOB_TIMEOUT — диагностика и exit 1."""
        c = self.cluster(job_done_at=None)
        code, rt = self.run_deploy(c, JOB_TIMEOUT="60")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            JOB_DIAG + "ОШИБКА: Job bus-initializer не завершился за 60 с\n",
        )
        # 0→30 (+2) →62: на второй неудаче время вышло.
        self.assertEqual(self.out(rt).count("  ...Job ещё выполняется\n"), 1)
        self.assertNotIn("Ожидание создания 30", self.out(rt))

    def test_workers_timeout(self) -> None:
        """Worker'ов меньше TOTAL_WORKERS дольше WORKERS_TIMEOUT."""
        c = self.cluster(deps=5)
        code, rt = self.run_deploy(c, WORKERS_TIMEOUT="9")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.out(rt).count("  worker Deployment'ов: 5 / 30\n"), 4
        )
        self.assertEqual(
            self.err(rt),
            HINT_LAUNCHER
            + "ОШИБКА: за 9 с создано только 5 из 30 worker'ов\n",
        )
        self.assertEqual(c.clock.sleeps, [3, 3, 3])

    def test_workers_kubectl_error_counts_zero(self) -> None:
        """Ошибка kubectl get deploy — 0, ожидание продолжается."""
        c = self.cluster(fail={"get deploy": 1})
        code, rt = self.run_deploy(c, WORKERS_TIMEOUT="0")
        self.assertEqual(code, 1)
        self.assertIn("  worker Deployment'ов: 0 / 30\n", self.out(rt))


class WrapperTest(unittest.TestCase):
    """scripts/deploy.sh — тонкая обёртка над rt-ops.py deploy."""

    def run_sh(
        self, *args: str, path: str
    ) -> subprocess.CompletedProcess[str]:
        """Запускает deploy.sh через bash из cwd=/ с PATH=path."""
        return subprocess.run(
            ["/bin/bash", str(DEPLOY_SH), *args],
            cwd="/",
            env={"PATH": path},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_executable(self) -> None:
        """Обёртка исполняемая."""
        self.assertTrue(os.access(DEPLOY_SH, os.X_OK))

    def test_help(self) -> None:
        """--help проходит до python и печатает справку, код 0."""
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        res = self.run_sh("--help", path=path)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("BOOTSTRAP_GRACE", res.stdout)

    def test_unknown_argument(self) -> None:
        """Неизвестный аргумент — код 2 (аргументы передаются)."""
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        res = self.run_sh("--bogus", path=path)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("неизвестный аргумент: --bogus", res.stderr)

    def test_no_python3(self) -> None:
        """Нет python3 в PATH — ОШИБКА и код 1."""
        res = self.run_sh(path="/nonexistent")
        self.assertEqual(res.returncode, 1)
        self.assertEqual(res.stdout, "")
        self.assertEqual(
            res.stderr,
            "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)\n",
        )


if __name__ == "__main__":
    unittest.main()
