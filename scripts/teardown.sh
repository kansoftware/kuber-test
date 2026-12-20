#!/usr/bin/env bash
# Удаление демо rt-demo.
#
#   scripts/teardown.sh        — удалить всё в rt-system и сам namespace; PV остаётся
#   scripts/teardown.sh --all  — то же плюс PV rt-shared-pv
#
# Данные в каталоге NFS_PATH из cluster.env на NFS-сервере сохраняются в любом случае
# (у PV persistentVolumeReclaimPolicy: Retain).
#
# Порядок:
#   0. логи launcher'а (kubectl logs deploy/rt-launcher --all-containers --timestamps)
#      сохраняются в ${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log; не удалось —
#      только предупреждение. Логи предыдущего контейнера (--previous), если он
#      был, — в rt-launcher-<время UTC>-previous.log.
#   1. POST /api/teardown (с заголовком X-RT-Demo: 1) — launcher останавливает
#      идущий bootstrap (ждёт до 60 с) и удаляет worker'ы, redis-bus, Job (всё с
#      part-of=rt-demo, кроме себя). Ответ 409 «bootstrap ещё выполняется» —
#      повтор через 5 с, до TEARDOWN_RETRIES раз. При другой ошибке — то же через
#      kubectl по меткам.
#   2. kubectl delete launcher, RBAC, NetworkPolicy, PVC rt-shared, namespace rt-system.
#   3. ожидание исчезновения pod'ов и namespace.
#
# Адрес launcher'а берётся из cluster.env (путь: ${RT_CONFIG:-<repo>/cluster.env}, см.
# scripts/lib/config.sh); переменная окружения имеет приоритет над файлом.
# Встроенного значения по умолчанию нет: если адрес не задан, скрипт завершается
# с ошибкой до обращения к кластеру. --help работает без cluster.env.
#
# Переменные: LAUNCHER_HOST (по умолчанию CONTROL_IP из cluster.env), WAIT_TIMEOUT (с, по умолчанию 180),
#   TEARDOWN_RETRIES (попыток POST /api/teardown при 409, по умолчанию 3),
#   LOG_DIR (каталог для логов launcher'а, по умолчанию /tmp).
set -euo pipefail

NS=rt-system
WAIT_TIMEOUT="${WAIT_TIMEOUT:-180}"
TEARDOWN_RETRIES="${TEARDOWN_RETRIES:-3}"
SELECTOR='app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher'

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K8S_DIR="$ROOT/k8s"

DELETE_PV=0
for arg in "$@"; do
    case "$arg" in
        --all) DELETE_PV=1 ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) echo "ОШИБКА: неизвестный аргумент: $arg (допустимо: --all)" >&2; exit 2 ;;
    esac
done

# Адрес launcher'а из cluster.env (env имеет приоритет) — после разбора аргументов
# (--help работает без конфига) и до любого обращения к кластеру.
# shellcheck source=lib/config.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
rt_load_config
rt_require LAUNCHER_HOST
rt_validate LAUNCHER_HOST

say() { printf '\n==> %s\n' "$*"; }

command -v kubectl >/dev/null 2>&1 || { echo "ОШИБКА: kubectl не найден в PATH" >&2; exit 1; }

