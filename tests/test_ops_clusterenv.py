"""Тесты rt_ops.clusterenv и паритета со scripts/lib/config.sh.

Случаи собраны в таблицу :data:`CASES` (перенос проверок
прежнего bash-теста config.sh, по одному случаю на каждый ``expect``,
плюс дополнительные). Каждый случай:

* :class:`ClusterEnvCases` — прогоняется через Python и сверяется с
  ожидаемыми stdout, кодом выхода и stderr;
* :class:`ConfigShParity` — прогоняется через bash
  (``source scripts/lib/config.sh; rt_load_config; rt_require …;
  rt_validate …; printf …``) и через Python, stdout, код и stderr
  должны совпасть. Без bash класс пропускается.

Конфиг пишется во временный файл, путь передаётся через RT_CONFIG; env
задаётся явно, настоящий cluster.env и окружение разработчика не
используются. Проверки владельца файла — только в Python (в bash их не
воспроизвести без root): stat и euid подменяются параметрами load.
"""

import io
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import _path  # noqa: F401  # импорт ради побочного эффекта: scripts/ в sys.path
from rt_ops import clusterenv
from rt_ops.errors import OpsError

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "scripts" / "lib" / "config.sh"

# Тестовые значения заведомо не совпадают с именами реальных машин.
FULL = """\
CONTROL_HOST=cfgtest-cp
CONTROL_IP=10.99.0.1
WORKER1_HOST=cfgtest-w1
WORKER1_IP=10.99.0.2
WORKER2_HOST=cfgtest-w2
WORKER2_IP=10.99.0.3
SSH_USER=tester
NFS_PATH=/srv/cfgtest
NFS_NET=10.99.0.0/24
"""

SYNTAX = """\

   # комментарий с отступом
CONTROL_HOST=cfgtest-cp
  CONTROL_IP = 10.99.0.1
NODES="cfgtest-w1 cfgtest-w2"
SSH_USER='tester'
NFS_NET=10.99.0.0/24   # хвостовой комментарий
NFS_PATH="/srv/with # hash"
"""

# Отметка «дошли» и значения: printf '%s\n' "дошли:${A:-}|${B:-}".
REACHED = "дошли:"
CP_HINT = (
    "; скопируйте cluster.env.example в cluster.env"
    " (cp cluster.env.example cluster.env)"
)
ALLOWED = (
    "CONTROL_HOST CONTROL_IP WORKER1_HOST WORKER1_IP WORKER2_HOST"
    " WORKER2_IP SSH_USER NFS_PATH NFS_NET NFS_SERVER LAUNCHER_HOST"
    " NODE_IP NODES"
)
HOST_RE = "^[A-Za-z0-9.:-]+$"
PATH_EXP = (
    "абсолютный путь из [A-Za-z0-9._/-], не «/», без компонентов «.» и «..»"
)


@dataclass(frozen=True)
class Case:
    """Случай таблицы: конфиг, env, вызовы и ожидаемый результат.

    ``file`` — содержимое конфига (None — файла нет), ``mode`` — права.
    ``extra`` — переменные, заданные скриптом после rt_load_config
    (EXPORT_DIR/EXPORT_NET). ``validate`` None — не вызывать, ``()`` —
    без аргументов (все ключи). ``out``/``err`` — ожидаемые stdout и
    stderr, ``{path}`` и ``{dir}`` подставляются; ``out`` None — отметка
    «дошли» не печатается.
    """

    name: str
    expect: str
    file: str | None = FULL
    env: Mapping[str, str] = field(default_factory=dict)
    mode: int = 0o644
    extra: Mapping[str, str] = field(default_factory=dict)
    require: tuple[str, ...] = ()
    validate: tuple[str, ...] | None = None
    show: tuple[str, ...] = ()
    rc: int = 0
    out: str | None = ""
    err: str = ""


def _bad(key: str, value: str, expected: str) -> str:
    """Строка stderr rt_validate о неверном формате."""
    return f"ОШИБКА: неверный формат {key}='{value}' (ожидается {expected})\n"


