"""Подкоманда deploy — перенос scripts/deploy.sh.

Применяет манифесты k8s/ (PV — с подстановкой NFS_SERVER/NFS_PATH через
stdin ``kubectl apply -f -``) и ждёт готовности: rollout launcher'а,
появление и завершение Job bus-initializer (при необходимости — один
POST /api/bootstrap), создание Deployment'ов worker'ов. Порядок шагов и
тексты совпадают с bash-версией.

Bash-конструкции и их замена:

* ``yaml_total_workers`` (heredoc-Python + PyYAML) —
  :func:`yaml_total_workers`, PyYAML импортируется опционально;
* awk-проверка шаблона и подстановки — :func:`check_template`,
  :func:`substituted` (поля строки как в awk);
* ``sed`` + ``$(…)`` + ``<<<`` — :func:`render_storage`;
* ``curl -w '%{http_code}'`` — :class:`LauncherClient`, нет ответа —
  код ``000``, как у curl;
* команда, обрывавшая скрипт по ``set -e`` —
  :class:`~rt_ops.errors.CommandFailedError` с её кодом.
"""

import importlib
import re
from collections.abc import Sequence
from pathlib import Path

from rt_ops import clusterenv
from rt_ops.console import Console
from rt_ops.constants import CSRF_HEADER, LAUNCHER_PORT, MAX_WORKERS, NS
from rt_ops.errors import CommandFailedError, OpsError, UsageError
from rt_ops.kubectl import Kubectl
from rt_ops.launcher_api import LauncherClient
from rt_ops.runtime import Runtime

HELP = """\
Развёртывание демо rt-demo: применение манифестов k8s/ (PV — с подстановкой
NFS_SERVER/NFS_PATH) и ожидание готовности. Не применяйте k8s/ вручную
(kubectl apply -f k8s/): в k8s/10-shared-storage.yaml вместо адреса NFS стоят
плейсхолдеры __NFS_SERVER__/__NFS_PATH__, их подставляет только этот скрипт.

Запуск (обычный пользователь с доступом kubectl к кластеру):
  scripts/deploy.sh

Перед первым запуском:
  cp cluster.env.example cluster.env — и вписать адреса узлов стенда;
  sudo scripts/setup-nfs.sh   — NFS-сервер и nfs-common на узлах;
  sudo scripts/load-image.sh  — образ rt-demo:1.0 в containerd всех узлов.

Адреса берутся из cluster.env (путь: ${RT_CONFIG:-<repo>/cluster.env});
переменная окружения имеет приоритет над файлом.
Встроенных значений по умолчанию для адресов нет: если значение не задано,
скрипт завершается с ошибкой до обращения к кластеру.

Переменные:
  TOTAL_WORKERS  — сколько Deployment'ов worker'ов ждать (по умолчанию
                   значение env TOTAL_WORKERS контейнера launcher в
                   k8s/30-launcher.yaml, разбирается PyYAML; иначе 30).
                   Целое 0..200.
  LAUNCHER_HOST  — адрес узла с NodePort launcher'а: POST /api/bootstrap и
                   ссылка на дашборд (по умолчанию CONTROL_IP из cluster.env)
  NFS_SERVER     — адрес NFS-сервера для PV rt-shared-pv (по умолчанию
                   CONTROL_IP)
  NFS_PATH       — экспортируемый каталог (ключ NFS_PATH в cluster.env)
                   NFS_SERVER/NFS_PATH подставляются в
                   k8s/10-shared-storage.yaml при apply (файл не меняется).
                   spec.nfs у PV неизменяем: чтобы сменить сервер, сначала
                   scripts/teardown.sh --all.
  JOB_APPEAR_TIMEOUT, JOB_TIMEOUT, WORKERS_TIMEOUT — таймауты ожиданий, с
  BOOTSTRAP_GRACE — через сколько секунд без Job bus-initializer вызвать
                   POST /api/bootstrap (по умолчанию 20)
"""

