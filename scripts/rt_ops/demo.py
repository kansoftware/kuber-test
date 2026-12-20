"""Подкоманда demo — перенос scripts/demo.sh.

Пошаговый сценарий: preflight (готовность, при необходимости bootstrap),
затем шаги 1–9 с проверками ✓/✗. ✗ не прерывают сценарий; в конце —
итог «Проверок: N, ошибок: M» и код 1, если были ✗. Тексты совпадают с
bash-версией; меняются только псевдокоманды в строках ``$ …``:

* ``$ status_summary`` → ``$ GET /api/status (сводка)``;
* ``$ events_since …`` → ``$ события шины после seq N: <типы> <worker>``;
* ``$ echo | nc -w 3 IP P`` → ``$ tcp IP:P (аналог: echo | nc -w 3 IP P)``.

Bash-протоколы и их замена: ``ready_state`` (строки и код) —
:func:`~rt_ops.status.ready_problems`; база «epoch:seq» с сентинелом
«-» — :class:`~rt_ops.events.Baseline` или ``None``; EV_PY —
:mod:`rt_ops.events`; ``post`` с ``-w '%{http_code}'`` —
:class:`~rt_ops.launcher_api.LauncherClient`; ``nc`` —
:class:`~rt_ops.runtime.TcpConnector`; шаг 9 вызывает teardown в том
же процессе (код — как у ``scripts/teardown.sh``).
"""

import json
from collections.abc import Sequence
from typing import Any

from rt_ops import clusterenv, events, status, teardown
from rt_ops.console import BOLD, YELLOW, Checks, Console
from rt_ops.constants import NS
from rt_ops.errors import OpsError
from rt_ops.events import Baseline
from rt_ops.handler import help_only, run_guarded
from rt_ops.kubectl import Kubectl
from rt_ops.launcher_api import LauncherClient, succeeded
from rt_ops.runtime import Runtime
from rt_ops.settings import env_seconds

HELP = """\
Пошаговый сценарий демонстрации rt-demo (после scripts/deploy.sh).

  scripts/demo.sh             — интерактивно, после каждого шага ждёт Enter
  DEMO_AUTO=1 scripts/demo.sh — без пауз, bootstrap и teardown без подтверждения

Preflight: фаза bootstrap done, redis-bus Ready, шина ok, worker Deployment'ов =
total_workers, живых по heartbeat >= total_workers. Если не хватает только живых
(Deployment'ы созданы, pod'ы ещё стартуют или медленно стартуют — обычно сразу
после deploy.sh), ждём heartbeat до READY_TIMEOUT секунд без bootstrap; не
дождались — выход 1 (смотрите kubectl get pods / describe), bootstrap не
запускается. Bootstrap предлагается (при DEMO_AUTO=1 — запускается) только если
не выполнено структурное условие (фаза не done, redis-bus нет или не Ready, шина
недоступна, Deployment'ов не total_workers); невыполненные условия печатаются.
Затем ждём готовности до READY_TIMEOUT секунд. Не дождались или отказ — выход 1.

Шаги: 1 статус → 2 TCP 10001..10003 → 3 удаление pod'а и его пересоздание →
4–5 масштабирование 30→10→20 (от фактического числа) → 6–7 broadcast ping/touch →
8 ls /shared из pod'ов на двух разных узлах → 9 teardown.

Проверки (✓/✗): шаг 3 — события stopping и started от rt-worker-001 (started — от
pod'а, отличного от удалённого); шаги 4–5 — число worker Deployment'ов = цели;
шаги 6–7 — перед broadcast живых по heartbeat >= цели масштабирования (ждём до
ALIVE_WAIT секунд), затем все worker'ы, живые на момент команды (снимок имён
workers_alive), ответили pong (шаг 6) / touched (шаг 7); не ответившие
перечисляются (✗), лишние ответившие (например, завершающийся pod, чей heartbeat
ещё не истёк) — только примечание; каждый POST — успешный HTTP-ответ.
Критерий «живых достаточно» везде один: живых по heartbeat >= цели.
Новыми считаются только события с seq больше events_seq, запомненного перед
командой вместе с events_epoch (старые события из буфера launcher'а не
засчитываются; сменился events_epoch — launcher перезапущен, новыми считаются все
события буфера). При ✗ сценарий не обрывается; в конце — «Проверок: N,
ошибок: M», exit code 1, если были ✗. Время событий выводится в UTC.

Адреса берутся из cluster.env (путь: ${RT_CONFIG:-<repo>/cluster.env});
переменная окружения имеет приоритет над файлом.
Встроенных значений по умолчанию для адресов нет: если значение не задано,
скрипт завершается с ошибкой до обращения к кластеру.

Переменные:
  LAUNCHER_HOST — узел с NodePort launcher'а 10080 (по умолчанию CONTROL_IP из cluster.env)
  NODE_IP       — узел для TCP на NodePort 10001..10003 (по умолчанию WORKER1_IP из cluster.env)
  DEMO_AUTO     — 1 = без пауз и подтверждений
  DEMO_TEARDOWN — 0 = не удалять демо в конце (по умолчанию 1: удалить; без
                  DEMO_AUTO=1 — после подтверждения)
  READY_TIMEOUT — ожидание готовности в preflight (heartbeat без bootstrap или
                  после bootstrap), в секундах (по умолчанию 300)
  ALIVE_WAIT    — ожидание heartbeat от worker'ов после масштабирования и перед
                  broadcast на шагах 6–7, в секундах (по умолчанию 60)
  EVENT_WAIT    — ожидание stopping/started на шаге 3, в секундах (по умолчанию 30)
  REPLY_WAIT    — ожидание pong/touched на шагах 6–7, в секундах (по умолчанию 10)
"""  # noqa: E501  # шапка demo.sh

