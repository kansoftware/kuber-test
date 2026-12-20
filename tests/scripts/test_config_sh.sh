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
# config.sh отклоняет cluster.env, доступный на запись группе/остальным.
umask 022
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

echo "пустая переменная окружения не перекрывает файл"
run emptyenv "$WORK/full.env" 'echo "$CONTROL_IP|$SSH_USER"' CONTROL_IP= SSH_USER=
expect "значения из файла" '[ $RC -eq 0 ] && [ "$(out emptyenv)" = "10.99.0.1|tester" ]'

echo "разбор файла без исполнения"
cat >"$WORK/syntax.env" <<'EOF'

   # комментарий с отступом
CONTROL_HOST=cfgtest-cp
  CONTROL_IP = 10.99.0.1   
NODES="cfgtest-w1 cfgtest-w2"
SSH_USER='tester'
NFS_NET=10.99.0.0/24   # хвостовой комментарий
NFS_PATH="/srv/with # hash"
EOF
run syntax "$WORK/syntax.env" 'echo "[$CONTROL_HOST|$CONTROL_IP|$NODES|$SSH_USER|$NFS_NET|$NFS_PATH]"'
expect "пробелы, кавычки, комментарии" \
    '[ $RC -eq 0 ] && [ "$(out syntax)" = "[cfgtest-cp|10.99.0.1|cfgtest-w1 cfgtest-w2|tester|10.99.0.0/24|/srv/with # hash]" ]'
printf 'CONTROL_HOST="$(touch %s/pwned1)"\nCONTROL_IP="`touch %s/pwned2`"\n' "$WORK" "$WORK" >"$WORK/subst.env"
run subst "$WORK/subst.env" 'printf "%s\n" "$CONTROL_HOST"'
expect "\$(...) и \`...\` не выполняются, значение буквальное" \
    '[ $RC -eq 0 ] && [ ! -e "$WORK/pwned1" ] && [ ! -e "$WORK/pwned2" ] && has subst "\$(touch"'
printf 'CONTROL_HOST=cfgtest-cp\ntouch %s/pwned3\n' "$WORK" >"$WORK/cmd.env"
run cmd "$WORK/cmd.env" 'echo дошли'
expect "строка-команда: exit 1, номер строки, не выполнена" \
    '[ $RC -eq 1 ] && has cmd "$WORK/cmd.env:2" && ! has cmd "дошли" && [ ! -e "$WORK/pwned3" ]'
printf 'CONTROL_HOST=cfgtest-cp\nTOTAL_WORKERS=999\n' >"$WORK/unknown.env"
run unknown "$WORK/unknown.env" 'echo дошли'
expect "неизвестный ключ (TOTAL_WORKERS): exit 1 с именем ключа" \
    '[ $RC -eq 1 ] && has unknown "TOTAL_WORKERS" && ! has unknown "дошли"'
printf 'PATH=/tmp\n' >"$WORK/path.env"
run pathkey "$WORK/path.env" 'echo дошли'
expect "PATH из файла не принимается" '[ $RC -eq 1 ] && has pathkey "PATH" && ! has pathkey "дошли"'
printf 'export CONTROL_HOST=cfgtest-cp\n' >"$WORK/export.env"
run exportkw "$WORK/export.env" 'echo дошли'
expect "export KEY=... не принимается" '[ $RC -eq 1 ] && ! has exportkw "дошли"'
printf 'NODES=a b\n' >"$WORK/space.env"
run space "$WORK/space.env" 'echo дошли'
expect "пробел в значении без кавычек: exit 1" '[ $RC -eq 1 ] && has space "кавычк" && ! has space "дошли"'
printf 'NODES="a b\n' >"$WORK/quote.env"
run quote "$WORK/quote.env" 'echo дошли'
expect "незакрытая кавычка: exit 1" '[ $RC -eq 1 ] && ! has quote "дошли"'

echo "права на файл"
cp "$WORK/full.env" "$WORK/perm.env"
chmod 0666 "$WORK/perm.env"
run perm_ow "$WORK/perm.env" 'echo дошли'
expect "доступен на запись всем: exit 1 с подсказкой chmod" \
    '[ $RC -eq 1 ] && has perm_ow "chmod go-w" && ! has perm_ow "дошли"'
chmod 0664 "$WORK/perm.env"
run perm_gw "$WORK/perm.env" 'echo дошли'
expect "доступен на запись группе: exit 1" '[ $RC -eq 1 ] && ! has perm_gw "дошли"'
chmod 0644 "$WORK/perm.env"
run perm_ok "$WORK/perm.env" 'echo дошли'
expect "0644: exit 0" '[ $RC -eq 0 ] && has perm_ok "дошли"'

echo "rt_validate: только переданные ключи"
run scoped "$WORK/full.env" 'rt_validate LAUNCHER_HOST NODE_IP; echo valid' 'SSH_USER=Bad User' 'NFS_NET=x;y' NFS_PATH=/
expect "неверные неиспользуемые ключи не мешают" '[ $RC -eq 0 ] && has scoped "valid"'
run bad_user "$WORK/full.env" 'rt_validate SSH_USER; echo дошли' 'SSH_USER=Bad User'
expect "SSH_USER=\"Bad User\": exit 1" '[ $RC -eq 1 ] && has bad_user "SSH_USER" && ! has bad_user "дошли"'
run bad_net "$WORK/full.env" 'rt_validate NFS_NET; echo дошли' 'NFS_NET=10.0.0.0/24;x'
expect "NFS_NET=10.0.0.0/24;x: exit 1" '[ $RC -eq 1 ] && has bad_net "NFS_NET" && ! has bad_net "дошли"'
for p in / /../../etc /srv/./x /srv/.. // ; do
    run bad_p "$WORK/full.env" 'rt_validate NFS_PATH; echo дошли' "NFS_PATH=$p"
    expect "NFS_PATH=$p: exit 1" '[ $RC -eq 1 ] && ! has bad_p "дошли"'
done
for p in /srv/rt-shared /srv/rt-shared/ /srv/a.b/..c; do
    run ok_p "$WORK/full.env" 'rt_validate NFS_PATH; echo valid' "NFS_PATH=$p"
    expect "NFS_PATH=$p: допустим" '[ $RC -eq 0 ] && has ok_p "valid"'
done
run export_vars "$WORK/full.env" 'EXPORT_DIR=/srv/../x EXPORT_NET=10.0.0.0/8; rt_validate EXPORT_DIR EXPORT_NET; echo дошли'
expect "EXPORT_DIR проверяется как путь" '[ $RC -eq 1 ] && has export_vars "EXPORT_DIR" && ! has export_vars "дошли"'
run export_net "$WORK/full.env" 'EXPORT_DIR=/srv/x EXPORT_NET="a b"; rt_validate EXPORT_DIR EXPORT_NET; echo дошли'
expect "EXPORT_NET проверяется как сеть" '[ $RC -eq 1 ] && has export_net "EXPORT_NET" && ! has export_net "дошли"'
run unknown_v "$WORK/full.env" 'rt_validate TOTAL_WORKERS; echo дошли'
expect "rt_validate с неизвестным именем: exit 1" '[ $RC -eq 1 ] && ! has unknown_v "дошли"'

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
