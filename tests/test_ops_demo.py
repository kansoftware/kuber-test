"""Тесты подкоманды demo (rt_ops.demo) и обёртки scripts/demo.sh.

Перенос tests/scripts/test_demo_stub.sh: по тесту на каждый сценарий
(а, б, б2, б3, в, г, д, д2, е, ж, ж2, з, и, к, л, м), проверки ``expect``
— те же тексты. Сценарии идут in-process через ``cli.run(["demo"], rt)``
с FakeCluster (launcher и kubectl), FakeTcp и виртуальными часами.
Окружение прогона — как run_demo в stub-тесте: DEMO_TEARDOWN=0,
EVENT_WAIT=2, REPLY_WAIT=2, READY_TIMEOUT=6, ALIVE_WAIT=4,
LAUNCHER_HOST=stub, адреса — из фиктивного cluster.env (RT_CONFIG).
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from rt_ops import cli
from rt_ops.runtime import Runtime
from test_ops_teardown import write_cluster_env

REPO = Path(__file__).resolve().parents[1]
DEMO_SH = REPO / "scripts" / "demo.sh"
ROOT = Path("/srv/rt")
BUS_DOWN: dict[str, Any] = {
    "phase": "torn-down",
    "bus": "down: connection refused",
    "redis_ready": 0,
    "deps": 0,
    "alive": 0,
}


class DemoCase(unittest.TestCase):
    """Общая подготовка: cluster.env, LOG_DIR и окружение run_demo."""

    def setUp(self) -> None:
        """Временный каталог, cluster.env и env прогона."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {
            "RT_CONFIG": str(write_cluster_env(self.tmp)),
            "LOG_DIR": str(self.tmp),
            "DEMO_TEARDOWN": "0",
            "EVENT_WAIT": "2",
            "REPLY_WAIT": "2",
            "READY_TIMEOUT": "6",
            "ALIVE_WAIT": "4",
            "LAUNCHER_HOST": "stub",
        }

    def run_demo(
        self,
        state: dict[str, Any] | None = None,
        stdin: str = "",
        *args: str,
        **env: str,
    ) -> tuple[int, str, ops_fakes.FakeCluster, Runtime]:
        """Прогон demo: (код, stdout+stderr, кластер, runtime)."""
        self.cluster = ops_fakes.FakeCluster(**(state or {}))
        rt = ops_fakes.make_runtime(
            self.cluster,
            env={**self.env, **env},
            stdin=stdin,
            repo_root=ROOT,
        )
        code = cli.run(["demo", *args], rt)
        text = self.out(rt) + self.err(rt)
        return code, text, self.cluster, rt

    @staticmethod
    def out(rt: Runtime) -> str:
        """Весь stdout прогона."""
        return rt.stdout.getvalue()  # type: ignore[attr-defined, no-any-return]

    @staticmethod
    def err(rt: Runtime) -> str:
        """Весь stderr прогона."""
        return rt.stderr.getvalue()  # type: ignore[attr-defined, no-any-return]

    def assert_has(self, text: str, *needles: str) -> None:
        """Каждая из строк needles есть в text (has в stub-тесте)."""
        for needle in needles:
            self.assertIn(needle, text)

    def assert_lacks(self, text: str, *needles: str) -> None:
        """Ни одной из строк needles нет в text (! has)."""
        for needle in needles:
            self.assertNotIn(needle, text)


def old_state(**extra: Any) -> dict[str, Any]:  # noqa: ANN401
    """Состояние со старыми событиями (OLD_EVENTS) и переопределениями."""
    return {**ops_fakes.old_events(), **extra}


