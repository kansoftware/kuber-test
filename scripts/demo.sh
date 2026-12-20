#!/usr/bin/env bash
# Пошаговый сценарий демонстрации rt-demo (после scripts/deploy.sh).
#
#   scripts/demo.sh             — интерактивно, после каждого шага ждёт Enter
#   DEMO_AUTO=1 scripts/demo.sh — без пауз, bootstrap и teardown без подтверждения
#
# Preflight: фаза bootstrap done, redis-bus Ready, шина ok, worker Deployment'ов =
# total_workers, живых по heartbeat >= total_workers. Если не хватает только живых
# (Deployment'ы созданы, pod'ы ещё стартуют или медленно стартуют — обычно сразу
# после deploy.sh), ждём heartbeat до READY_TIMEOUT секунд без bootstrap; не
# дождались — выход 1 (смотрите kubectl get pods / describe), bootstrap не
# запускается. Bootstrap предлагается (при DEMO_AUTO=1 — запускается) только если
# не выполнено структурное условие (фаза не done, redis-bus нет или не Ready, шина
# недоступна, Deployment'ов не total_workers); невыполненные условия печатаются.
# Затем ждём готовности до READY_TIMEOUT секунд. Не дождались или отказ — выход 1.
#
# Шаги: 1 статус → 2 nc 10001..10003 → 3 удаление pod'а и его пересоздание →
# 4–5 масштабирование 30→10→20 (от фактического числа) → 6–7 broadcast ping/touch →
# 8 ls /shared из pod'ов на двух разных узлах → 9 teardown.
#
# Проверки (✓/✗): шаг 3 — события stopping и started от rt-worker-001 (started — от
# pod'а, отличного от удалённого); шаги 4–5 — число worker Deployment'ов = цели;
# шаги 6–7 — перед broadcast живых по heartbeat >= цели масштабирования (ждём до
# ALIVE_WAIT секунд), затем все worker'ы, живые на момент команды (снимок имён
# workers_alive), ответили pong (шаг 6) / touched (шаг 7); не ответившие
# перечисляются (✗), лишние ответившие (например, завершающийся pod, чей heartbeat
# ещё не истёк) — только примечание; каждый POST — успешный HTTP-ответ.
# Критерий «живых достаточно» везде один: живых по heartbeat >= цели.
# Новыми считаются только события с seq больше events_seq, запомненного перед
# командой вместе с events_epoch (старые события из буфера launcher'а не
# засчитываются; сменился events_epoch — launcher перезапущен, новыми считаются все
# события буфера). При ✗ сценарий не обрывается; в конце — «Проверок: N,
# ошибок: M», exit code 1, если были ✗. Время событий выводится в UTC.
#
# Адреса берутся из cluster.env (путь: ${RT_CONFIG:-<repo>/cluster.env}, см.
# scripts/lib/config.sh); переменная окружения имеет приоритет над файлом.
# Встроенных значений по умолчанию для адресов нет: если значение не задано,
# скрипт завершается с ошибкой до обращения к кластеру.
#
# Переменные:
#   LAUNCHER_HOST — узел с NodePort launcher'а 10080 (по умолчанию CONTROL_IP из cluster.env)
#   NODE_IP       — узел для nc на NodePort 10001..10003 (по умолчанию WORKER1_IP из cluster.env)
#   DEMO_AUTO     — 1 = без пауз и подтверждений
#   DEMO_TEARDOWN — 0 = не удалять демо в конце (по умолчанию 1: удалить; без
#                   DEMO_AUTO=1 — после подтверждения)
#   READY_TIMEOUT — ожидание готовности в preflight (heartbeat без bootstrap или
#                   после bootstrap), в секундах (по умолчанию 300)
#   ALIVE_WAIT    — ожидание heartbeat от worker'ов после масштабирования и перед
#                   broadcast на шагах 6–7, в секундах (по умолчанию 60)
#   EVENT_WAIT    — ожидание stopping/started на шаге 3, в секундах (по умолчанию 30)
#   REPLY_WAIT    — ожидание pong/touched на шагах 6–7, в секундах (по умолчанию 10)
set -euo pipefail

