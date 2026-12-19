#!/usr/bin/env bash
# Развёртывание демо rt-demo: применение манифестов k8s/ (PV — с подстановкой
# NFS_SERVER/NFS_PATH) и ожидание готовности. Не применяйте k8s/ вручную
# (kubectl apply -f k8s/), если NFS-сервер и каталог отличаются от значений
# по умолчанию: PV получит 192.168.122.60:/srv/rt-shared.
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
#                    env TOTAL_WORKERS контейнера launcher в k8s/30-launcher.yaml,
#                    разбирается python3 + PyYAML; иначе 30). Целое 0..200.
#   LAUNCHER_HOST  — адрес узла с NodePort launcher'а: POST /api/bootstrap и
#                    ссылка на дашборд (по умолчанию 192.168.122.60)
#   NFS_SERVER     — адрес NFS-сервера для PV rt-shared-pv (по умолчанию 192.168.122.60)
#   NFS_PATH       — экспортируемый каталог (по умолчанию /srv/rt-shared)
#                    NFS_SERVER/NFS_PATH подставляются в k8s/10-shared-storage.yaml
#                    при apply (файл не меняется). spec.nfs у PV неизменяем: чтобы
#                    сменить сервер, сначала scripts/teardown.sh --all.
#   JOB_APPEAR_TIMEOUT, JOB_TIMEOUT, WORKERS_TIMEOUT — таймауты ожиданий, с
#   BOOTSTRAP_GRACE — через сколько секунд без Job bus-initializer вызвать
#                    POST /api/bootstrap (по умолчанию 20)
set -euo pipefail

NS=rt-system
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
K8S_DIR="$ROOT/k8s"

# Значения NFS в k8s/10-shared-storage.yaml; deploy.sh заменяет именно их.
NFS_SERVER_DEFAULT=192.168.122.60
NFS_PATH_DEFAULT=/srv/rt-shared
# Заголовок, без которого launcher отвечает 403 на изменяющие запросы
# (защита от CSRF, не аутентификация).
CSRF_HEADER='X-RT-Demo: 1'
MAX_WORKERS=200  # rt_demo.config.MAX_WORKERS

say() { printf '\n==> %s\n' "$*"; }
die() { printf 'ОШИБКА: %s\n' "$*" >&2; exit 1; }

# yaml_total_workers <файл> — значение env TOTAL_WORKERS контейнера launcher
# Deployment'а rt-launcher (пусто, если не найдено, нет python3/PyYAML или
# файл не разбирается как YAML).
# Разбор YAML целиком: порядок ключей (name/value) и форматирование не важны.
yaml_total_workers() {
    python3 - "$1" <<'PY' 2>/dev/null || true
import sys

import yaml

with open(sys.argv[1], encoding="utf-8") as f:
    docs = list(yaml.safe_load_all(f))
for doc in docs:
    if not isinstance(doc, dict) or doc.get("kind") != "Deployment":
        continue
    if (doc.get("metadata") or {}).get("name") != "rt-launcher":
        continue
    pod = ((doc.get("spec") or {}).get("template") or {}).get("spec") or {}
    for c in pod.get("containers") or []:
        if c.get("name") != "launcher":
            continue
        for e in c.get("env") or []:
            if e.get("name") == "TOTAL_WORKERS" and "value" in e:
                print(str(e["value"]).strip())
                sys.exit(0)
PY
}

# По умолчанию TOTAL_WORKERS берётся из env launcher'а в k8s/30-launcher.yaml.
if [ -z "${TOTAL_WORKERS:-}" ]; then
    TOTAL_WORKERS=$(yaml_total_workers "$K8S_DIR/30-launcher.yaml")
    if [ -z "$TOTAL_WORKERS" ]; then
        echo "ПРЕДУПРЕЖДЕНИЕ: не удалось прочитать TOTAL_WORKERS из k8s/30-launcher.yaml" \
            "(нет python3/PyYAML, ошибка разбора YAML или значения нет в файле)" \
            "— жду 30 worker'ов (по умолчанию launcher'а)" >&2
        TOTAL_WORKERS=30
    fi
fi
case "$TOTAL_WORKERS" in
    ''|*[!0-9]*) die "TOTAL_WORKERS должно быть целым числом 0..$MAX_WORKERS, получено '$TOTAL_WORKERS'" ;;
