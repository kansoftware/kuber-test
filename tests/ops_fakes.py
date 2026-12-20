"""Фейки внешнего мира для тестов rt_ops (замена test_demo_stub.sh).

:class:`FakeCluster` — перенос фейковых curl и kubectl из
tests/scripts/test_demo_stub.sh: одно состояние ``st`` (те же ключи, что
JSON в ``$STATE``) и обработчики, сопоставляющие запрос по argv/URL. Он
одновременно :class:`~rt_ops.runtime.Transport` (launcher на
``http://HOST:10080``) и :class:`~rt_ops.runtime.CommandRunner`
(``kubectl``). Переменные окружения фейков стали ключами состояния:
``STUB_BASELINE_FAIL`` → ``baseline_fail``, ``STUB_LOGS_FAIL`` →
``logs_fail``, ``STUB_PREVIOUS`` → ``previous``.

Ключи состояния (по умолчанию — «всё готово», как ``state '{}'``):
``total``, ``phase``, ``running``, ``bus``, ``redis_ready``, ``deps``,
``alive``, ``gen``, ``seq``, ``events``, ``epoch``; сценарные —
``alive_lag``/``alive_low``, ``alive_cap``, ``status_fail``/
``status_skip``, ``bootstrap_works``, ``pod_events``,
``started_from_old``, ``bus_gone_after_delete``, ``broadcast_code``,
``restart_on_broadcast``, ``restart_keep_seq``, ``replies``,
``extra_reply``, ``no_reply``; счётчик ``bootstrap_calls``.
Дополнительно (нет в stub-тесте): ``launcher_down`` — launcher не
отвечает ни на что; ``namespace`` — False, если namespace нет;
``teardown_codes`` — HTTP-коды POST /api/teardown по очереди (пусто —
200); ``pods_left`` — сколько pod'ов осталось, по очереди для каждого
``get pods --no-headers`` (пусто — 0).

Для deploy: ``fail`` — {префикс команды: код} (``"version"``,
``"rollout status"``, ``"apply -f -"`` …), такая команда завершается
с этим кодом; ``ns_phase`` — фаза namespace (по умолчанию Active);
``pv_phase`` — фаза PV rt-shared-pv (None — PV нет); ``job_at`` —
время часов, с которого есть Job bus-initializer (None — нет, пока
удачный POST /api/bootstrap его не создаст); ``job_done_at`` — время
завершения Job (None — не завершается); ``job_failed`` — Job Failed;
``bootstrap_code`` — HTTP-код POST /api/bootstrap (по умолчанию 202).
``kubectl wait`` без результата сдвигает часы на свой ``--timeout``.
Изменяющий запрос без ``X-RT-Demo: 1`` получает 403, как у launcher'а.

:class:`FakeTcp` — замена фейкового ``nc``; :func:`make_runtime` —
Runtime на StringIO и фейках; :class:`FakeClock` — из :mod:`fakes`.
"""

import copy
import io
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

from fakes import FakeClock
from rt_ops.runtime import (
    RC_NOT_FOUND,
    Clock,
    CommandRunner,
    Completed,
    HttpResult,
    Runtime,
    TcpConnector,
    Transport,
)

__all__ = [
    "DEFAULT_STATE",
    "FakeClock",
    "FakeCluster",
    "FakeTcp",
    "make_runtime",
    "old_events",
    "workers",
]

# Время событий: TS0 + время FakeClock (в stub-тесте — time.time()).
TS0 = 1766160000.0
# utcnow() фейкового runtime'а при времени часов 0.
UTC0 = datetime(2026, 12, 19, 16, 0, 0, tzinfo=UTC)
NS = "rt-system"
EVENT_BUFFER = 50

DEFAULT_STATE: dict[str, Any] = {
    "total": 30,
    "phase": "done",
    "running": False,
    "bus": "ok",
    "redis_ready": 1,
    "deps": 30,
    "alive": 30,
    "gen": 1,
    "seq": 0,
    "events": [],
}

BUS_DOWN_ERROR = (
    "шина недоступна: down. Если шина не развёрнута, выполните POST "
    "/api/bootstrap"
)


def workers(n: int) -> list[str]:
    """Имена rt-worker-001 … rt-worker-NNN."""
    return [f"rt-worker-{k:03d}" for k in range(1, n + 1)]