if kubectl get namespace "$NS" >/dev/null 2>&1; then
    # Логи launcher'а пропадут вместе с namespace — сохраняем их для диагностики.
    # Ошибка (нет pod'а, нет прав, не пишется каталог) — только предупреждение.
    log_file="${LOG_DIR:-/tmp}/rt-launcher-$(date -u '+%Y%m%dT%H%M%SZ').log"
    say "Сохранение логов launcher'а в $log_file"
    if kubectl -n "$NS" logs deploy/rt-launcher --all-containers --timestamps >"$log_file"; then
        echo "  сохранено строк: $(wc -l <"$log_file")"
    else
        rm -f "$log_file" 2>/dev/null || true
        echo "ПРЕДУПРЕЖДЕНИЕ: не удалось сохранить логи launcher'а в $log_file" >&2
    fi
    # Если контейнер launcher'а перезапускался, полезные логи — в предыдущем
    # экземпляре. Его нет — молча пропускаем.
    prev_file="${log_file%.log}-previous.log"
    if kubectl -n "$NS" logs deploy/rt-launcher --all-containers --timestamps --previous \
        >"$prev_file" 2>/dev/null; then
        echo "  логи предыдущего контейнера: $prev_file"
    else
        rm -f "$prev_file" 2>/dev/null || true
    fi

    say "Удаление объектов демо через launcher: POST /api/teardown"
    # Launcher сначала ждёт остановки bootstrap (до 60 с), поэтому таймаут 90 с.
    # 409 — bootstrap не успел остановиться: повторяем. Заголовок X-RT-Demo: 1
    # обязателен для изменяющих запросов (иначе 403).
    body_file=$(mktemp)
    trap 'rm -f "$body_file"' EXIT
    attempt=1
    while :; do
        code=$(curl -sS -o "$body_file" -w '%{http_code}' --max-time 90 -X POST \
            -H 'X-RT-Demo: 1' "http://${LAUNCHER_HOST}:10080/api/teardown" || true)
        cat "$body_file" 2>/dev/null || true
        echo
        case "$code" in
            2??) break ;;
            409)
                if [ "$attempt" -lt "$TEARDOWN_RETRIES" ]; then
                    echo "  bootstrap ещё выполняется (HTTP 409) — повтор через 5 с ($attempt/$TEARDOWN_RETRIES)"
                    attempt=$((attempt + 1))
                    sleep 5
                    continue
                fi
                ;;
        esac
        echo "ПРЕДУПРЕЖДЕНИЕ: launcher недоступен или вернул ошибку (HTTP '${code:-нет ответа}')" \
            "— удаляю объекты через kubectl по меткам" >&2
        break
    done
    # Подстраховка (и основной путь, если launcher недоступен): повторное
    # удаление по меткам безопасно — уже удалённое просто не найдётся.
    kubectl -n "$NS" delete deploy,svc,job -l "$SELECTOR" --ignore-not-found --wait=false

    say "Удаление launcher'а, RBAC, NetworkPolicy и PVC"
    kubectl delete -f "$K8S_DIR/30-launcher.yaml" -f "$K8S_DIR/20-rbac.yaml" \
        -f "$K8S_DIR/40-networkpolicy.yaml" --ignore-not-found --wait=false
    kubectl -n "$NS" delete pvc rt-shared --ignore-not-found --wait=false

    say "Ожидание удаления pod'ов (до ${WAIT_TIMEOUT} с)"
    deadline=$((SECONDS + WAIT_TIMEOUT))
    while :; do
        left=$( { kubectl -n "$NS" get pods --no-headers 2>/dev/null || true; } | wc -l)
        [ "$left" -eq 0 ] && break
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "ПРЕДУПРЕЖДЕНИЕ: за ${WAIT_TIMEOUT} с осталось pod'ов: $left" >&2
            kubectl -n "$NS" get pods -o wide >&2 || true
            break
        fi
        echo "  осталось pod'ов: $left"
        sleep 3
    done

    say "Удаление namespace $NS"
    kubectl delete -f "$K8S_DIR/00-namespace.yaml" --ignore-not-found --timeout="${WAIT_TIMEOUT}s" \
        || echo "ПРЕДУПРЕЖДЕНИЕ: namespace $NS удаляется дольше ${WAIT_TIMEOUT} с; проверьте: kubectl get ns $NS" >&2
else
    echo "Namespace $NS не найден — объекты демо уже удалены"
fi

if [ "$DELETE_PV" -eq 1 ]; then
    say "Удаление PV rt-shared-pv (данные в ${NFS_PATH:-NFS_PATH} сохраняются)"
    kubectl delete pv rt-shared-pv --ignore-not-found
else
    echo
    echo "PV rt-shared-pv оставлен. Удалить: scripts/teardown.sh --all"
    echo "  или: kubectl delete pv rt-shared-pv  (данные в ${NFS_PATH:-NFS_PATH} сохраняются)"
fi

say "Готово"
