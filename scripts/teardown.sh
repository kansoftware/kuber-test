#!/usr/bin/env bash
# Удаление демо rt-demo.
#
#   scripts/teardown.sh        — удалить всё в rt-system и сам namespace; PV остаётся
#   scripts/teardown.sh --all  — то же плюс PV rt-shared-pv
#
# Данные в /srv/rt-shared на NFS-сервере сохраняются в любом случае
# (у PV persistentVolumeReclaimPolicy: Retain).
#
# Порядок:
#   1. POST /api/teardown — launcher сам удаляет worker'ы, redis-bus, Job
#      (всё с part-of=rt-demo, кроме себя). При ошибке — то же через kubectl по меткам.
#   2. kubectl delete launcher, RBAC, PVC rt-shared, namespace rt-system.
#   3. ожидание исчезновения pod'ов и namespace.
#
# Переменные: LAUNCHER_HOST (по умолчанию 192.168.122.60), WAIT_TIMEOUT (с, по умолчанию 180).
set -euo pipefail

NS=rt-system
LAUNCHER_HOST="${LAUNCHER_HOST:-192.168.122.60}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-180}"
SELECTOR='app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher'

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K8S_DIR="$ROOT/k8s"

DELETE_PV=0
for arg in "$@"; do
    case "$arg" in
        --all) DELETE_PV=1 ;;
        -h|--help) sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "ОШИБКА: неизвестный аргумент: $arg (допустимо: --all)" >&2; exit 2 ;;
    esac
done

say() { printf '\n==> %s\n' "$*"; }

command -v kubectl >/dev/null 2>&1 || { echo "ОШИБКА: kubectl не найден в PATH" >&2; exit 1; }

if kubectl get namespace "$NS" >/dev/null 2>&1; then
    say "Удаление объектов демо через launcher: POST /api/teardown"
    if curl -fsS --max-time 30 -X POST "http://${LAUNCHER_HOST}:10080/api/teardown"; then
        echo
    else
        echo "ПРЕДУПРЕЖДЕНИЕ: launcher недоступен или вернул ошибку — удаляю объекты через kubectl по меткам" >&2
    fi
    # Подстраховка (и основной путь, если launcher недоступен): повторное
    # удаление по меткам безопасно — уже удалённое просто не найдётся.
    kubectl -n "$NS" delete deploy,svc,job -l "$SELECTOR" --ignore-not-found --wait=false

    say "Удаление launcher'а, RBAC и PVC"
    kubectl delete -f "$K8S_DIR/30-launcher.yaml" -f "$K8S_DIR/20-rbac.yaml" --ignore-not-found --wait=false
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
    say "Удаление PV rt-shared-pv (данные в /srv/rt-shared сохраняются)"
    kubectl delete pv rt-shared-pv --ignore-not-found
else
    echo
    echo "PV rt-shared-pv оставлен. Удалить: scripts/teardown.sh --all"
    echo "  или: kubectl delete pv rt-shared-pv  (данные в /srv/rt-shared сохраняются)"
fi

say "Готово"