def old_events() -> dict[str, Any]:
    """Старые события «из прошлого прогона» (OLD_EVENTS в stub-тесте).

    pong/touched от 30 worker'ов и stopping/started rt-worker-001; в
    буфере (50) — последние 50, seq 13..62. Результат — переопределения
    состояния ``events`` и ``seq``.
    """
    ev: list[dict[str, Any]] = []
    for t in ("pong", "touched"):
        ev += [{"type": t, "worker": w} for w in workers(30)]
    ev += [
        {"type": "stopping", "worker": "rt-worker-001"},
        {"type": "started", "worker": "rt-worker-001"},
    ]
    ev = ev[-EVENT_BUFFER:]
    for i, e in enumerate(ev, 13):
        e.update(seq=i, ts=1766000000 + i, pod="old", node="node-a")
    return {"events": ev, "seq": ev[-1]["seq"]}


class FakeCluster:
    """Launcher и kubectl по общему состоянию ``st`` (как $STATE)."""

    def __init__(
        self,
        clock: FakeClock | None = None,
        tools: Iterable[str] = ("kubectl",),
        **overrides: Any,  # noqa: ANN401  # значения JSON-состояния
    ) -> None:
        """Состояние «всё готово» с переопределениями overrides."""
        self.clock = clock if clock is not None else FakeClock()
        self.st: dict[str, Any] = copy.deepcopy(DEFAULT_STATE)
        self.st.update(copy.deepcopy(overrides))
        self.tools = set(tools)
        # Журналы: HTTP-запросы (метод, путь, заголовки, тело) и argv.
        self.requests: list[tuple[str, str, dict[str, str], str | None]]
        self.requests = []
        self.commands: list[list[str]] = []
        # stdin каждой команды (параллельно commands) и время каждого
        # HTTP-запроса по часам (параллельно requests).
        self.stdins: list[str | None] = []
        self.request_times: list[float] = []
        self.request_timeouts: list[float] = []
        self.request_urls: list[str] = []
        # Куда пишет команда с capture=False (задаёт make_runtime).
        self.stdout: TextIO = io.StringIO()
        self.stderr: TextIO = io.StringIO()

    # --- launcher (фейковый curl) ---------------------------------------

    def _add_event(
        self, type_: str, worker: str, pod: str = "", node: str = "node-a"
    ) -> None:
        """Событие шины с очередным seq; буфер — последние 50."""
        st = self.st
        st["seq"] += 1
        st["events"].append(
            {
                "type": type_,
                "worker": worker,
                "pod": pod,
                "node": node,
                "ts": TS0 + self.clock.monotonic(),
                "seq": st["seq"],
            }
        )
        st["events"] = st["events"][-EVENT_BUFFER:]

    def _ready(self) -> None:
        """Bootstrap сработал: всё готово."""
        st = self.st
        st.update(
            phase="done",
            running=False,
            bus="ok",
            redis_ready=1,
            deps=st["total"],
            alive=st["total"],
            alive_lag=0,
        )

    def _status(self) -> dict[str, Any]:
        """Тело /api/status."""
        st = self.st
        if st.get("status_skip", 0) > 0:
            st["status_skip"] -= 1
        alive_n = st["alive"]
        if st.get("alive_lag", 0) > 0:  # pod'ы стартуют
            st["alive_lag"] -= 1
            alive_n = st.get("alive_low", 0)
        evs = list(reversed(st["events"]))
        return {
            "namespace": NS,
            "total_workers": st["total"],
            "bootstrap": {"phase": st["phase"], "running": st["running"]},
            "pods": [],
            "worker_deployments": workers(st["deps"]),
            "k8s_error": None,
            "bus": st["bus"],
            "workers_alive": workers(alive_n) if st["bus"] == "ok" else [],
            "events": evs,
            "events_seq": evs[0]["seq"] if evs else 0,
            "events_epoch": st.get("epoch", "e1"),
            "shared": {"dir": "/shared", "files": [], "available": True},
        }

    def _delete_pod(self) -> dict[str, Any]:
        """POST /api/pods/<pod>/delete: stopping старого, started нового."""
        st = self.st
        old = f"rt-worker-001-g{st['gen']}"
        st["gen"] += 1
        if st.get("pod_events", True):
            self._add_event("stopping", "rt-worker-001", old)
            new = (
                old
                if st.get("started_from_old")
                else f"rt-worker-001-g{st['gen']}"
            )
            self._add_event("started", "rt-worker-001", new, "node-b")
        if st.get("bus_gone_after_delete"):
            st["redis_ready"] = 0
        return {"deleted": old}

    def _broadcast(self, data: Any) -> tuple[int, dict[str, Any]]:  # noqa: ANN401
        """POST /api/bus/broadcast: ответы pong/touched живых worker'ов."""
        st = self.st
        cmd = data["cmd"]
        if st.get("broadcast_code", 200) != 200:
            return st["broadcast_code"], {"error": BUS_DOWN_ERROR}
        if st.get("restart_on_broadcast"):  # один перезапуск launcher'а
            st["seq"], st["events"], st["restart_on_broadcast"] = 0, [], False
            st["epoch"] = "e2"
        if st.get("restart_keep_seq"):  # новый launcher уже набрал seq
            st["seq"] = max(0, st["seq"] - 5)
            st["events"], st["restart_keep_seq"], st["epoch"] = [], False, "e3"
        if st.get("replies", True):
            for w in workers(st["alive"]) + st.get("extra_reply", []):
                if w not in st.get("no_reply", []):
                    self._add_event("pong" if cmd == "ping" else "touched", w)
        return 200, {"cmd": cmd, "receivers": st["alive"]}

    def _handle(
        self,
        method: str,
        path: str,
        data: Any,  # noqa: ANN401
    ) -> HttpResult:
        """Ответ launcher'а; None-статус — curl не получил ответа."""
        st = self.st
        code: int = 200
        body: dict[str, Any] = {}
        if st.get("launcher_down"):
            return HttpResult(None, "")
        if path == "/healthz":
            body = {"ok": True}
        elif (
            path == "/api/status"
            and st.get("status_skip", 0) == 0
            and st.get("status_fail", 0) > 0
        ):
            st["status_fail"] -= 1  # имитация сбоя /api/status
            return HttpResult(None, "")
        elif path == "/api/status":
            body = self._status()
        elif method == "POST" and path == "/api/bootstrap":
            st["bootstrap_calls"] = st.get("bootstrap_calls", 0) + 1
            code = st.get("bootstrap_code", 202)
            if code >= 300:
                err = {"error": "bootstrap уже выполняется"}
                return HttpResult(code, json.dumps(err, ensure_ascii=False))
            if st.get("bootstrap_works", True):
                self._ready()
                if st.get("job_at", 0) is None:  # launcher создаёт Job
                    st["job_at"] = self.clock.monotonic()
            body = {"started": True}
        elif method == "POST" and path == "/api/workers":
            n = data["count"]
            if not st["redis_ready"] and n > st["deps"]:
                code = 409
                body = {
                    "error": "шина не развёрнута, выполните POST "
                    "/api/bootstrap"
                }
            else:
                st["deps"] = n
                st["alive"] = min(n, st.get("alive_cap", n))
                body = {"count": n}
        elif method == "POST" and path.startswith("/api/pods/"):
            body = self._delete_pod()
        elif method == "POST" and path == "/api/bus/broadcast":
            code, body = self._broadcast(data)
        elif method == "POST" and path == "/api/teardown":
            codes = st.get("teardown_codes") or []
            code = codes.pop(0) if codes else 200
            if code == 409:
                body = {"error": "bootstrap ещё выполняется"}
            else:
                body = {"deleted": {}}
        else:
            code, body = 404, {"error": "not found"}
        return HttpResult(code, json.dumps(body, ensure_ascii=False))

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """Transport: запрос к launcher'у (путь берётся из URL)."""
        path = urlsplit(url).path or "/"
        self.requests.append((method, path, dict(headers), body))
        self.request_times.append(self.clock.monotonic())
        self.request_timeouts.append(timeout)
        self.request_urls.append(url)
        if self.st.get("launcher_down"):
            return HttpResult(None, "")
        if method != "GET" and headers.get("X-RT-Demo") != "1":
            err = {"error": "нужен заголовок X-RT-Demo: 1"}
            return HttpResult(403, json.dumps(err, ensure_ascii=False))
        data = json.loads(body) if body else None
        return self._handle(method, path, data)

    def posts(self) -> list[str]:
        """Пути всех POST-запросов по порядку."""
        return [p for m, p, _h, _b in self.requests if m == "POST"]

    # --- kubectl -----------------------------------------------------------

    def _job(self, a: list[str]) -> Completed:
        """Job bus-initializer: get, jsonpath Failed и kubectl wait."""
        st = self.st
        now = self.clock.monotonic()
        job_at = st.get("job_at", 0)
        exists = job_at is not None and now >= job_at
        not_found = 'Error from server (NotFound): "bus-initializer"\n'
        if a[0] == "wait":
            done_at = st.get("job_done_at", 0)
            if exists and done_at is not None and now >= done_at:
                return Completed(0, "job.batch/bus-initializer met\n", "")
            # wait без результата длится свой --timeout.
            for arg in a:
                if arg.startswith("--timeout="):
                    self.clock.sleep(float(arg.split("=", 1)[1].rstrip("s")))
            return Completed(1, "", "error: timed out waiting\n")
        if not exists:
            return Completed(1, "", not_found)
        if "jsonpath" in " ".join(a):
            return Completed(0, "True" if st.get("job_failed") else "", "")
        return Completed(0, "bus-initializer   0/1   5s\n", "")

    def _kubectl(self, a: list[str]) -> Completed:
        """Ответ фейкового kubectl на аргументы a (без ``-n rt-system``)."""
        st = self.st
        s = " ".join(a)
        for prefix, rc in st.get("fail", {}).items():
            if s.startswith(prefix):
                return Completed(rc, "", f"[stub kubectl] {s}: ошибка\n")
        if a[:1] == ["logs"]:
            if st.get("logs_fail"):
                err = 'error: deployments.apps "rt-launcher" not found\n'
                return Completed(1, "", err)
            out = "2026-12-19T16:00:00.000000000Z launcher: старт\n"
            if "--previous" in a and st.get("previous"):
                out += "2026-12-19T15:59:00.000000000Z launcher: упал\n"
                return Completed(0, out, "")
            if "--previous" in a:
                err = "previous terminated container not found\n"
                return Completed(1, out, err)
            out += "2026-12-19T16:00:01.000000000Z launcher: bootstrap done\n"
            return Completed(0, out, "")
        if s.startswith("get deploy redis-bus"):
            return Completed(0, str(st["redis_ready"] or ""), "")
        if s.startswith("get deploy -l rt-demo/role=worker --no-headers"):
            out = "".join(
                f"{w}   1/1   1   1   1m\n" for w in workers(st["deps"])
            )
            return Completed(0, out, "")
        if s.startswith("get pods -l app=rt-worker-001 -o jsonpath"):
            return Completed(
                0, f"rt-worker-001-g{st['gen']}|node-b|Running|\n", ""
            )
        if s.startswith("get pods -l rt-demo/role=worker -o jsonpath"):
            out = "".join(
                f"rt-worker-{k:03d}-x|node-{'ab'[k % 2]}|Running|\n"
                for k in range(1, st["deps"] + 1)
            )
            return Completed(0, out, "")
        if s in (
            "get pods -l app=rt-worker-001 -o wide",
            "get pods -l rt-demo/role=worker -o wide",
        ):
            # Сбой /api/status ровно на время снятия базы (шаг 3 / шаг 6;
            # на шаге 6 первый вызов статуса — alive_count — проходит).
            if st.get("baseline_fail"):
                st["status_skip"] = 0 if "rt-worker-001" in s else 1
                st["status_fail"] = 3
            return Completed(0, "[stub kubectl] " + s + "\n", "")
        if s.startswith("get pods --no-headers"):
            left = st.get("pods_left") or []
            n = left.pop(0) if left else 0  # teardown: сколько pod'ов
            return Completed(0, "rt-worker-001-x   1/1   Running\n" * n, "")
        if s.startswith(("get namespace", "get ns")):
            ok = st.get("namespace", True)
            phase = st.get("ns_phase", "Active") if "jsonpath" in s else ""
            return Completed(0 if ok else 1, phase if ok else "", "")
        if s.startswith("get pv rt-shared-pv"):
            pv = st.get("pv_phase")
            if pv is None:
                err = 'Error from server (NotFound): "rt-shared-pv"\n'
                return Completed(1, "", err)
            return Completed(0, pv, "")
        if s.startswith(("get job bus-initializer", "wait ")):
            return self._job(a)
        if a[:1] == ["apply"]:
            return Completed(0, "[stub kubectl] applied\n", "")
        if s.startswith("delete"):
            return Completed(0, "", "")
        return Completed(0, "[stub kubectl] " + s + "\n", "")

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """CommandRunner: kubectl; прочие команды — «не найдена» (127).

        capture=False — вывод пишется в self.stdout/self.stderr, как у
        процесса, унаследовавшего потоки.
        """
        argv = list(argv)
        self.commands.append(argv)
        self.stdins.append(stdin_text)
        if argv[:1] != ["kubectl"]:
            res = Completed(RC_NOT_FOUND, "", f"{argv[0]}: not found\n")
        else:
            a = argv[1:]
            if a[:2] == ["-n", NS]:
                a = a[2:]
            res = self._kubectl(a)
        if capture:
            return res
        self.stdout.write(res.out)
        self.stderr.write(res.err)
        return Completed(res.rc, "", "")

    def which(self, name: str) -> bool:
        """Команда есть, если она в self.tools."""
        return name in self.tools

    def kubectl_calls(self) -> list[str]:
        """Команды kubectl строками (без ``kubectl -n rt-system``)."""
        result = []
        for argv in self.commands:
            a = argv[1:]
            if a[:2] == ["-n", NS]:
                a = a[2:]
            result.append(" ".join(a))
        return result