CONFIG_KEYS = ("LAUNCHER_HOST", "NFS_SERVER", "NFS_PATH")
# Таймауты (с) и значения по умолчанию, как ${X:-N} в deploy.sh.
TIMEOUTS = {
    "JOB_APPEAR_TIMEOUT": 180,
    "JOB_TIMEOUT": 300,
    "WORKERS_TIMEOUT": 300,
    "BOOTSTRAP_GRACE": 20,
}
DEFAULT_TOTAL_WORKERS = 30
ROLLOUT_TIMEOUT = 180
BOOTSTRAP_TIMEOUT = 10
JOB_WAIT = "30s"
JOB_POLL = 2
WORKERS_POLL = 3
PV_NAME = "rt-shared-pv"
JOB_NAME = "bus-initializer"
WORKER_ROLE_SELECTOR = "rt-demo/role=worker"
STORAGE_FILE = "10-shared-storage.yaml"
NAMESPACE_FILE = "00-namespace.yaml"
LAUNCHER_FILE = "30-launcher.yaml"
FAILED_JSONPATH = '{.status.conditions[?(@.type=="Failed")].status}'

YAML_WARNING = (
    "не удалось прочитать TOTAL_WORKERS из k8s/30-launcher.yaml"
    " (нет PyYAML, ошибка разбора YAML или значения нет в файле)"
    " — жду 30 worker'ов (по умолчанию launcher'а)"
)
TEMPLATE_ERROR = (
    "k8s/10-shared-storage.yaml: ожидаются ровно строки"
    " 'server: __NFS_SERVER__'\n"
    "  и 'path: __NFS_PATH__' и никаких других плейсхолдеров __NFS_*"
    " вне комментариев"
)

# Поля строки как в awk (FS по умолчанию): разделители — пробел и таб.
_AWK_FS = re.compile("[ \t]+")
# Комментарий для awk: /^[[:space:]]*#/.
_COMMENT = re.compile("[ \t\n\v\f\r]*#")
_DIGITS = re.compile("[0-9]+")


def _fields(line: str) -> list[str]:
    """Поля строки, как $1, $2, … в awk."""
    return [f for f in _AWK_FS.split(line) if f]


def yaml_total_workers(path: Path) -> str:
    """Env TOTAL_WORKERS контейнера launcher Deployment'а rt-launcher.

    Пусто, если значения нет, нет PyYAML или файл не читается/не
    разбирается как YAML (любая ошибка, как ``2>/dev/null || true``).
    Разбор YAML целиком: порядок ключей и форматирование не важны.
    """
    try:
        yaml = importlib.import_module("yaml")
        with path.open(encoding="utf-8") as f:
            docs = list(yaml.safe_load_all(f))
        for doc in docs:
            if not isinstance(doc, dict) or doc.get("kind") != "Deployment":
                continue
            if (doc.get("metadata") or {}).get("name") != "rt-launcher":
                continue
            pod = ((doc.get("spec") or {}).get("template") or {}).get(
                "spec"
            ) or {}
            for c in pod.get("containers") or []:
                if c.get("name") != "launcher":
                    continue
                for e in c.get("env") or []:
                    if e.get("name") == "TOTAL_WORKERS" and "value" in e:
                        return str(e["value"]).strip()
    except Exception:  # любая ошибка — как 2>/dev/null || true
        return ""
    return ""


def total_workers(rt: Runtime, con: Console, k8s_dir: Path) -> int:
    """TOTAL_WORKERS из env или k8s/30-launcher.yaml; целое 0..MAX."""
    value = rt.env.get("TOTAL_WORKERS", "")
    if not value:
        value = yaml_total_workers(k8s_dir / LAUNCHER_FILE)
        if not value:
            con.warn(YAML_WARNING)
            value = str(DEFAULT_TOTAL_WORKERS)
    if not _DIGITS.fullmatch(value):
        raise OpsError(
            f"TOTAL_WORKERS должно быть целым числом 0..{MAX_WORKERS},"
            f" получено '{value}'"
        )
    n = int(value, 10)  # без восьмеричного толкования ведущих нулей
    if n > MAX_WORKERS:
        raise OpsError(
            f"TOTAL_WORKERS={n} больше предела {MAX_WORKERS}"
            " (rt_demo.config.MAX_WORKERS)"
        )
    return n


