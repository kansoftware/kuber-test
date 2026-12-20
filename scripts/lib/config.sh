# shellcheck shell=bash
# Конфигурация стенда: имена узлов и IP из cluster.env.
#
# Подключается только через source, сам не запускается:
#   source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
#   rt_load_config; rt_require CONTROL_IP ...; rt_validate
#
# Путь к файлу: ${RT_CONFIG:-<repo>/cluster.env}. Приоритет: переменная окружения >
# cluster.env. Встроенных значений по умолчанию для хостов и IP нет.
# Все внутренние имена — с префиксом _rt_/_RT_, чтобы не задеть переменные
# подключающего скрипта (в том числе его ROOT). Безопасно под set -euo pipefail.

# Корень репозитория — от расположения этого файла (scripts/lib/../..).
# CDPATH= — чтобы cd не искал каталог по CDPATH и ничего не печатал.
_RT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." >/dev/null && pwd)"

# Ключи файла и производные (выводятся из ключей, если не заданы явно).
_RT_KEYS=(CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST WORKER2_IP
          SSH_USER NFS_PATH NFS_NET)
_RT_DERIVED=(NFS_SERVER LAUNCHER_HOST NODE_IP NODES)
# Ключи, которые проверяются как хост или IP.
_RT_HOST_KEYS=(CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST WORKER2_IP
               NFS_SERVER LAUNCHER_HOST NODE_IP)

_rt_config_file=""
_rt_config_found=0

# rt_load_config — прочитать cluster.env с учётом окружения и вычислить производные.
rt_load_config() {
    local _rt_k
    local -a _rt_env=()
    # 1. Запомнить значения, уже заданные (непустыми) в окружении.
    for _rt_k in "${_RT_KEYS[@]}" "${_RT_DERIVED[@]}"; do
        if [ -n "${!_rt_k:-}" ]; then
            _rt_env+=("$_rt_k=${!_rt_k}")
        fi
    done
    # 2. Прочитать файл, если он есть.
    _rt_config_file="${RT_CONFIG:-$_RT_ROOT/cluster.env}"
    _rt_config_found=0
    if [ -f "$_rt_config_file" ]; then
        _rt_config_found=1
        # shellcheck source=/dev/null
        source "$_rt_config_file"
    fi
    # 3. Вернуть значения из окружения — у них приоритет над файлом.
    for _rt_k in ${_rt_env[@]+"${_rt_env[@]}"}; do
        printf -v "${_rt_k%%=*}" '%s' "${_rt_k#*=}"
    done
    # 4. Производные — только если не заданы явно.
    [ -n "${NFS_SERVER:-}" ] || NFS_SERVER="${CONTROL_IP:-}"
    [ -n "${LAUNCHER_HOST:-}" ] || LAUNCHER_HOST="${CONTROL_IP:-}"
    [ -n "${NODE_IP:-}" ] || NODE_IP="${WORKER1_IP:-}"
    if [ -z "${NODES:-}" ]; then
        NODES="${WORKER1_HOST:-}${WORKER1_HOST:+${WORKER2_HOST:+ }}${WORKER2_HOST:-}"
    fi
    return 0
}

# rt_require VAR... — exit 1 с подсказкой, если хоть одна переменная пуста.
rt_require() {
    local _rt_k _rt_file="${_rt_config_file:-${RT_CONFIG:-$_RT_ROOT/cluster.env}}" _rt_bad=0
    for _rt_k in "$@"; do
        [ -z "${!_rt_k:-}" ] || continue
        if [ "$_rt_config_found" = "1" ]; then
            echo "ОШИБКА: не задано $_rt_k (в $_rt_file нет $_rt_k); скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)" >&2
        else
            echo "ОШИБКА: не задано $_rt_k (файл $_rt_file не найден); скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)" >&2
        fi
        _rt_bad=1
    done
    [ "$_rt_bad" -eq 0 ] || exit 1
}

# _rt_check VAR REGEX — непустое значение VAR должно подходить под REGEX.
_rt_check() {
    local _rt_v="${!1:-}"
    [ -n "$_rt_v" ] || return 0
    [[ "$_rt_v" =~ $2 ]] && return 0
    echo "ОШИБКА: неверный формат $1='$_rt_v' (ожидается $2)" >&2
    return 1
}

# rt_validate — проверить формат непустых значений; при ошибке exit 1.
rt_validate() {
    local _rt_k _rt_node _rt_bad=0
    local _rt_host_re='^[A-Za-z0-9.:-]+$'
    local -a _rt_nodes=()
    for _rt_k in "${_RT_HOST_KEYS[@]}"; do
        _rt_check "$_rt_k" "$_rt_host_re" || _rt_bad=1
    done
    _rt_check NFS_PATH '^/[A-Za-z0-9._/-]*$' || _rt_bad=1
    _rt_check NFS_NET '^[0-9./]+$' || _rt_bad=1
    _rt_check SSH_USER '^[a-z_][a-z0-9_-]*$' || _rt_bad=1
    # read -a — разбиение по словам без раскрытия шаблонов (* ? [).
    read -ra _rt_nodes <<<"${NODES:-}" || true
    for _rt_node in ${_rt_nodes[@]+"${_rt_nodes[@]}"}; do
        if ! [[ "$_rt_node" =~ $_rt_host_re ]]; then
            echo "ОШИБКА: неверный формат NODES='$NODES': узел '$_rt_node' (ожидается $_rt_host_re)" >&2
            _rt_bad=1
        fi
    done
    [ "$_rt_bad" -eq 0 ] || exit 1
}

# rt_is_local_node NODE — истина, если NODE — это текущая машина
# (hostname -s, hostname, CONTROL_HOST или CONTROL_IP). Ничего не выводит.
rt_is_local_node() {
    local _rt_n="${1:-}" _rt_c
    [ -n "$_rt_n" ] || return 1
    for _rt_c in "$(hostname -s 2>/dev/null || true)" "$(hostname 2>/dev/null || true)" \
                 "${CONTROL_HOST:-}" "${CONTROL_IP:-}"; do
        [ -n "$_rt_c" ] && [ "$_rt_n" = "$_rt_c" ] && return 0
    done
    return 1
}
