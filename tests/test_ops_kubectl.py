"""Тесты rt_ops.kubectl и kubectl-части ops_fakes.FakeCluster."""

import io
import unittest
from collections.abc import Sequence

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from rt_ops.console import Console
from rt_ops.kubectl import Kubectl, Pod
from rt_ops.runtime import Completed, Runtime

JSONPATH = (
    "jsonpath={range .items[*]}{.metadata.name}|{.spec.nodeName}"
    '|{.status.phase}|{.metadata.deletionTimestamp}{"\\n"}{end}'
)


class _Runner:
    """CommandRunner с заранее заданным ответом; argv записываются."""

    def __init__(self, result: Completed) -> None:
        """Все команды получат result."""
        self.result = result
        self.calls: list[list[str]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Записывает argv и возвращает result."""
        self.calls.append(list(argv))
        return self.result

    def which(self, name: str) -> bool:
        """Все команды «есть»."""
        return True


def make(
    result: Completed, *, is_tty: bool = False
) -> tuple[Kubectl, _Runner, Runtime]:
    """Kubectl на фейковом runner'е с ответом result."""
    runner = _Runner(result)
    rt = ops_fakes.make_runtime(runner=runner, is_tty=is_tty)
    return Kubectl(rt, "rt-system"), runner, rt


def out(rt: Runtime) -> str:
    """Вывод stdout runtime'а."""
    assert isinstance(rt.stdout, io.StringIO)
    return rt.stdout.getvalue()


def err(rt: Runtime) -> str:
    """Вывод stderr runtime'а."""
    assert isinstance(rt.stderr, io.StringIO)
    return rt.stderr.getvalue()


class KubectlTest(unittest.TestCase):
    """argv, вывод show, count, live_pods, jsonpath."""

    def test_capture_argv(self) -> None:
        """capture: kubectl -n NS …; namespaced=False — без -n."""
        k, runner, _ = make(Completed(0, "x", ""))
        self.assertEqual(k.capture("get", "pods"), Completed(0, "x", ""))
        k.capture("get", "ns", "rt-system", namespaced=False)
        self.assertEqual(
            runner.calls,
            [
                ["kubectl", "-n", "rt-system", "get", "pods"],
                ["kubectl", "get", "ns", "rt-system"],
            ],
        )

    def test_show_prints_command_and_output(self) -> None:
        """show: «$ kubectl -n NS …», вывод, stderr — в stderr."""
        k, _, rt = make(Completed(0, "NAME  READY\n", "warn\n"))
        rc = k.show("get", "pods", "-o", "wide")
        self.assertEqual(rc, 0)
        self.assertEqual(
            out(rt), "$ kubectl -n rt-system get pods -o wide\nNAME  READY\n"
        )
        self.assertEqual(err(rt), "warn\n")

    def test_show_quotes_like_shell(self) -> None:
        """Аргументы с пробелами — в одинарных кавычках, как в demo.sh."""
        k, _, rt = make(Completed(0, "", ""))
        k.show(
            "exec",
            "deploy/rt-launcher",
            "--",
            "sh",
            "-c",
            "ls -l /shared/workers/*.touch",
        )
        self.assertEqual(
            out(rt),
            "$ kubectl -n rt-system exec deploy/rt-launcher -- sh -c "
            "'ls -l /shared/workers/*.touch'\n",
        )

    def test_show_failure_note(self) -> None:
        """Код ≠ 0 — «(команда завершилась с кодом N)», жёлтым на tty."""
        k, _, rt = make(Completed(1, "", "boom\n"))
        self.assertEqual(k.show("get", "x"), 1)
        self.assertIn("(команда завершилась с кодом 1)\n", out(rt))
        k2, _, rt2 = make(Completed(2, "", ""), is_tty=True)
        k2.show("get", "x")
        self.assertIn(
            "\x1b[33m(команда завершилась с кодом 2)\x1b[0m\n", out(rt2)
        )
        self.assertIn(
            "\x1b[36m$ kubectl -n rt-system get x\x1b[0m\n", out(rt2)
        )

    def test_show_output_without_newline(self) -> None:
        """Вывод без завершающего перевода строки — как есть."""
        k, _, rt = make(Completed(0, "3", ""))
        k.show(
            "exec",
            "deploy/redis-bus",
            "--",
            "redis-cli",
            "SCARD",
            "rt:workers",
        )
        self.assertEqual(
            out(rt),
            "$ kubectl -n rt-system exec deploy/redis-bus -- redis-cli "
            "SCARD rt:workers\n3",
        )

    def test_count(self) -> None:
        """count: строки --no-headers; argv как в worker_deploy_count."""
        k, runner, _ = make(Completed(0, "a 1/1\nb 1/1\n", ""))
        self.assertEqual(k.count("deploy", "rt-demo/role=worker"), 2)
        self.assertEqual(
            runner.calls[0],
            [
                "kubectl",
                "-n",
                "rt-system",
                "get",
                "deploy",
                "-l",
                "rt-demo/role=worker",
                "--no-headers",
            ],
        )

    def test_count_empty(self) -> None:
        """Нет объектов — 0."""
        k, _, _ = make(Completed(0, "", "No resources found\n"))
        self.assertEqual(k.count("pods", "x=y"), 0)

    def test_count_error(self) -> None:
        """Метод count при rc ≠ 0 — 0 (ошибка не обрывает сценарий)."""
        k, _, _ = make(Completed(1, "a 1/1\n", "error: timeout\n"))
        self.assertEqual(k.count("deploy", "rt-demo/role=worker"), 0)

    def test_live_pods(self) -> None:
        """live_pods: без deletionTimestamp и пустых имён; argv jsonpath."""
        text = (
            "p1|node-a|Running|\n"
            "p2|node-b|Running|2026-12-19T16:00:00Z\n"
            "|node-a|Pending|\n"
            "p3||Pending|\n"
        )
        k, runner, _ = make(Completed(0, text, ""))
        self.assertEqual(
            k.live_pods("app=rt-worker-001"),
            [Pod("p1", "node-a", "Running"), Pod("p3", "", "Pending")],
        )
        self.assertEqual(
            runner.calls[0],
            [
                "kubectl",
                "-n",
                "rt-system",
                "get",
                "pods",
                "-l",
                "app=rt-worker-001",
                "-o",
                JSONPATH,
            ],
        )

    def test_live_pods_error(self) -> None:
        """Ошибка kubectl — разбирается то, что успело прийти."""
        k, _, _ = make(Completed(1, "p1|n|Running|\n", "err\n"))
        self.assertEqual(k.live_pods("x"), [Pod("p1", "n", "Running")])
        k2, _, _ = make(Completed(1, "", "err\n"))
        self.assertEqual(k2.live_pods("x"), [])

    def test_jsonpath(self) -> None:
        """jsonpath: «-o jsonpath=EXPR»; rc ≠ 0 — None."""
        k, runner, _ = make(Completed(0, "1", ""))
        self.assertEqual(
            k.jsonpath("deploy", "redis-bus", expr="{.status.readyReplicas}"),
            "1",
        )
        self.assertEqual(
            runner.calls[0],
            [
                "kubectl",
                "-n",
                "rt-system",
                "get",
                "deploy",
                "redis-bus",
                "-o",
                "jsonpath={.status.readyReplicas}",
            ],
        )
        k2, _, _ = make(Completed(1, "", "NotFound\n"))
        self.assertIsNone(k2.jsonpath("deploy", "x", expr="{.a}"))

    def test_ready_replicas(self) -> None:
        """ready_replicas: пусто, ошибка или мусор — 0."""
        for result, want in [
            (Completed(0, "2", ""), 2),
            (Completed(0, "", ""), 0),
            (Completed(1, "", "NotFound"), 0),
            (Completed(0, "x", ""), 0),
        ]:
            k, _, _ = make(result)
            self.assertEqual(k.ready_replicas("redis-bus"), want, result)

    def test_console_shared(self) -> None:
        """Kubectl печатает через переданную Console (общий счётчик)."""
        runner = _Runner(Completed(0, "", ""))
        rt = ops_fakes.make_runtime(runner=runner)
        con = Console(rt)
        k = Kubectl(rt, "rt-system", con)
        k.show("get", "pods")
        self.assertEqual(out(rt), "$ kubectl -n rt-system get pods\n")


class FakeClusterKubectlTest(unittest.TestCase):
    """Фейковый kubectl ведёт себя как в прежнем bash stub-тесте demo."""

    def setUp(self) -> None:
        """Кластер «всё готово» и Kubectl к нему."""
        self.cluster = ops_fakes.FakeCluster()
        self.rt = ops_fakes.make_runtime(cluster=self.cluster)
        self.k = Kubectl(self.rt, "rt-system")

    def test_ready_and_counts(self) -> None:
        """redis-bus Ready, 30 worker Deployment'ов."""
        self.assertEqual(self.k.ready_replicas("redis-bus"), 1)
        self.assertEqual(self.k.count("deploy", "rt-demo/role=worker"), 30)
        self.cluster.st["redis_ready"] = 0
        self.assertEqual(self.k.ready_replicas("redis-bus"), 0)

    def test_pods(self) -> None:
        """Pod rt-worker-001-gN и worker'ы на двух узлах."""
        self.assertEqual(
            self.k.live_pods("app=rt-worker-001"),
            [Pod("rt-worker-001-g1", "node-b", "Running")],
        )
        pods = self.k.live_pods("rt-demo/role=worker")
        self.assertEqual(len(pods), 30)
        self.assertEqual(pods[0], Pod("rt-worker-001-x", "node-b", "Running"))
        self.assertEqual(pods[1], Pod("rt-worker-002-x", "node-a", "Running"))

    def test_logs(self) -> None:
        """logs: строки launcher'а; --previous нет; logs_fail — ошибка."""
        res = self.k.capture("logs", "deploy/rt-launcher")
        self.assertEqual(res.rc, 0)
        self.assertEqual(len(res.out.splitlines()), 2)
        prev = self.k.capture("logs", "deploy/rt-launcher", "--previous")
        self.assertEqual(prev.rc, 1)
        self.cluster.st["previous"] = True
        prev = self.k.capture("logs", "deploy/rt-launcher", "--previous")
        self.assertEqual((prev.rc, len(prev.out.splitlines())), (0, 2))
        self.cluster.st["logs_fail"] = True
        self.assertEqual(self.k.capture("logs", "deploy/rt-launcher").rc, 1)

    def test_baseline_fail_hook(self) -> None:
        """baseline_fail: get pods -o wide ломает следующие /api/status."""
        self.cluster.st["baseline_fail"] = True
        self.k.show("get", "pods", "-l", "app=rt-worker-001", "-o", "wide")
        self.assertEqual(
            (self.cluster.st["status_skip"], self.cluster.st["status_fail"]),
            (0, 3),
        )
        self.k.show("get", "pods", "-l", "rt-demo/role=worker", "-o", "wide")
        self.assertEqual(self.cluster.st["status_skip"], 1)
        self.assertIn(
            "[stub kubectl] get pods -l rt-demo/role=worker -o wide",
            out(self.rt),
        )

    def test_unknown_and_records(self) -> None:
        """Прочие команды — эхо; вызовы записываются; which по списку."""
        self.k.show("get", "deploy,svc,job")
        self.assertIn("[stub kubectl] get deploy,svc,job\n", out(self.rt))
        self.assertIn(
            ["kubectl", "-n", "rt-system", "get", "deploy,svc,job"],
            self.cluster.commands,
        )
        self.assertTrue(self.cluster.which("kubectl"))
        self.assertFalse(self.cluster.which("curl"))
        self.assertEqual(self.cluster.run(["nc"]).rc, 127)


if __name__ == "__main__":
    unittest.main()