def _bad_paths() -> list[Case]:
    """NFS_PATH, которые rt_validate отклоняет."""
    return [
        Case(
            name=f"bad_path_{i}",
            expect=f"NFS_PATH={p}: exit 1",
            env={"NFS_PATH": p},
            validate=("NFS_PATH",),
            rc=1,
            out=None,
            err=_bad("NFS_PATH", p, PATH_EXP),
        )
        for i, p in enumerate(["/", "/../../etc", "/srv/./x", "/srv/..", "//"])
    ]


def _ok_paths() -> list[Case]:
    """NFS_PATH, которые rt_validate принимает."""
    return [
        Case(
            name=f"ok_path_{i}",
            expect=f"NFS_PATH={p}: допустим",
            env={"NFS_PATH": p},
            validate=("NFS_PATH",),
        )
        for i, p in enumerate(
            ["/srv/rt-shared", "/srv/rt-shared/", "/srv/a.b/..c"]
        )
    ]


CASES: list[Case] = [
    # --- значения из файла и окружения ---
    Case(
        name="file",
        expect="exit 0; все ключи прочитаны",
        show=(
            "CONTROL_HOST",
            "CONTROL_IP",
            "WORKER2_IP",
            "SSH_USER",
            "NFS_PATH",
            "NFS_NET",
        ),
        out="cfgtest-cp|10.99.0.1|10.99.0.3|tester|/srv/cfgtest|10.99.0.0/24",
    ),
    Case(
        name="envwins",
        expect="exit 0; CONTROL_IP и SSH_USER из env, остальное из файла",
        env={"CONTROL_IP": "10.88.0.1", "SSH_USER": "other"},
        show=("CONTROL_IP", "SSH_USER", "WORKER1_HOST"),
        out="10.88.0.1|other|cfgtest-w1",
    ),
    Case(
        name="derived",
        expect="выведены из CONTROL_IP, WORKER1_IP, WORKER*_HOST",
        show=("NFS_SERVER", "LAUNCHER_HOST", "NODE_IP", "NODES"),
        out="10.99.0.1|10.99.0.1|10.99.0.2|cfgtest-w1 cfgtest-w2",
    ),
    Case(
        name="derived_envip",
        expect="CONTROL_IP только в env (в файле другой) — NFS_SERVER из env",
        env={"CONTROL_IP": "10.55.0.1"},
        show=("NFS_SERVER", "LAUNCHER_HOST"),
        out="10.55.0.1|10.55.0.1",
    ),
    Case(
        name="derived_env",
        expect="явно заданные в env производные не перезаписаны",
        env={
            "NFS_SERVER": "nfs-box",
            "LAUNCHER_HOST": "10.77.0.1",
            "NODE_IP": "10.77.0.2",
            "NODES": "solo",
        },
        show=("NFS_SERVER", "LAUNCHER_HOST", "NODE_IP", "NODES"),
        out="nfs-box|10.77.0.1|10.77.0.2|solo",
    ),
    Case(
        name="derived_file",
        expect="явно заданные в файле производные не перезаписаны",
        file=FULL + "NFS_SERVER=nfs-file\nNODES=only-one\n",
        show=("NFS_SERVER", "LAUNCHER_HOST", "NODES"),
        out="nfs-file|10.99.0.1|only-one",
    ),
    Case(
        name="nodes_one",
        expect="NODES из одного WORKER2_HOST — без лишних пробелов",
        file="WORKER2_HOST=cfgtest-w2\n",
        show=("NODES",),
        out="cfgtest-w2",
    ),
    Case(
        name="nodes_none",
        expect="без WORKER*_HOST NODES пуст",
        file="CONTROL_HOST=cfgtest-cp\n",
        show=("NODES",),
        out="",
    ),
    Case(
        name="emptyenv",
        expect="пустая переменная окружения не перекрывает файл",
        env={"CONTROL_IP": "", "SSH_USER": ""},
        show=("CONTROL_IP", "SSH_USER"),
        out="10.99.0.1|tester",
    ),
    # --- rt_require ---
    Case(
        name="missing",
        expect=(
            "rt_require: exit 1; не дошли дальше; имя переменной и путь;"
            " подсказка с командой cp"
        ),
        file=None,
        require=("CONTROL_IP", "SSH_USER"),
        rc=1,
        out=None,
        err=(
            "ОШИБКА: не задано CONTROL_IP (файл {path} не найден)"
            + CP_HINT
            + "\nОШИБКА: не задано SSH_USER (файл {path} не найден)"
            + CP_HINT
            + "\n"
        ),
    ),
    Case(
        name="envonly",
        expect="значение только из env, файла нет: exit 0",
        file=None,
        env={"CONTROL_IP": "10.66.0.1"},
        require=("CONTROL_IP",),
        show=("CONTROL_IP",),
        out="10.66.0.1",
    ),
    Case(
        name="nokey",
        expect="ключа нет в файле: exit 1 и «в <путь> нет» с командой cp",
        file="CONTROL_HOST=cfgtest-cp\n",
        require=("CONTROL_HOST", "WORKER1_IP"),
        rc=1,
        out=None,
        err="ОШИБКА: не задано WORKER1_IP (в {path} нет WORKER1_IP)"
        + CP_HINT
        + "\n",
    ),
    # --- rt_validate ---
    Case(name="valid", expect="корректные значения: exit 0", validate=()),
    Case(
        name="bad_path",
        expect="NFS_PATH=rel/path: exit 1 с именем и значением",
        env={"NFS_PATH": "rel/path"},
        validate=(),
        rc=1,
        out=None,
        err=_bad("NFS_PATH", "rel/path", PATH_EXP),
    ),
    Case(
        name="bad_ip",
        expect="CONTROL_IP=a|b: exit 1 с именем и значением",
        env={"CONTROL_IP": "a|b"},
        validate=(),
        rc=1,
        out=None,
        # NFS_SERVER и LAUNCHER_HOST выведены из CONTROL_IP — тоже неверны.
        err=(
            _bad("CONTROL_IP", "a|b", HOST_RE)
            + _bad("NFS_SERVER", "a|b", HOST_RE)
            + _bad("LAUNCHER_HOST", "a|b", HOST_RE)
        ),
    ),
    Case(
        name="bad_nodes",
        expect='NODES="ok bad|x": exit 1 с именем и значением',
        env={"NODES": "ok bad|x"},
        validate=(),
        rc=1,
        out=None,
        err=(
            "ОШИБКА: неверный формат NODES='ok bad|x': узел 'bad|x'"
            f" (ожидается {HOST_RE})\n"
        ),
    ),
    Case(
        name="empty_ok",
        expect="пустые значения не проверяются",
        file=None,
        validate=(),
    ),
    Case(
        name="scoped",
        expect="неверные неиспользуемые ключи не мешают",
        env={"SSH_USER": "Bad User", "NFS_NET": "x;y", "NFS_PATH": "/"},
        validate=("LAUNCHER_HOST", "NODE_IP"),
    ),
    Case(
        name="bad_user",
        expect='SSH_USER="Bad User": exit 1',
        env={"SSH_USER": "Bad User"},
        validate=("SSH_USER",),
        rc=1,
        out=None,
        err=_bad("SSH_USER", "Bad User", "^[a-z_][a-z0-9_-]*$"),
    ),
    Case(
        name="bad_net",
        expect="NFS_NET=10.0.0.0/24;x: exit 1",
        env={"NFS_NET": "10.0.0.0/24;x"},
        validate=("NFS_NET",),
        rc=1,
        out=None,
        err=_bad("NFS_NET", "10.0.0.0/24;x", "^[0-9./]+$"),
    ),
    *_bad_paths(),
    *_ok_paths(),
    Case(
        name="export_vars",
        expect="EXPORT_DIR проверяется как путь",
        extra={"EXPORT_DIR": "/srv/../x", "EXPORT_NET": "10.0.0.0/8"},
        validate=("EXPORT_DIR", "EXPORT_NET"),
        rc=1,
        out=None,
        err=_bad("EXPORT_DIR", "/srv/../x", PATH_EXP),
    ),
    Case(
        name="export_net",
        expect="EXPORT_NET проверяется как сеть",
        extra={"EXPORT_DIR": "/srv/x", "EXPORT_NET": "a b"},
        validate=("EXPORT_DIR", "EXPORT_NET"),
        rc=1,
        out=None,
        err=_bad("EXPORT_NET", "a b", "^[0-9./]+$"),
    ),
    Case(
        name="unknown_v",
        expect="rt_validate с неизвестным именем: exit 1",
        validate=("TOTAL_WORKERS",),
        rc=1,
        out=None,
        err="ОШИБКА: rt_validate: неизвестная переменная TOTAL_WORKERS\n",
    ),
    # --- разбор файла без исполнения ---
    Case(
        name="syntax",
        expect="пробелы, кавычки, комментарии",
        file=SYNTAX,
        show=(
            "CONTROL_HOST",
            "CONTROL_IP",
            "NODES",
            "SSH_USER",
            "NFS_NET",
            "NFS_PATH",
        ),
        out=(
            "cfgtest-cp|10.99.0.1|cfgtest-w1 cfgtest-w2|tester"
            "|10.99.0.0/24|/srv/with # hash"
        ),
    ),
    Case(
        name="subst",
        expect="$(...) и `...` не выполняются, значение буквальное",
        file=(
            'CONTROL_HOST="$(touch {dir}/pwned1)"\n'
            'CONTROL_IP="`touch {dir}/pwned2`"\n'
        ),
        show=("CONTROL_HOST", "CONTROL_IP"),
        out="$(touch {dir}/pwned1)|`touch {dir}/pwned2`",
    ),
    Case(
        name="cmd",
        expect="строка-команда: exit 1, номер строки, не выполнена",
        file="CONTROL_HOST=cfgtest-cp\ntouch {dir}/pwned3\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:2: ожидается KEY=value, получено:"
            " touch {dir}/pwned3\n"
        ),
    ),
    Case(
        name="unknown",
        expect="неизвестный ключ (TOTAL_WORKERS): exit 1 с именем ключа",
        file="CONTROL_HOST=cfgtest-cp\nTOTAL_WORKERS=999\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:2: неизвестный ключ TOTAL_WORKERS"
            f" (допустимы: {ALLOWED})\n"
        ),
    ),
    Case(
        name="pathkey",
        expect="PATH из файла не принимается",
        file="PATH=/tmp\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: неизвестный ключ PATH"
            f" (допустимы: {ALLOWED})\n"
        ),
    ),
    Case(
        name="exportkw",
        expect="export KEY=... не принимается",
        file="export CONTROL_HOST=cfgtest-cp\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: ожидается KEY=value, получено:"
            " export CONTROL_HOST=cfgtest-cp\n"
        ),
    ),
    Case(
        name="space",
        expect="пробел в значении без кавычек: exit 1",
        file="NODES=a b\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: неверное значение NODES (значение с"
            " пробелами — в кавычках, без вложенных кавычек): NODES=a b\n"
        ),
    ),
    Case(
        name="quote",
        expect="незакрытая кавычка: exit 1",
        file='NODES="a b\n',
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: неверное значение NODES (значение с"
            ' пробелами — в кавычках, без вложенных кавычек): NODES="a b\n'
        ),
    ),
    # --- права на файл ---
    Case(
        name="perm_ow",
        expect="доступен на запись всем: exit 1 с подсказкой chmod",
        mode=0o666,
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path} доступен на запись группе или остальным"
            " (права 666); выполните: chmod go-w {path}\n"
        ),
    ),
    Case(
        name="perm_gw",
        expect="доступен на запись группе: exit 1",
        mode=0o664,
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path} доступен на запись группе или остальным"
            " (права 664); выполните: chmod go-w {path}\n"
        ),
    ),
    Case(name="perm_ok", expect="0644: exit 0", mode=0o644),
    # --- дополнительные случаи (не было в прежнем bash-тесте) ---
    Case(
        name="crlf",
        expect="CRLF: \\r в конце строки отбрасывается",
        file="CONTROL_HOST=cfgtest-cp\r\nSSH_USER='tester'  # c\r\n",
        show=("CONTROL_HOST", "SSH_USER"),
        out="cfgtest-cp|tester",
    ),
    Case(
        name="no_final_newline",
        expect="последняя строка без перевода строки читается",
        file="CONTROL_HOST=cfgtest-cp\nCONTROL_IP=10.99.0.1",
        show=("CONTROL_HOST", "CONTROL_IP"),
        out="cfgtest-cp|10.99.0.1",
    ),
    Case(
        name="empty_value_dup",
        expect="KEY= — пустое значение; повтор ключа — последнее значение",
        file="CONTROL_IP=10.99.0.1\nCONTROL_IP=10.99.0.9\nSSH_USER=\n",
        show=("CONTROL_IP", "SSH_USER", "NFS_SERVER"),
        out="10.99.0.9||10.99.0.9",
    ),
    Case(
        name="hash_no_space",
        expect="«#» сразу после значения без пробела — ошибка",
        file="CONTROL_HOST=a#b\n",
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: неверное значение CONTROL_HOST (значение с"
            " пробелами — в кавычках, без вложенных кавычек):"
            " CONTROL_HOST=a#b\n"
        ),
    ),
    Case(
        name="env_skips_file_value_still_parsed",
        expect="ключ из env: строка файла всё равно проверяется",
        file="CONTROL_IP=a b\n",
        env={"CONTROL_IP": "10.88.0.1"},
        rc=1,
        out=None,
        err=(
            "ОШИБКА: {path}:1: неверное значение CONTROL_IP (значение с"
            " пробелами — в кавычках, без вложенных кавычек):"
            " CONTROL_IP=a b\n"
        ),
    ),
    Case(
        name="validate_all_messages",
        expect="rt_validate печатает все ошибки, затем неизвестное имя",
        env={"SSH_USER": "Bad", "NFS_NET": "x"},
        validate=("SSH_USER", "NFS_NET", "NOPE", "CONTROL_IP"),
        rc=1,
        out=None,
        err=(
            _bad("SSH_USER", "Bad", "^[a-z_][a-z0-9_-]*$")
            + _bad("NFS_NET", "x", "^[0-9./]+$")
            + "ОШИБКА: rt_validate: неизвестная переменная NOPE\n"
        ),
    ),
    Case(
        name="require_validate_order",
        expect="rt_require срабатывает раньше rt_validate",
        file=None,
        env={"SSH_USER": "Bad"},
        require=("CONTROL_IP",),
        validate=("SSH_USER",),
        rc=1,
        out=None,
        err="ОШИБКА: не задано CONTROL_IP (файл {path} не найден)"
        + CP_HINT
        + "\n",
    ),
    Case(
        name="nodes_env_newline",
        expect="NODES: проверяется только первая строка (как read -ra)",
        env={"NODES": " ok\tok2 \nbad|x"},
        validate=("NODES",),
    ),
    Case(
        name="nodes_tabs_bad",
        expect="NODES: слова через пробелы и табы, плохое слово найдено",
        env={"NODES": "a\tb c|d"},
        validate=("NODES",),
        rc=1,
        out=None,
        err=(
            "ОШИБКА: неверный формат NODES='a\tb c|d': узел 'c|d'"
            f" (ожидается {HOST_RE})\n"
        ),
    ),
]


