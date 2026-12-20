"""Подкоманда teardown — перенос scripts/teardown.sh.

Сохраняет логи launcher'а в LOG_DIR, просит launcher удалить объекты
демо (POST /api/teardown, повторы при 409), подстраховывается удалением
по меткам, удаляет launcher, RBAC, NetworkPolicy, PVC и namespace, ждёт
исчезновения pod'ов; с ``--all`` — ещё и PV. Порядок шагов и тексты
совпадают с bash-версией.

Bash-конструкции и их замена:

* ``kubectl logs … >"$log_file"`` — захват вывода и запись файла; файл не
  пишется — предупреждение, как при ошибке редиректа;
* ``curl -w '%{http_code}'`` — :class:`LauncherClient`, нет ответа —
  код ``000``, как у curl;
* ``kubectl get pods --no-headers | wc -l`` — число строк вывода;
* команда, обрывавшая скрипт по ``set -e`` —
  :class:`~rt_ops.errors.CommandFailedError` с её кодом.
"""

from collections.abc import Sequence
from pathlib import Path

from rt_ops import clusterenv
from rt_ops.console import Console
from rt_ops.constants import NS, TEARDOWN_SELECTOR
from rt_ops.errors import OpsError, UsageError
from rt_ops.kubectl import Kubectl
from rt_ops.launcher_api import LauncherClient
from rt_ops.runtime import Runtime
from rt_ops.settings import env_int, env_seconds

HELP = """\
Удаление демо rt-demo.

  scripts/teardown.sh        — удалить всё в rt-system и сам namespace; PV остаётся
  scripts/teardown.sh --all  — то же плюс PV rt-shared-pv

Данные в каталоге NFS_PATH из cluster.env на NFS-сервере сохраняются в любом случае
(у PV persistentVolumeReclaimPolicy: Retain).

Порядок:
  0. логи launcher'а (kubectl logs deploy/rt-launcher --all-containers --timestamps)
     сохраняются в ${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log; не удалось —
     только предупреждение. Логи предыдущего контейнера (--previous), если он
     был, — в rt-launcher-<время UTC>-previous.log.
  1. POST /api/teardown (с заголовком X-RT-Demo: 1) — launcher останавливает
     идущий bootstrap (ждёт до 60 с) и удаляет worker'ы, redis-bus, Job (всё с
     part-of=rt-demo, кроме себя). Ответ 409 «bootstrap ещё выполняется» —
     повтор через 5 с, до TEARDOWN_RETRIES раз. При другой ошибке — то же через
     kubectl по меткам.
  2. kubectl delete launcher, RBAC, NetworkPolicy, PVC rt-shared, namespace rt-system.
  3. ожидание исчезновения pod'ов и namespace.

Адрес launcher'а берётся из cluster.env (путь: ${RT_CONFIG:-<repo>/cluster.env});
переменная окружения имеет приоритет над файлом.
Встроенного значения по умолчанию нет: если адрес не задан, скрипт завершается
с ошибкой до обращения к кластеру. --help работает без cluster.env.

Переменные: LAUNCHER_HOST (по умолчанию CONTROL_IP из cluster.env), WAIT_TIMEOUT (с, по умолчанию 180),
  TEARDOWN_RETRIES (попыток POST /api/teardown при 409, по умолчанию 3),
  LOG_DIR (каталог для логов launcher'а, по умолчанию /tmp).
"""  # noqa: E501  # шапка teardown.sh дословно

CONFIG_KEYS = ("LAUNCHER_HOST",)
DEFAULT_WAIT_TIMEOUT = 180
DEFAULT_RETRIES = 3
TEARDOWN_TIMEOUT = 90  # launcher ждёт остановки bootstrap до 60 с
RETRY_DELAY = 5
PODS_POLL = 3
PV_NAME = "rt-shared-pv"
# Манифесты, удаляемые на шаге 2 (namespace — отдельно, в конце).
OBJECT_FILES = ("30-launcher.yaml", "20-rbac.yaml", "40-networkpolicy.yaml")
NAMESPACE_FILE = "00-namespace.yaml"
LOGS_ARGS = ("logs", "deploy/rt-launcher", "--all-containers", "--timestamps")


