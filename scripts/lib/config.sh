# shellcheck shell=bash
# Конфигурация стенда: имена узлов и IP из cluster.env.
#
# Подключается только через source, сам не запускается:
#   source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
#   rt_load_config; rt_require CONTROL_IP ...; rt_validate CONTROL_IP ...
#
# Путь к файлу: ${RT_CONFIG:-<repo>/cluster.env}. Приоритет: переменная окружения >
# cluster.env. Встроенных значений по умолчанию для хостов и IP нет.
# cluster.env не исполняется (скрипты setup-nfs.sh и load-image.sh работают от root):
# он разбирается построчно как KEY=value, принимаются только ключи из белого
# списка, любая другая строка — ошибка. Файл, доступный на запись группе или
# остальным либо принадлежащий постороннему пользователю, отклоняется.
# Переменные подключающего скрипта, кроме ключей из списка, не затрагиваются.
# Все внутренние имена — с префиксом _rt_/_RT_, чтобы не задеть переменные
# подключающего скрипта (в том числе его ROOT). Безопасно под set -euo pipefail.
#
# Дубль на Python — scripts/rt_ops/clusterenv.py (для deploy/demo/teardown);
# логику и тексты сообщений менять в обоих файлах, паритет проверяет
# tests/test_ops_clusterenv.py.

# Корень репозитория — от расположения этого файла (scripts/lib/../..).
# CDPATH= — чтобы cd не искал каталог по CDPATH и ничего не печатал.
_RT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." >/dev/null && pwd)"

# Ключи файла и производные (выводятся из ключей, если не заданы явно).
_RT_KEYS=(CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST WORKER2_IP
          SSH_USER NFS_PATH NFS_NET)
_RT_DERIVED=(NFS_SERVER LAUNCHER_HOST NODE_IP NODES)
# Все ключи, которые rt_validate умеет проверять, и их тип.
declare -A _RT_TYPE=(
    [CONTROL_HOST]=host [CONTROL_IP]=host [WORKER1_HOST]=host [WORKER1_IP]=host
    [WORKER2_HOST]=host [WORKER2_IP]=host [NFS_SERVER]=host [LAUNCHER_HOST]=host
    [NODE_IP]=host [NODES]=nodes [SSH_USER]=user
    [NFS_PATH]=path [EXPORT_DIR]=path [NFS_NET]=net [EXPORT_NET]=net
)

_rt_config_file=""
_rt_config_found=0

# _rt_is_key NAME — NAME из белого списка ключей cluster.env.
_rt_is_key() {
    local _rt_k
    for _rt_k in "${_RT_KEYS[@]}" "${_RT_DERIVED[@]}"; do
        [ "$_rt_k" = "$1" ] && return 0
    done
    return 1
}

