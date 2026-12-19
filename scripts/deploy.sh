#!/usr/bin/env bash
# Развёртывание демо rt-demo: kubectl apply -f k8s/ и ожидание готовности.
#
# Запуск (обычный пользователь с доступом kubectl к кластеру):
#   scripts/deploy.sh
#
# Перед первым запуском пользователь (root) должен выполнить:
#   sudo scripts/setup-nfs.sh   — NFS-сервер и nfs-common на узлах;
#   sudo scripts/load-image.sh  — образ rt-demo:1.0 в containerd всех узлов.
#
# Переменные:
#   TOTAL_WORKERS  — сколько Deployment'ов worker'ов ждать (по умолчанию значение
#                    env TOTAL_WORKERS из k8s/30-launcher.yaml, иначе 30)
#   LAUNCHER_HOST  — адрес узла для ссылки на дашборд (по умолчанию 192.168.122.60)
#   JOB_APPEAR_TIMEOUT, JOB_TIMEOUT, WORKERS_TIMEOUT — таймауты ожиданий, с
#   BOOTSTRAP_GRACE — через сколько секунд без Job bus-initializer вызвать
#                    POST /api/bootstrap (по умолчанию 20)
set -euo pipefail

NS=rt-system
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K8S_DIR="$ROOT/k8s"

# По умолчанию TOTAL_WORKERS берётся из env launcher'а в k8s/30-launcher.yaml.
yaml_workers=$(awk '/name: TOTAL_WORKERS/ {getline; gsub(/[^0-9]/, ""); print; exit}' \
    "$K8S_DIR/30-launcher.yaml" 2>/dev/null || true)
TOTAL_WORKERS="${TOTAL_WORKERS:-${yaml_workers:-30}}"
LAUNCHER_HOST="${LAUNCHER_HOST:-192.168.122.60}"
JOB_APPEAR_TIMEOUT="${JOB_APPEAR_TIMEOUT:-180}"
JOB_TIMEOUT="${JOB_TIMEOUT:-300}"
WORKERS_TIMEOUT="${WORKERS_TIMEOUT:-300}"

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

hint_launcher() {
    echo "Диагностика:" >&2
    echo "  kubectl -n $NS get pods -o wide" >&2
    echo "  kubectl -n $NS describe pod -l app=rt-launcher" >&2
    echo "  kubectl -n $NS logs deploy/rt-launcher" >&2
}

# --- предварительные проверки -------------------------------------------------
say "Предварительные проверки"
command -v kubectl >/dev/null 2>&1 || die "kubectl не найден в PATH"
[ -d "$K8S_DIR" ] || die "нет каталога с манифестами: $K8S_DIR"
kubectl version --request-timeout=10s >/dev/null 2>&1 \
    || die "кластер недоступен через kubectl (проверьте ~/.kube/config и доступность API-сервера)"
echo "kubectl: кластер доступен"
echo "Напоминание: образ rt-demo:1.0 должен быть импортирован на все узлы (sudo scripts/load-image.sh),"
echo "а NFS настроен (sudo scripts/setup-nfs.sh). Проверить containerd без root нельзя:"
echo "если pod'ы окажутся в ErrImageNeverPull или зависнут в ContainerCreating — см. README."

ns_phase=$(kubectl get namespace "$NS" -o jsonpath='{.status.phase}' 2>/dev/null || true)
if [ "$ns_phase" = "Terminating" ]; then
    die "namespace $NS ещё удаляется (Terminating) после teardown. Дождитесь окончания:
  kubectl wait --for=delete namespace/$NS --timeout=300s
и запустите scripts/deploy.sh снова"
fi

# --- применение манифестов ----------------------------------------------------
# После teardown.sh без --all PV остаётся в состоянии Released с claimRef на
# удалённый PVC (Retain) и к новому PVC не привяжется. Снимаем claimRef
# (merge-patch с null идемпотентен).
pv_phase=$(kubectl get pv rt-shared-pv -o jsonpath='{.status.phase}' 2>/dev/null || true)
if [ "$pv_phase" = "Released" ]; then
    say "PV rt-shared-pv в состоянии Released — снимаю старую привязку (claimRef)"
    kubectl patch pv rt-shared-pv --type=merge -p '{"spec":{"claimRef":null}}'
fi

say "kubectl apply -f k8s/"
# Сначала namespace: остальные манифесты ссылаются на него.
kubectl apply -f "$K8S_DIR/00-namespace.yaml"
kubectl apply -f "$K8S_DIR/"

say "Ожидание rollout deploy/rt-launcher"
if ! kubectl -n "$NS" rollout status deploy/rt-launcher --timeout=180s; then
    hint_launcher
    die "launcher не стал готов за 180 с"
fi

