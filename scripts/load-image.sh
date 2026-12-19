#!/usr/bin/env bash
# Импорт образа rt-demo в containerd (namespace k8s.io) на всех узлах кластера.
#
# Запуск (на astra-58550, где есть docker и собран образ):
#   sudo scripts/load-image.sh
#
# Переменные (можно переопределить: sudo IMAGE=... NODES="..." scripts/load-image.sh):
#   IMAGE     — образ docker (по умолчанию rt-demo:1.0)
#   NODES     — удалённые узлы (по умолчанию "astra-worker1 astra-worker2")
#   SSH_USER  — пользователь для ssh/scp на узлы (по умолчанию $SUDO_USER, иначе kan)
#
# Локальный узел обрабатывается без ssh: docker save | ctr import.
# На удалённые узлы образ передаётся файлом (scp), затем импортируется через
# `ssh -t ... sudo ctr ...`. Вариант с pipe (docker save | ssh node sudo ctr import -)
# не используется: при пароле на sudo stdin занят образом и пароль ввести нельзя,
# а с -t нельзя передавать двоичные данные через stdin.
# ssh/scp выполняются от имени SSH-пользователя, вызвавшего sudo (его ключи и
# known_hosts); будут запрошены пароль ssh (если нет ключей) и пароль sudo на узле.
# Повторный запуск безопасен: ctr import просто перезаписывает образ.
set -euo pipefail

IMAGE="${IMAGE:-rt-demo:1.0}"
NODES="${NODES:-astra-worker1 astra-worker2}"
SSH_USER="${SSH_USER:-${SUDO_USER:-kan}}"
REMOTE_TAR="${REMOTE_TAR:-/tmp/rt-demo-image.tar}"

if [ "${EUID}" -ne 0 ]; then
    echo "ОШИБКА: скрипт нужно запускать от root: sudo $0" >&2
    exit 1
fi

for cmd in docker ctr ssh scp; do
    if ! command -v "$cmd" >/dev/null 2>&1; then
        echo "ОШИБКА: не найдена команда $cmd" >&2
        exit 1
    fi
done

if ! docker image inspect "$IMAGE" >/dev/null 2>&1; then
    echo "ОШИБКА: образ $IMAGE не найден в docker. Сначала: scripts/build-image.sh" >&2
    exit 1
fi

# ssh/scp — от имени пользователя, вызвавшего sudo (если он есть).
# Общее мастер-соединение (ControlMaster), чтобы пароль ssh спрашивался один раз на узел.
WORKDIR="$(mktemp -d /tmp/rt-demo-load.XXXXXX)"
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

AS_USER=()
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
    chown "$SUDO_USER" "$WORKDIR"
    AS_USER=(sudo -u "$SUDO_USER" -H)
fi
SSH_OPTS=(-o ControlMaster=auto -o "ControlPath=$WORKDIR/ssh-%r@%h:%p" -o ControlPersist=120)

run_ssh() { "${AS_USER[@]}" ssh "${SSH_OPTS[@]}" "$@"; }
run_scp() { "${AS_USER[@]}" scp "${SSH_OPTS[@]}" "$@"; }

LOCAL_HOST="$(hostname -s)"

echo ">>> Локальный узел $LOCAL_HOST: импорт $IMAGE в containerd (k8s.io)"
docker save "$IMAGE" | ctr -n k8s.io images import -
ctr -n k8s.io images ls -q | grep -F "rt-demo" || {
    echo "ОШИБКА: образ не появился в containerd на $LOCAL_HOST" >&2
    exit 1
}

TAR="$WORKDIR/rt-demo-image.tar"
remote_nodes=()
for node in $NODES; do
    if [ "$node" = "$LOCAL_HOST" ] || [ "$node" = "$(hostname)" ]; then
        echo ">>> $node — локальный узел, уже обработан"
        continue
    fi
    remote_nodes+=("$node")
done

if [ "${#remote_nodes[@]}" -gt 0 ]; then
    echo ">>> Сохранение $IMAGE в $TAR"
    docker save -o "$TAR" "$IMAGE"
    chmod 0644 "$TAR"
fi

for node in "${remote_nodes[@]}"; do
    echo ">>> $node: копирование образа ($SSH_USER@$node:$REMOTE_TAR)"
    run_scp "$TAR" "$SSH_USER@$node:$REMOTE_TAR"
    echo ">>> $node: импорт в containerd (потребуется пароль sudo на $node)"
    run_ssh -t "$SSH_USER@$node" \
        "sudo ctr -n k8s.io images import '$REMOTE_TAR' && rm -f '$REMOTE_TAR'"
done

echo
echo ">>> Проверка: образ rt-demo в containerd на узлах"
echo "--- $LOCAL_HOST"
ctr -n k8s.io images ls | grep -F "rt-demo"
for node in "${remote_nodes[@]}"; do
    echo "--- $node"
    run_ssh -t "$SSH_USER@$node" "sudo ctr -n k8s.io images ls | grep -F rt-demo"
done

echo
echo ">>> Готово: образ $IMAGE импортирован на все узлы."