NS=rt-system
# shellcheck source=lib/config.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
# Адреса из cluster.env (env имеет приоритет) — до любого обращения к launcher'у.
rt_load_config
rt_require LAUNCHER_HOST NODE_IP
rt_validate LAUNCHER_HOST NODE_IP
DEMO_AUTO="${DEMO_AUTO:-0}"
DEMO_TEARDOWN="${DEMO_TEARDOWN:-1}"
READY_TIMEOUT="${READY_TIMEOUT:-300}"
ALIVE_WAIT="${ALIVE_WAIT:-60}"
EVENT_WAIT="${EVENT_WAIT:-30}"
REPLY_WAIT="${REPLY_WAIT:-10}"
API="http://${LAUNCHER_HOST}:10080"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K="kubectl -n $NS"

if [ -t 1 ]; then
    B=$'\e[1m'; C=$'\e[36m'; Y=$'\e[33m'; G=$'\e[32m'; R=$'\e[31m'; N=$'\e[0m'
else
    B=; C=; Y=; G=; R=; N=
fi

STEP=0
step() {
    STEP=$((STEP + 1))
    printf '\n%s========== Шаг %d. %s ==========%s\n' "$B" "$STEP" "$*" "$N"
}
note() { printf '%s# %s%s\n' "$Y" "$*" "$N"; }
# run "команда" — одна строка: показать команду и выполнить её (ошибка не прерывает сценарий).
run() {
    printf '%s$ %s%s\n' "$C" "$1" "$N"
    eval "$1" || printf '%s(команда завершилась с кодом %d)%s\n' "$Y" "$?" "$N"
}
pause() {
    [ "$DEMO_AUTO" = "1" ] && return 0
    read -r -p "--- Enter — следующий шаг (Ctrl+C — выход) ---" _ || true
}

# check <описание> <условие> — условие (строка для eval) истинно → ✓, иначе ✗.
# Всегда возвращает 0: ✗ копятся в FAILS и не обрывают сценарий.
CHECKS=0
FAILS=0
FAILED=()
check() {
    CHECKS=$((CHECKS + 1))
    if eval "$2"; then
        printf '%s✓ %s%s\n' "$G" "$1" "$N"
    else
        FAILS=$((FAILS + 1))
        FAILED+=("$1")
        printf '%s✗ %s%s\n' "$R" "$1" "$N"
    fi
}
# Итог проверок; exit code 1, если были ✗.
finish() {
    printf '\n%sПроверок: %d, ошибок: %d%s\n' "$B" "$CHECKS" "$FAILS" "$N"
    local f
    for f in "${FAILED[@]}"; do
        printf '%s  ✗ %s%s\n' "$R" "$f" "$N"
    done
    [ "$FAILS" -eq 0 ] || exit 1
    exit 0
}

# Изменяющие запросы к API шлют заголовок X-RT-Demo: 1, иначе launcher ответит 403
# (защита от CSRF, не аутентификация).
# post <путь> [json] — печатает тело ответа; код 1, если нет ответа или HTTP не 2xx.
post() {
    local out code
    out=$(curl -sS --max-time 60 -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' \
        -d "${2:-{\}}" -w '\n%{http_code}' "$API$1") || { echo "(нет ответа от launcher'а)"; return 1; }
    code=${out##*$'\n'}
    printf '%s\n' "${out%$'\n'*}"
    case "$code" in
        2??) return 0 ;;
        *) printf '%s(HTTP %s)%s\n' "$Y" "$code" "$N"; return 1 ;;
    esac
}
# post_ok <путь> [json] — post с показом команды и проверкой: ошибка curl/HTTP — ✗.
# Возвращает код post (вызывать в if или с ||, иначе set -e оборвёт сценарий).
post_ok() {
    local rc=0
    printf '%s$ post %s %s%s\n' "$C" "$1" "${2:-}" "$N"
    post "$@" || rc=$?
    check "POST $1 выполнен" "[ $rc -eq 0 ]"
    return "$rc"
}
# live_pods <селектор> — "имя узел фаза" для pod'ов, которые не удаляются
# (Terminating pod тоже имеет phase Running, поэтому фильтруем по deletionTimestamp).
live_pods() {
    { $K get pods -l "$1" -o jsonpath='{range .items[*]}{.metadata.name}|{.spec.nodeName}|{.status.phase}|{.metadata.deletionTimestamp}{"\n"}{end}' \
        2>/dev/null || true; } | awk -F'|' '$1 != "" && $4 == "" {print $1, $2, $3}'
}
worker_deploy_count() {
    # || true: временная ошибка kubectl не должна обрывать сценарий (set -e + pipefail)
    { $K get deploy -l rt-demo/role=worker --no-headers 2>/dev/null || true; } | wc -l
}
api_status() { curl -fsS --max-time 15 "$API/api/status"; }

