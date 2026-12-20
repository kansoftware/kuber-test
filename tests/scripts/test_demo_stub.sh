#!/usr/bin/env bash
# Stub-прогон scripts/demo.sh и scripts/teardown.sh без кластера.
#
#   tests/scripts/test_demo_stub.sh        — все сценарии; exit 0, если все прошли
#   STUB_VERBOSE=1 tests/scripts/test_demo_stub.sh — плюс полный вывод каждого прогона
#
# На PATH кладутся фейковые curl, kubectl и nc. Фейковый curl (python3) отвечает
# как launcher по состоянию из $STATE (JSON): /healthz, GET /api/status
# (bootstrap, bus, worker_deployments, workers_alive, events с seq, events_seq,
# events_epoch),
# POST /api/bootstrap, /api/workers, /api/pods/<pod>/delete, /api/bus/broadcast,
# /api/teardown. Фейковый kubectl читает то же состояние (redis-bus readyReplicas,
# worker Deployment'ы, pod'ы rt-worker-001 и worker'ов на двух узлах, logs).
#
# Сценарии (из плана, задача 4–5):
#   а  всё готово — все ✓, exit 0 (с teardown: лог launcher'а сохранён)
#   б  шина down (фаза torn-down) — preflight предлагает bootstrap; при DEMO_AUTO=1
#      bootstrap запускается, демо доходит до конца, exit 0
#   б2 шина down, ответ «N» на вопрос о bootstrap — exit 1
#   б3 шина down, bootstrap не помогает — exit 1 по таймауту готовности
#   в  broadcast → 503 — ✗, exit 1
#   г  в буфере launcher'а старые stopping/started/pong/touched, новых нет —
#      старые не засчитываются: ✗, exit 1
#   д  launcher перезапущен между запоминанием seq и ответами (events_seq меньше
#      запомненного, epoch сменился) — новые события засчитываются, exit 0
#   д2 launcher перезапущен, сменился events_epoch, но новый launcher уже набрал
#      seq >= запомненного — все новые события засчитываются, exit 0
#   е  /api/status падает в момент снятия базового seq (шаг 3 и ping), в буфере
#      старые события — ✗ «базовый events_seq получен», старые не засчитаны, exit 1
#   ж  сразу после deploy.sh живых < total, через 2 опроса — все: preflight ждёт
#      heartbeat (READY_TIMEOUT), bootstrap не запускается, exit 0
#   ж2 pod'ы медленные: живых < total дольше READY_TIMEOUT — bootstrap не
#      запускается, exit 1 с подсказкой kubectl get pods / describe
#   з  после масштабирования живых 19 из 20 — ✗ перед broadcast, exit 1
#   и  started только от удалённого pod'а — ✗ started, exit 1
#   к  ответил лишний worker (не живой на момент команды) — ✓ с примечанием, exit 0
#   л  живой на момент команды worker не ответил — ✗ с его именем, exit 1
#   м  шина пропала после preflight: уменьшение 30 → 10 проходит, увеличение
#      10 → 20 — 409, ✗ POST, exit 1
#   cluster.env: адреса — из фиктивного $WORK/cluster.env (RT_CONFIG); без конфига
#      demo.sh и teardown.sh — exit 1 с подсказкой cp, teardown.sh --help — exit 0
#   teardown: логи сохраняются в LOG_DIR; kubectl logs падает — предупреждение,
#      teardown продолжается, exit 0
# Условия expect вычисляются через eval позже, поэтому в одинарных кавычках.
# shellcheck disable=SC2016,SC2034  # переменные используются в eval-условиях expect
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# config.sh отклоняет cluster.env, доступный на запись группе/остальным.
umask 022
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
BIN="$WORK/bin"
mkdir -p "$BIN"
export STATE="$WORK/state.json"

# Фиктивный cluster.env: локальный cluster.env разработчика и его окружение на тест
# не влияют (значения стенда из окружения сбрасываются, конфиг — только из $WORK).
unset CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST WORKER2_IP \
      SSH_USER NFS_PATH NFS_NET NFS_SERVER LAUNCHER_HOST NODE_IP NODES
