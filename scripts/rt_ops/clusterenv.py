"""Конфигурация стенда из cluster.env — дубль scripts/lib/config.sh.

config.sh остаётся для root-скриптов (setup-nfs.sh, load-image.sh), этот
модуль — для rt_ops. Логика и тексты ошибок совпадают с config.sh
дословно; паритет проверяет tests/test_ops_clusterenv.py. Менять оба
файла вместе.

* :func:`config_path` — ``${RT_CONFIG:-<repo>/cluster.env}``;
* :func:`load` — rt_load_config: файл не исполняется, а разбирается
  построчно как KEY=value (только ключи из белого списка); непустые
  значения из env имеют приоритет; файл, доступный на запись группе или
  остальным либо принадлежащий постороннему пользователю, отклоняется;
  затем вычисляются производные ключи;
* :func:`require` — rt_require: все пустые ключи с подсказкой ``cp``;
* :func:`validate` — rt_validate: формат непустых значений, все ошибки.

Ошибки — :class:`OpsError`; несколько сообщений склеиваются через
перевод строки и ``ОШИБКА: ``, так что cli печатает каждое отдельной
строкой, как bash.
"""

import os
import re
import stat as stat_mod
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from rt_ops.errors import OpsError

# Ключи файла и производные (выводятся из ключей, если не заданы явно).
KEYS = (
    "CONTROL_HOST",
    "CONTROL_IP",
    "WORKER1_HOST",
    "WORKER1_IP",
    "WORKER2_HOST",
    "WORKER2_IP",
    "SSH_USER",
    "NFS_PATH",
    "NFS_NET",
)
DERIVED = ("NFS_SERVER", "LAUNCHER_HOST", "NODE_IP", "NODES")
ALL_KEYS = KEYS + DERIVED

# Все ключи, которые validate умеет проверять, и их тип.
TYPES: dict[str, str] = {
    "CONTROL_HOST": "host",
    "CONTROL_IP": "host",
    "WORKER1_HOST": "host",
    "WORKER1_IP": "host",
    "WORKER2_HOST": "host",
    "WORKER2_IP": "host",
    "NFS_SERVER": "host",
    "LAUNCHER_HOST": "host",
    "NODE_IP": "host",
    "NODES": "nodes",
    "SSH_USER": "user",
    "NFS_PATH": "path",
    "EXPORT_DIR": "path",
    "NFS_NET": "net",
    "EXPORT_NET": "net",
}

HOST_RE = "^[A-Za-z0-9.:-]+$"
NET_RE = "^[0-9./]+$"
USER_RE = "^[a-z_][a-z0-9_-]*$"
PATH_EXPECTED = (
    "абсолютный путь из [A-Za-z0-9._/-], не «/», без компонентов «.» и «..»"
)
CP_HINT = (
    "скопируйте cluster.env.example в cluster.env"
    " (cp cluster.env.example cluster.env)"
)

# [[:space:]] POSIX-класса (в локали C).
_SP = " \t\n\v\f\r"
_RE_SKIP = re.compile(f"[{_SP}]*(#.*)?", re.DOTALL)
_RE_KV = re.compile(
    f"[{_SP}]*([A-Za-z_][A-Za-z0-9_]*)[{_SP}]*=[{_SP}]*(.*)", re.DOTALL
)
_RE_DQ = re.compile('"([^"]*)"(.*)', re.DOTALL)
_RE_SQ = re.compile("'([^']*)'(.*)", re.DOTALL)
_RE_BARE = re.compile(f"([^{_SP}\"'#]*)(.*)", re.DOTALL)
_RE_TAIL = re.compile(f"[{_SP}]+#.*|[{_SP}]*", re.DOTALL)
_RE_PATH = re.compile("/[A-Za-z0-9._/-]*")

StatFn = Callable[[Path], os.stat_result]


@dataclass(frozen=True)
class ClusterEnv:
    """Загруженная конфигурация: значения, путь к файлу и «файл найден».

    ``values`` — ключи белого списка и (из env) EXPORT_DIR/EXPORT_NET;
    отсутствующий ключ читается как пустая строка (``${KEY:-}``).
    """

    path: str
    found: bool
    values: Mapping[str, str] = field(default_factory=dict)

    def get(self, key: str) -> str:
        """Значение ключа или "" (как ``${KEY:-}``)."""
        return self.values.get(key, "")

    def with_values(self, extra: Mapping[str, str]) -> "ClusterEnv":
        """Копия с заданными значениями (присваивание после загрузки)."""
        return replace(self, values={**self.values, **extra})


def config_path(env: Mapping[str, str], repo_root: Path) -> Path:
    """Путь к cluster.env: ``${RT_CONFIG:-<repo_root>/cluster.env}``."""
    return Path(env.get("RT_CONFIG") or repo_root / "cluster.env")


def _check_perms(
    name: str,
    st: os.stat_result,
    env: Mapping[str, str],
    geteuid: Callable[[], int],
) -> None:
    """Файл не на запись группе/остальным; владелец — свой, root, sudo."""
    mode = format(stat_mod.S_IMODE(st.st_mode), "o")
    if st.st_mode & 0o022:
        raise OpsError(
            f"{name} доступен на запись группе или остальным (права {mode});"
            f" выполните: chmod go-w {name}"
        )
    uid = str(st.st_uid)
    if uid not in (str(geteuid()), "0", env.get("SUDO_UID", "")):
        raise OpsError(
            f"владелец {name} (uid {uid}) — не текущий пользователь,"
            " не root и не $SUDO_USER"
        )