# Краткая сводка /api/status.
# shellcheck disable=SC2329  # вызывается через run (eval)
status_summary() {
    api_status | python3 -c '
import collections, json, sys
s = json.load(sys.stdin)
b = s.get("bootstrap") or {}
print("bootstrap:", b.get("phase", b))
print("шина:", s.get("bus"))
print("worker Deployment'"'"'ов:", len(s.get("worker_deployments") or []), "из", s.get("total_workers"))
print("живых worker'"'"'ов (heartbeat):", len(s.get("workers_alive") or []))
pods = s.get("pods") or []
phases = collections.Counter(p.get("phase") for p in pods)
nodes = collections.Counter(p.get("node") or "-" for p in pods if p.get("role") == "worker")
print("pod'"'"'ов:", len(pods), dict(phases))
print("worker'"'"'ы по узлам:", dict(nodes))
sh = s.get("shared") or {}
print("файлов в", sh.get("dir"), ":", len(sh.get("files") or []))
if sh.get("available") is False:
    print("общая папка недоступна:", sh.get("unavailable"))
if s.get("k8s_error"):
    print("ошибка K8s:", s["k8s_error"])
'
}

# seq_now — база «epoch:seq» из /api/status: events_epoch (идентификатор буфера
# событий, меняется при перезапуске launcher'а) и events_seq (seq последнего
# события; 0, если событий нет). Статус недоступен (3 попытки через 1 с) —
# печатает «-»: базы нет, и события после неё не засчитываются (иначе старые
# события буфера сошли бы за новые).
seq_now() {
    local try out
    for try in 1 2 3; do
        out=$({ api_status 2>/dev/null || true; } | python3 -c '
import json, sys
try:
    s = json.load(sys.stdin)
    print("%s:%d" % (s.get("events_epoch") or "", int(s.get("events_seq") or 0)))
except (ValueError, TypeError, AttributeError):
    sys.exit(1)
') && { echo "$out"; return 0; }
        [ "$try" -lt 3 ] && sleep 1
    done
    echo "-"
}
# baseline_ok <seq> <где> — ✗, если базовый seq не получен (seq_now вернул «-»).
baseline_ok() {
    [ "$1" != "-" ] && return 0
    note "статус launcher'а недоступен — базовый events_seq не получен, новые события не засчитываются"
    check "базовый events_seq получен ($2)" false
    return 1
}

# Разбор событий из /api/status. Аргументы: режим (show|count|workers), база
# «epoch:seq» (см. seq_now), типы через запятую, worker, сколько показать, [pod,
# события которого не считать]. Новые — события с seq > seq базы. Если events_epoch
# отличается от epoch базы, launcher перезапущен (нумерация началась заново) —
# новыми считаются все события буфера; то же, если epoch нет (старый launcher), а
# events_seq меньше seq базы. База «-» (не получена) — новых событий нет.
# Режим count — число разных worker'ов, workers — их имена (по одному в строке).
read -r -d '' EV_PY <<'EOF' || true
import json, sys, time
mode = sys.argv[1]
if sys.argv[2] == "-":
    if mode == "count":
        print(0)
    elif mode == "show":
        print("(базовый seq не получен: события не засчитываются)")
    sys.exit(0)
epoch0, _, seq0 = sys.argv[2].rpartition(":")
since = int(seq0 or 0)
types = set(filter(None, sys.argv[3].split(",")))
worker, limit = sys.argv[4], int(sys.argv[5] or 25)
skip_pod = sys.argv[6] if len(sys.argv) > 6 else ""
try:
    s = json.load(sys.stdin)
except ValueError:
    print("# статус launcher'а недоступен", file=sys.stderr)
    if mode == "count":
        print(0)
    elif mode == "show":
        print("(событий нет: статус недоступен)")
    sys.exit(0)
cur = int(s.get("events_seq") or 0)
epoch = s.get("events_epoch") or ""
evs = s.get("events") or []
if epoch0 and epoch and epoch != epoch0:
    if mode == "show":
        print("# launcher перезапущен (events_epoch сменился): все события буфера считаются новыми",
              file=sys.stderr)
    since = 0
elif cur < since:
    if mode == "show":
        print("# launcher перезапущен (events_seq %d < %d): все события буфера считаются новыми"
              % (cur, since), file=sys.stderr)
    since = 0
new = [e for e in evs if int(e.get("seq") or 0) > since]
if mode == "show" and since and new and min(int(e.get("seq") or 0) for e in new) > since + 1:
    print("# часть новых событий уже вытеснена из буфера launcher'а", file=sys.stderr)
out = [e for e in new
       if (not types or e.get("type") in types) and (not worker or e.get("worker") == worker)
       and (not skip_pod or e.get("pod") != skip_pod)]
if mode == "count":
    print(len({e.get("worker") for e in out}))
elif mode == "workers":
    for w in sorted({e.get("worker") or "" for e in out} - {""}):
        print(w)
else:
    for e in reversed(out[:limit]):
        ts = time.strftime("%H:%M:%S", time.gmtime(float(e.get("ts") or 0)))
        print("%s UTC #%-5s %-9s %-14s pod=%s node=%s" % (
            ts, e.get("seq", "?"), e.get("type", "?"), e.get("worker", ""),
            e.get("pod", ""), e.get("node", "")))
    print("(новых событий: показано %d из %d; время UTC)" % (min(len(out), limit), len(out)))
EOF
# events_since <база> [типы,...] [worker] [сколько] — новые события шины (время UTC).
# shellcheck disable=SC2329  # вызывается через run (eval)
events_since() {
    { api_status || true; } | python3 -c "$EV_PY" show "$1" "${2:-}" "${3:-}" "${4:-25}"
}
# count_since <база> <типы,...> [worker] [pod] — число разных worker'ов с новыми
# событиями (события от pod'а <pod> не считаются).
count_since() {
    { api_status || true; } | python3 -c "$EV_PY" count "$1" "${2:-}" "${3:-}" 0 "${4:-}"
}
# workers_since <база> <типы,...> — имена worker'ов с новыми событиями (сортированы).
workers_since() {
    { api_status || true; } | python3 -c "$EV_PY" workers "$1" "${2:-}" "" 0
}
# alive_names — имена живых по heartbeat (workers_alive), сортированы, по одному в строке.
alive_names() {
    { api_status || true; } | python3 -c '
import json, sys
try:
    names = json.load(sys.stdin).get("workers_alive") or []
except ValueError:
    names = []
for n in sorted(set(names)):
    print(n)
'
}
alive_count() {
    alive_names | wc -l
}

# wait_alive <n> <таймаут> — ждать, пока живых по heartbeat станет не меньше n
# (лишние — например, завершающийся pod, чей heartbeat ещё не истёк, — не мешают);
# последнее значение — в ALIVE; код 1, если не дождались.
ALIVE=0
wait_alive() {
    local n=$1 deadline=$((SECONDS + $2)) prev=
    while :; do
        ALIVE=$(alive_count)
        [ "$ALIVE" != "$prev" ] && echo "  живых по heartbeat: $ALIVE (нужно >= $n)"
        prev=$ALIVE
        [ "$ALIVE" -ge "$n" ] && return 0
        [ "$SECONDS" -ge "$deadline" ] && { note "живых $ALIVE (нужно >= $n) за $2 с"; return 1; }
        sleep 2
    done
}

# ready_state — печатает невыполненные условия готовности; код 0 — всё готово.
# Строка «bootstrap выполняется» — bootstrap уже идёт (запускать не нужно);
# строка «живых по heartbeat» — не хватает heartbeat (pod'ы стартуют); если она
# единственная, структурно всё готово и bootstrap не нужен.
ready_state() {
    local rr
    rr=$({ $K get deploy redis-bus -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true; })
    { api_status || true; } | python3 -c '
import json, sys
bus_ready = int(sys.argv[1] or 0)
try:
    s = json.load(sys.stdin)
except ValueError:
    print("статус launcher'"'"'а недоступен")
    sys.exit(1)
b = s.get("bootstrap") or {}
total = int(s.get("total_workers") or 0)
deps = len(s.get("worker_deployments") or [])
alive = len(s.get("workers_alive") or [])
bad = []
if b.get("running"):
    bad.append("bootstrap выполняется (фаза %s)" % b.get("phase"))
elif b.get("phase") != "done":
    bad.append("фаза bootstrap: %s (нужна done)" % b.get("phase"))
if bus_ready < 1:
    bad.append("redis-bus не Ready")
if s.get("bus") != "ok":
    bad.append("шина: %s" % s.get("bus"))
if deps != total:
    bad.append("worker Deployment'"'"'ов: %d (нужно %d)" % (deps, total))
if alive < total:
    bad.append("живых по heartbeat: %d (нужно >= %d)" % (alive, total))
print("\n".join(bad))
sys.exit(1 if bad else 0)
' "${rr:-0}"
}
# wait_ready <таймаут> — ждать готовности; код 1, если не дождались.
wait_ready() {
    local deadline=$((SECONDS + $1)) state prev=
    while :; do
        state=$(ready_state) && return 0
        [ "$state" != "$prev" ] && printf '  не готово: %s\n' "${state//$'\n'/; }"
        prev=$state
        [ "$SECONDS" -ge "$deadline" ] && return 1
        sleep 5
    done
}

# --- проверки окружения ------------------------------------------------------------
command -v kubectl >/dev/null || { echo "ОШИБКА: kubectl не найден" >&2; exit 1; }
command -v curl >/dev/null || { echo "ОШИБКА: curl не найден" >&2; exit 1; }
curl -fsS --max-time 5 "$API/healthz" >/dev/null \
    || { echo "ОШИБКА: launcher недоступен по $API — сначала scripts/deploy.sh" >&2; exit 1; }

echo "${B}Демонстрация rt-demo${N}. Дашборд: $API/ (откройте в браузере параллельно)"
note "Chrome/Edge/Firefox блокируют порт 10080 (ERR_UNSAFE_PORT); curl и этот сценарий работают напрямую."
note "Для браузера: kubectl -n $NS port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080"
note "  и открыть http://<адрес этой машины>:8080/; или Chrome --explicitly-allowed-ports=10080;"
note "  или Firefox about:config: network.security.ports.banned.override = 10080 (подробнее в README)"
note "Время в выводе — UTC; сейчас $(date -u '+%Y-%m-%d %H:%M:%S') UTC"

# --- preflight ------------------------------------------------------------------------
printf '\n%s========== Проверка готовности (preflight) ==========%s\n' "$B" "$N"
preflight_ok=0
if state=$(ready_state); then
    preflight_ok=1
elif [[ "$state" == "живых по heartbeat"* && "$state" != *$'\n'* ]]; then
    # Только alive < total: Deployment'ы есть, pod'ы ещё стартуют (deploy.sh
    # возвращается, как только созданы Deployment'ы) или стартуют медленно —
    # bootstrap не нужен и не поможет, ждём heartbeat.
    note "bootstrap done, шина ok, Deployment'ы созданы; $state — pod'ы стартуют"
    note "ждём heartbeat от всех worker'ов (до ${READY_TIMEOUT} с), bootstrap не нужен"
    if wait_ready "$READY_TIMEOUT" || state=$(ready_state); then
        preflight_ok=1
    elif [[ "$state" == "живых по heartbeat"* && "$state" != *$'\n'* ]]; then
        note "не готово: $state"
        run "status_summary"
        echo "ОШИБКА: Deployment'ы есть, pod'ы не прислали heartbeat за ${READY_TIMEOUT} с —" \
            "смотрите kubectl -n $NS get pods / describe pod; bootstrap не запускается" >&2
        exit 1
    fi
fi
if [ "$preflight_ok" = "1" ]; then
    note "preflight OK: bootstrap done, redis-bus Ready, шина ok, все worker'ы живы"
else
    note "демо не готово, не выполнены условия:"
    printf '  - %s\n' "${state//$'\n'/$'\n'  - }"
    run "status_summary"
    if [[ "$state" == "bootstrap выполняется"* ]]; then
        note "bootstrap уже идёт — ждём его завершения"
    else
        note "поэтому предлагается bootstrap (условия выше)"
        if [ "$DEMO_AUTO" = "1" ]; then
            answer=y
            note "DEMO_AUTO=1: запускаем bootstrap без подтверждения"
        else
            read -r -p "Запустить bootstrap (POST /api/bootstrap)? [y/N] " answer || answer=
        fi
        case "$answer" in
            y|Y|yes|д|Д|да) ;;
            *) echo "ОШИБКА: демо не готово, bootstrap не запущен" >&2; exit 1 ;;
        esac
        printf '%s$ post /api/bootstrap%s\n' "$C" "$N"
        # 409 «bootstrap уже выполняется» — тоже годится: просто ждём.
        post /api/bootstrap || note "bootstrap не запущен (см. ответ выше) — всё равно ждём готовности"
    fi
    note "ждём готовности (до ${READY_TIMEOUT} с)"
    if ! wait_ready "$READY_TIMEOUT"; then
        run "status_summary"
        echo "ОШИБКА: демо не готово за ${READY_TIMEOUT} с" >&2
        exit 1
    fi
    note "готово"
fi
pause

# --- 1. статус ----------------------------------------------------------------------
step "Состояние: pod'ы в namespace $NS и сводка от launcher'а"
note "launcher создал redis-bus, Job bus-initializer (Completed) и worker'ы rt-worker-NNN"
run "$K get pods -o wide"
run "$K get deploy,svc,job"
run "status_summary"
run "$K exec deploy/redis-bus -- redis-cli SCARD rt:workers"
pause

# --- 2. nc ------------------------------------------------------------------------------
step "Подключение к worker'ам через NodePort 10001..10003 (узел $NODE_IP)"
note "Первые 3 worker'а слушают TCP и опубликованы как NodePort; ответ приходит с любого узла"
for port in 10001 10002 10003; do
    run "echo | nc -w 3 $NODE_IP $port"
done
pause

# --- 3. удаление pod'а -----------------------------------------------------------------
step "Самовосстановление: удаляем pod worker'а rt-worker-001"
OLD_POD=$(live_pods app=rt-worker-001 | awk '$3 == "Running" {print $1; exit}')
n_stop=0; n_start=0
if [ -z "$OLD_POD" ]; then
    note "Running pod rt-worker-001 не найден"
    check "Running pod rt-worker-001 найден" false
else
    run "$K get pods -l app=rt-worker-001 -o wide"
    seq0=$(seq_now)
    baseline_ok "$seq0" "шаг 3" || true
    if post_ok "/api/pods/$OLD_POD/delete"; then
        note "Deployment создаёт новый pod; ждём, пока он станет Running (до 60 с)"
        deadline=$((SECONDS + 60))
        while :; do
            { $K get pods -l app=rt-worker-001 -o wide --no-headers 2>/dev/null || true; } | sed 's/^/  /'
            new_running=$(live_pods app=rt-worker-001 | awk -v old="$OLD_POD" '$1 != old && $3 == "Running" {print $1; exit}')
            [ -n "$new_running" ] && break
            [ "$SECONDS" -ge "$deadline" ] && { note "новый pod ещё не Running"; break; }
            echo "  ---"
            sleep 3
        done
        [ -n "${new_running:-}" ] && note "старый pod: $OLD_POD, новый pod: $new_running"
        note "ждём события шины по rt-worker-001 после seq ${seq0##*:}: stopping (старый pod) и started (новый), до ${EVENT_WAIT} с"
        deadline=$((SECONDS + EVENT_WAIT))
        # базы нет («-») — события всё равно не засчитаются, ждать незачем
        while [ "$seq0" != "-" ]; do
            n_stop=$(count_since "$seq0" stopping rt-worker-001)
            # started — только от нового pod'а (не от удалённого $OLD_POD)
            n_start=$(count_since "$seq0" started rt-worker-001 "$OLD_POD")
            [ "$n_stop" -ge 1 ] && [ "$n_start" -ge 1 ] && break
            [ "$SECONDS" -ge "$deadline" ] && break
            sleep 2
        done
        run "events_since $seq0 stopping,started rt-worker-001 6"
    fi
    check "событие stopping от rt-worker-001 (старый pod)" "[ $n_stop -ge 1 ]"
    check "событие started от rt-worker-001 (новый pod)" "[ $n_start -ge 1 ]"
fi
pause

# --- 4–5. масштабирование ---------------------------------------------------------------
# scale_to <n> — POST /api/workers, ожидание n Deployment'ов (до 120 с) и живых
# по heartbeat >= n (до ALIVE_WAIT секунд); проверка: Deployment'ов = n.
scale_to() {
    local n=$1 deadline cnt prev=''
    if post_ok /api/workers "{\"count\": $n}"; then
        deadline=$((SECONDS + 120))
        while :; do
            cnt=$(worker_deploy_count)
            [ "$cnt" != "$prev" ] && echo "  worker Deployment'ов: $cnt (цель $n)"
            prev=$cnt
            [ "$cnt" -eq "$n" ] && break
            [ "$SECONDS" -ge "$deadline" ] && { note "цель не достигнута за 120 с"; break; }
            sleep 2
        done
        note "ждём, пока живых по heartbeat станет >= $n (до ${ALIVE_WAIT} с)"
        wait_alive "$n" "$ALIVE_WAIT" || true
    fi
    cnt=$(worker_deploy_count)
    check "worker Deployment'ов: $cnt (цель $n)" "[ $cnt -eq $n ]"
}
step "Масштабирование: $(worker_deploy_count) → 10 worker'ов"
note "launcher удаляет лишние Deployment'ы и Service'ы с конца"
scale_to 10
run "$K get deploy -l rt-demo/role=worker"
pause

SCALE_TARGET=20
step "Масштабирование: $(worker_deploy_count) → $SCALE_TARGET worker'ов"
note "launcher создаёт недостающие Deployment'ы пачками"
scale_to "$SCALE_TARGET"
run "$K get deploy -l rt-demo/role=worker"
run "$K get pods -l rt-demo/role=worker -o wide"
pause

# --- 6–7. broadcast ----------------------------------------------------------------------
# broadcast_check <команда> <тип ответа> — broadcast и проверка: ответили все
# worker'ы, живые на момент команды. Перед этим ждём (до ALIVE_WAIT секунд), пока
# живых по heartbeat станет >= SCALE_TARGET (не дождались — ✗, проверка ответов
# всё равно делается). Непосредственно перед командой — снимок имён workers_alive;
# ✓, если среди worker'ов новых событий <тип ответа> есть все имена снимка (ждём до
# REPLY_WAIT секунд). Не ответившие перечисляются; лишние ответившие (например,
# завершающийся pod, чей heartbeat ещё не истёк) — примечание, не ✗.
broadcast_check() {
    local cmd=$1 reply=$2 seq0 snap got missing extra alive nmiss deadline
    note "ждём, пока живых по heartbeat станет >= $SCALE_TARGET (до ${ALIVE_WAIT} с)"
    wait_alive "$SCALE_TARGET" "$ALIVE_WAIT" || true
    check "перед $cmd живых по heartbeat: $ALIVE (нужно >= $SCALE_TARGET)" "[ $ALIVE -ge $SCALE_TARGET ]"
    seq0=$(seq_now)
    baseline_ok "$seq0" "$cmd" || true
    snap=$(alive_names)
    alive=$(printf '%s' "$snap" | grep -c . || true)
    missing=$snap
    note "живых worker'ов по heartbeat на момент команды: $alive; ждём $reply от каждого (до ${REPLY_WAIT} с, события после seq ${seq0##*:})"
    if post_ok /api/bus/broadcast "{\"cmd\": \"$cmd\"}"; then
        deadline=$((SECONDS + REPLY_WAIT))
        # базы нет («-») — ответы всё равно не засчитаются, ждать незачем
        while :; do
            got=$(workers_since "$seq0" "$reply")
            missing=$(LC_ALL=C comm -23 <(printf '%s\n' "$snap" | sed '/^$/d') <(printf '%s\n' "$got" | sed '/^$/d'))
            [ -z "$missing" ] && break
            [ "$seq0" = "-" ] && break
            [ "$SECONDS" -ge "$deadline" ] && break
            sleep 1
        done
        extra=$(LC_ALL=C comm -13 <(printf '%s\n' "$snap" | sed '/^$/d') <(printf '%s\n' "$got" | sed '/^$/d'))
        run "events_since $seq0 $reply '' 25"
        if [ -n "$extra" ]; then
            note "ответили также не бывшие живыми на момент команды (не ошибка): ${extra//$'\n'/ }"
        fi
    fi
    nmiss=$(printf '%s' "$missing" | grep -c . || true)
    if [ "$nmiss" -gt 0 ]; then
        note "не ответили $reply ($nmiss): ${missing//$'\n'/ }"
    fi
    check "$reply: ответили $((alive - nmiss)) из $alive живых на момент команды" "[ $alive -gt 0 ] && [ $nmiss -eq 0 ]"
}
step "Шина Redis: broadcast ping — каждый worker отвечает pong"
broadcast_check ping pong
pause

step "Шина Redis: broadcast touch — каждый worker создаёт файл в общей папке"
broadcast_check touch touched
note "время файлов в pod'е — UTC"
run "$K exec deploy/rt-launcher -- sh -c 'ls -l /shared/workers/*.touch'"
pause

# --- 8. общая папка с двух узлов ------------------------------------------------------
step "Общая папка (NFS, ReadWriteMany): ls /shared/workers из pod'ов на двух разных узлах"
POD_A=; NODE_A=; POD_B=; NODE_B=
while read -r pod node phase; do
    [ "$phase" = "Running" ] || continue
    if [ -z "$POD_A" ]; then
        POD_A=$pod; NODE_A=$node
    elif [ "$node" != "$NODE_A" ]; then
        POD_B=$pod; NODE_B=$node; break
    fi
done < <(live_pods rt-demo/role=worker)
if [ -z "$POD_A" ] || [ -z "$POD_B" ]; then
    note "не нашлось Running worker'ов на двух разных узлах — шаг пропущен"
else
    note "pod A: $POD_A на узле $NODE_A"
    run "$K exec $POD_A -- sh -c 'hostname; ls /shared/workers | sort | md5sum; ls /shared/workers | head -n 12'"
    note "pod B: $POD_B на узле $NODE_B"
    run "$K exec $POD_B -- sh -c 'hostname; ls /shared/workers | sort | md5sum; ls /shared/workers | head -n 12'"
    note "Одинаковая контрольная сумма списка файлов — оба pod'а видят одну и ту же папку"
    run "$K exec $POD_A -- sh -c 'echo \"привет от $POD_A ($NODE_A)\" > /shared/demo-note.txt'"
    run "$K exec $POD_B -- cat /shared/demo-note.txt"
fi
pause

# --- 9. teardown ------------------------------------------------------------------------
step "Удаление демо (scripts/teardown.sh)"
if [ "$DEMO_TEARDOWN" = "0" ]; then
    note "DEMO_TEARDOWN=0: teardown пропущен. Удалить позже: scripts/teardown.sh"
    finish
fi
if [ "$DEMO_AUTO" != "1" ]; then
    read -r -p "Удалить всё демо из кластера? [y/N] " answer || answer=
    case "$answer" in
        y|Y|yes|д|Д|да) ;;
        *) note "teardown пропущен. Удалить позже: scripts/teardown.sh"; finish ;;
    esac
fi
printf '%s$ %s%s\n' "$C" "$ROOT/scripts/teardown.sh" "$N"
td_rc=0
"$ROOT/scripts/teardown.sh" || td_rc=$?
check "teardown.sh выполнен (код $td_rc)" "[ $td_rc -eq 0 ]"
run "kubectl get ns $NS"
note "Демонстрация завершена"
finish
