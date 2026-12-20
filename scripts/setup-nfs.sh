#!/usr/bin/env bash
# Общая папка для pod'ов rt-demo: NFS-сервер на control-plane узле (CONTROL_HOST)
# + nfs-common на всех узлах.
#
# Запуск (на control-plane узле, CONTROL_HOST):
#   sudo scripts/setup-nfs.sh
#
# Значения берутся из cluster.env (см. scripts/lib/config.sh); переменная окружения
# имеет приоритет над файлом. Встроенных значений по умолчанию для адресов нет:
# если значение не задано, скрипт завершается с ошибкой до изменения системы.
# Под sudo по умолчанию читается <repo>/cluster.env: sudo без -E не передаёт
# RT_CONFIG из окружения пользователя. Другой файл: sudo RT_CONFIG=/путь/cluster.env
# scripts/setup-nfs.sh (или sudo -E при экспортированном RT_CONFIG).
#
# Переменные (можно переопределить: sudo NODES="..." scripts/setup-nfs.sh):
#   EXPORT_DIR — экспортируемый каталог (по умолчанию NFS_PATH из cluster.env)
#   EXPORT_NET — сеть клиентов (по умолчанию NFS_NET из cluster.env)
#   NODES      — удалённые узлы (по умолчанию "WORKER1_HOST WORKER2_HOST" из cluster.env)
#   SSH_USER   — пользователь для ssh на узлы (по умолчанию SSH_USER из cluster.env,
#                иначе $SUDO_USER)
#
# Локальный узел настраивается без ssh. На удалённых узлах выполняется
# `ssh -t ... sudo apt-get update && sudo apt-get install -y nfs-common`
# (будут запрошены пароли ssh и sudo).
# Повторный запуск безопасен: строка экспорта добавляется только один раз.
set -euo pipefail

# shellcheck source=lib/config.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
rt_load_config
SSH_USER="${SSH_USER:-${SUDO_USER:-}}"
EXPORT_DIR="${EXPORT_DIR:-${NFS_PATH:-}}"
EXPORT_NET="${EXPORT_NET:-${NFS_NET:-}}"
rt_require SSH_USER NODES EXPORT_DIR EXPORT_NET
rt_validate
# Явные EXPORT_DIR/EXPORT_NET rt_validate не проверяет — проверяем используемые значения.
if ! [[ "$EXPORT_DIR" =~ ^/[A-Za-z0-9._/-]*$ ]]; then
    echo "ОШИБКА: EXPORT_DIR: неверный формат '$EXPORT_DIR' (ожидается абсолютный путь ^/[A-Za-z0-9._/-]*\$)" >&2
    exit 1
fi
if ! [[ "$EXPORT_NET" =~ ^[0-9./]+$ ]]; then
    echo "ОШИБКА: EXPORT_NET: неверный формат '$EXPORT_NET' (ожидается сеть вида 10.0.0.0/24, ^[0-9./]+\$)" >&2
    exit 1
fi

EXPORT_LINE="${EXPORT_DIR} ${EXPORT_NET}(rw,sync,no_subtree_check,no_root_squash)"

if [ "${EUID}" -ne 0 ]; then
    echo "ОШИБКА: скрипт нужно запускать от root: sudo $0" >&2
    exit 1
fi

WORKDIR="$(mktemp -d /tmp/rt-demo-nfs.XXXXXX)"
cleanup() { rm -rf "$WORKDIR"; }
trap cleanup EXIT

# ssh — от имени пользователя, вызвавшего sudo (его ключи и known_hosts).
AS_USER=()
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
    chown "$SUDO_USER" "$WORKDIR"
    AS_USER=(sudo -u "$SUDO_USER" -H)
fi
SSH_OPTS=(-o ControlMaster=auto -o "ControlPath=$WORKDIR/ssh-%r@%h:%p" -o ControlPersist=60)
run_ssh() { "${AS_USER[@]}" ssh "${SSH_OPTS[@]}" "$@"; }

LOCAL_HOST="$(hostname -s)"

echo ">>> $LOCAL_HOST: установка nfs-kernel-server и nfs-common"
apt-get update
apt-get install -y nfs-kernel-server nfs-common

echo ">>> $LOCAL_HOST: каталог $EXPORT_DIR (права 0777)"
mkdir -p "$EXPORT_DIR"
chmod 0777 "$EXPORT_DIR"

touch /etc/exports
if grep -qxF "$EXPORT_LINE" /etc/exports; then
    echo ">>> /etc/exports: строка экспорта уже есть"
elif grep -qE "^[[:space:]]*${EXPORT_DIR}[[:space:]]" /etc/exports; then
    echo "ОШИБКА: $EXPORT_DIR уже экспортируется с другими параметрами." >&2
    echo "  Сейчас в /etc/exports:" >&2
    grep -E "^[[:space:]]*${EXPORT_DIR}[[:space:]]" /etc/exports | sed 's/^/    /' >&2
    echo "  Ожидается:" >&2
    echo "    $EXPORT_LINE" >&2
    echo "  Исправьте /etc/exports вручную (замените строку на ожидаемую) и запустите скрипт снова." >&2
    exit 1
else
    echo ">>> /etc/exports: добавляю «$EXPORT_LINE»"
    printf '%s\n' "$EXPORT_LINE" >> /etc/exports
fi

# Имя службы: nfs-server (Debian 12 / Astra 1.8), в старых версиях — nfs-kernel-server.
if systemctl cat nfs-server.service >/dev/null 2>&1; then
    NFS_SERVICE=nfs-server
else
    NFS_SERVICE=nfs-kernel-server
fi
echo ">>> Включение и запуск службы $NFS_SERVICE"
systemctl enable --now "$NFS_SERVICE"
exportfs -ra

for node in $NODES; do
    if rt_is_local_node "$node"; then
        echo ">>> $node — локальный узел, nfs-common уже установлен"
        continue
    fi
    echo ">>> $node: установка nfs-common (потребуется пароль sudo на $node)"
    run_ssh -t "$SSH_USER@$node" 'sudo apt-get update && sudo apt-get install -y nfs-common'
done

echo
echo ">>> Проверка: showmount -e localhost"
showmount -e localhost

echo
echo ">>> Готово: $EXPORT_DIR экспортируется в $EXPORT_NET."