def _parse_args(args: Sequence[str]) -> tuple[bool, bool]:
    """Аргументы по порядку: (справка?, --all?); прочее — UsageError."""
    delete_pv = False
    for arg in args:
        if arg == "--all":
            delete_pv = True
        elif arg in ("-h", "--help"):
            return True, delete_pv
        else:
            raise UsageError(f"неизвестный аргумент: {arg} (допустимо: --all)")
    return False, delete_pv


def _remove(path: Path) -> None:
    """Удаляет файл, если он есть; ошибки молча (``rm -f … || true``)."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _write(path: Path, text: str) -> bool:
    """Пишет text в path; не удалось — False (как ошибка редиректа)."""
    try:
        # Явно UTF-8: вывод kubectl декодирован как UTF-8 (с U+FFFD), а
        # кодировка локали может не уметь эти символы.
        path.write_text(text, encoding="utf-8")
    except (OSError, ValueError):  # UnicodeError — подкласс ValueError
        return False
    return True


class _Teardown:
    """Состояние одного запуска teardown (аналог глобалов teardown.sh)."""

    def __init__(self, rt: Runtime, host: str) -> None:
        """Консоль, kubectl, клиент launcher'а и каталог k8s/."""
        self.rt = rt
        self.con = Console(rt)
        self.k = Kubectl(rt, NS, self.con)
        self.client = LauncherClient.for_host(host, rt.transport)
        self.k8s_dir = rt.repo_root / "k8s"

    def save_logs(self) -> None:
        """Шаг 0: логи launcher'а (и предыдущего контейнера) в LOG_DIR."""
        con = self.con
        log_dir = self.rt.env.get("LOG_DIR") or "/tmp"
        stamp = self.rt.utcnow().strftime("%Y%m%dT%H%M%SZ")
        log_file = Path(f"{log_dir}/rt-launcher-{stamp}.log")
        con.say(f"Сохранение логов launcher'а в {log_file}")
        res = self.k.capture(*LOGS_ARGS)
        if res.err:
            self.rt.stderr.write(res.err)
            self.rt.stderr.flush()
        if res.rc == 0 and _write(log_file, res.out):
            con.print(f"  сохранено строк: {res.out.count(chr(10))}")
        else:
            _remove(log_file)
            con.warn(f"не удалось сохранить логи launcher'а в {log_file}")
        # Если контейнер launcher'а перезапускался, полезные логи — в
        # предыдущем экземпляре. Его нет — молча пропускаем.
        prev_file = Path(f"{log_dir}/rt-launcher-{stamp}-previous.log")
        prev = self.k.capture(*LOGS_ARGS, "--previous")
        if prev.rc == 0 and _write(prev_file, prev.out):
            con.print(f"  логи предыдущего контейнера: {prev_file}")
        else:
            _remove(prev_file)

    def api_teardown(self, retries: int) -> None:
        """Шаг 1: POST /api/teardown с повторами при 409, затем метки."""
        con = self.con
        con.say("Удаление объектов демо через launcher: POST /api/teardown")
        attempt = 1
        while True:
            res = self.client.post("/api/teardown", timeout=TEARDOWN_TIMEOUT)
            con.print(res.body)
            code = res.status
            if code is not None and 200 <= code < 300:
                break
            if code == 409 and attempt < retries:
                con.print(
                    "  bootstrap ещё выполняется (HTTP 409) — повтор через"
                    f" {RETRY_DELAY} с ({attempt}/{retries})"
                )
                attempt += 1
                self.rt.clock.sleep(RETRY_DELAY)
                continue
            # curl -w '%{http_code}' без ответа печатает 000.
            shown = "000" if code is None else str(code)
            con.warn(
                f"launcher недоступен или вернул ошибку (HTTP '{shown}')"
                " — удаляю объекты через kubectl по меткам"
            )
            break
        # Подстраховка (и основной путь, если launcher недоступен):
        # повторное удаление по меткам безопасно.
        self.k.must(
            "delete",
            "deploy,svc,job",
            "-l",
            TEARDOWN_SELECTOR,
            "--ignore-not-found",
            "--wait=false",
        )

    def delete_objects(self) -> None:
        """Шаг 2: launcher, RBAC, NetworkPolicy и PVC."""
        self.con.say("Удаление launcher'а, RBAC, NetworkPolicy и PVC")
        files: list[str] = []
        for name in OBJECT_FILES:
            files += ["-f", str(self.k8s_dir / name)]
        self.k.must(
            "delete",
            *files,
            "--ignore-not-found",
            "--wait=false",
            namespaced=False,
        )
        self.k.must(
            "delete", "pvc", "rt-shared", "--ignore-not-found", "--wait=false"
        )

    def wait_pods(self, timeout: int) -> None:
        """Шаг 3: ожидание исчезновения pod'ов (до timeout с)."""
        con, clock = self.con, self.rt.clock
        con.say(f"Ожидание удаления pod'ов (до {timeout} с)")
        deadline = clock.monotonic() + timeout
        while True:
            # Ошибка kubectl не прерывает ожидание: считаются строки вывода.
            left = self.k.capture("get", "pods", "--no-headers").out
            n = left.count("\n")
            if n == 0:
                break
            if clock.monotonic() >= deadline:
                con.warn(f"за {timeout} с осталось pod'ов: {n}")
                res = self.k.capture("get", "pods", "-o", "wide")
                self.rt.stderr.write(res.out + res.err)
                self.rt.stderr.flush()
                break
            con.print(f"  осталось pod'ов: {n}")
            clock.sleep(PODS_POLL)

    def delete_namespace(self, timeout: int) -> None:
        """Удаление namespace; не уложился в timeout — предупреждение."""
        self.con.say(f"Удаление namespace {NS}")
        rc = self.k.inherit(
            "delete",
            "-f",
            str(self.k8s_dir / NAMESPACE_FILE),
            "--ignore-not-found",
            f"--timeout={timeout}s",
            namespaced=False,
        )
        if rc != 0:
            self.con.warn(
                f"namespace {NS} удаляется дольше {timeout} с; проверьте:"
                f" kubectl get ns {NS}"
            )

    def pv(self, delete_pv: bool, nfs_path: str) -> None:
        """PV: удалить (--all) или подсказать, как удалить."""
        con = self.con
        where = nfs_path or "NFS_PATH"
        if delete_pv:
            con.say(f"Удаление PV {PV_NAME} (данные в {where} сохраняются)")
            self.k.must(
                "delete",
                "pv",
                PV_NAME,
                "--ignore-not-found",
                namespaced=False,
            )
        else:
            con.print()
            con.print(
                f"PV {PV_NAME} оставлен. Удалить: scripts/teardown.sh --all"
            )
            con.print(
                f"  или: kubectl delete pv {PV_NAME}  (данные в {where}"
                " сохраняются)"
            )