def _timeouts(rt: Runtime) -> dict[str, int]:
    """Таймауты из env (пусто — по умолчанию); не целое — OpsError."""
    result = {}
    for name, default in TIMEOUTS.items():
        value = rt.env.get(name, "")
        if not value:
            result[name] = default
        elif _DIGITS.fullmatch(value):
            result[name] = int(value, 10)
        else:
            raise OpsError(
                f"{name} должно быть целым числом секунд, получено '{value}'"
            )
    return result


def check_template(text: str) -> bool:
    """Шаблон PV: ровно одна строка ``server: __NFS_SERVER__``.

    Также ровно одна ``path: __NFS_PATH__`` и ровно две строки с
    ``__NFS_`` вне комментариев (awk-подсчёт по строкам, поля как $1/$2).
    """
    s = p = n = 0
    for line in text.split("\n"):
        f = _fields(line)
        if f[:2] == ["server:", "__NFS_SERVER__"]:
            s += 1
        if f[:2] == ["path:", "__NFS_PATH__"]:
            p += 1
        if not _COMMENT.match(line) and "__NFS_" in line:
            n += 1
    return s == 1 and p == 1 and n == 2


def render_storage(text: str, server: str, path: str) -> str:
    """Шаблон с подстановкой; хвост — один перевод строки.

    Как ``storage=$(sed …)`` (срезает хвостовые переводы строк) и
    ``<<<"$storage"`` (добавляет один).
    """
    out = text.replace("__NFS_SERVER__", server)
    out = out.replace("__NFS_PATH__", path)
    return out.rstrip("\n") + "\n"


def substituted(text: str, server: str, path: str) -> bool:
    """Есть строки ``server: <server>`` и ``path: <path>`` (точно)."""
    s = p = False
    for line in text.split("\n"):
        f = _fields(line)
        s = s or f[:2] == ["server:", server]
        p = p or f[:2] == ["path:", path]
    return s and p