esac
# 10# — без восьмеричного толкования ведущих нулей
TOTAL_WORKERS=$((10#$TOTAL_WORKERS))
[ "$TOTAL_WORKERS" -le "$MAX_WORKERS" ] \
    || die "TOTAL_WORKERS=$TOTAL_WORKERS больше предела $MAX_WORKERS (rt_demo.config.MAX_WORKERS)"

LAUNCHER_HOST="${LAUNCHER_HOST:-192.168.122.60}"
NFS_SERVER="${NFS_SERVER:-$NFS_SERVER_DEFAULT}"
NFS_PATH="${NFS_PATH:-$NFS_PATH_DEFAULT}"
# Проверка формата заодно гарантирует, что в значениях нет символов,
# особых для sed (| & \ и перевода строки).
[[ "$NFS_SERVER" =~ ^[A-Za-z0-9.:-]+$ ]] \
    || die "NFS_SERVER: ожидается IP-адрес или имя узла, получено '$NFS_SERVER'"
[[ "$NFS_PATH" =~ ^/[A-Za-z0-9._/-]*$ ]] \
    || die "NFS_PATH: ожидается абсолютный путь из [A-Za-z0-9._/-], получено '$NFS_PATH'"
JOB_APPEAR_TIMEOUT="${JOB_APPEAR_TIMEOUT:-180}"
JOB_TIMEOUT="${JOB_TIMEOUT:-300}"
WORKERS_TIMEOUT="${WORKERS_TIMEOUT:-300}"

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

# shared_storage — k8s/10-shared-storage.yaml с NFS_SERVER/NFS_PATH вместо
# значений по умолчанию (заменяются только строки "server:" и "path:" PV).
shared_storage() {
    sed -e "s|^\([[:space:]]*server:[[:space:]]*\)${NFS_SERVER_DEFAULT//./\\.}[[:space:]]*\$|\\1${NFS_SERVER}|" \
        -e "s|^\([[:space:]]*path:[[:space:]]*\)${NFS_PATH_DEFAULT}[[:space:]]*\$|\\1${NFS_PATH}|" \
        "$K8S_DIR/10-shared-storage.yaml"
}

say "Применение k8s/: PV с подстановкой NFS ${NFS_SERVER}:${NFS_PATH}, остальное как есть"
storage=$(shared_storage)
# Проверка, что подстановка сработала (точное сравнение полей, без regex).
if ! awk -v srv="$NFS_SERVER" -v pth="$NFS_PATH" \
        '$1 == "server:" && $2 == srv {s = 1} $1 == "path:" && $2 == pth {p = 1}
         END {exit !(s && p)}' <<<"$storage"; then
    die "не удалось подставить NFS_SERVER/NFS_PATH в k8s/10-shared-storage.yaml
  (ожидались строки 'server: $NFS_SERVER_DEFAULT' и 'path: $NFS_PATH_DEFAULT')"
fi
# Сначала namespace: остальные манифесты ссылаются на него. PV/PVC — через
# stdin с подстановкой, остальные файлы k8s/ — как есть.
kubectl apply -f "$K8S_DIR/00-namespace.yaml"
kubectl apply -f - <<<"$storage"
rest=()
for f in "$K8S_DIR"/*.yaml; do
    case "$(basename "$f")" in
        00-namespace.yaml|10-shared-storage.yaml) ;;
        *) rest+=(-f "$f") ;;
    esac
done
kubectl apply "${rest[@]}"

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
            code=$(curl -sS -o /dev/null -w '%{http_code}' -m 10 -X POST -H "$CSRF_HEADER" \
                "$BOOTSTRAP_URL" 2>/dev/null || true)
            case "$code" in
                2??) echo "  bootstrap запущен (HTTP $code)" ;;
                409) echo "  bootstrap уже выполняется (HTTP 409)" ;;
                *)   echo "  не удалось вызвать API (HTTP '${code:-нет ответа}'); продолжаю ждать" >&2 ;;
            esac
        else
            echo "  curl не найден; выполните вручную: curl -X POST -H '$CSRF_HEADER' $BOOTSTRAP_URL" >&2
        fi
    fi
    if [ "$SECONDS" -ge "$deadline" ]; then
        hint_launcher
        echo "  Если объекты демо удалялись через API (teardown), запустите bootstrap:" >&2
        echo "    curl -X POST -H '$CSRF_HEADER' $BOOTSTRAP_URL" >&2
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