def run(args: Sequence[str], rt: Runtime) -> int:
    """Подкоманда teardown: удалить демо из кластера."""
    show_help, delete_pv = _parse_args(args)
    if show_help:
        rt.stdout.write(HELP)
        rt.stdout.flush()
        return 0
    # Адрес launcher'а из cluster.env (env имеет приоритет) — после разбора
    # аргументов и до любого обращения к кластеру.
    cfg = clusterenv.load(rt.env, clusterenv.config_path(rt.env, rt.repo_root))
    clusterenv.require(cfg, CONFIG_KEYS)
    clusterenv.validate(cfg, CONFIG_KEYS)
    wait_timeout = env_seconds(rt.env, "WAIT_TIMEOUT", DEFAULT_WAIT_TIMEOUT)
    retries = env_int(rt.env, "TEARDOWN_RETRIES", DEFAULT_RETRIES)

    if not rt.runner.which("kubectl"):
        raise OpsError("kubectl не найден в PATH")
    td = _Teardown(rt, cfg.get("LAUNCHER_HOST"))
    if td.k.capture("get", "namespace", NS, namespaced=False).rc == 0:
        td.save_logs()
        td.api_teardown(retries)
        td.delete_objects()
        td.wait_pods(wait_timeout)
        td.delete_namespace(wait_timeout)
    else:
        td.con.print(f"Namespace {NS} не найден — объекты демо уже удалены")
    td.pv(delete_pv, cfg.get("NFS_PATH"))
    td.con.say("Готово")
    return 0