class _Deploy:
    """Состояние одного запуска deploy (аналог глобалов deploy.sh)."""

    def __init__(self, rt: Runtime) -> None:
        """Готовит консоль, kubectl и пути от rt.repo_root."""
        self.rt = rt
        self.con = Console(rt)
        self.k = Kubectl(rt, NS, self.con)
        self.k8s_dir = rt.repo_root / "k8s"

    # --- запуск kubectl ----------------------------------------------------

    def quiet(self, *args: str, namespaced: bool = True) -> int:
        """Команда с выводом в /dev/null; возвращает код."""
        return self.k.capture(*args, namespaced=namespaced).rc

    def output(self, *args: str, namespaced: bool = True) -> str:
        """Вывод команды в stdout (``$(… 2>/dev/null || true)``)."""
        return self.k.capture(*args, namespaced=namespaced).out

    def shown(
        self, *args: str, namespaced: bool = True, stdin: str | None = None
    ) -> int:
        """Команда с унаследованным выводом; возвращает код."""
        res = self.rt.runner.run(
            self.k.argv(*args, namespaced=namespaced),
            stdin_text=stdin,
            capture=False,
        )
        return res.rc

    def must(
        self, *args: str, namespaced: bool = True, stdin: str | None = None
    ) -> None:
        """Как строка под ``set -e``: ошибка — выход с кодом команды."""
        rc = self.shown(*args, namespaced=namespaced, stdin=stdin)
        if rc != 0:
            raise CommandFailedError(rc)

    # --- диагностика -------------------------------------------------------

    def hint_launcher(self) -> None:
        """Подсказка по launcher'у в stderr."""
        self.con.eprint("Диагностика:")
        self.con.eprint(f"  kubectl -n {NS} get pods -o wide")
        self.con.eprint(f"  kubectl -n {NS} describe pod -l app=rt-launcher")
        self.con.eprint(f"  kubectl -n {NS} logs deploy/rt-launcher")

    def job_diag(self) -> None:
        """Подсказка по Job bus-initializer в stderr."""
        self.con.eprint("Диагностика:")
        self.con.eprint(f"  kubectl -n {NS} describe job {JOB_NAME}")
        self.con.eprint(f"  kubectl -n {NS} logs job/{JOB_NAME}")
        self.con.eprint(f"  kubectl -n {NS} logs deploy/rt-launcher")

    # --- этапы -------------------------------------------------------------

    def preflight(self) -> None:
        """Предварительные проверки, namespace и PV Released."""
        con = self.con
        con.say("Предварительные проверки")
        if not self.rt.runner.which("kubectl"):
            raise OpsError("kubectl не найден в PATH")
        if not self.k8s_dir.is_dir():
            raise OpsError(f"нет каталога с манифестами: {self.k8s_dir}")
        if self.quiet("version", "--request-timeout=10s", namespaced=False):
            raise OpsError(
                "кластер недоступен через kubectl (проверьте ~/.kube/config"
                " и доступность API-сервера)"
            )
        con.print("kubectl: кластер доступен")
        con.print(
            "Напоминание: образ rt-demo:1.0 должен быть импортирован на все"
            " узлы (sudo scripts/load-image.sh),"
        )
        con.print(
            "а NFS настроен (sudo scripts/setup-nfs.sh). Проверить"
            " containerd без root нельзя:"
        )
        con.print(
            "если pod'ы окажутся в ErrImageNeverPull или зависнут в"
            " ContainerCreating — см. README."
        )
        ns_phase = self.output(
            "get",
            "namespace",
            NS,
            "-o",
            "jsonpath={.status.phase}",
            namespaced=False,
        )
        if ns_phase == "Terminating":
            raise OpsError(
                f"namespace {NS} ещё удаляется (Terminating) после teardown."
                " Дождитесь окончания:\n"
                f"  kubectl wait --for=delete namespace/{NS} --timeout=300s\n"
                "и запустите scripts/deploy.sh снова"
            )
        # После teardown без --all PV остаётся Released с claimRef на
        # удалённый PVC (Retain) и к новому PVC не привяжется. Снимаем
        # claimRef (merge-patch с null идемпотентен).
        pv_phase = self.output(
            "get",
            "pv",
            PV_NAME,
            "-o",
            "jsonpath={.status.phase}",
            namespaced=False,
        )
        if pv_phase == "Released":
            con.say(
                f"PV {PV_NAME} в состоянии Released — снимаю старую привязку"
                " (claimRef)"
            )
            self.must(
                "patch",
                "pv",
                PV_NAME,
                "--type=merge",
                "-p",
                '{"spec":{"claimRef":null}}',
                namespaced=False,
            )

    def apply(self, server: str, path: str) -> None:
        """Namespace, PV/PVC через stdin, затем остальные манифесты."""
        self.con.say(
            f"Применение k8s/: PV с подстановкой NFS {server}:{path},"
            " остальное как есть"
        )
        storage_file = self.k8s_dir / STORAGE_FILE
        try:
            template = storage_file.read_text("utf-8")
        except OSError:
            template = ""
        if not check_template(template):
            raise OpsError(TEMPLATE_ERROR)
        storage = render_storage(template, server, path)
        if not substituted(storage, server, path):
            raise OpsError(
                "не удалось подставить NFS_SERVER/NFS_PATH в"
                " k8s/10-shared-storage.yaml"
            )
        # Сначала namespace: остальные манифесты ссылаются на него.
        self.must(
            "apply", "-f", str(self.k8s_dir / NAMESPACE_FILE), namespaced=False
        )
        self.must("apply", "-f", "-", namespaced=False, stdin=storage)
        rest: list[str] = []
        for f in sorted(self.k8s_dir.glob("*.yaml")):
            if f.name.startswith(".") or f.name in (
                NAMESPACE_FILE,
                STORAGE_FILE,
            ):
                continue
            rest += ["-f", str(f)]
        self.must("apply", *rest, namespaced=False)

    def rollout(self) -> None:
        """Ожидание rollout deploy/rt-launcher."""
        self.con.say("Ожидание rollout deploy/rt-launcher")
        if self.shown(
            "rollout",
            "status",
            "deploy/rt-launcher",
            f"--timeout={ROLLOUT_TIMEOUT}s",
        ):
            self.hint_launcher()
            raise OpsError(f"launcher не стал готов за {ROLLOUT_TIMEOUT} с")

    def bootstrap(self, host: str) -> None:
        """Один POST /api/bootstrap; результат — строкой."""
        res = LauncherClient.for_host(host, self.rt.transport).post(
            "/api/bootstrap", timeout=BOOTSTRAP_TIMEOUT
        )
        code = res.status
        if code is not None and 200 <= code < 300:
            self.con.print(f"  bootstrap запущен (HTTP {code})")
        elif code == 409:
            self.con.print("  bootstrap уже выполняется (HTTP 409)")
        else:
            # curl -w '%{http_code}' без ответа печатает 000.
            shown = "000" if code is None else str(code)
            self.con.eprint(
                f"  не удалось вызвать API (HTTP '{shown}'); продолжаю ждать"
            )

    def wait_job_created(
        self, host: str, grace: int, appear_timeout: int
    ) -> None:
        """Ждёт Job bus-initializer; после grace — один POST bootstrap.

        Если launcher уже работал (rollout ничего не перезапустил), а
        объекты демо удалены через API (POST /api/teardown), сам он
        bootstrap не повторит; 409 — bootstrap уже идёт, это нормально.
        """
        con, clock = self.con, self.rt.clock
        con.say(
            "Ожидание создания Job bus-initializer (launcher создаёт его"
            " после запуска redis-bus)"
        )
        url = f"http://{host}:{LAUNCHER_PORT}/api/bootstrap"
        header = f"{CSRF_HEADER[0]}: {CSRF_HEADER[1]}"
        grace_deadline = clock.monotonic() + grace
        deadline = clock.monotonic() + appear_timeout
        triggered = False
        while self.quiet("get", "job", JOB_NAME) != 0:
            if not triggered and clock.monotonic() >= grace_deadline:
                triggered = True
                con.print(
                    f"Job не появился за {grace} с — запускаю bootstrap:"
                    f" POST {url}"
                )
                self.bootstrap(host)
            if clock.monotonic() >= deadline:
                self.hint_launcher()
                con.eprint(
                    "  Если объекты демо удалялись через API (teardown),"
                    " запустите bootstrap:"
                )
                con.eprint(f"    curl -X POST -H '{header}' {url}")
                raise OpsError(
                    f"Job bus-initializer не появился за {appear_timeout} с"
                )
            clock.sleep(JOB_POLL)
        con.print("Job bus-initializer создан")

    def wait_job_complete(self, timeout: int) -> None:
        """Ждёт Complete; kubectl wait повторяется до общего таймаута.

        Launcher при повторном bootstrap удаляет старый Job и создаёт
        новый, поэтому kubectl wait может прерваться на удалении.
        """
        con, clock = self.con, self.rt.clock
        con.say("Ожидание завершения Job bus-initializer")
        deadline = clock.monotonic() + timeout
        while self.quiet(
            "wait",
            "--for=condition=complete",
            f"job/{JOB_NAME}",
            f"--timeout={JOB_WAIT}",
        ):
            failed = self.output(
                "get", "job", JOB_NAME, "-o", f"jsonpath={FAILED_JSONPATH}"
            )
            if failed == "True":
                self.job_diag()
                raise OpsError(
                    "Job bus-initializer завершился с ошибкой (Failed)"
                )
            if clock.monotonic() >= deadline:
                self.job_diag()
                raise OpsError(
                    f"Job bus-initializer не завершился за {timeout} с"
                )
            con.print("  ...Job ещё выполняется")
            clock.sleep(JOB_POLL)
        con.print("Job bus-initializer: Complete")

    def wait_workers(self, total: int, timeout: int) -> None:
        """Ждёт total Deployment'ов worker'ов (ошибка kubectl — 0)."""
        con, clock = self.con, self.rt.clock
        con.say(f"Ожидание создания {total} Deployment'ов worker'ов")
        deadline = clock.monotonic() + timeout
        while True:
            count = self.k.count("deploy", WORKER_ROLE_SELECTOR)
            con.print(f"  worker Deployment'ов: {count} / {total}")
            if count >= total:
                return
            if clock.monotonic() >= deadline:
                self.hint_launcher()
                raise OpsError(
                    f"за {timeout} с создано только {count} из {total}"
                    " worker'ов"
                )
            clock.sleep(WORKERS_POLL)

    def finish(self, host: str) -> None:
        """Pod'ы в namespace и подсказки по дашборду."""
        con = self.con
        con.say(f"Pod'ы в {NS}")
        self.must("get", "pods", "-o", "wide")
        con.say("Готово")
        con.print(f"Дашборд: http://{host}:{LAUNCHER_PORT}/")
        con.print(
            f"  Внимание: Chrome/Edge/Firefox блокируют порт {LAUNCHER_PORT}"
            " (ERR_UNSAFE_PORT). curl работает напрямую."
        )
        con.print("  Обход для браузера (любой из вариантов):")
        con.print(
            f"    kubectl -n {NS} port-forward --address 0.0.0.0"
            " svc/rt-launcher 8080:8080"
        )
        con.print("      и открыть http://<адрес этой машины>:8080/")
        con.print(
            "    Chrome/Chromium: запуск с"
            f" --explicitly-allowed-ports={LAUNCHER_PORT}"
        )
        con.print(
            "    Firefox: about:config → network.security.ports.banned"
            f".override = {LAUNCHER_PORT}"
        )
        con.print(
            "Pod'ы worker'ов могут ещё несколько секунд переходить в Running"
            " — дашборд обновляется сам."
        )
        con.print("Сценарий демонстрации: scripts/demo.sh")