def _write_config(case: Case, workdir: Path) -> Path:
    """Пишет конфиг случая (если он есть) и возвращает его путь."""
    path = workdir / f"{case.name}.env"
    if case.file is not None:
        path.write_bytes(case.file.format(dir=workdir).encode())
        path.chmod(case.mode)
    return path


def _expected(case: Case, path: Path) -> tuple[int, str, str]:
    """Ожидаемые (rc, stdout, stderr) случая."""
    sub = {"path": str(path), "dir": str(path.parent)}
    out = "" if case.out is None else REACHED + case.out.format(**sub) + "\n"
    return case.rc, out, case.err.format(**sub)


def run_python(case: Case, path: Path) -> tuple[int, str, str]:
    """Прогоняет случай через clusterenv; возвращает (rc, stdout, stderr)."""
    env = dict(case.env)
    env["RT_CONFIG"] = str(path)
    out = io.StringIO()
    try:
        cfg = clusterenv.load(env, clusterenv.config_path(env, REPO))
        if case.extra:
            cfg = cfg.with_values(case.extra)
        if case.require:
            clusterenv.require(cfg, case.require)
        if case.validate is not None:
            clusterenv.validate(cfg, case.validate)
        out.write(REACHED + "|".join(cfg.get(k) for k in case.show) + "\n")
    except OpsError as exc:
        return exc.code, out.getvalue(), f"ОШИБКА: {exc.message}\n"
    return 0, out.getvalue(), ""