# _rt_check_perms FILE — файл не должен быть доступен на запись группе и остальным,
# владелец — текущий пользователь, root или пользователь, вызвавший sudo.
# Значения попадают в команды от root (ssh, mkdir/chmod, /etc/exports).
_rt_check_perms() {
    local _rt_mode _rt_uid
    read -r _rt_mode _rt_uid < <(stat -L -c '%a %u' -- "$1") || {
        echo "ОШИБКА: не удалось прочитать права $1" >&2; exit 1; }
    if (( 8#$_rt_mode & 8#022 )); then
        echo "ОШИБКА: $1 доступен на запись группе или остальным (права $_rt_mode); выполните: chmod go-w $1" >&2
        exit 1
    fi
    if [ "$_rt_uid" != "$EUID" ] && [ "$_rt_uid" != 0 ] && [ "$_rt_uid" != "${SUDO_UID:-}" ]; then
        echo "ОШИБКА: владелец $1 (uid $_rt_uid) — не текущий пользователь, не root и не \$SUDO_USER" >&2
        exit 1
    fi
}

# _rt_parse_file FILE — прочитать строки KEY=VALUE без исполнения файла.
# Формат: пустые строки и комментарии (#); KEY=VALUE, пробелы вокруг допустимы;
# VALUE — без пробелов, либо в "..." или '...' (содержимое берётся буквально,
# $(...), `...` и $VAR не раскрываются); после значения — необязательный « # комментарий».
# KEY — только из белого списка; присваиваются только ключи, не заданные в окружении
# (их имена переданы во втором аргументе как " KEY1 KEY2 ").
# Любая другая строка — exit 1 с номером строки.
_rt_parse_file() {
    local _rt_f=$1 _rt_skip=$2 _rt_line _rt_n=0 _rt_k _rt_v _rt_rest
    local _rt_re_kv='^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)[[:space:]]*=[[:space:]]*(.*)$'
    local _rt_re_dq='^"([^"]*)"(.*)$' _rt_re_sq="^'([^']*)'(.*)\$"
    local _rt_re_bare='^([^[:space:]"'"'"'#]*)(.*)$'
    local _rt_re_tail='^([[:space:]]+#.*|[[:space:]]*)$'
    while IFS= read -r _rt_line || [ -n "$_rt_line" ]; do
        _rt_n=$((_rt_n + 1))
        _rt_line=${_rt_line%$'\r'}
        [[ "$_rt_line" =~ ^[[:space:]]*(#.*)?$ ]] && continue
        if ! [[ "$_rt_line" =~ $_rt_re_kv ]]; then
            echo "ОШИБКА: $_rt_f:$_rt_n: ожидается KEY=value, получено: $_rt_line" >&2
            exit 1
        fi
        _rt_k=${BASH_REMATCH[1]}
        _rt_rest=${BASH_REMATCH[2]}
        if ! _rt_is_key "$_rt_k"; then
            echo "ОШИБКА: $_rt_f:$_rt_n: неизвестный ключ $_rt_k (допустимы: ${_RT_KEYS[*]} ${_RT_DERIVED[*]})" >&2
            exit 1
        fi
        if [[ "$_rt_rest" =~ $_rt_re_dq ]] || [[ "$_rt_rest" =~ $_rt_re_sq ]] \
                || [[ "$_rt_rest" =~ $_rt_re_bare ]]; then
            _rt_v=${BASH_REMATCH[1]}
            _rt_rest=${BASH_REMATCH[2]}
        fi
        if ! [[ "$_rt_rest" =~ $_rt_re_tail ]]; then
            echo "ОШИБКА: $_rt_f:$_rt_n: неверное значение $_rt_k (значение с пробелами — в кавычках, без вложенных кавычек): $_rt_line" >&2
            exit 1
        fi
        [[ "$_rt_skip" == *" $_rt_k "* ]] || printf -v "$_rt_k" '%s' "$_rt_v"
    done <"$_rt_f"
}

# rt_load_config — прочитать cluster.env с учётом окружения и вычислить производные.
# Файл не исполняется; задаются только ключи из белого списка.
rt_load_config() {
    local _rt_k _rt_skip=" "
    # 1. Запомнить ключи, уже заданные (непустыми) в окружении, — у них приоритет.
    for _rt_k in "${_RT_KEYS[@]}" "${_RT_DERIVED[@]}"; do
        [ -z "${!_rt_k:-}" ] || _rt_skip+="$_rt_k "
    done
    # 2. Прочитать файл, если он есть; ключи из окружения не трогать.
    _rt_config_file="${RT_CONFIG:-$_RT_ROOT/cluster.env}"
    _rt_config_found=0
    if [ -f "$_rt_config_file" ]; then
        _rt_config_found=1
        _rt_check_perms "$_rt_config_file"
        _rt_parse_file "$_rt_config_file" "$_rt_skip"
    fi
    # 3. Производные — только если не заданы явно.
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

# _rt_bad_format VAR ОЖИДАНИЕ — сообщение о неверном формате.
_rt_bad_format() {
    echo "ОШИБКА: неверный формат $1='${!1}' (ожидается $2)" >&2
}

# _rt_valid_path VALUE — абсолютный путь из [A-Za-z0-9._/-], не «/» и без
# компонентов «.» и «..» (значение уходит в mkdir -p / chmod 0777 от root).
_rt_valid_path() {
    local _rt_p=$1 _rt_c _rt_named=0
    [[ "$_rt_p" =~ ^/[A-Za-z0-9._/-]*$ ]] || return 1
    local IFS=/
    for _rt_c in $_rt_p; do
        case "$_rt_c" in
            .|..) return 1 ;;
            '') ;;
            *) _rt_named=1 ;;
        esac
    done
    [ "$_rt_named" -eq 1 ]
}

# rt_validate [VAR...] — проверить формат непустых значений; при ошибке exit 1.
# Проверяются только перечисленные переменные (те, что скрипт использует);
# без аргументов — все известные ключи. Формат определяется именем:
#   хосты и IP: ^[A-Za-z0-9.:-]+$; NODES — каждое слово как хост;
#   NFS_PATH, EXPORT_DIR — абсолютный путь, не «/», без «.» и «..»;
#   NFS_NET, EXPORT_NET: ^[0-9./]+$; SSH_USER: ^[a-z_][a-z0-9_-]*$.
rt_validate() {
    local _rt_k _rt_v _rt_node _rt_bad=0
    local _rt_host_re='^[A-Za-z0-9.:-]+$'
    local -a _rt_nodes=() _rt_list=("$@")
    [ $# -gt 0 ] || _rt_list=("${_RT_KEYS[@]}" "${_RT_DERIVED[@]}")
    for _rt_k in "${_rt_list[@]}"; do
        if [ -z "${_RT_TYPE[$_rt_k]+x}" ]; then
            echo "ОШИБКА: rt_validate: неизвестная переменная $_rt_k" >&2
            exit 1
        fi
        _rt_v="${!_rt_k:-}"
        [ -n "$_rt_v" ] || continue
        case "${_RT_TYPE[$_rt_k]}" in
            host)
                [[ "$_rt_v" =~ $_rt_host_re ]] \
                    || { _rt_bad_format "$_rt_k" "$_rt_host_re"; _rt_bad=1; } ;;
            nodes)
                # read -a — разбиение по словам без раскрытия шаблонов (* ? [).
                read -ra _rt_nodes <<<"$_rt_v" || true
                for _rt_node in ${_rt_nodes[@]+"${_rt_nodes[@]}"}; do
                    if ! [[ "$_rt_node" =~ $_rt_host_re ]]; then
                        echo "ОШИБКА: неверный формат $_rt_k='$_rt_v': узел '$_rt_node' (ожидается $_rt_host_re)" >&2
                        _rt_bad=1
                    fi
                done ;;
            path)
                _rt_valid_path "$_rt_v" || {
                    _rt_bad_format "$_rt_k" "абсолютный путь из [A-Za-z0-9._/-], не «/», без компонентов «.» и «..»"
                    _rt_bad=1; } ;;
            net)
                [[ "$_rt_v" =~ ^[0-9./]+$ ]] \
                    || { _rt_bad_format "$_rt_k" '^[0-9./]+$'; _rt_bad=1; } ;;
            user)
                [[ "$_rt_v" =~ ^[a-z_][a-z0-9_-]*$ ]] \
                    || { _rt_bad_format "$_rt_k" '^[a-z_][a-z0-9_-]*$'; _rt_bad=1; } ;;
        esac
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