class FakeTcp:
    """TcpConnector: ответ по порту (по умолчанию как фейковый nc)."""

    def __init__(
        self,
        replies: Mapping[int, str | None] | None = None,
        default: str | None = "RT-SYSTEM-OK stub\n",
    ) -> None:
        """Задаёт ответы по портам (None — не соединиться)."""
        self.replies = dict(replies or {})
        self.default = default
        self.calls: list[tuple[str, int, str, float]] = []

    def exchange(
        self, host: str, port: int, data: str, timeout: float
    ) -> str | None:
        """Записывает вызов и возвращает ответ для порта."""
        self.calls.append((host, port, data, timeout))
        return self.replies.get(port, self.default)


class _NoRunner:
    """CommandRunner, который падает при любом вызове."""

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Запуск команд без FakeCluster запрещён."""
        raise AssertionError(f"неожиданный запуск: {list(argv)}")

    def which(self, name: str) -> bool:
        """Поиск команд без FakeCluster запрещён."""
        raise AssertionError(f"неожиданный which: {name}")


class _NoTransport:
    """Transport, который падает при любом запросе."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """HTTP без FakeCluster запрещён."""
        raise AssertionError(f"неожиданный HTTP: {method} {url}")


def make_runtime(
    cluster: FakeCluster | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdin: str = "",
    is_tty: bool = False,
    stdin_is_tty: bool = False,
    clock: Clock | None = None,
    runner: CommandRunner | None = None,
    transport: Transport | None = None,
    tcp: TcpConnector | None = None,
    repo_root: Path | None = None,
) -> Runtime:
    """Runtime на StringIO и фейках, без доступа к внешнему миру.

    С cluster: runner и transport — он сам, часы — cluster.clock, вывод
    команд с capture=False — в stdout/stderr runtime'а. Без cluster
    runner и transport падают при вызове. utcnow — UTC0 плюс время часов.
    """
    if clock is None:
        clock = cluster.clock if cluster is not None else FakeClock()
    fixed_clock = clock
    rt = Runtime(
        env=dict(env or {}),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stdin=io.StringIO(stdin),
        clock=clock,
        utcnow=lambda: UTC0 + timedelta(seconds=fixed_clock.monotonic()),
        runner=runner or cluster or _NoRunner(),
        transport=transport or cluster or _NoTransport(),
        tcp=tcp or FakeTcp(),
        repo_root=repo_root or Path("/nonexistent-repo"),
        is_tty=is_tty,
        stdin_is_tty=stdin_is_tty,
    )
    if cluster is not None:
        cluster.stdout = rt.stdout
        cluster.stderr = rt.stderr
    return rt