# --- Job bus-initializer --------------------------------------------------------
say "Ожидание создания Job bus-initializer (launcher создаёт его после запуска redis-bus)"
# Если launcher уже работал (rollout ничего не перезапустил), а объекты демо были
# удалены через API (POST /api/teardown), сам он bootstrap не повторит. Поэтому,
# если Job не появился за BOOTSTRAP_GRACE с, один раз запускаем bootstrap через API
# (409 — bootstrap уже идёт, это нормально).
BOOTSTRAP_GRACE="${BOOTSTRAP_GRACE:-20}"
BOOTSTRAP_URL="http://${LAUNCHER_HOST}:10080/api/bootstrap"
grace_deadline=$((SECONDS + BOOTSTRAP_GRACE))
bootstrap_triggered=0
deadline=$((SECONDS + JOB_APPEAR_TIMEOUT))
until kubectl -n "$NS" get job bus-initializer >/dev/null 2>&1; do
    if [ "$bootstrap_triggered" -eq 0 ] && [ "$SECONDS" -ge "$grace_deadline" ]; then
        bootstrap_triggered=1
        echo "Job не появился за ${BOOTSTRAP_GRACE} с — запускаю bootstrap: POST $BOOTSTRAP_URL"
        if command -v curl >/dev/null 2>&1; then
            code=$(curl -sS -o /dev/null -w '%{http_code}' -m 10 -X POST "$BOOTSTRAP_URL" 2>/dev/null || true)
            case "$code" in
                2??) echo "  bootstrap запущен (HTTP $code)" ;;
                409) echo "  bootstrap уже выполняется (HTTP 409)" ;;
                *)   echo "  не удалось вызвать API (HTTP '${code:-нет ответа}'); продолжаю ждать" >&2 ;;
            esac
        else
            echo "  curl не найден; выполните вручную: curl -X POST $BOOTSTRAP_URL" >&2
        fi
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        hint_launcher
        echo "  Если объекты демо удалялись через API (teardown), запустите bootstrap:" >&2
        echo "    curl -X POST $BOOTSTRAP_URL" >&2
        die "Job bus-initializer не появился за ${JOB_APPEAR_TIMEOUT} с"
    fi
    sleep 2
done
echo "Job bus-initializer создан"

say "Ожидание завершения Job bus-initializer"
# Launcher при повторном bootstrap удаляет старый Job и создаёт новый, поэтому
# kubectl wait может прерваться на удалении — повторяем до общего таймаута.
deadline=$((SECONDS + JOB_TIMEOUT))
job_diag() {
    echo "Диагностика:" >&2
    echo "  kubectl -n $NS describe job bus-initializer" >&2
    echo "  kubectl -n $NS logs job/bus-initializer" >&2
    echo "  kubectl -n $NS logs deploy/rt-launcher" >&2
}
until kubectl -n "$NS" wait --for=condition=complete job/bus-initializer --timeout=30s >/dev/null 2>&1; do
    failed=$(kubectl -n "$NS" get job bus-initializer \
        -o jsonpath='{.status.conditions[?(@.type=="Failed")].status}' 2>/dev/null || true)
    if [ "$failed" = "True" ]; then
        job_diag
        die "Job bus-initializer завершился с ошибкой (Failed)"
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        job_diag
        die "Job bus-initializer не завершился за ${JOB_TIMEOUT} с"
    fi
    echo "  ...Job ещё выполняется"
    sleep 2
done
echo "Job bus-initializer: Complete"

# --- worker'ы ----------------------------------------------------------------------
say "Ожидание создания $TOTAL_WORKERS Deployment'ов worker'ов"
deadline=$((SECONDS + WORKERS_TIMEOUT))
while :; do
    # Временная ошибка kubectl не должна обрывать скрипт (set -e + pipefail).
    count=$( { kubectl -n "$NS" get deploy -l 'rt-demo/role=worker' --no-headers 2>/dev/null || true; } | wc -l)
    echo "  worker Deployment'ов: $count / $TOTAL_WORKERS"
    [ "$count" -ge "$TOTAL_WORKERS" ] && break
    if [ "$SECONDS" -ge "$deadline" ]; then
        hint_launcher
        die "за ${WORKERS_TIMEOUT} с создано только $count из $TOTAL_WORKERS worker'ов"
    fi
    sleep 3
done

say "Pod'ы в $NS"
kubectl -n "$NS" get pods -o wide

say "Готово"
echo "Дашборд: http://${LAUNCHER_HOST}:10080/"
echo "  Внимание: Chrome/Edge/Firefox блокируют порт 10080 (ERR_UNSAFE_PORT). curl работает напрямую."
echo "  Обход для браузера (любой из вариантов):"
echo "    kubectl -n $NS port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080"
echo "      и открыть http://<адрес этой машины>:8080/"
echo "    Chrome/Chromium: запуск с --explicitly-allowed-ports=10080"
echo "    Firefox: about:config → network.security.ports.banned.override = 10080"
echo "Pod'ы worker'ов могут ещё несколько секунд переходить в Running — дашборд обновляется сам."
echo "Сценарий демонстрации: scripts/demo.sh"