CONFIG_KEYS = ("LAUNCHER_HOST", "NODE_IP")
TIMEOUTS = {
    "READY_TIMEOUT": 300,
    "ALIVE_WAIT": 60,
    "EVENT_WAIT": 30,
    "REPLY_WAIT": 10,
}
YES = ("y", "Y", "yes", "д", "Д", "да")
WORKER_ROLE = "rt-demo/role=worker"  # селектор, как в demo.sh
POD_001 = "app=rt-worker-001"
WORKER_001 = "rt-worker-001"
TCP_PORTS = (10001, 10002, 10003)
TCP_TIMEOUT = 3
NEW_POD_TIMEOUT = 60
SCALE_TIMEOUT = 120
SCALE_TARGET = 20
READY_POLL = 5
NEW_POD_POLL = 3
COUNT_POLL = 2
REPLY_POLL = 1
SHARED_LS = (
    "hostname; ls /shared/workers | sort | md5sum; "
    "ls /shared/workers | head -n 12"
)


class _Demo:
    """Состояние одного прогона demo (аналог глобалов demo.sh)."""

    def __init__(
        self, rt: Runtime, host: str, node_ip: str, timeouts: dict[str, int]
    ) -> None:
        """Консоль, проверки, kubectl, клиент launcher'а и настройки."""
        self.rt = rt
        self.con = Console(rt)
        self.checks = Checks(self.con)
        self.k = Kubectl(rt, NS, self.con)
        self.client = LauncherClient.for_host(host, rt.transport)
        self.api = self.client.base
        self.node_ip = node_ip
        self.t = timeouts
        self.auto = rt.env.get("DEMO_AUTO", "") == "1"
        self.teardown = (rt.env.get("DEMO_TEARDOWN") or "1") != "0"
        self.clock = rt.clock

    # --- вывод и команды ---------------------------------------------------

    def pause(self) -> None:
        """Ждёт Enter (без DEMO_AUTO=1); EOF не прерывает сценарий."""
        if not self.auto:
            self.con.ask("--- Enter — следующий шаг (Ctrl+C — выход) ---")

    def failed(self, rc: int) -> None:
        """``(команда завершилась с кодом N)`` (как run в demo.sh)."""
        self.con.print(f"(команда завершилась с кодом {rc})", YELLOW)

    def write(self, text: str, err: bool = False) -> None:
        """Пишет text как есть в stdout (или stderr)."""
        stream = self.rt.stderr if err else self.rt.stdout
        stream.write(text)
        stream.flush()

    def status_summary(self) -> None:
        """``run "status_summary"``: сводка /api/status; нет — код 1."""
        self.con.cmd("GET /api/status (сводка)")
        st = self.client.status()
        if st is None:
            self.failed(1)
            return
        for line in status.summary_lines(st):
            self.con.print(line)

    def events_since(
        self,
        base: Baseline | None,
        types: Sequence[str],
        worker: str,
        limit: int,
    ) -> None:
        """``run "events_since …"``: новые события шины (время UTC)."""
        title = f"события шины после seq {events.seq_text(base)}: "
        title += " ".join(x for x in (",".join(types), worker) if x)
        self.con.cmd(title)
        st = self.client.status() if base is not None else None
        rendered = events.render(st, base, types, worker, limit)
        for line in rendered.err:
            self.con.eprint(line)
        for line in rendered.out:
            self.con.print(line)

    def post(self, path: str, body: Any = None) -> bool:  # noqa: ANN401
        """post: тело ответа; False — нет ответа или HTTP не 2xx."""
        res = self.client.post(path, body)
        if res.status is None:
            self.con.print("(нет ответа от launcher'а)")
            return False
        self.con.print(res.body)
        if succeeded(res):
            return True
        self.con.print(f"(HTTP {res.status})", YELLOW)
        return False

    def post_ok(self, path: str, body: Any = None) -> bool:  # noqa: ANN401
        """post_ok: показ команды, post и проверка ✓/✗."""
        shown = "" if body is None else json.dumps(body, ensure_ascii=False)
        self.con.cmd(f"post {path} {shown}")
        ok = self.post(path, body)
        self.checks.check(f"POST {path} выполнен", ok)
        return ok

    # --- состояние кластера ------------------------------------------------

    def problems(self) -> list[status.Problem]:
        """ready_state: невыполненные условия готовности."""
        rr = self.k.ready_replicas("redis-bus")
        return status.ready_problems(self.client.status(), rr)

    def wait_ready(self, timeout: int) -> list[status.Problem]:
        """wait_ready: ждёт готовности; не дождались — последние условия."""
        deadline = self.clock.monotonic() + timeout
        prev: str | None = None
        while True:
            bad = self.problems()
            if not bad:
                return bad
            text = "; ".join(p.text for p in bad)
            if text != prev:
                self.con.print(f"  не готово: {text}")
            prev = text
            if self.clock.monotonic() >= deadline:
                return bad
            self.clock.sleep(READY_POLL)

    def alive_count(self) -> int:
        """Число живых по heartbeat (статус недоступен — 0)."""
        return len(status.alive_names(self.client.status()))

    def wait_alive(self, n: int, timeout: int) -> int:
        """wait_alive: ждёт живых >= n до timeout с; последнее значение."""
        deadline = self.clock.monotonic() + timeout
        prev: int | None = None
        while True:
            alive = self.alive_count()
            if alive != prev:
                self.con.print(f"  живых по heartbeat: {alive} (нужно >= {n})")
            prev = alive
            if alive >= n:
                return alive
            if self.clock.monotonic() >= deadline:
                self.con.note(f"живых {alive} (нужно >= {n}) за {timeout} с")
                return alive
            self.clock.sleep(COUNT_POLL)

    def worker_count(self) -> int:
        """worker_deploy_count: Deployment'ы worker'ов (ошибка — 0)."""
        return self.k.count("deploy", WORKER_ROLE)

    def baseline(self, where: str) -> Baseline | None:
        """seq_now и baseline_ok: база событий; нет — ✗ с пояснением."""
        base = events.take_baseline(self.client, self.clock)
        if base is None:
            self.con.note(
                "статус launcher'а недоступен — базовый events_seq не"
                " получен, новые события не засчитываются"
            )
            self.checks.check(f"базовый events_seq получен ({where})", False)
        return base

    def count_since(
        self, base: Baseline, types: Sequence[str], skip_pod: str = ""
    ) -> int:
        """count_since: число разных worker'ов с новыми событиями."""
        new = events.select_new(
            self.client.status(), base, types, WORKER_001, skip_pod
        )
        return events.count_workers(new)

    # --- сценарий ----------------------------------------------------------

    def intro(self) -> None:
        """Шапка: дашборд, обход блокировки порта, время UTC."""
        con = self.con
        con.print(
            f"{con.paint(BOLD, 'Демонстрация rt-demo')}. Дашборд:"
            f" {self.api}/ (откройте в браузере параллельно)"
        )
        con.note(
            "Chrome/Edge/Firefox блокируют порт 10080 (ERR_UNSAFE_PORT);"
            " curl и этот сценарий работают напрямую."
        )
        con.note(
            f"Для браузера: kubectl -n {NS} port-forward --address 0.0.0.0"
            " svc/rt-launcher 8080:8080"
        )
        con.note(
            "  и открыть http://<адрес этой машины>:8080/; или Chrome"
            " --explicitly-allowed-ports=10080;"
        )
        con.note(
            "  или Firefox about:config:"
            " network.security.ports.banned.override = 10080 (подробнее"
            " в README)"
        )
        now = self.rt.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        con.note(f"Время в выводе — UTC; сейчас {now} UTC")

    def preflight(self) -> None:
        """Проверка готовности; не готово — bootstrap или выход 1."""
        con = self.con
        timeout = self.t["READY_TIMEOUT"]
        con.print()
        con.print(
            "========== Проверка готовности (preflight) ==========", BOLD
        )
        bad = self.problems()
        if bad and status.only_alive_missing(bad):
            # Только alive < total: Deployment'ы есть, pod'ы ещё стартуют
            # (deploy возвращается, как только созданы Deployment'ы) или
            # стартуют медленно — bootstrap не нужен и не поможет.
            con.note(
                "bootstrap done, шина ok, Deployment'ы созданы;"
                f" {bad[0].text} — pod'ы стартуют"
            )
            con.note(
                f"ждём heartbeat от всех worker'ов (до {timeout} с),"
                " bootstrap не нужен"
            )
            bad = self.wait_ready(timeout)
            if bad:
                bad = self.problems()
            if bad and status.only_alive_missing(bad):
                con.note(f"не готово: {bad[0].text}")
                self.status_summary()
                raise OpsError(
                    "Deployment'ы есть, pod'ы не прислали heartbeat за"
                    f" {timeout} с — смотрите kubectl -n {NS} get pods /"
                    " describe pod; bootstrap не запускается"
                )
        if not bad:
            con.note(
                "preflight OK: bootstrap done, redis-bus Ready, шина ok,"
                " все worker'ы живы"
            )
        else:
            self.bootstrap(bad, timeout)
        self.pause()

    def bootstrap(self, bad: list[status.Problem], timeout: int) -> None:
        """Демо не готово: условия, bootstrap (если нужен) и ожидание."""
        con = self.con
        con.note("демо не готово, не выполнены условия:")
        for p in bad:
            con.print(f"  - {p.text}")
        self.status_summary()
        if bad[0].kind == "running":
            con.note("bootstrap уже идёт — ждём его завершения")
        else:
            con.note("поэтому предлагается bootstrap (условия выше)")
            if self.auto:
                answer: str | None = "y"
                con.note("DEMO_AUTO=1: запускаем bootstrap без подтверждения")
            else:
                answer = con.ask(
                    "Запустить bootstrap (POST /api/bootstrap)? [y/N] "
                )
            if answer not in YES:
                raise OpsError("демо не готово, bootstrap не запущен")
            con.cmd("post /api/bootstrap")
            # 409 «bootstrap уже выполняется» — тоже годится: просто ждём.
            if not self.post("/api/bootstrap"):
                con.note(
                    "bootstrap не запущен (см. ответ выше) — всё равно ждём"
                    " готовности"
                )
        con.note(f"ждём готовности (до {timeout} с)")
        if self.wait_ready(timeout):
            self.status_summary()
            raise OpsError(f"демо не готово за {timeout} с")
        con.note("готово")

    def step_status(self) -> None:
        """Шаг 1: pod'ы и сводка launcher'а."""
        con, k = self.con, self.k
        con.step(f"Состояние: pod'ы в namespace {NS} и сводка от launcher'а")
        con.note(
            "launcher создал redis-bus, Job bus-initializer (Completed) и"
            " worker'ы rt-worker-NNN"
        )
        k.show("get", "pods", "-o", "wide")
        k.show("get", "deploy,svc,job")
        self.status_summary()
        k.show(
            "exec",
            "deploy/redis-bus",
            "--",
            "redis-cli",
            "SCARD",
            "rt:workers",
        )
        self.pause()

    def step_tcp(self) -> None:
        """Шаг 2: TCP к worker'ам через NodePort 10001..10003."""
        con, ip = self.con, self.node_ip
        con.step(
            f"Подключение к worker'ам через NodePort 10001..10003 (узел {ip})"
        )
        con.note(
            "Первые 3 worker'а слушают TCP и опубликованы как NodePort; ответ"
            " приходит с любого узла"
        )
        for port in TCP_PORTS:
            con.cmd(f"tcp {ip}:{port} (аналог: echo | nc -w 3 {ip} {port})")
            reply = self.rt.tcp.exchange(ip, port, "\n", TCP_TIMEOUT)
            if reply is None:
                self.failed(1)
            else:
                self.write(reply)
        self.pause()

    def step_delete_pod(self) -> None:
        """Шаг 3: удаление pod'а rt-worker-001 и события stopping/started."""
        con, k, clock = self.con, self.k, self.clock
        con.step("Самовосстановление: удаляем pod worker'а rt-worker-001")
        old_pod = next(
            (p.name for p in k.live_pods(POD_001) if p.phase == "Running"), ""
        )
        n_stop = n_start = 0
        if not old_pod:
            con.note("Running pod rt-worker-001 не найден")
            self.checks.check("Running pod rt-worker-001 найден", False)
            self.pause()
            return
        k.show("get", "pods", "-l", POD_001, "-o", "wide")
        base = self.baseline("шаг 3")
        if self.post_ok(f"/api/pods/{old_pod}/delete"):
            con.note(
                "Deployment создаёт новый pod; ждём, пока он станет Running"
                f" (до {NEW_POD_TIMEOUT} с)"
            )
            deadline = clock.monotonic() + NEW_POD_TIMEOUT
            new_running = ""
            while True:
                res = k.capture(
                    "get", "pods", "-l", POD_001, "-o", "wide", "--no-headers"
                )
                for line in res.out.splitlines():
                    con.print(f"  {line}")
                new_running = next(
                    (
                        p.name
                        for p in k.live_pods(POD_001)
                        if p.name != old_pod and p.phase == "Running"
                    ),
                    "",
                )
                if new_running:
                    break
                if clock.monotonic() >= deadline:
                    con.note("новый pod ещё не Running")
                    break
                con.print("  ---")
                clock.sleep(NEW_POD_POLL)
            if new_running:
                con.note(f"старый pod: {old_pod}, новый pod: {new_running}")
            wait = self.t["EVENT_WAIT"]
            con.note(
                "ждём события шины по rt-worker-001 после seq"
                f" {events.seq_text(base)}: stopping (старый pod) и started"
                f" (новый), до {wait} с"
            )
            deadline = clock.monotonic() + wait
            # базы нет — события всё равно не засчитаются, ждать незачем
            while base is not None:
                n_stop = self.count_since(base, ["stopping"])
                # started — только от нового pod'а (не от удалённого)
                n_start = self.count_since(base, ["started"], old_pod)
                if n_stop >= 1 and n_start >= 1:
                    break
                if clock.monotonic() >= deadline:
                    break
                clock.sleep(COUNT_POLL)
            self.events_since(base, ["stopping", "started"], WORKER_001, 6)
        self.checks.check(
            "событие stopping от rt-worker-001 (старый pod)", n_stop >= 1
        )
        self.checks.check(
            "событие started от rt-worker-001 (новый pod)", n_start >= 1
        )
        self.pause()

    def scale_to(self, n: int) -> None:
        """scale_to: POST /api/workers, ожидание n Deployment'ов и живых."""
        con, clock = self.con, self.clock
        if self.post_ok("/api/workers", {"count": n}):
            deadline = clock.monotonic() + SCALE_TIMEOUT
            prev: int | None = None
            while True:
                cnt = self.worker_count()
                if cnt != prev:
                    con.print(f"  worker Deployment'ов: {cnt} (цель {n})")
                prev = cnt
                if cnt == n:
                    break
                if clock.monotonic() >= deadline:
                    con.note(f"цель не достигнута за {SCALE_TIMEOUT} с")
                    break
                clock.sleep(COUNT_POLL)
            wait = self.t["ALIVE_WAIT"]
            con.note(
                f"ждём, пока живых по heartbeat станет >= {n} (до {wait} с)"
            )
            self.wait_alive(n, wait)
        cnt = self.worker_count()
        self.checks.check(f"worker Deployment'ов: {cnt} (цель {n})", cnt == n)

    def step_scale(self) -> None:
        """Шаги 4–5: масштабирование до 10, затем до SCALE_TARGET."""
        con, k = self.con, self.k
        con.step(f"Масштабирование: {self.worker_count()} → 10 worker'ов")
        con.note("launcher удаляет лишние Deployment'ы и Service'ы с конца")
        self.scale_to(10)
        k.show("get", "deploy", "-l", WORKER_ROLE)
        self.pause()

        con.step(
            f"Масштабирование: {self.worker_count()} → {SCALE_TARGET}"
            " worker'ов"
        )
        con.note("launcher создаёт недостающие Deployment'ы пачками")
        self.scale_to(SCALE_TARGET)
        k.show("get", "deploy", "-l", WORKER_ROLE)
        k.show("get", "pods", "-l", WORKER_ROLE, "-o", "wide")
        self.pause()

    def broadcast_check(self, cmd: str, reply: str) -> None:
        """broadcast_check: ответили все worker'ы, живые на момент команды."""
        con, clock = self.con, self.clock
        wait = self.t["ALIVE_WAIT"]
        con.note(
            f"ждём, пока живых по heartbeat станет >= {SCALE_TARGET}"
            f" (до {wait} с)"
        )
        alive_now = self.wait_alive(SCALE_TARGET, wait)
        self.checks.check(
            f"перед {cmd} живых по heartbeat: {alive_now}"
            f" (нужно >= {SCALE_TARGET})",
            alive_now >= SCALE_TARGET,
        )
        base = self.baseline(cmd)
        snap = status.alive_names(self.client.status())
        alive = len(snap)
        missing = snap
        reply_wait = self.t["REPLY_WAIT"]
        con.note(
            f"живых worker'ов по heartbeat на момент команды: {alive}; ждём"
            f" {reply} от каждого (до {reply_wait} с, события после seq"
            f" {events.seq_text(base)})"
        )
        if self.post_ok("/api/bus/broadcast", {"cmd": cmd}):
            deadline = clock.monotonic() + reply_wait
            while True:
                got = events.worker_names(
                    events.select_new(self.client.status(), base, [reply])
                )
                missing = sorted(set(snap) - set(got))
                if not missing:
                    break
                # базы нет — ответы всё равно не засчитаются, ждать незачем
                if base is None:
                    break
                if clock.monotonic() >= deadline:
                    break
                clock.sleep(REPLY_POLL)
            extra = sorted(set(got) - set(snap))
            self.events_since(base, [reply], "", events.DEFAULT_LIMIT)
            if extra:
                con.note(
                    "ответили также не бывшие живыми на момент команды"
                    f" (не ошибка): {' '.join(extra)}"
                )
        nmiss = len(missing)
        if nmiss:
            con.note(f"не ответили {reply} ({nmiss}): {' '.join(missing)}")
        self.checks.check(
            f"{reply}: ответили {alive - nmiss} из {alive} живых на момент"
            " команды",
            alive > 0 and nmiss == 0,
        )

    def step_broadcast(self) -> None:
        """Шаги 6–7: broadcast ping и touch."""
        con = self.con
        con.step("Шина Redis: broadcast ping — каждый worker отвечает pong")
        self.broadcast_check("ping", "pong")
        self.pause()

        con.step(
            "Шина Redis: broadcast touch — каждый worker создаёт файл в"
            " общей папке"
        )
        self.broadcast_check("touch", "touched")
        con.note("время файлов в pod'е — UTC")
        self.k.show(
            "exec",
            "deploy/rt-launcher",
            "--",
            "sh",
            "-c",
            "ls -l /shared/workers/*.touch",
        )
        self.pause()

    def step_shared(self) -> None:
        """Шаг 8: общая папка из pod'ов на двух разных узлах."""
        con, k = self.con, self.k
        con.step(
            "Общая папка (NFS, ReadWriteMany): ls /shared/workers из pod'ов"
            " на двух разных узлах"
        )
        pod_a = pod_b = None
        for p in k.live_pods(WORKER_ROLE):
            if p.phase != "Running":
                continue
            if pod_a is None:
                pod_a = p
            elif p.node != pod_a.node:
                pod_b = p
                break
        if pod_a is None or pod_b is None:
            con.note(
                "не нашлось Running worker'ов на двух разных узлах — шаг"
                " пропущен"
            )
        else:
            con.note(f"pod A: {pod_a.name} на узле {pod_a.node}")
            k.show("exec", pod_a.name, "--", "sh", "-c", SHARED_LS)
            con.note(f"pod B: {pod_b.name} на узле {pod_b.node}")
            k.show("exec", pod_b.name, "--", "sh", "-c", SHARED_LS)
            con.note(
                "Одинаковая контрольная сумма списка файлов — оба pod'а видят"
                " одну и ту же папку"
            )
            note = f"привет от {pod_a.name} ({pod_a.node})"
            k.show(
                "exec",
                pod_a.name,
                "--",
                "sh",
                "-c",
                f'echo "{note}" > /shared/demo-note.txt',
            )
            k.show("exec", pod_b.name, "--", "cat", "/shared/demo-note.txt")
        self.pause()

    def step_teardown(self) -> int:
        """Шаг 9: teardown (с подтверждением без DEMO_AUTO=1) и итог."""
        con = self.con
        con.step("Удаление демо (scripts/teardown.sh)")
        if not self.teardown:
            con.note(
                "DEMO_TEARDOWN=0: teardown пропущен. Удалить позже:"
                " scripts/teardown.sh"
            )
            return self.checks.finish()
        if not self.auto:
            answer = con.ask("Удалить всё демо из кластера? [y/N] ")
            if answer not in YES:
                con.note(
                    "teardown пропущен. Удалить позже: scripts/teardown.sh"
                )
                return self.checks.finish()
        con.cmd(f"{self.rt.repo_root}/scripts/teardown.sh")
        td_rc = run_guarded(teardown.run, [], self.rt)
        self.checks.check(f"teardown.sh выполнен (код {td_rc})", td_rc == 0)
        self.k.show("get", "ns", NS, namespaced=False)
        con.note("Демонстрация завершена")
        return self.checks.finish()


def run(args: Sequence[str], rt: Runtime) -> int:
    """Подкоманда demo: пошаговая демонстрация с проверками."""
    if help_only(args):
        rt.stdout.write(HELP)
        rt.stdout.flush()
        return 0
    # Адреса из cluster.env (env имеет приоритет) — до любого обращения к
    # launcher'у.
    cfg = clusterenv.load(rt.env, clusterenv.config_path(rt.env, rt.repo_root))
    clusterenv.require(cfg, CONFIG_KEYS)
    clusterenv.validate(cfg, CONFIG_KEYS)
    timeouts = {
        name: env_seconds(rt.env, name, default)
        for name, default in TIMEOUTS.items()
    }
    if not rt.runner.which("kubectl"):
        raise OpsError("kubectl не найден")
    d = _Demo(rt, cfg.get("LAUNCHER_HOST"), cfg.get("NODE_IP"), timeouts)
    if not d.client.healthz():
        raise OpsError(
            f"launcher недоступен по {d.api} — сначала scripts/deploy.sh"
        )
    d.intro()
    d.preflight()
    d.step_status()
    d.step_tcp()
    d.step_delete_pod()
    d.step_scale()
    d.step_broadcast()
    d.step_shared()
    return d.step_teardown()