def _lines(data: bytes) -> list[str]:
    """Строки файла как у ``while read -r … || [ -n "$line" ]``."""
    lines = data.decode("utf-8", "surrogateescape").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _parse(
    name: str, data: bytes, skip: Iterable[str], values: dict[str, str]
) -> None:
    """Разбирает KEY=value без исполнения; ключи из skip не присваивает."""
    skipped = set(skip)
    for n, raw in enumerate(_lines(data), start=1):
        line = raw.removesuffix("\r")
        if _RE_SKIP.fullmatch(line):
            continue
        kv = _RE_KV.fullmatch(line)
        if kv is None:
            raise OpsError(
                f"{name}:{n}: ожидается KEY=value, получено: {line}"
            )
        key, rest = kv.group(1), kv.group(2)
        if key not in ALL_KEYS:
            raise OpsError(
                f"{name}:{n}: неизвестный ключ {key} (допустимы:"
                f" {' '.join(KEYS)} {' '.join(DERIVED)})"
            )
        m = (
            _RE_DQ.fullmatch(rest)
            or _RE_SQ.fullmatch(rest)
            or _RE_BARE.fullmatch(rest)
        )
        assert m is not None  # _RE_BARE совпадает с любой строкой
        value, rest = m.group(1), m.group(2)
        if not _RE_TAIL.fullmatch(rest):
            raise OpsError(
                f"{name}:{n}: неверное значение {key} (значение с пробелами"
                f" — в кавычках, без вложенных кавычек): {line}"
            )
        if key not in skipped:
            values[key] = value


def load(
    env: Mapping[str, str],
    path: Path,
    *,
    stat: StatFn = os.stat,
    geteuid: Callable[[], int] = os.geteuid,
) -> ClusterEnv:
    """rt_load_config: env > файл, затем производные ключи.

    ``stat`` и ``geteuid`` подменяются в тестах (владелец файла).
    """
    name = str(path)
    values = {k: env[k] for k in TYPES if k in env}
    # Ключи, уже заданные (непустыми) в окружении, — у них приоритет.
    skip = [k for k in ALL_KEYS if values.get(k)]
    try:
        st: os.stat_result | None = stat(path)
    except OSError:
        st = None
    found = st is not None and stat_mod.S_ISREG(st.st_mode)
    if st is not None and found:
        _check_perms(name, st, env, geteuid)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise OpsError(f"не удалось прочитать {name}: {exc}") from exc
        _parse(name, data, skip, values)

    def get(key: str) -> str:
        return values.get(key, "")

    for key, source in (
        ("NFS_SERVER", "CONTROL_IP"),
        ("LAUNCHER_HOST", "CONTROL_IP"),
        ("NODE_IP", "WORKER1_IP"),
    ):
        if not get(key):
            values[key] = get(source)
    if not get("NODES"):
        values["NODES"] = " ".join(
            h for h in (get("WORKER1_HOST"), get("WORKER2_HOST")) if h
        )
    return ClusterEnv(path=name, found=found, values=values)


def require(cfg: ClusterEnv, keys: Iterable[str]) -> None:
    """rt_require: OpsError со всеми пустыми ключами и подсказкой cp."""
    errors = []
    for key in keys:
        if cfg.get(key):
            continue
        if cfg.found:
            where = f"в {cfg.path} нет {key}"
        else:
            where = f"файл {cfg.path} не найден"
        errors.append(f"не задано {key} ({where}); {CP_HINT}")
    if errors:
        raise OpsError("\nОШИБКА: ".join(errors))


def _valid_path(value: str) -> bool:
    """Абсолютный путь из [A-Za-z0-9._/-], не «/», без «.» и «..»."""
    if not _RE_PATH.fullmatch(value):
        return False
    parts = value.split("/")
    if any(p in (".", "..") for p in parts):
        return False
    return any(parts)


def _bad(key: str, value: str, expected: str) -> str:
    """Сообщение о неверном формате (_rt_bad_format)."""
    return f"неверный формат {key}='{value}' (ожидается {expected})"


def _check(key: str, value: str) -> list[str]:
    """Ошибки формата одного непустого значения."""
    kind = TYPES[key]
    if kind == "host":
        ok = re.fullmatch(HOST_RE[1:-1], value) is not None
        return [] if ok else [_bad(key, value, HOST_RE)]
    if kind == "nodes":
        # read -ra: только первая строка, слова через пробелы и табы.
        words = value.split("\n", 1)[0].replace("\t", " ").split(" ")
        return [
            f"неверный формат {key}='{value}': узел '{w}'"
            f" (ожидается {HOST_RE})"
            for w in words
            if w and re.fullmatch(HOST_RE[1:-1], w) is None
        ]
    if kind == "path":
        return [] if _valid_path(value) else [_bad(key, value, PATH_EXPECTED)]
    regex = NET_RE if kind == "net" else USER_RE
    ok = re.fullmatch(regex[1:-1], value) is not None
    return [] if ok else [_bad(key, value, regex)]


def validate(cfg: ClusterEnv, keys: Iterable[str] = ()) -> None:
    """rt_validate: формат непустых значений; пусто keys — все ключи.

    Ошибки копятся и выводятся все; неизвестное имя прерывает проверку
    сразу (после уже найденных ошибок), как exit 1 в config.sh.
    """
    names = list(keys) or list(ALL_KEYS)
    errors: list[str] = []
    for key in names:
        if key not in TYPES:
            errors.append(f"rt_validate: неизвестная переменная {key}")
            break
        value = cfg.get(key)
        if value:
            errors.extend(_check(key, value))
    if errors:
        raise OpsError("\nОШИБКА: ".join(errors))