cat >"$WORK/cluster.env" <<'EOF'
CONTROL_HOST=stub-cp
CONTROL_IP=203.0.113.10
WORKER1_HOST=stub-w1
WORKER1_IP=203.0.113.21
WORKER2_HOST=stub-w2
WORKER2_IP=203.0.113.22
SSH_USER=stub
NFS_PATH=/srv/rt-shared
NFS_NET=203.0.113.0/24
EOF
export RT_CONFIG="$WORK/cluster.env"

# --- фейковый curl (launcher) ---------------------------------------------------------
cat >"$BIN/curl" <<'PYEOF'
#!/usr/bin/env python3
import json, os, sys, time

args = sys.argv[1:]
method, data, wfmt, ofile, url, fail = "GET", None, None, None, None, False
i = 0
while i < len(args):
    a = args[i]
    if a in ("-X", "-H", "-d", "-w", "-o", "--max-time"):
        v = args[i + 1]
        i += 2
        if a == "-X":
            method = v
        elif a == "-d":
            data = v
        elif a == "-w":
            wfmt = v
        elif a == "-o":
            ofile = v
        continue
    if a.startswith("-") and not a.startswith("--"):
        fail = fail or "f" in a
    elif not a.startswith("-"):
        url = a
    i += 1

path = url.split(":10080", 1)[1] if url and ":10080" in url else "/"
st = json.load(open(os.environ["STATE"]))


def add_event(type_, worker, pod="", node="node-a"):
    st["seq"] += 1
    st["events"].append({"type": type_, "worker": worker, "pod": pod,
                         "node": node, "ts": time.time(), "seq": st["seq"]})
    st["events"] = st["events"][-50:]


def workers(n):
    return ["rt-worker-%03d" % k for k in range(1, n + 1)]


def ready():
    st.update(phase="done", running=False, bus="ok", redis_ready=1,
              deps=st["total"], alive=st["total"], alive_lag=0)


code, body = 200, {}
if path == "/healthz":
    body = {"ok": True}
elif path == "/api/status" and st.get("status_skip", 0) == 0 and st.get("status_fail", 0) > 0:
    st["status_fail"] -= 1  # имитация сбоя /api/status
    json.dump(st, open(os.environ["STATE"], "w"))
    sys.stderr.write("curl: (28) Operation timed out\n")
    sys.exit(28)
elif path == "/api/status":
    if st.get("status_skip", 0) > 0:
        st["status_skip"] -= 1
    alive_n = st["alive"]
    if st.get("alive_lag", 0) > 0:  # pod'ы стартуют: ещё alive_lag ответов alive_low
        st["alive_lag"] -= 1
        alive_n = st.get("alive_low", 0)
    evs = list(reversed(st["events"]))
    body = {
        "namespace": "rt-system", "total_workers": st["total"],
        "bootstrap": {"phase": st["phase"], "running": st["running"]},
        "pods": [], "worker_deployments": workers(st["deps"]),
        "k8s_error": None, "bus": st["bus"],
        "workers_alive": workers(alive_n) if st["bus"] == "ok" else [],
        "events": evs, "events_seq": evs[0]["seq"] if evs else 0,
        "events_epoch": st.get("epoch", "e1"),
        "shared": {"dir": "/shared", "files": [], "available": True},
    }
elif method == "POST" and path == "/api/bootstrap":
    st["bootstrap_calls"] = st.get("bootstrap_calls", 0) + 1
    if st.get("bootstrap_works", True):
        ready()
    code, body = 202, {"started": True}
elif method == "POST" and path == "/api/workers":
    n = json.loads(data)["count"]
    if not st["redis_ready"] and n > st["deps"]:  # как launcher: 409, только если создавать
        code, body = 409, {"error": "шина не развёрнута, выполните POST /api/bootstrap"}
    else:
        st["deps"] = n
        st["alive"] = min(n, st.get("alive_cap", n))  # alive_cap: часть pod'ов не стартует
        body = {"count": n}
