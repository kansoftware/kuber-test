#!/usr/bin/env bash
# Импорт образа rt-demo в containerd (namespace k8s.io) на всех узлах кластера.
#
# Запуск (на control-plane узле, CONTROL_HOST, где есть docker и собран образ):
#   sudo scripts/load-image.sh
#
# Узлы и пользователь ssh берутся из cluster.env (см. scripts/lib/config.sh);
# переменная окружения имеет приоритет над файлом. Встроенных значений по умолчанию
# для адресов нет: если значение не задано, скрипт завершается с ошибкой до
# обращения к узлам. Под sudo по умолчанию читается <repo>/cluster.env: sudo без -E
# не передаёт RT_CONFIG из окружения пользователя. Другой файл:
# sudo RT_CONFIG=/путь/cluster.env scripts/load-image.sh (или sudo -E при
# экспортированном RT_CONFIG).
#
# Переменные (можно переопределить: sudo IMAGE=... NODES="..." scripts/load-image.sh):
#   IMAGE     — образ docker (по умолчанию rt-demo:1.0)
#   NODES     — удалённые узлы (по умолчанию "WORKER1_HOST WORKER2_HOST" из cluster.env)
#   SSH_USER  — пользователь для ssh/scp на узлы (по умолчанию SSH_USER из cluster.env,
#               иначе $SUDO_USER)
#   CONTAINERD_ADDRESS — сокет containerd, который использует kubelet
#               (по умолчанию /run/containerd/containerd.sock). Адрес задаётся
#               явно: ctr из пакета k3s по умолчанию ищет /run/k3s/containerd/...
#               и импортировал бы образ не в тот containerd.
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

# shellcheck source=lib/config.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
rt_load_config
SSH_USER="${SSH_USER:-${SUDO_USER:-}}"
rt_require SSH_USER NODES
rt_validate SSH_USER NODES

IMAGE="${IMAGE:-rt-demo:1.0}"
REMOTE_TAR="${REMOTE_TAR:-/tmp/rt-demo-image.tar}"
CONTAINERD_ADDRESS="${CONTAINERD_ADDRESS:-/run/containerd/containerd.sock}"
# Команда ctr с явным сокетом и namespace kubelet'а: массив — для локального
# запуска, строка — для команды, передаваемой на узел через ssh.
CTR=(ctr --address "$CONTAINERD_ADDRESS" -n k8s.io)
CTR_REMOTE="ctr --address $CONTAINERD_ADDRESS -n k8s.io"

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

if [ ! -S "$CONTAINERD_ADDRESS" ]; then
    echo "ОШИБКА: нет сокета containerd $CONTAINERD_ADDRESS на $LOCAL_HOST" >&2
    echo "Укажите нужный: sudo CONTAINERD_ADDRESS=... $0" >&2
    exit 1
fi

echo ">>> Локальный узел $LOCAL_HOST: импорт $IMAGE в containerd (k8s.io)"
docker save "$IMAGE" | "${CTR[@]}" images import -
"${CTR[@]}" images ls -q | grep -F "rt-demo" || {
    echo "ОШИБКА: образ не появился в containerd на $LOCAL_HOST" >&2
    exit 1
}

TAR="$WORKDIR/rt-demo-image.tar"
remote_nodes=()
for node in $NODES; do
    if rt_is_local_node "$node"; then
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
    # Проверка сокета, импорт и сразу проверка — один вызов sudo на узел.
    # Архив удаляется в любом случае (при повторном запуске копируется заново).
    run_ssh -t "$SSH_USER@$node" "sudo sh -c '
        if [ ! -S $CONTAINERD_ADDRESS ]; then
            echo \"ОШИБКА: нет сокета containerd $CONTAINERD_ADDRESS на $node\" >&2
            rm -f $REMOTE_TAR; exit 1
        fi
        $CTR_REMOTE images import $REMOTE_TAR; rc=\$?
        rm -f $REMOTE_TAR
        [ \$rc -eq 0 ] || exit \$rc
        $CTR_REMOTE images ls | grep -F rt-demo'"
done

echo
echo ">>> Готово: образ $IMAGE импортирован на все узлы."