def bash_env(extra: Mapping[str, str]) -> dict[str, str]:
    """Явное окружение для bash: PATH, локаль и переменные случая."""
    env = {"PATH": os.environ.get("PATH", os.defpath), "LC_ALL": "C.UTF-8"}
    env.update(extra)
    return env


def run_bash_code(code: str, env: Mapping[str, str]) -> tuple[int, str, str]:
    """Выполняет код после source config.sh; возвращает (rc, out, err)."""
    script = 'set -euo pipefail\nsource "$1"\n' + code
    proc = subprocess.run(
        ["bash", "-c", script, "_", str(LIB)],
        env=bash_env(env),
        capture_output=True,
        text=True,
        umask=0o022,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def run_bash(case: Case, path: Path) -> tuple[int, str, str]:
    """Прогоняет случай через config.sh; возвращает (rc, stdout, stderr)."""
    lines = ["rt_load_config"]
    lines += [f"{k}={shlex.quote(v)}" for k, v in case.extra.items()]
    if case.require:
        lines.append("rt_require " + " ".join(case.require))
    if case.validate is not None:
        lines.append(" ".join(["rt_validate", *case.validate]))
    shown = "|".join("${%s:-}" % k for k in case.show)  # noqa: UP031
    lines.append(f"printf '%s\\n' \"{REACHED}{shown}\"")
    env = dict(case.env)
    env["RT_CONFIG"] = str(path)
    return run_bash_code("\n".join(lines) + "\n", env)


class ClusterEnvCases(unittest.TestCase):
    """Таблица CASES через Python: stdout, код выхода и stderr."""

    def check(self, case: Case) -> None:
        """Сверяет результат Python с ожидаемым."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(case, Path(tmp))
            self.assertEqual(run_python(case, path), _expected(case, path))
            self.assertEqual(
                sorted(p.name for p in Path(tmp).iterdir()),
                [] if case.file is None else [path.name],
            )


@unittest.skipIf(shutil.which("bash") is None, "нет bash")
class ConfigShParity(unittest.TestCase):
    """Таблица CASES через bash (config.sh) и Python: вывод совпадает."""

    def check(self, case: Case) -> None:
        """Сверяет bash, Python и ожидаемый результат; файл не исполняется."""
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_config(case, Path(tmp))
            bash = run_bash(case, path)
            self.assertEqual(bash, _expected(case, path))
            self.assertEqual(run_python(case, path), bash)
            self.assertFalse(any(Path(tmp).glob("pwned*")))

    @unittest.skipIf(shutil.which("hostname") is None, "нет hostname")
    def test_is_local_node(self) -> None:
        """rt_is_local_node (только bash: в Python не переносится).

        Истина для CONTROL_HOST, CONTROL_IP, hostname -s; ложь для
        WORKER1_HOST и пустого имени; сама ничего не выводит, exit 0.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full.env"
            path.write_text(FULL)
            path.chmod(0o644)
            code = (
                "rt_load_config\n"
                'rt_is_local_node "$CONTROL_HOST" && echo cp-host\n'
                'rt_is_local_node "$CONTROL_IP" && echo cp-ip\n'
                'rt_is_local_node "$(hostname -s)" && echo short\n'
                'rt_is_local_node "$WORKER1_HOST" || echo w1-remote\n'
                'rt_is_local_node "" || echo empty-remote\n'
            )
            result = run_bash_code(code, {"RT_CONFIG": str(path)})
        self.assertEqual(
            result, (0, "cp-host\ncp-ip\nshort\nw1-remote\nempty-remote\n", "")
        )

    def test_root_of_caller_kept(self) -> None:
        """config.sh не трогает ROOT подключающего скрипта (только bash)."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full.env"
            path.write_text(FULL)
            path.chmod(0o644)
            result = run_bash_code(
                'rt_load_config\necho "$ROOT"\n',
                {"RT_CONFIG": str(path), "ROOT": "/caller/root"},
            )
        self.assertEqual(result, (0, "/caller/root\n", ""))


def _make_test(case: Case) -> Callable[[unittest.TestCase], None]:
    """Тестовый метод для случая таблицы."""

    def test(self: unittest.TestCase) -> None:
        self.check(case)  # type: ignore[attr-defined]

    test.__doc__ = case.expect
    return test


for _case in CASES:
    setattr(ClusterEnvCases, f"test_{_case.name}", _make_test(_case))
    setattr(ConfigShParity, f"test_{_case.name}", _make_test(_case))


def _fake_stat(mode: int, uid: int) -> Callable[[Path], os.stat_result]:
    """Подменный stat: обычный файл с правами mode и владельцем uid."""
    result = os.stat_result((stat.S_IFREG | mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    def fake(path: Path) -> os.stat_result:
        return result

    return fake


class OwnerCheck(unittest.TestCase):
    """Владелец cluster.env: текущий пользователь, root или SUDO_UID.

    Только Python: в bash чужого владельца не воспроизвести без root.
    """

    def load(self, uid: int, env: Mapping[str, str]) -> clusterenv.ClusterEnv:
        """Загружает full.env с подменёнными stat (владелец uid) и euid."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full.env"
            path.write_text(FULL)
            self.path = path
            return clusterenv.load(
                env, path, stat=_fake_stat(0o644, uid), geteuid=lambda: 1000
            )

    def test_foreign_owner_rejected(self) -> None:
        """Чужой владелец: OpsError с uid и подсказкой про $SUDO_USER."""
        with self.assertRaises(OpsError) as ctx:
            self.load(4242, {"SUDO_UID": "777"})
        self.assertEqual(ctx.exception.code, 1)
        self.assertEqual(
            ctx.exception.message,
            f"владелец {self.path} (uid 4242) — не текущий пользователь,"
            " не root и не $SUDO_USER",
        )

    def test_owner_current_user(self) -> None:
        """Владелец — текущий euid: файл принят."""
        self.assertEqual(self.load(1000, {}).get("CONTROL_IP"), "10.99.0.1")

    def test_owner_root(self) -> None:
        """Владелец — root: файл принят."""
        self.assertTrue(self.load(0, {}).found)

    def test_owner_sudo_uid(self) -> None:
        """Владелец — SUDO_UID из env: файл принят."""
        self.assertTrue(self.load(4242, {"SUDO_UID": "4242"}).found)

    def test_mode_from_fake_stat(self) -> None:
        """Права берутся из stat: o+w отклоняется с правами в восьмеричном."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "full.env"
            path.write_text(FULL)
            with self.assertRaises(OpsError) as ctx:
                clusterenv.load(
                    {},
                    path,
                    stat=_fake_stat(0o602, 1000),
                    geteuid=lambda: 1000,
                )
        self.assertIn("(права 602)", ctx.exception.message)

    def test_not_regular_file_is_missing(self) -> None:
        """Каталог вместо файла — «файл не найден» (как [ -f ])."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = clusterenv.load({}, Path(tmp))
        self.assertFalse(cfg.found)


class ConfigPath(unittest.TestCase):
    """config_path: RT_CONFIG или <repo>/cluster.env."""

    def test_default(self) -> None:
        """Без RT_CONFIG — cluster.env в корне репозитория."""
        self.assertEqual(
            clusterenv.config_path({}, Path("/r")), Path("/r/cluster.env")
        )

    def test_empty_rt_config(self) -> None:
        """Пустой RT_CONFIG — как не заданный (${RT_CONFIG:-…})."""
        self.assertEqual(
            clusterenv.config_path({"RT_CONFIG": ""}, Path("/r")),
            Path("/r/cluster.env"),
        )

    def test_rt_config(self) -> None:
        """RT_CONFIG задан — берётся он."""
        self.assertEqual(
            clusterenv.config_path({"RT_CONFIG": "/x/c.env"}, Path("/r")),
            Path("/x/c.env"),
        )


if __name__ == "__main__":
    unittest.main()