def _parse_args(args: Sequence[str]) -> bool:
    """Разбирает аргументы: True — справка; неизвестный — UsageError."""
    for arg in args:
        if arg in ("-h", "--help"):
            return True
        raise UsageError(
            f"неизвестный аргумент: {arg} (допустимо: -h, --help)"
        )
    return False


def run(args: Sequence[str], rt: Runtime) -> int:
    """Подкоманда deploy: развернуть демо и дождаться готовности."""
    if _parse_args(args):
        rt.stdout.write(HELP)
        rt.stdout.flush()
        return 0
    d = _Deploy(rt)
    # Порядок как в deploy.sh: TOTAL_WORKERS, затем адреса из cluster.env
    # — всё до любого обращения к kubectl.
    total = total_workers(rt, d.con, d.k8s_dir)
    cfg = clusterenv.load(rt.env, clusterenv.config_path(rt.env, rt.repo_root))
    clusterenv.require(cfg, CONFIG_KEYS)
    clusterenv.validate(cfg, CONFIG_KEYS)
    host = cfg.get("LAUNCHER_HOST")
    server, path = cfg.get("NFS_SERVER"), cfg.get("NFS_PATH")
    timeouts = _timeouts(rt)

    d.preflight()
    d.apply(server, path)
    d.rollout()
    d.wait_job_created(
        host, timeouts["BOOTSTRAP_GRACE"], timeouts["JOB_APPEAR_TIMEOUT"]
    )
    d.wait_job_complete(timeouts["JOB_TIMEOUT"])
    d.wait_workers(total, timeouts["WORKERS_TIMEOUT"])
    d.finish(host)
    return 0
