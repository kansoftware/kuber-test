#!/usr/bin/env bash
# Проверка scripts/lib/config.sh без сети и кластера.
#
#   tests/scripts/test_config_sh.sh — все проверки; exit 0, если все прошли
#
# Каждая проверка идёт в отдельном подшелле: ключи конфигурации из окружения
# снимаются, конфиг берётся из временного файла через RT_CONFIG — настоящий
# cluster.env и окружение разработчика на результат не влияют.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
LIB="$ROOT/scripts/lib/config.sh"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

UNSET=()
for k in CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST WORKER2_IP \
         SSH_USER NFS_PATH NFS_NET NFS_SERVER LAUNCHER_HOST NODE_IP NODES RT_CONFIG ROOT; do
    UNSET+=(-u "$k")
done

# Тестовые значения заведомо не совпадают с именами реальных машин.
cat >"$WORK/full.env" <<'EOF'
CONTROL_HOST=cfgtest-cp
CONTROL_IP=10.99.0.1
WORKER1_HOST=cfgtest-w1
WORKER1_IP=10.99.0.2
WORKER2_HOST=cfgtest-w2
WORKER2_IP=10.99.0.3
SSH_USER=tester
NFS_PATH=/srv/cfgtest
NFS_NET=10.99.0.0/24
EOF

PASS=0; FAIL=0
# expect <описание> <условие> — проверка харнесса.
expect() {
    if eval "$2"; then
        PASS=$((PASS + 1)); echo "  ok   $1"
    else
        FAIL=$((FAIL + 1)); echo "  FAIL $1"
    fi
}
# run <имя> <конфиг> <код> [VAR=знач ...] — выполнить <код> после rt_load_config
# в чистом подшелле с set -euo pipefail; вывод в $WORK/<имя>.out, код в RC.
run() {
    local name=$1 cfg=$2 code=$3; shift 3
    env "${UNSET[@]}" "$@" RT_CONFIG="$cfg" bash -c '
        set -euo pipefail
        source "$1"
        rt_load_config
        eval "$2"
    ' _ "$LIB" "$code" >"$WORK/$name.out" 2>&1
    RC=$?
}
has() { grep -qF -- "$2" "$WORK/$1.out"; }
out() { cat "$WORK/$1.out"; }

echo "значения из файла"
run file "$WORK/full.env" 'echo "$CONTROL_HOST|$CONTROL_IP|$WORKER2_IP|$SSH_USER|$NFS_PATH|$NFS_NET"'
expect "exit 0" '[ $RC -eq 0 ]'
expect "все ключи прочитаны" '[ "$(out file)" = "cfgtest-cp|10.99.0.1|10.99.0.3|tester|/srv/cfgtest|10.99.0.0/24" ]'

echo "env перекрывает файл"
run envwins "$WORK/full.env" 'echo "$CONTROL_IP|$SSH_USER|$WORKER1_HOST"' CONTROL_IP=10.88.0.1 SSH_USER=other
expect "exit 0" '[ $RC -eq 0 ]'
expect "CONTROL_IP и SSH_USER из env, остальное из файла" '[ "$(out envwins)" = "10.88.0.1|other|cfgtest-w1" ]'

echo "производные значения"
run derived "$WORK/full.env" 'echo "$NFS_SERVER|$LAUNCHER_HOST|$NODE_IP|$NODES"'
expect "выведены из CONTROL_IP, WORKER1_IP, WORKER*_HOST" \
    '[ "$(out derived)" = "10.99.0.1|10.99.0.1|10.99.0.2|cfgtest-w1 cfgtest-w2" ]'
run derived_envip "$WORK/full.env" 'echo "$NFS_SERVER|$LAUNCHER_HOST"' CONTROL_IP=10.55.0.1
expect "CONTROL_IP только в env (в файле другой) — NFS_SERVER из env" '[ "$(out derived_envip)" = "10.55.0.1|10.55.0.1" ]'
run derived_env "$WORK/full.env" 'echo "$NFS_SERVER|$LAUNCHER_HOST|$NODE_IP|$NODES"' \
    NFS_SERVER=nfs-box LAUNCHER_HOST=10.77.0.1 NODE_IP=10.77.0.2 NODES=solo
