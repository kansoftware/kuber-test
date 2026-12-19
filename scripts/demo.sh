#!/usr/bin/env bash
# Пошаговый сценарий демонстрации rt-demo (после scripts/deploy.sh).
#
#   scripts/demo.sh             — интерактивно, после каждого шага ждёт Enter
#   DEMO_AUTO=1 scripts/demo.sh — без пауз и без подтверждения teardown
#
# Шаги: статус → nc 10001..10003 → удаление pod'а и его пересоздание →
# масштабирование 30→10→20 → broadcast ping/touch → ls /shared из pod'ов на
# двух разных узлах → teardown.
#
# Переменные:
#   LAUNCHER_HOST — узел с NodePort launcher'а 10080 (по умолчанию 192.168.122.60)
#   NODE_IP       — узел для nc на NodePort 10001..10003 (по умолчанию 192.168.122.95)
#   DEMO_AUTO     — 1 = без пауз
set -euo pipefail

NS=rt-system
LAUNCHER_HOST="${LAUNCHER_HOST:-192.168.122.60}"
NODE_IP="${NODE_IP:-192.168.122.95}"
DEMO_AUTO="${DEMO_AUTO:-0}"
API="http://${LAUNCHER_HOST}:10080"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K="kubectl -n $NS"

if [ -t 1 ]; then B=$'\e[1m'; C=$'\e[36m'; Y=$'\e[33m'; N=$'\e[0m'; else B=; C=; Y=; N=; fi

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
# Изменяющие запросы к API шлют заголовок X-RT-Demo: 1, иначе launcher ответит 403
# (защита от CSRF, не аутентификация).
post() {  # post <путь> [json]
    curl -fsS --max-time 60 -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' \
        -d "${2:-{\}}" "$API$1"
    echo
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

# Краткая сводка /api/status.
status_summary() {
    curl -fsS --max-time 15 "$API/api/status" | python3 -c '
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

# Последние события шины: events [тип,...] [worker] [сколько]
events() {
    curl -fsS --max-time 15 "$API/api/status" | python3 -c '
import json, sys, time
types = set(filter(None, sys.argv[1].split(",")))
worker = sys.argv[2]
limit = int(sys.argv[3])
evs = json.load(sys.stdin).get("events") or []
out = [e for e in evs
       if (not types or e.get("type") in types) and (not worker or e.get("worker") == worker)]
for e in reversed(out[:limit]):
    ts = time.strftime("%H:%M:%S", time.localtime(float(e.get("ts") or 0)))
    print("%s %-9s %-14s pod=%s node=%s" % (ts, e.get("type", "?"), e.get("worker", ""),
                                            e.get("pod", ""), e.get("node", "")))
print(f"(показано {min(len(out), limit)} из {len(out)})")
' "${1:-}" "${2:-}" "${3:-15}"
}

# --- проверки -----------------------------------------------------------------------
command -v kubectl >/dev/null || { echo "ОШИБКА: kubectl не найден" >&2; exit 1; }
command -v curl >/dev/null || { echo "ОШИБКА: curl не найден" >&2; exit 1; }
curl -fsS --max-time 5 "$API/healthz" >/dev/null \
    || { echo "ОШИБКА: launcher недоступен по $API — сначала scripts/deploy.sh" >&2; exit 1; }

echo "${B}Демонстрация rt-demo${N}. Дашборд: $API/ (откройте в браузере параллельно)"
note "Chrome/Edge/Firefox блокируют порт 10080 (ERR_UNSAFE_PORT); curl и этот сценарий работают напрямую."
note "Для браузера: kubectl -n $NS port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080"
note "  и открыть http://<адрес этой машины>:8080/; или Chrome --explicitly-allowed-ports=10080;"
note "  или Firefox about:config: network.security.ports.banned.override = 10080 (подробнее в README)"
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
if [ -z "$OLD_POD" ]; then
    note "pod rt-worker-001 не найден — шаг пропущен"
else
    run "$K get pods -l app=rt-worker-001 -o wide"
    run "post /api/pods/$OLD_POD/delete"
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
    sleep 2
    note "События шины по rt-worker-001: stopping (старый pod) и started (новый)"
    run "events stopping,started rt-worker-001 6"
fi
pause

# --- 4. масштабирование ---------------------------------------------------------------
scale_to() {
    local n=$1 deadline cnt prev=
    run "post /api/workers '{\"count\": $n}'"
    deadline=$((SECONDS + 120))
    while :; do
        cnt=$(worker_deploy_count)
        [ "$cnt" != "$prev" ] && echo "  worker Deployment'ов: $cnt (цель $n)"
        prev=$cnt
        [ "$cnt" -eq "$n" ] && break
        [ "$SECONDS" -ge "$deadline" ] && { note "цель не достигнута за 120 с"; break; }
        sleep 2
    done
}
step "Масштабирование: $(worker_deploy_count) → 10 worker'ов"
note "launcher удаляет лишние Deployment'ы и Service'ы с конца"
scale_to 10
run "$K get deploy -l rt-demo/role=worker"
pause

step "Масштабирование: 10 → 20 worker'ов"
note "launcher создаёт недостающие Deployment'ы пачками"
scale_to 20
run "$K get deploy -l rt-demo/role=worker"
note "через несколько секунд новые pod'ы станут Running:"
sleep 5
run "$K get pods -l rt-demo/role=worker -o wide"
pause

# --- 5. broadcast -------------------------------------------------------------------------
step "Шина Redis: broadcast ping — каждый worker отвечает pong"
run "post /api/bus/broadcast '{\"cmd\": \"ping\"}'"
sleep 2
run "events pong '' 25"
pause

step "Шина Redis: broadcast touch — каждый worker создаёт файл в общей папке"
run "post /api/bus/broadcast '{\"cmd\": \"touch\"}'"
sleep 2
run "events touched '' 5"
run "$K exec deploy/rt-launcher -- sh -c 'ls -l /shared/workers/*.touch'"
pause

# --- 6. общая папка с двух узлов ------------------------------------------------------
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

# --- 7. teardown ------------------------------------------------------------------------
step "Удаление демо (scripts/teardown.sh)"
if [ "$DEMO_AUTO" != "1" ]; then
    read -r -p "Удалить всё демо из кластера? [y/N] " answer || answer=
    case "$answer" in
        y|Y|yes|д|Д|да) ;;
        *) note "teardown пропущен. Удалить позже: scripts/teardown.sh"; exit 0 ;;
    esac
fi
run "\"$ROOT/scripts/teardown.sh\""
run "kubectl get ns $NS"
note "Демонстрация завершена"