elif method == "POST" and path.startswith("/api/pods/"):
    old = "rt-worker-001-g%d" % st["gen"]
    st["gen"] += 1
    if st.get("pod_events", True):
        add_event("stopping", "rt-worker-001", old)
        # started_from_old: started только от удалённого pod'а (нового started нет)
        new = old if st.get("started_from_old") else "rt-worker-001-g%d" % st["gen"]
        add_event("started", "rt-worker-001", new, "node-b")
    if st.get("bus_gone_after_delete"):  # Deployment redis-bus удалён после шага 3
        st["redis_ready"] = 0
    body = {"deleted": old}
elif method == "POST" and path == "/api/bus/broadcast":
    cmd = json.loads(data)["cmd"]
    if st.get("broadcast_code", 200) != 200:
        code = st["broadcast_code"]
        body = {"error": "шина недоступна: down. Если шина не развёрнута, выполните POST /api/bootstrap"}
    else:
        if st.get("restart_on_broadcast"):  # один перезапуск launcher'а
            st["seq"], st["events"], st["restart_on_broadcast"] = 0, [], False
            st["epoch"] = "e2"
        if st.get("restart_keep_seq"):  # перезапуск; новый launcher уже набрал seq
            st["seq"] = max(0, st["seq"] - 5)
            st["events"], st["restart_keep_seq"], st["epoch"] = [], False, "e3"
        if st.get("replies", True):
            for w in workers(st["alive"]) + st.get("extra_reply", []):
                if w not in st.get("no_reply", []):
                    add_event("pong" if cmd == "ping" else "touched", w)
        body = {"cmd": cmd, "receivers": st["alive"]}
elif method == "POST" and path == "/api/teardown":
    body = {"deleted": {}}
else:
    code, body = 404, {"error": "not found"}

json.dump(st, open(os.environ["STATE"], "w"))
text = json.dumps(body, ensure_ascii=False)
if fail and code >= 400:
    sys.stderr.write("curl: (22) The requested URL returned error: %d\n" % code)
    sys.exit(22)
if ofile:
    open(ofile, "w").write(text)
else:
    sys.stdout.write(text)
if wfmt:
    sys.stdout.write(wfmt.replace("\\n", "\n").replace("%{http_code}", str(code)))
PYEOF

# --- фейковый kubectl -----------------------------------------------------------------
cat >"$BIN/kubectl" <<'PYEOF'
#!/usr/bin/env python3
import json, os, sys

a = sys.argv[1:]
if a[:2] == ["-n", "rt-system"]:
    a = a[2:]
st = json.load(open(os.environ["STATE"]))
s = " ".join(a)
if a[:1] == ["logs"]:
    if os.environ.get("STUB_LOGS_FAIL"):
        sys.stderr.write("error: deployments.apps \"rt-launcher\" not found\n")
        sys.exit(1)
    print("2026-12-19T16:00:00.000000000Z launcher: старт")
    if "--previous" in a and os.environ.get("STUB_PREVIOUS"):
        print("2026-12-19T15:59:00.000000000Z launcher: упал")
        sys.exit(0)
    if "--previous" in a:
        sys.stderr.write("previous terminated container not found\n")
        sys.exit(1)
    print("2026-12-19T16:00:01.000000000Z launcher: bootstrap done")
elif s.startswith("get deploy redis-bus"):
    print(st["redis_ready"] or "", end="")
elif s.startswith("get deploy -l rt-demo/role=worker --no-headers"):
    for k in range(1, st["deps"] + 1):
        print("rt-worker-%03d   1/1   1   1   1m" % k)
elif s.startswith("get pods -l app=rt-worker-001 -o jsonpath"):
    print("rt-worker-001-g%d|node-b|Running|" % st["gen"])
elif s.startswith("get pods -l rt-demo/role=worker -o jsonpath"):
    for k in range(1, st["deps"] + 1):
        print("rt-worker-%03d-x|node-%s|Running|" % (k, "ab"[k % 2]))