class ScenarioTest(DemoCase):
    """Сценарии stub-теста а … м."""

    def test_a_all_ready_with_teardown(self) -> None:
        """(а) всё готово, с teardown."""
        code, t, c, rt = self.run_demo({}, DEMO_AUTO="1", DEMO_TEARDOWN="1")
        self.assertEqual(code, 0)
        self.assert_has(t, "preflight OK: bootstrap done")
        self.assert_lacks(t, "✗")
        self.assert_has(
            t, "Проверок: 14, ошибок: 0", "✓ teardown.sh выполнен (код 0)"
        )
        self.assert_has(t, "✓ событие stopping", "✓ событие started")
        self.assert_has(
            t, "Масштабирование: 30 → 10", "Масштабирование: 10 → 20"
        )
        self.assert_has(
            t,
            "✓ worker Deployment'ов: 10 (цель 10)",
            "✓ worker Deployment'ов: 20 (цель 20)",
        )
        self.assert_has(
            t,
            "✓ перед ping живых по heartbeat: 20 (нужно >= 20)",
            "✓ перед touch живых по heartbeat: 20 (нужно >= 20)",
        )
        self.assert_has(
            t,
            "✓ pong: ответили 20 из 20 живых",
            "✓ touched: ответили 20 из 20 живых",
        )
        self.assert_lacks(t, "ответили также", "не ответили")
        self.assertRegex(t, re.compile(r"^\d{2}:\d{2}:\d{2} UTC #", re.M))
        self.assert_lacks(t, "post /api/bootstrap")
        logs = sorted(self.tmp.glob("rt-launcher-*Z.log"))
        self.assertEqual(len(logs), 1)
        self.assertIn("bootstrap done", logs[0].read_text())
        # Шаг 9: показ команды и teardown в том же процессе.
        self.assert_has(
            self.out(rt),
            f"$ {ROOT}/scripts/teardown.sh\n"
            f"\n==> Сохранение логов launcher'а в {self.tmp}/rt-launcher-",
        )
        self.assertIn("/api/teardown", c.posts())
        self.assert_has(
            self.out(rt),
            "$ kubectl get ns rt-system\n",
            "# Демонстрация завершена\n",
        )

    def test_b_bus_down_auto_bootstrap(self) -> None:
        """(б) шина down, DEMO_AUTO=1 — bootstrap и дальше всё ✓."""
        code, t, c, _rt = self.run_demo(BUS_DOWN, DEMO_AUTO="1")
        self.assertEqual(code, 0)
        self.assert_has(t, "фаза bootstrap: torn-down (нужна done)")
        self.assert_has(
            t, "redis-bus не Ready", "шина: down: connection refused"
        )
        self.assert_has(
            t,
            "демо не готово, не выполнены условия:",
            "поэтому предлагается bootstrap",
        )
        self.assert_has(t, "post /api/bootstrap", '"started": true')
        self.assert_has(t, "Проверок: 13, ошибок: 0")
        self.assertEqual(c.st["bootstrap_calls"], 1)

    def test_b2_bus_down_answer_no(self) -> None:
        """(б2) шина down, интерактивно, ответ N — exit 1."""
        code, t, c, _rt = self.run_demo(BUS_DOWN, "n\n")
        self.assertEqual(code, 1)
        self.assert_has(t, "bootstrap не запущен")
        self.assert_has(t, "ОШИБКА: демо не готово, bootstrap не запущен\n")
        self.assert_lacks(t, "Шаг 1.")
        self.assertEqual(c.posts(), [])

    def test_b2_eof_is_refusal(self) -> None:
        """(б2) EOF на вопрос о bootstrap — отказ."""
        code, t, c, _rt = self.run_demo(BUS_DOWN, "")
        self.assertEqual(code, 1)
        self.assert_has(t, "ОШИБКА: демо не готово, bootstrap не запущен")
        self.assertEqual(c.posts(), [])

    def test_b2_yes_answers(self) -> None:
        """Ответы y|Y|yes|д|Д|да запускают bootstrap."""
        for answer in ("y", "Y", "yes", "д", "Д", "да"):
            with self.subTest(answer):
                code, _t, c, _rt = self.run_demo(
                    BUS_DOWN, answer + "\n" + "\n" * 20
                )
                self.assertEqual(code, 0)
                self.assertEqual(c.st["bootstrap_calls"], 1)

    def test_b3_bootstrap_does_not_help(self) -> None:
        """(б3) bootstrap не помогает — таймаут готовности, exit 1."""
        code, t, _c, _rt = self.run_demo(
            {**BUS_DOWN, "bootstrap_works": False}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        self.assert_has(t, "ОШИБКА: демо не готово за 6 с\n")
        self.assert_lacks(t, "Шаг 1.")
        self.assert_has(t, "$ GET /api/status (сводка)\n")

    def test_v_broadcast_503(self) -> None:
        """(в) broadcast → 503: ✗, сценарий доходит до конца."""
        code, t, _c, rt = self.run_demo({"broadcast_code": 503}, DEMO_AUTO="1")
        self.assertEqual(code, 1)
        self.assert_has(t, "(HTTP 503)", "выполните POST /api/bootstrap")
        self.assertEqual(
            len(
                re.findall(
                    r"^✗ POST /api/bus/broadcast выполнен",
                    self.out(rt),
                    re.M,
                )
            ),
            2,
        )
        self.assert_has(
            t, "✗ pong: ответили 0 из 20", "✗ touched: ответили 0 из 20"
        )
        self.assert_has(t, "Шаг 8.", "Проверок: 13, ошибок: 4")

    def test_g_old_events_not_counted(self) -> None:
        """(г) старые события в буфере не засчитываются."""
        code, t, _c, _rt = self.run_demo(
            old_state(pod_events=False, replies=False), DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        self.assert_has(t, "✗ событие stopping", "✗ событие started")
        self.assert_has(
            t,
            "✗ pong: ответили 0 из 20",
            "✗ touched: ответили 0 из 20",
            "не ответили pong (20): rt-worker-001",
        )
        self.assert_has(t, "(новых событий: показано 0 из 0; время UTC)")
        self.assert_lacks(t, "pod=old")
        self.assert_has(t, "Проверок: 13, ошибок: 4")

    def test_d_launcher_restarted(self) -> None:
        """(д) launcher перезапущен (events_seq < запомненного)."""
        code, t, _c, _rt = self.run_demo(
            old_state(restart_on_broadcast=True), DEMO_AUTO="1"
        )
        self.assertEqual(code, 0)
        self.assert_has(t, "launcher перезапущен (events_epoch сменился)")
        self.assert_has(
            t, "✓ pong: ответили 20 из 20", "✓ touched: ответили 20 из 20"
        )

    def test_d2_restarted_keep_seq(self) -> None:
        """(д2) перезапуск, новый launcher набрал seq >= запомненного."""
        code, t, _c, _rt = self.run_demo(
            old_state(restart_keep_seq=True), DEMO_AUTO="1"
        )
        self.assertEqual(code, 0)
        self.assert_has(t, "launcher перезапущен (events_epoch сменился)")
        self.assert_has(t, "✓ pong: ответили 20 из 20")
        self.assert_lacks(t, "не ответили")

    def test_e_baseline_unavailable(self) -> None:
        """(е) /api/status недоступен при снятии базы, старые события."""
        code, t, c, _rt = self.run_demo(
            old_state(pod_events=False, replies=False, baseline_fail=True),
            DEMO_AUTO="1",
            EVENT_WAIT="40",
            REPLY_WAIT="20",
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t,
            "✗ базовый events_seq получен (шаг 3)",
            "✗ базовый events_seq получен (ping)",
        )
        self.assert_has(t, "✗ событие stopping", "✗ событие started")
        self.assert_has(t, "✗ pong: ответили 0 из 20")
        self.assert_lacks(t, "pod=old")
        self.assert_has(t, "Шаг 8.", "Проверок: 15, ошибок: 6")
        # Без базы не ждали EVENT_WAIT (40 с) и REPLY_WAIT для ping (20 с).
        self.assertLess(c.clock.monotonic(), 40)
        self.assert_has(
            t,
            "# статус launcher'а недоступен — базовый events_seq не получен,"
            " новые события не засчитываются",
            "$ события шины после seq -: stopping,started rt-worker-001\n"
            "(базовый seq не получен: события не засчитываются)\n",
        )

    def test_zh_alive_lag(self) -> None:
        """(ж) живых < total, через пару опросов — все (без bootstrap)."""
        code, t, c, _rt = self.run_demo(
            {"alive_lag": 2, "alive_low": 7},
            DEMO_AUTO="1",
            READY_TIMEOUT="15",
        )
        self.assertEqual(code, 0)
        self.assert_has(
            t, "ждём heartbeat от всех worker'ов (до 15 с), bootstrap не нужен"
        )
        self.assert_has(t, "preflight OK: bootstrap done")
        self.assert_lacks(t, "post /api/bootstrap", "демо не готово", "✗")
        self.assert_has(
            t,
            "# bootstrap done, шина ok, Deployment'ы созданы; живых по"
            " heartbeat: 7 (нужно >= 30) — pod'ы стартуют\n",
            "  не готово: живых по heartbeat: 7 (нужно >= 30)\n",
        )
        self.assertNotIn("bootstrap_calls", c.st)

    def test_zh2_alive_too_slow(self) -> None:
        """(ж2) живых < total дольше READY_TIMEOUT — без bootstrap, exit 1."""
        code, t, c, rt = self.run_demo(
            {"alive_lag": 100, "alive_low": 7},
            DEMO_AUTO="1",
            READY_TIMEOUT="6",
            ALIVE_WAIT="2",
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t, "ждём heartbeat от всех worker'ов (до 6 с), bootstrap не нужен"
        )
        self.assert_has(
            t, "pod'ы не прислали heartbeat за 6 с", "get pods / describe"
        )
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: Deployment'ы есть, pod'ы не прислали heartbeat за 6 с —"
            " смотрите kubectl -n rt-system get pods / describe pod;"
            " bootstrap не запускается\n",
        )
        self.assert_lacks(t, "post /api/bootstrap", "предлагается bootstrap")
        self.assertEqual(c.st.get("bootstrap_calls", 0), 0)
        self.assert_lacks(t, "Шаг 1.")

    def test_z_alive_19_of_20(self) -> None:
        """(з) после масштабирования живых 19 из 20 — ✗ перед broadcast."""
        code, t, _c, _rt = self.run_demo({"alive_cap": 19}, DEMO_AUTO="1")
        self.assertEqual(code, 1)
        self.assert_has(
            t,
            "✗ перед ping живых по heartbeat: 19 (нужно >= 20)",
            "✗ перед touch живых по heartbeat: 19 (нужно >= 20)",
        )
        self.assert_has(
            t, "✓ pong: ответили 19 из 19", "✓ touched: ответили 19 из 19"
        )
        self.assert_has(t, "# живых 19 (нужно >= 20) за 4 с\n")

    def test_i_started_only_from_old_pod(self) -> None:
        """(и) started только от удалённого pod'а — не засчитывается."""
        code, t, _c, _rt = self.run_demo(
            {"started_from_old": True}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        self.assert_has(t, "✓ событие stopping", "✗ событие started")

    def test_k_extra_reply(self) -> None:
        """(к) ответил лишний worker — ✓ с примечанием."""
        code, t, _c, _rt = self.run_demo(
            {"extra_reply": ["rt-worker-021"]}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 0)
        self.assert_has(
            t, "✓ pong: ответили 20 из 20", "✓ touched: ответили 20 из 20"
        )
        self.assert_has(
            t,
            "ответили также не бывшие живыми на момент команды (не ошибка):"
            " rt-worker-021",
        )
        self.assert_lacks(t, "✗")

    def test_l_missing_reply(self) -> None:
        """(л) живой worker не ответил — ✗ с его именем."""
        code, t, _c, _rt = self.run_demo(
            {"no_reply": ["rt-worker-007", "rt-worker-013"]}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t, "✗ pong: ответили 18 из 20", "✗ touched: ответили 18 из 20"
        )
        self.assert_has(
            t,
            "не ответили pong (2): rt-worker-007 rt-worker-013",
            "не ответили touched (2): rt-worker-007 rt-worker-013",
        )

    def test_m_bus_gone_after_preflight(self) -> None:
        """(м) шина пропала: уменьшение проходит, увеличение — 409."""
        code, t, _c, rt = self.run_demo(
            {"bus_gone_after_delete": True}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        out = self.out(rt)
        self.assert_has(t, "✓ worker Deployment'ов: 10 (цель 10)")
        self.assertRegex(
            out, re.compile("^✓ POST /api/workers выполнен", re.M)
        )
        self.assert_has(
            t, "(HTTP 409)", "✗ worker Deployment'ов: 10 (цель 20)"
        )
        self.assertRegex(
            out, re.compile("^✗ POST /api/workers выполнен", re.M)
        )


class OutputTest(DemoCase):
    """Тексты шагов, псевдокоманды и порядок вызовов."""

    def test_full_run_texts(self) -> None:
        """Шапка, preflight, шаги 1–2 и 8, псевдокоманды решения 5."""
        code, _t, c, rt = self.run_demo({}, DEMO_AUTO="1")
        self.assertEqual(code, 0)
        out = self.out(rt)
        self.assertTrue(
            out.startswith(
                "Демонстрация rt-demo. Дашборд: http://stub:10080/"
                " (откройте в браузере параллельно)\n"
                "# Chrome/Edge/Firefox блокируют порт 10080"
                " (ERR_UNSAFE_PORT); curl и этот сценарий работают"
                " напрямую.\n"
            ),
            out[:300],
        )
        self.assert_has(
            out,
            "# Время в выводе — UTC; сейчас 2026-12-19 16:00:00 UTC\n"
            "\n========== Проверка готовности (preflight) ==========\n"
            "# preflight OK: bootstrap done, redis-bus Ready, шина ok,"
            " все worker'ы живы\n"
            "\n========== Шаг 1. Состояние: pod'ы в namespace rt-system"
            " и сводка от launcher'а ==========\n",
        )
        self.assert_has(
            out,
            "$ GET /api/status (сводка)\n"
            "bootstrap: done\n"
            "шина: ok\n"
            "worker Deployment'ов: 30 из 30\n",
            "$ kubectl -n rt-system exec deploy/redis-bus -- redis-cli SCARD"
            " rt:workers\n",
        )
        self.assert_has(
            out,
            "========== Шаг 2. Подключение к worker'ам через NodePort"
            " 10001..10003 (узел 203.0.113.21) ==========\n",
            "$ tcp 203.0.113.21:10001 (аналог: echo | nc -w 3 203.0.113.21"
            " 10001)\nRT-SYSTEM-OK stub\n",
            "$ tcp 203.0.113.21:10003 (аналог: echo | nc -w 3 203.0.113.21"
            " 10003)\n",
        )
        self.assertEqual(
            [(h, p, d, t) for h, p, d, t in rt.tcp.calls],  # type: ignore[attr-defined]
            [("203.0.113.21", p, "\n", 3) for p in (10001, 10002, 10003)],
        )
        self.assert_has(
            out,
            "$ post /api/pods/rt-worker-001-g1/delete \n",
            '$ post /api/workers {"count": 10}\n',
            '$ post /api/bus/broadcast {"cmd": "ping"}\n',
            "$ события шины после seq 0: stopping,started rt-worker-001\n",
            "# старый pod: rt-worker-001-g1, новый pod: rt-worker-001-g2\n",
            "# pod A: rt-worker-001-x на узле node-b\n",
            "# pod B: rt-worker-002-x на узле node-a\n",
            "$ kubectl -n rt-system exec rt-worker-001-x -- sh -c 'echo"
            ' "привет от rt-worker-001-x (node-b)"'
            " > /shared/demo-note.txt'\n",
            "$ kubectl -n rt-system exec deploy/rt-launcher -- sh -c 'ls -l"
            " /shared/workers/*.touch'\n",
            "# DEMO_TEARDOWN=0: teardown пропущен. Удалить позже:"
            " scripts/teardown.sh\n",
        )
        self.assertNotIn("/api/teardown", c.posts())
        # Все изменяющие запросы — с CSRF-заголовком.
        for method, _p, headers, _body in c.requests:
            if method != "GET":
                self.assertEqual(headers.get("X-RT-Demo"), "1")

    def test_tcp_no_connection(self) -> None:
        """TCP не соединился — код 1, как у nc."""
        self.cluster = ops_fakes.FakeCluster()
        rt = ops_fakes.make_runtime(
            self.cluster,
            env={**self.env, "DEMO_AUTO": "1"},
            tcp=ops_fakes.FakeTcp({10002: None}),
            repo_root=ROOT,
        )
        self.assertEqual(cli.run(["demo"], rt), 0)
        self.assertIn(
            "nc -w 3 203.0.113.21 10002)\n(команда завершилась с кодом 1)\n",
            self.out(rt),
        )

    def test_status_summary_unavailable(self) -> None:
        """Сводка при недоступном /api/status — код 1 в выводе."""
        code, t, _c, _rt = self.run_demo(
            {**BUS_DOWN, "bootstrap_works": False, "status_fail": 1000},
            DEMO_AUTO="1",
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t,
            "  - статус launcher'а недоступен\n$ GET /api/status (сводка)\n",
            "(команда завершилась с кодом 1)\n",
        )

    def test_bootstrap_running_waits(self) -> None:
        """Bootstrap уже идёт — без вопроса, ждём завершения."""
        code, t, c, _rt = self.run_demo(
            {"running": True, "phase": "workers"}, DEMO_AUTO="1"
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t,
            "  - bootstrap выполняется (фаза workers)\n",
            "# bootstrap уже идёт — ждём его завершения\n",
            "ОШИБКА: демо не готово за 6 с",
        )
        self.assert_lacks(t, "предлагается bootstrap")
        self.assertEqual(c.posts(), [])

    def test_interactive_pauses(self) -> None:
        """Без DEMO_AUTO — паузы Enter и вопрос перед teardown."""
        code, t, c, _rt = self.run_demo({}, "\n" * 20, DEMO_TEARDOWN="1")
        self.assertEqual(code, 0)
        self.assert_has(
            t,
            "# teardown пропущен. Удалить позже: scripts/teardown.sh\n",
        )
        self.assertNotIn("/api/teardown", c.posts())

    def test_interactive_teardown_yes(self) -> None:
        """Без DEMO_AUTO — ответ «да» на вопрос перед teardown."""
        code, t, c, _rt = self.run_demo(
            {}, "\n" * 9 + "да\n", DEMO_TEARDOWN="1"
        )
        self.assertEqual(code, 0)
        self.assertIn("/api/teardown", c.posts())
        self.assert_has(t, "✓ teardown.sh выполнен (код 0)")

    def test_teardown_failure_is_check(self) -> None:
        """Ошибка teardown — ✗ с его кодом, сценарий завершается итогом."""
        code, t, _c, _rt = self.run_demo(
            {"fail": {"delete deploy,svc,job": 4}},
            DEMO_AUTO="1",
            DEMO_TEARDOWN="1",
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t, "✗ teardown.sh выполнен (код 4)", "Проверок: 14, ошибок: 1"
        )


class ConfigTest(DemoCase):
    """Аргументы, конфиг и проверки окружения до шагов."""

    def test_node_ip_from_cluster_env(self) -> None:
        """NODE_IP из cluster.env (WORKER1_IP) в шаге 2."""
        _code, t, _c, _rt = self.run_demo({}, DEMO_AUTO="1")
        self.assert_has(t, "(узел 203.0.113.21)")

    def test_no_config(self) -> None:
        """Нет конфига — exit 1 с подсказкой, до обращения к launcher'у."""
        code, t, c, _rt = self.run_demo(
            {},
            DEMO_AUTO="1",
            RT_CONFIG=str(self.tmp / "nonexistent.env"),
            LAUNCHER_HOST="",
        )
        self.assertEqual(code, 1)
        self.assert_has(
            t,
            "ОШИБКА: не задано LAUNCHER_HOST",
            "cp cluster.env.example cluster.env",
        )
        self.assert_lacks(t, "Шаг")
        self.assertEqual(c.requests, [])
        self.assertEqual(c.commands, [])

    def test_healthz_unavailable(self) -> None:
        """Launcher недоступен — ОШИБКА со ссылкой на deploy.sh."""
        code, t, c, rt = self.run_demo({"launcher_down": True}, DEMO_AUTO="1")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: launcher недоступен по http://stub:10080 — сначала"
            " scripts/deploy.sh\n",
        )
        self.assertEqual(self.out(rt), "")
        self.assertEqual(c.request_timeouts, [5])

    def test_no_kubectl(self) -> None:
        """Нет kubectl в PATH — ОШИБКА, код 1."""
        self.cluster = ops_fakes.FakeCluster(tools=())
        rt = ops_fakes.make_runtime(
            self.cluster, env={**self.env, "DEMO_AUTO": "1"}, repo_root=ROOT
        )
        self.assertEqual(cli.run(["demo"], rt), 1)
        self.assertEqual(self.err(rt), "ОШИБКА: kubectl не найден\n")

    def test_help_and_unknown_argument(self) -> None:
        """-h/--help без конфига — 0; неизвестный аргумент — 2."""
        env = {"RT_CONFIG": str(self.tmp / "нет.env")}
        for arg in ("-h", "--help"):
            with self.subTest(arg):
                code, t, c, rt = self.run_demo(None, "", arg, **env)
                self.assertEqual(code, 0)
                self.assert_has(
                    self.out(rt),
                    "Пошаговый сценарий демонстрации rt-demo",
                    "REPLY_WAIT",
                )
                self.assertEqual(self.err(rt), "")
                self.assertEqual(c.commands, [])
        code, _t, _c, rt = self.run_demo(None, "", "--bogus")
        self.assertEqual(code, 2)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: неизвестный аргумент: --bogus (допустимо: -h, --help)\n",
        )

    def test_bad_timeout(self) -> None:
        """Нецелый таймаут — ошибка до обращения к кластеру."""
        code, _t, c, rt = self.run_demo({}, REPLY_WAIT="1.5")
        self.assertEqual(code, 1)
        self.assertEqual(
            self.err(rt),
            "ОШИБКА: REPLY_WAIT должно быть целым числом секунд, "
            "получено '1.5'\n",
        )
        self.assertEqual(c.requests, [])


class WrapperTest(unittest.TestCase):
    """scripts/demo.sh — тонкая обёртка над rt-ops.py demo."""

    def run_sh(
        self, *args: str, path: str
    ) -> subprocess.CompletedProcess[str]:
        """Запускает demo.sh через bash из cwd=/ с PATH=path."""
        return subprocess.run(
            ["/bin/bash", str(DEMO_SH), *args],
            cwd="/",
            env={"PATH": path},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_executable(self) -> None:
        """Обёртка исполняемая и ссылается на rt-ops.py demo."""
        self.assertTrue(os.access(DEMO_SH, os.X_OK))
        self.assertIn('rt-ops.py" demo "$@"', DEMO_SH.read_text())

    def test_help(self) -> None:
        """--help проходит до python и печатает справку, код 0."""
        path = os.path.dirname(sys.executable) + ":/usr/bin:/bin"
        res = self.run_sh("--help", path=path)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("DEMO_TEARDOWN", res.stdout)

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