expect "явно заданные в env производные не перезаписаны" '[ "$(out derived_env)" = "nfs-box|10.77.0.1|10.77.0.2|solo" ]'
{ cat "$WORK/full.env"; echo "NFS_SERVER=nfs-file"; echo "NODES=only-one"; } >"$WORK/derived.env"
run derived_file "$WORK/derived.env" 'echo "$NFS_SERVER|$LAUNCHER_HOST|$NODES"'
expect "явно заданные в файле производные не перезаписаны" '[ "$(out derived_file)" = "nfs-file|10.99.0.1|only-one" ]'
printf 'WORKER2_HOST=cfgtest-w2\n' >"$WORK/w2only.env"
run nodes_one "$WORK/w2only.env" 'echo "[$NODES]"'
expect "NODES из одного WORKER2_HOST — без лишних пробелов" '[ "$(out nodes_one)" = "[cfgtest-w2]" ]'
printf 'CONTROL_HOST=cfgtest-cp\n' >"$WORK/noworkers.env"
run nodes_none "$WORK/noworkers.env" 'echo "[${NODES:-}]"'
expect "без WORKER*_HOST NODES пуст" '[ "$(out nodes_none)" = "[]" ]'

echo "нет файла"
run missing "$WORK/nope.env" 'rt_require CONTROL_IP SSH_USER; echo дошли'
expect "rt_require: exit 1" '[ $RC -eq 1 ]'
expect "rt_require: не дошли дальше" '! has missing "дошли"'
expect "rt_require: имя переменной и путь" 'has missing "ОШИБКА: не задано CONTROL_IP (файл $WORK/nope.env не найден)"'
expect "rt_require: подсказка с командой cp" \
    'has missing "; скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)"'
run envonly "$WORK/nope.env" 'rt_require CONTROL_IP; echo "ok $CONTROL_IP"' CONTROL_IP=10.66.0.1
expect "значение только из env, файла нет: exit 0" '[ $RC -eq 0 ] && [ "$(out envonly)" = "ok 10.66.0.1" ]'
run nokey "$WORK/noworkers.env" 'rt_require CONTROL_HOST WORKER1_IP'
expect "ключа нет в файле: exit 1 и «в <путь> нет» с командой cp" \
    '[ $RC -eq 1 ] && has nokey "ОШИБКА: не задано WORKER1_IP (в $WORK/noworkers.env нет WORKER1_IP); скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)"'

echo "rt_validate"
run valid "$WORK/full.env" 'rt_validate; echo valid'
expect "корректные значения: exit 0" '[ $RC -eq 0 ] && has valid "valid"'
run bad_path "$WORK/full.env" 'rt_validate; echo дошли' NFS_PATH=rel/path
expect "NFS_PATH=rel/path: exit 1 с именем и значением" \
    '[ $RC -eq 1 ] && has bad_path "NFS_PATH" && has bad_path "rel/path" && ! has bad_path "дошли"'
run bad_ip "$WORK/full.env" 'rt_validate; echo дошли' 'CONTROL_IP=a|b'
expect "CONTROL_IP=a|b: exit 1 с именем и значением" \
    '[ $RC -eq 1 ] && has bad_ip "CONTROL_IP" && has bad_ip "a|b" && ! has bad_ip "дошли"'
run bad_nodes "$WORK/full.env" 'rt_validate; echo дошли' 'NODES=ok bad|x'
expect "NODES=\"ok bad|x\": exit 1 с именем и значением" \
    '[ $RC -eq 1 ] && has bad_nodes "NODES" && has bad_nodes "bad|x" && ! has bad_nodes "дошли"'
run empty_ok "$WORK/nope.env" 'rt_validate; echo valid'
expect "пустые значения не проверяются" '[ $RC -eq 0 ] && has empty_ok "valid"'

echo "rt_is_local_node"
run local "$WORK/full.env" '
    rt_is_local_node "$CONTROL_HOST" && echo cp-host
    rt_is_local_node "$CONTROL_IP" && echo cp-ip
    rt_is_local_node "$(hostname -s)" && echo short
    rt_is_local_node "$WORKER1_HOST" || echo w1-remote
    rt_is_local_node "" || echo empty-remote'
expect "истина для CONTROL_HOST" 'has local "cp-host"'
expect "истина для CONTROL_IP" 'has local "cp-ip"'
expect "истина для hostname -s" 'has local "short"'
expect "ложь для WORKER1_HOST" 'has local "w1-remote"'
expect "ложь для пустого имени" 'has local "empty-remote"'
expect "без вывода и exit 0" '[ $RC -eq 0 ] && [ "$(out local)" = "$(printf "cp-host\ncp-ip\nshort\nw1-remote\nempty-remote")" ]'

echo "не трогает ROOT вызывающего"
run root "$WORK/full.env" 'echo "$ROOT"' ROOT=/caller/root
expect "ROOT сохранён" '[ "$(out root)" = "/caller/root" ]'

echo
echo "Итого: пройдено $PASS, не пройдено $FAIL"
[ "$FAIL" -eq 0 ]