elif s in ("get pods -l app=rt-worker-001 -o wide", "get pods -l rt-demo/role=worker -o wide"):
    # Перед seq_now шага 3 / шага 6: сбой /api/status ровно на время снятия базы
    # (на шаге 6 первый вызов статуса — alive_count — проходит).
    if os.environ.get("STUB_BASELINE_FAIL"):
        st["status_skip"] = 0 if "rt-worker-001" in s else 1
        st["status_fail"] = 3
        json.dump(st, open(os.environ["STATE"], "w"))
    print("[stub kubectl] " + s)
elif s.startswith("get pods --no-headers"):
    pass  # teardown: pod'ов не осталось
elif s.startswith("get namespace") or s.startswith("delete") or s.startswith("get ns"):
    pass
else:
    print("[stub kubectl] " + s)
PYEOF

printf '#!/bin/sh\necho "RT-SYSTEM-OK stub"\n' >"$BIN/nc"
chmod +x "$BIN/curl" "$BIN/kubectl" "$BIN/nc"

# state <json-переопределения> — исходное состояние «всё готово» + переопределения.
state() {
    python3 - "$1" >"$STATE" <<'PYEOF'
import json, sys
st = {"total": 30, "phase": "done", "running": False, "bus": "ok", "redis_ready": 1,
      "deps": 30, "alive": 30, "gen": 1, "seq": 0, "events": []}
st.update(json.loads(sys.argv[1]))
print(json.dumps(st))
PYEOF
}
# Старые события (будто из прошлого прогона): pong/touched от 30 worker'ов и
# stopping/started rt-worker-001; в буфере (50) — последние 50, seq 13..62.
OLD_EVENTS=$(python3 -c '
import json
ev = []
for t in ("pong", "touched"):
    ev += [{"type": t, "worker": "rt-worker-%03d" % k} for k in range(1, 31)]
ev += [{"type": "stopping", "worker": "rt-worker-001"}, {"type": "started", "worker": "rt-worker-001"}]
ev = ev[-50:]
for i, e in enumerate(ev, 13):
    e.update(seq=i, ts=1766000000 + i, pod="old", node="node-a")
print(json.dumps({"events": ev, "seq": ev[-1]["seq"]}))')

PASS=0; FAIL=0
# run_demo <имя> <stdin> [VAR=знач ...] — прогон demo.sh; вывод в $WORK/<имя>.out, код в RC.
run_demo() {
    local name=$1 input=$2; shift 2
    env PATH="$BIN:$PATH" LOG_DIR="$WORK" DEMO_TEARDOWN=0 EVENT_WAIT=2 REPLY_WAIT=2 READY_TIMEOUT=6 ALIVE_WAIT=4 \
        LAUNCHER_HOST=stub "$@" bash "$ROOT/scripts/demo.sh" <<<"$input" >"$WORK/$name.out" 2>&1
    RC=$?
    if [ "${STUB_VERBOSE:-0}" = "1" ]; then
        echo "----- $name (rc=$RC) -----"; cat "$WORK/$name.out"
    fi
}
# expect <описание> <условие> — проверка харнесса.
expect() {
    if eval "$2"; then
        PASS=$((PASS + 1)); echo "  ok   $1"
    else
        FAIL=$((FAIL + 1)); echo "  FAIL $1"
    fi
}
has() { grep -qF -- "$2" "$WORK/$1.out"; }

echo "(а) всё готово, с teardown"
state '{}'
run_demo a "" DEMO_AUTO=1 DEMO_TEARDOWN=1
expect "exit 0" '[ $RC -eq 0 ]'
expect "preflight: готово" 'has a "preflight OK: bootstrap done"'
expect "нет ✗" '! has a "✗"'
expect "итог Проверок: 14, ошибок: 0 (с teardown.sh)" 'has a "Проверок: 14, ошибок: 0" && has a "✓ teardown.sh выполнен (код 0)"'
expect "stopping/started ✓" 'has a "✓ событие stopping" && has a "✓ событие started"'
expect "масштабирование 30 → 10 и 10 → 20" 'has a "Масштабирование: 30 → 10" && has a "Масштабирование: 10 → 20"'
expect "Deployment'ов = цели ✓" 'has a "✓ worker Deployment'"'"'ов: 10 (цель 10)" && has a "✓ worker Deployment'"'"'ов: 20 (цель 20)"'
expect "перед ping/touch живых >= 20 ✓" 'has a "✓ перед ping живых по heartbeat: 20 (нужно >= 20)" && has a "✓ перед touch живых по heartbeat: 20 (нужно >= 20)"'
expect "pong/touched от всех 20 живых ✓" 'has a "✓ pong: ответили 20 из 20 живых" && has a "✓ touched: ответили 20 из 20 живых"'
expect "нет примечаний о лишних/не ответивших" '! has a "ответили также" && ! has a "не ответили"'
expect "время событий с пометкой UTC" 'grep -qE "^[0-9]{2}:[0-9]{2}:[0-9]{2} UTC #" "$WORK/a.out"'
expect "bootstrap не запускался" '! has a "post /api/bootstrap"'
expect "teardown сохранил лог launcher'а" 'ls "$WORK"/rt-launcher-*Z.log >/dev/null 2>&1 && grep -q "bootstrap done" "$WORK"/rt-launcher-*Z.log'
rm -f "$WORK"/rt-launcher-*.log

echo "(б) шина down (torn-down), DEMO_AUTO=1 — bootstrap и дальше всё ✓"
state '{"phase": "torn-down", "bus": "down: connection refused", "redis_ready": 0, "deps": 0, "alive": 0}'
run_demo b "" DEMO_AUTO=1
expect "exit 0" '[ $RC -eq 0 ]'
expect "показано состояние: фаза torn-down" 'has b "фаза bootstrap: torn-down (нужна done)"'
expect "показано: redis-bus не Ready, шина down" 'has b "redis-bus не Ready" && has b "шина: down: connection refused"'
expect "перечислены невыполненные условия" 'has b "демо не готово, не выполнены условия:" && has b "поэтому предлагается bootstrap"'
expect "предложен и выполнен POST /api/bootstrap" 'has b "post /api/bootstrap" && has b "\"started\": true"'
expect "после bootstrap — готово, ошибок 0" 'has b "Проверок: 13, ошибок: 0"'

echo "(б2) шина down, интерактивно, ответ N"
state '{"phase": "torn-down", "bus": "down: connection refused", "redis_ready": 0, "deps": 0, "alive": 0}'
run_demo b2 "n"
expect "exit 1" '[ $RC -eq 1 ]'
expect "вопрос о bootstrap и отказ" 'has b2 "bootstrap не запущен"'
expect "шаги не выполнялись" '! has b2 "Шаг 1."'

echo "(б3) шина down, bootstrap не помогает — таймаут готовности"
state '{"phase": "torn-down", "bus": "down: connection refused", "redis_ready": 0, "deps": 0, "alive": 0, "bootstrap_works": false}'
run_demo b3 "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "сообщение о таймауте" 'has b3 "демо не готово за 6 с"'
expect "шаги не выполнялись" '! has b3 "Шаг 1."'

echo "(в) broadcast → 503"
state '{"broadcast_code": 503}'
run_demo v "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "показан HTTP 503 с подсказкой" 'has v "(HTTP 503)" && has v "выполните POST /api/bootstrap"'
expect "✗ POST broadcast (2 раза)" '[ "$(grep -c "^✗ POST /api/bus/broadcast выполнен" "$WORK/v.out")" -eq 2 ]'
expect "✗ pong и touched" 'has v "✗ pong: ответили 0 из 20" && has v "✗ touched: ответили 0 из 20"'
expect "сценарий дошёл до конца" 'has v "Шаг 8." && has v "Проверок: 13, ошибок: 4"'

echo "(г) старые события в буфере не засчитываются"
state "$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.update(pod_events=False, replies=False); print(json.dumps(d))' "$OLD_EVENTS")"
run_demo g "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "✗ stopping и started" 'has g "✗ событие stopping" && has g "✗ событие started"'
expect "✗ pong 0 и touched 0" 'has g "✗ pong: ответили 0 из 20" && has g "✗ touched: ответили 0 из 20" && has g "не ответили pong (20): rt-worker-001"'
expect "старые события не показаны" 'has g "(новых событий: показано 0 из 0; время UTC)" && ! has g "pod=old"'
expect "итог Проверок: 13, ошибок: 4" 'has g "Проверок: 13, ошибок: 4"'

echo "(д) launcher перезапущен (events_seq < запомненного)"
state "$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.update(restart_on_broadcast=True); print(json.dumps(d))' "$OLD_EVENTS")"
run_demo d "" DEMO_AUTO=1
expect "exit 0" '[ $RC -eq 0 ]'
expect "замечен перезапуск launcher'а" 'has d "launcher перезапущен (events_epoch сменился)"'
expect "pong/touched засчитаны" 'has d "✓ pong: ответили 20 из 20" && has d "✓ touched: ответили 20 из 20"'

echo "(д2) launcher перезапущен, новый уже набрал seq >= запомненного (сменился epoch)"
state "$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.update(restart_keep_seq=True); print(json.dumps(d))' "$OLD_EVENTS")"
run_demo d2 "" DEMO_AUTO=1
expect "exit 0" '[ $RC -eq 0 ]'
expect "перезапуск замечен по epoch" 'has d2 "launcher перезапущен (events_epoch сменился)"'
expect "все 20 pong засчитаны (seq <= запомненного тоже)" 'has d2 "✓ pong: ответили 20 из 20" && ! has d2 "не ответили"'

echo "(е) /api/status недоступен при снятии базового seq, старые события в буфере"
state "$(python3 -c 'import json,sys; d=json.loads(sys.argv[1]); d.update(pod_events=False, replies=False); print(json.dumps(d))' "$OLD_EVENTS")"
T0=$SECONDS
run_demo e "" DEMO_AUTO=1 STUB_BASELINE_FAIL=1 EVENT_WAIT=40 REPLY_WAIT=20
T_E=$((SECONDS - T0)); echo "  (е) прогон: ${T_E} с"
expect "exit 1" '[ $RC -eq 1 ]'
expect "✗ базовый seq на шаге 3 и для ping" 'has e "✗ базовый events_seq получен (шаг 3)" && has e "✗ базовый events_seq получен (ping)"'
expect "старые stopping/started не засчитаны" 'has e "✗ событие stopping" && has e "✗ событие started"'
expect "старые pong не засчитаны" 'has e "✗ pong: ответили 0 из 20"'
expect "старые события не показаны" '! has e "pod=old"'
expect "сценарий дошёл до конца, итог 15/6" 'has e "Шаг 8." && has e "Проверок: 15, ошибок: 6"'
# Базы нет на шаге 3 и для ping — их ожидание (40 + 20 с) пропускается; для touch
# база есть, ответов нет — ждём REPLY_WAIT (20 с) честно.
expect "без базы не ждали EVENT_WAIT (40 с) и REPLY_WAIT для ping (20 с): прогон < 40 с" '[ $T_E -lt 40 ]'

echo "(ж) сразу после deploy.sh: живых < total, через пару опросов — все (без bootstrap)"
state '{"alive_lag": 2, "alive_low": 7}'
run_demo zh "" DEMO_AUTO=1 READY_TIMEOUT=15
expect "exit 0" '[ $RC -eq 0 ]'
expect "ждали heartbeat (READY_TIMEOUT), а не bootstrap" 'has zh "ждём heartbeat от всех worker'"'"'ов (до 15 с), bootstrap не нужен"'
expect "preflight OK" 'has zh "preflight OK: bootstrap done"'
expect "bootstrap не запускался" '! has zh "post /api/bootstrap" && ! has zh "демо не готово"'
expect "нет ✗" '! has zh "✗"'

echo "(ж2) pod'ы медленные: живых < total дольше READY_TIMEOUT — без bootstrap, exit 1"
state '{"alive_lag": 100, "alive_low": 7}'
run_demo zh2 "" DEMO_AUTO=1 READY_TIMEOUT=6 ALIVE_WAIT=2
expect "exit 1" '[ $RC -eq 1 ]'
expect "ждали heartbeat" 'has zh2 "ждём heartbeat от всех worker'"'"'ов (до 6 с), bootstrap не нужен"'
expect "сообщение: heartbeat нет, смотрите get pods / describe" 'has zh2 "pod'"'"'ы не прислали heartbeat за 6 с" && has zh2 "get pods / describe"'
expect "bootstrap не предлагался и не запускался" '! has zh2 "post /api/bootstrap" && ! has zh2 "предлагается bootstrap" && [ "$(python3 -c "import json; print(json.load(open(\"$STATE\")).get(\"bootstrap_calls\", 0))")" -eq 0 ]'
expect "шаги не выполнялись" '! has zh2 "Шаг 1."'

echo "(з) после масштабирования живых 19 из 20 — ✗ перед broadcast"
state '{"alive_cap": 19}'
run_demo z "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "✗ живых 19 (нужно >= 20) перед ping и touch" 'has z "✗ перед ping живых по heartbeat: 19 (нужно >= 20)" && has z "✗ перед touch живых по heartbeat: 19 (нужно >= 20)"'
expect "pong/touched сравниваются со снимком живых (19 из 19 ✓)" 'has z "✓ pong: ответили 19 из 19" && has z "✓ touched: ответили 19 из 19"'

echo "(и) started только от удалённого pod'а — не засчитывается"
state '{"started_from_old": true}'
run_demo i "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "✓ stopping, ✗ started" 'has i "✓ событие stopping" && has i "✗ событие started"'

echo "(к) ответил лишний worker (heartbeat ещё не истёк у завершающегося pod'а) — ✓ с примечанием"
state '{"extra_reply": ["rt-worker-021"]}'
run_demo k "" DEMO_AUTO=1
expect "exit 0" '[ $RC -eq 0 ]'
expect "✓ pong/touched 20 из 20" 'has k "✓ pong: ответили 20 из 20" && has k "✓ touched: ответили 20 из 20"'
expect "примечание о лишнем rt-worker-021" 'has k "ответили также не бывшие живыми на момент команды (не ошибка): rt-worker-021"'
expect "нет ✗" '! has k "✗"'

echo "(л) живой worker не ответил — ✗ с его именем"
state '{"no_reply": ["rt-worker-007", "rt-worker-013"]}'
run_demo l "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "✗ pong/touched 18 из 20" 'has l "✗ pong: ответили 18 из 20" && has l "✗ touched: ответили 18 из 20"'
expect "названы не ответившие" 'has l "не ответили pong (2): rt-worker-007 rt-worker-013" && has l "не ответили touched (2): rt-worker-007 rt-worker-013"'

echo "(м) шина пропала после preflight: уменьшение без шины проходит, увеличение — 409"
state '{"bus_gone_after_delete": true}'
run_demo m "" DEMO_AUTO=1
expect "exit 1" '[ $RC -eq 1 ]'
expect "30 → 10 без шины: ✓ POST и Deployment'ов 10" 'has m "✓ worker Deployment'"'"'ов: 10 (цель 10)" && grep -q "^✓ POST /api/workers выполнен" "$WORK/m.out"'
expect "10 → 20 без шины: HTTP 409, ✗ POST" 'has m "(HTTP 409)" && grep -q "^✗ POST /api/workers выполнен" "$WORK/m.out" && has m "✗ worker Deployment'"'"'ов: 10 (цель 20)"'

echo "cluster.env: адреса из конфига, нет конфига — exit 1 с подсказкой"
expect "NODE_IP из cluster.env (WORKER1_IP) в шаге 2" 'has a "(узел 203.0.113.21)"'
state '{}'
run_demo cfg_missing "" DEMO_AUTO=1 RT_CONFIG="$WORK/nonexistent.env" LAUNCHER_HOST=
expect "demo.sh без конфига: exit 1" '[ $RC -eq 1 ]'
expect "demo.sh без конфига: подсказка cp" 'has cfg_missing "ОШИБКА: не задано LAUNCHER_HOST" && has cfg_missing "cp cluster.env.example cluster.env"'
expect "demo.sh без конфига: до обращения к launcher'у" '! has cfg_missing "Шаг"'
env PATH="$BIN:$PATH" LOG_DIR="$WORK" RT_CONFIG="$WORK/nonexistent.env" \
    bash "$ROOT/scripts/teardown.sh" >"$WORK/t_cfg.out" 2>&1
RC=$?
expect "teardown.sh без конфига: exit 1 с подсказкой" '[ $RC -eq 1 ] && has t_cfg "ОШИБКА: не задано LAUNCHER_HOST" && has t_cfg "cp cluster.env.example cluster.env"'
env RT_CONFIG="$WORK/nonexistent.env" bash "$ROOT/scripts/teardown.sh" --help >"$WORK/t_help.out" 2>&1
RC=$?
expect "teardown.sh --help без конфига: exit 0, шапка целиком" '[ $RC -eq 0 ] && has t_help "Удаление демо rt-demo." && has t_help "LOG_DIR (каталог для логов" && ! grep -q "^set -euo" "$WORK/t_help.out"'

echo "teardown: логи launcher'а"
state '{}'
mkdir -p "$WORK/logs"
env PATH="$BIN:$PATH" LOG_DIR="$WORK/logs" LAUNCHER_HOST=stub bash "$ROOT/scripts/teardown.sh" >"$WORK/t1.out" 2>&1
RC=$?
expect "exit 0" '[ $RC -eq 0 ]'
LOGF=$(find "$WORK/logs" -name "rt-launcher-*.log" | head -n 1)
expect "файл rt-launcher-<UTC>.log создан" '[[ "$(basename "$LOGF")" =~ ^rt-launcher-[0-9]{8}T[0-9]{6}Z\.log$ ]]'
expect "в файле логи с временем" 'grep -q "^2026-12-19T16:00:01.000000000Z launcher: bootstrap done" "$LOGF"'
expect "нет --previous — файла *-previous.log нет" '! ls "$WORK"/logs/*-previous.log >/dev/null 2>&1'
rm -rf "$WORK/logs3"; mkdir -p "$WORK/logs3"
env PATH="$BIN:$PATH" LOG_DIR="$WORK/logs3" STUB_PREVIOUS=1 LAUNCHER_HOST=stub \
    bash "$ROOT/scripts/teardown.sh" >"$WORK/t3.out" 2>&1
expect "есть --previous — сохранён в *-previous.log" 'grep -q "launcher: упал" "$WORK"/logs3/rt-launcher-*Z-previous.log'
expect "путь показан в выводе" 'has t1 "Сохранение логов launcher'"'"'а в $WORK/logs/rt-launcher-"'
env PATH="$BIN:$PATH" LOG_DIR="$WORK/logs" STUB_LOGS_FAIL=1 LAUNCHER_HOST=stub \
    bash "$ROOT/scripts/teardown.sh" >"$WORK/t2.out" 2>&1
RC=$?
expect "kubectl logs упал: exit 0" '[ $RC -eq 0 ]'
expect "kubectl logs упал: предупреждение" 'has t2 "ПРЕДУПРЕЖДЕНИЕ: не удалось сохранить логи launcher'"'"'а"'
expect "kubectl logs упал: teardown продолжен" 'has t2 "POST /api/teardown" && has t2 "Готово"'

echo
echo "Итого: пройдено $PASS, не пройдено $FAIL"
[ "$FAIL" -eq 0 ]
