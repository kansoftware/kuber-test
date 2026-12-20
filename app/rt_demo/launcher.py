"""Launcher rt-demo: оркестратор внутри кластера.

* bootstrap: Redis-шина -> Job bus-initializer -> worker'ы пачками;
* масштабирование, удаление pod'ов/worker'ов, рассылка команд, teardown;
* HTTP API и HTML-дашборд (Flask) на :8080.

Содержимое модуля:

* исключения :class:`K8sApiError`, :class:`BadRequestError`,
  :class:`ForbiddenError`, :class:`NotFoundError`, :class:`ConflictError`,
  :class:`CancelledError` и их HTTP-коды (``ERROR_STATUS``,
  :func:`http_status`);
* :func:`csrf_error` — проверка заголовка ``X-RT-Demo: 1`` у изменяющих
  запросов (защита от CSRF, не аутентификация);
* чистые функции: :func:`parse_worker_index`, :func:`plan_scale`,
  :func:`batches`, :func:`validate_count`, :func:`pod_summary`,
  :func:`carry_over`, :func:`list_shared`;
* :class:`K8sClient` — протокол операций с Kubernetes API, нужных
  launcher'у; :class:`K8sOps` — его реализация поверх
  kubernetes.client, :func:`make_k8s` — создание in-cluster;
* :class:`SharedCache` — кэш списка общей папки, обновляемый одним
  фоновым потоком (зависший NFS не блокирует дашборд);
* :class:`EventBuffer` и :func:`run_subscriber` — последние события
  канала rt:events;
* :class:`Launcher` — бизнес-логика (bootstrap, scale, удаление,
  broadcast, teardown, статус);
* :func:`create_app` — Flask-приложение (HTTP API и дашборд);
  :func:`main` — точка входа процесса.

kubernetes, redis и flask импортируются лениво (Ruling R1): модуль
импортируется на хосте без этих пакетов. Вся работа с Kubernetes API
сосредоточена в K8sOps; бизнес-логика (Launcher) получает k8s/redis через
параметры и тестируется с фейками.
"""

import collections
import copy
import functools
import json
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from types import FrameType
from typing import Any, Protocol, TypeVar

from rt_demo import common
from rt_demo import manifests as m
from rt_demo.config import MAX_WORKERS, Config

log = logging.getLogger("rt_demo.launcher")

# Объект Kubernetes API, событие шины или ответ HTTP API: JSON-объект.
JsonDict = dict[str, Any]
# Фабрика клиента Redis без аргументов (настройки уже известны).
RedisFactory = Callable[[], common.RedisLike]
_T = TypeVar("_T")
_View = TypeVar("_View", bound=Callable[..., Any])

HTTP_PORT = 8080
EVENTS_MAXLEN = 50
SHARED_LIST_CAP = 200
# Период обновления кэша общей папки и возраст, после которого список
# считается устаревшим («NFS не отвечает»), секунды.
SHARED_REFRESH_SEC = 3.0
SHARED_STALE_SEC = 10.0
REDIS_READY_TIMEOUT = 180.0
JOB_GONE_TIMEOUT = 60.0
JOB_DONE_TIMEOUT = 300.0
POLL_INTERVAL = 2.0
# Сколько teardown ждёт остановки отменённого bootstrap'а.
TEARDOWN_JOIN_TIMEOUT = 60.0
# Сколько раз ensure() пробует replace, если API отвечает 409 Conflict
# (объект изменили между GET и PUT); после последней попытки 409
# пробрасывается.
ENSURE_REPLACE_ATTEMPTS = 3

WORKER_NAME_RE = re.compile(r"^rt-worker-(\d{3,})$")
# Имя объекта Kubernetes (DNS-1123 subdomain).
K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
BROADCAST_COMMANDS = ("ping", "touch")
# Подсказка, когда шины (Deployment redis-bus) нет: после teardown или до
# первого bootstrap. Используется в 409 у scale (когда нужно создавать
# worker'ов).
BUS_MISSING_HINT = "шина не развёрнута, выполните POST /api/bootstrap"
# Pod'ы на дашборде: только объекты демо (включая сам launcher).
POD_SELECTOR = f"{m.PART_OF_KEY}={m.PART_OF_VALUE}"
# Заголовок, обязательный для изменяющих запросов (защита от CSRF).
CSRF_HEADER = "X-RT-Demo"
CSRF_VALUE = "1"
# Методы, которые ничего не меняют и проходят без заголовка.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# --- ошибки ------------------------------------------------------------------


class K8sApiError(Exception):
    """Ошибка Kubernetes API, не зависящая от пакета kubernetes."""

    def __init__(self, status: int, reason: str = "") -> None:
        """Создаёт ошибку с HTTP-статусом status и причиной reason."""
        super().__init__(f"{status} {reason}".strip())
        self.status = status
        self.reason = reason


class BadRequestError(ValueError):
    """Некорректный запрос (HTTP 400)."""


class ForbiddenError(Exception):
    """Запрос отклонён проверкой CSRF-заголовка (HTTP 403)."""


class NotFoundError(LookupError):
    """Объект не найден (HTTP 404)."""


class ConflictError(RuntimeError):
    """Операция уже выполняется (HTTP 409)."""


class CancelledError(RuntimeError):
    """Bootstrap прерван (teardown)."""


# --- чистые функции -------------------------------------------------------


def parse_worker_index(name: str) -> int | None:
    """Возвращает номер worker'а из имени rt-worker-NNN или None."""
    mt = WORKER_NAME_RE.match(name or "")
    if not mt:
        return None
    i = int(mt.group(1))
    return i if i >= 1 else None


def plan_scale(
    existing: Iterable[str], count: int
) -> tuple[list[int], list[str]]:
    """Что создать и что удалить, чтобы worker'ов стало ровно 1..count.

    Возвращает (номера для создания по возрастанию, имена для удаления —
    с конца). Имена, не похожие на rt-worker-NNN, игнорируются.
    """
    by_index: dict[int, str] = {}
    for name in existing:
        i = parse_worker_index(name)
        if i is not None:
            by_index[i] = name
    to_create = [i for i in range(1, count + 1) if i not in by_index]
    to_delete = [
        by_index[i] for i in sorted(by_index, reverse=True) if i > count
    ]
    return to_create, to_delete


def batches(items: Iterable[_T], size: int) -> list[list[_T]]:
    """Делит items на пачки по size элементов (size < 1 считается 1)."""
    size = max(1, int(size))
    seq = list(items)
    return [seq[k : k + size] for k in range(0, len(seq), size)]


def validate_count(value: Any, maximum: int = MAX_WORKERS) -> int:
    """Проверяет число worker'ов из запроса и возвращает его как int.

    Допускаются int и строка из ASCII-цифр (пробелы по краям
    отбрасываются); bool, прочие типы и значения вне 0..maximum дают
    BadRequestError — и никогда другое исключение (иначе HTTP 500).
    """
    if isinstance(value, bool):
        raise BadRequestError("count должен быть целым числом")
    if isinstance(value, str):
        text = value.strip()
        # str.isdigit() истинно и для '²', '٣' и т. п.: int() на них
        # падает или принимает не-ASCII цифры, поэтому требуем ASCII.
        if not (text.isascii() and text.isdigit()):
            raise BadRequestError("count должен быть целым числом")
        try:
            value = int(text)
        except ValueError:
            raise BadRequestError("count должен быть целым числом") from None
    if not isinstance(value, int):
        raise BadRequestError("count должен быть целым числом")
    if not 0 <= value <= maximum:
        raise BadRequestError(f"count должен быть в диапазоне 0..{maximum}")
    return value


def _meta(obj: JsonDict | None) -> JsonDict:
    """Возвращает metadata объекта Kubernetes (пустой dict, если нет)."""
    meta: JsonDict = (obj or {}).get("metadata") or {}
    return meta


def _name(obj: JsonDict) -> str:
    """Возвращает metadata.name объекта Kubernetes ("" если нет)."""
    return str(_meta(obj).get("name", ""))


def pod_summary(pod: JsonDict) -> JsonDict:
    """Краткие сведения о pod'е для дашборда.

    Возвращает name, node, phase (Terminating, если pod удаляется),
    restarts (сумма по контейнерам) и role (метка rt-demo/role).
    """
    meta = _meta(pod)
    spec = pod.get("spec") or {}
    status = pod.get("status") or {}
    restarts = sum(
        int(cs.get("restartCount") or 0)
        for cs in status.get("containerStatuses") or []
    )
    phase = status.get("phase") or "Unknown"
    if meta.get("deletionTimestamp"):
        phase = "Terminating"
    return {
        "name": meta.get("name", ""),
        "node": spec.get("nodeName") or "",
        "phase": phase,
        "restarts": restarts,
        "role": (meta.get("labels") or {}).get(m.ROLE_KEY, ""),
    }


# Поля spec Service'а, назначаемые сервером при создании: при replace их
# нужно передать как есть, иначе API отвергнет запрос как попытку
# изменить неизменяемое поле или сочтёт их сброшенными.
SERVICE_KEEP_FIELDS = (
    "clusterIP",
    "clusterIPs",
    "ipFamilies",
    "ipFamilyPolicy",
)


def carry_over(body: JsonDict, current: JsonDict) -> JsonDict:
    """Готовит body к replace поверх существующего объекта current.

    Возвращает копию body; для Service в неё переносятся из current
    spec.clusterIP, clusterIPs, ipFamilies и ipFamilyPolicy (если они там
    есть). Остальное берётся из body целиком, поэтому, например, лишние
    старые порты Service исчезают. Исходные dict не меняются.

    metadata.resourceVersion НЕ переносится (и удаляется, если он есть в
    body): Deployment и Service допускают безусловное обновление
    (AllowUnconditionalUpdate), а с resourceVersion PUT становится
    условным и падает с 409 при любом изменении объекта между GET и PUT
    (контроллер постоянно обновляет status Deployment'а).
    """
    out = copy.deepcopy(body)
    out.get("metadata", {}).pop("resourceVersion", None)
    if body.get("kind") == "Service":
        cur_spec = current.get("spec") or {}
        spec = out.setdefault("spec", {})
        for field in SERVICE_KEEP_FIELDS:
            if field in cur_spec:
                spec[field] = copy.deepcopy(cur_spec[field])
    return out


def list_shared(base: str, cap: int = SHARED_LIST_CAP) -> JsonDict:
    """Возвращает список файлов общей папки для дашборда.

    Перечисляются base и base/workers, не больше cap имён на каталог.
    Результат: ``{"dir", "files": [{"path", "size", "mtime", "dir"}],
    "truncated", "error"}``; отсутствующий каталог пропускается, прочие
    ошибки чтения попадают в "error".
    """
    files: list[JsonDict] = []
    result: JsonDict = {
        "dir": base,
        "files": files,
        "truncated": False,
        "error": None,
    }
    for sub in ("", "workers"):
        path = os.path.join(base, sub) if sub else base
        try:
            names = sorted(os.listdir(path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            result["error"] = f"{path}: {exc}"
            continue
        if len(names) > cap:
            result["truncated"] = True
            names = names[:cap]
        for n in names:
            full = os.path.join(path, n)
            try:
                st = os.stat(full)
            except OSError:
                continue
            is_dir = os.path.isdir(full)
            files.append(
                {
                    "path": os.path.join(sub, n) if sub else n,
                    "size": 0 if is_dir else st.st_size,
                    "mtime": st.st_mtime,
                    "dir": is_dir,
                }
            )
    return result


class SharedCache:
    """Кэш списка файлов общей папки, обновляемый одним фоновым потоком.

    Зависший NFS (listdir/stat без ответа) не должен блокировать
    дашборд: список строит только фоновый поток (:meth:`start`) каждые
    interval секунд, а :meth:`snapshot` лишь читает кэш и никогда не
    обращается к файловой системе. Поток один, и одновременно идёт не
    больше одного обновления: зависший listdir держит только этот поток,
    новые не создаются. Если последнее успешное обновление старше
    stale_after секунд, папка считается недоступной («NFS не отвечает»).
    """

    def __init__(
        self,
        base: str,
        lister: Callable[[str], JsonDict] = list_shared,
        clock: Callable[[], float] = time.monotonic,
        interval: float = SHARED_REFRESH_SEC,
        stale_after: float = SHARED_STALE_SEC,
    ) -> None:
        """Создаёт пустой кэш каталога base.

        lister строит список (по умолчанию :func:`list_shared`), clock —
        монотонные часы; оба подменяются в тестах.
        """
        self.base = base
        self.lister = lister
        self.clock = clock
        self.interval = interval
        self.stale_after = stale_after
        self._lock = threading.Lock()
        self._listing: JsonDict | None = None
        self._ok_at: float | None = None
        self._error: str | None = None
        self._thread: threading.Thread | None = None

    def refresh(self) -> None:
        """Строит список заново и сохраняет его в кэш.

        Исключение lister'а записывается в error; время последнего успеха
        при этом не меняется. Вызывается фоновым потоком (и тестами).
        """
        try:
            listing = self.lister(self.base)
        except Exception as exc:  # любая ошибка ФС не роняет поток
            with self._lock:
                self._error = f"{self.base}: {exc}"
            return
        with self._lock:
            self._listing = listing
            self._ok_at = self.clock()
            self._error = listing.get("error")

    def snapshot(self) -> JsonDict:
        """Возвращает содержимое кэша для статуса (без обращения к ФС).

        Поля: dir, files, truncated, error (как у :func:`list_shared`),
        available (свежий ли список), age (секунд с последнего успешного
        обновления или None), unavailable (причина недоступности или
        None). При недоступности остаётся последний известный список.
        """
        with self._lock:
            listing = self._listing or {}
            ok_at = self._ok_at
            error = self._error
            files = list(listing.get("files") or [])
            truncated = bool(listing.get("truncated"))
        age = None if ok_at is None else max(0.0, self.clock() - ok_at)
        unavailable: str | None = None
        if age is None:
            unavailable = "список ещё не получен"
        elif age > self.stale_after:
            unavailable = (
                f"NFS не отвечает: последнее успешное чтение {age:.0f} с назад"
            )
        return {
            "dir": self.base,
            "files": files,
            "truncated": truncated,
            "error": error,
            "available": unavailable is None,
            "age": age,
            "unavailable": unavailable,
        }

    def _loop(self, stop: threading.Event) -> None:
        """Обновляет кэш каждые interval секунд до установки stop."""
        while not stop.is_set():
            self.refresh()
            stop.wait(self.interval)

    def start(self, stop: threading.Event) -> None:
        """Запускает фоновый daemon-поток обновления (один на кэш).

        Повторный вызов, пока поток жив, ничего не делает.
        """
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._loop,
                args=(stop,),
                name="shared-cache",
                daemon=True,
            )
            thread = self._thread
        thread.start()


# --- адаптер Kubernetes API -----------------------------------------------

_KINDS = {
    # kind -> (группа API, суффикс методов *_namespaced_<suffix>)
    "Deployment": ("apps", "deployment"),
    "Service": ("core", "service"),
    "Job": ("batch", "job"),
    "Pod": ("core", "pod"),
}


class K8sClient(Protocol):
    """Операции с объектами Kubernetes в namespace демо.

    Реализации: :class:`K8sOps` (настоящий API) и фейк в тестах.
    Объекты передаются и возвращаются как JSON-dict; ошибки API —
    :class:`K8sApiError`.
    """

    def create(self, body: JsonDict) -> JsonDict:
        """Создаёт объект body (409 — уже существует)."""

    def replace(self, body: JsonDict) -> JsonDict:
        """Заменяет существующий объект body (PUT).

        body передаётся без metadata.resourceVersion (безусловное
        обновление), но с неизменяемыми полями, например spec.clusterIP
        Service'а, — см. :func:`carry_over`. 409 — объект изменён
        параллельно (только если resourceVersion всё же указан).
        """

    def get(self, kind: str, name: str) -> JsonDict | None:
        """Возвращает объект или None, если его нет."""

    def delete(self, kind: str, name: str) -> bool:
        """Удаляет объект; False, если его не было."""

    def list(self, kind: str, selector: str | None = None) -> list[JsonDict]:
        """Возвращает объекты kind, подходящие под label selector."""


class K8sOps:
    """Тонкий адаптер над kubernetes.client.

    Все вызовы делаются с _preload_content=False, ответ разбирается как JSON
    в обычные dict: клиент 22.6 не десериализует объекты сервера 1.37.
    ApiException превращается в K8sApiError.
    """

    def __init__(
        self,
        apis: dict[str, Any],
        namespace: str,
        api_exception: type[BaseException] = Exception,
    ) -> None:
        """Создаёт адаптер.

        apis — клиенты групп API: {"apps": AppsV1Api, "core": CoreV1Api,
        "batch": BatchV1Api}; api_exception — класс ошибки клиента
        (kubernetes.client.rest.ApiException), превращаемый в K8sApiError.
        """
        self.apis = apis
        self.namespace = namespace
        self.api_exception = api_exception

    def _call(self, verb: str, kind: str, *args: Any, **kwargs: Any) -> Any:
        """Вызывает метод <verb>_namespaced_<kind> клиента API.

        Возвращает сырой ответ (без десериализации).
        """
        group, suffix = _KINDS[kind]
        fn = getattr(self.apis[group], f"{verb}_namespaced_{suffix}")
        kwargs["_preload_content"] = False
        try:
            return fn(*args, **kwargs)
        except self.api_exception as exc:
            raise K8sApiError(
                int(getattr(exc, "status", 0) or 0),
                str(getattr(exc, "reason", "") or exc),
            ) from None

    @staticmethod
    def _json(resp: Any) -> JsonDict:
        """Разбирает тело ответа API (bytes/str/dict) в dict."""
        data = getattr(resp, "data", resp)
        if isinstance(data, (bytes, bytearray)):
            data = data.decode("utf-8")
        result: JsonDict
        if isinstance(data, str):
            result = json.loads(data) if data.strip() else {}
        else:
            result = data or {}
        return result

    def create(self, body: JsonDict) -> JsonDict:
        """Создаёт объект body в namespace."""
        return self._json(
            self._call("create", body["kind"], self.namespace, body)
        )

    def replace(self, body: JsonDict) -> JsonDict:
        """Заменяет объект body (replace_namespaced_*, один PUT).

        Поля, которые нужно взять из текущего объекта (clusterIP и др.
        у Service), подставляет вызывающий — :func:`carry_over`;
        resourceVersion не передаётся, поэтому обновление безусловное.
        """
        kind, name = body["kind"], body["metadata"]["name"]
        return self._json(
            self._call("replace", kind, name, self.namespace, body)
        )

    def get(self, kind: str, name: str) -> JsonDict | None:
        """Возвращает объект kind/name или None при 404."""
        try:
            return self._json(self._call("read", kind, name, self.namespace))
        except K8sApiError as exc:
            if exc.status == 404:
                return None
            raise

    def delete(self, kind: str, name: str) -> bool:
        """Удаляет объект (Background propagation); False при 404."""
        try:
            self._call(
                "delete",
                kind,
                name,
                self.namespace,
                propagation_policy="Background",
            )
        except K8sApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def list(self, kind: str, selector: str | None = None) -> list[JsonDict]:
        """Возвращает объекты kind в namespace по label selector."""
        kwargs = {"label_selector": selector} if selector else {}
        return list(
            self._json(self._call("list", kind, self.namespace, **kwargs)).get(
                "items"
            )
            or []
        )


def make_k8s(cfg: Config) -> K8sOps:
    """K8sOps на in-cluster конфигурации (ленивый импорт kubernetes)."""
    # Ленивый импорт (Ruling R1): модуль импортируется и без kubernetes.
    from kubernetes import client
    from kubernetes import config as kconfig
    from kubernetes.client.rest import ApiException

    kconfig.load_incluster_config()
    api = client.ApiClient()
    apis = {
        "apps": client.AppsV1Api(api),
        "core": client.CoreV1Api(api),
        "batch": client.BatchV1Api(api),
    }
    return K8sOps(apis, cfg.namespace, ApiException)


# --- события шины ---------------------------------------------------------


class EventBuffer:
    """Кольцевой буфер последних событий rt:events (потокобезопасный).

    Каждое событие получает поле "seq" — монотонный номер приёма в этом
    launcher'е (1, 2, ...). Нумерация не зависит от часов узлов и не
    сбрасывается при вытеснении старых событий из кольца, поэтому клиент
    может запомнить последний seq и потом показать только более новые.

    "epoch" — случайный идентификатор (uuid4 hex) этого буфера, то есть
    процесса launcher'а: после перезапуска нумерация seq начинается
    заново, и клиент по смене epoch понимает, что запомненный seq
    больше не годится (сравнения seq для этого недостаточно: новый
    launcher мог уже набрать столько же событий).
    """

    def __init__(self, maxlen: int = EVENTS_MAXLEN) -> None:
        """Создаёт буфер на maxlen последних событий."""
        self._items: collections.deque[JsonDict] = collections.deque(
            maxlen=maxlen
        )
        self._lock = threading.Lock()
        self._seq = 0
        self.epoch = uuid.uuid4().hex

    def add(self, raw: Any) -> JsonDict:
        """Добавляет событие и возвращает его в виде dict.

        raw — JSON-объект (str/bytes); иное сохраняется как
        ``{"type": "raw", "data": ...}``. Без "ts" ставится текущее время.
        Поле "seq" ставится под блокировкой (пришедшее в raw заменяется).
        """
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        ev: JsonDict
        try:
            ev = json.loads(raw)
            if not isinstance(ev, dict):
                raise ValueError
        except (TypeError, ValueError):
            ev = {"type": "raw", "data": str(raw)}
        ev.setdefault("ts", time.time())
        with self._lock:
            self._seq += 1
            ev["seq"] = self._seq
            self._items.append(ev)
        return ev

    def recent(self) -> list[JsonDict]:
        """Возвращает события (с полем "seq"), новые первыми."""
        with self._lock:
            return list(reversed(self._items))


def run_subscriber(
    redis_factory: RedisFactory,
    events: EventBuffer,
    stop: threading.Event,
    backoff_initial: float = 1.0,
    backoff_max: float = 30.0,
) -> None:
    """Слушает rt:events и складывает события в events до установки stop.

    При ошибках шины переподключается с экспоненциальной паузой от
    backoff_initial до backoff_max секунд.
    """
    backoff = backoff_initial
    while not stop.is_set():
        ps = None
        try:
            ps = redis_factory().pubsub(ignore_subscribe_messages=True)
            ps.subscribe(common.EVENTS_CHANNEL)
            log.info("подписка на %s установлена", common.EVENTS_CHANNEL)
            backoff = backoff_initial
            while not stop.is_set():
                msg = ps.get_message(timeout=1.0)
                if msg and msg.get("type") == "message":
                    events.add(msg.get("data"))
        except Exception as exc:  # шина может быть недоступна
            log.warning(
                "подписка на %s: %s; повтор через %.1f с",
                common.EVENTS_CHANNEL,
                exc,
                backoff,
            )
            stop.wait(backoff)
            backoff = min(backoff * 2, backoff_max)
        finally:
            if ps is not None:
                try:
                    ps.close()
                except Exception:  # закрытие при сбое шины — не важно
                    pass


# --- бизнес-логика --------------------------------------------------------


class Launcher:
    """Бизнес-логика launcher'а: bootstrap, масштабирование, teardown.

    Kubernetes (k8s) и Redis (redis_factory) передаются снаружи, поэтому
    класс тестируется с фейками. Методы потокобезопасны: scale, удаление
    worker'ов и teardown сериализуются _scale_lock, состояние bootstrap
    защищено _boot_lock.
    """

    def __init__(
        self,
        k8s: K8sClient,
        cfg: Config,
        redis_factory: RedisFactory,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        events: EventBuffer | None = None,
        max_workers: int = MAX_WORKERS,
        poll_interval: float = POLL_INTERVAL,
        teardown_join_timeout: float = TEARDOWN_JOIN_TIMEOUT,
        shared: SharedCache | None = None,
    ) -> None:
        """Создаёт launcher.

        sleep и clock подменяются в тестах; events — буфер событий шины
        (по умолчанию новый); max_workers — предел для scale;
        poll_interval — шаг опроса при ожиданиях;
        teardown_join_timeout — сколько секунд teardown ждёт остановки
        отменённого bootstrap'а; shared — кэш списка общей папки (по
        умолчанию новый на cfg.shared_dir; фоновый поток запускает main).
        """
        self.k8s = k8s
        self.cfg = cfg
        self.redis_factory = redis_factory
        self.sleep = sleep
        self.clock = clock
        self.events = events or EventBuffer()
        self.max_workers = max_workers
        self.poll_interval = poll_interval
        self.teardown_join_timeout = teardown_join_timeout
        self.shared = shared or SharedCache(cfg.shared_dir)
        self._redis: common.RedisLike | None = None
        self._redis_lock = threading.Lock()
        self._scale_lock = threading.Lock()
        self._boot_lock = threading.Lock()
        # Флаг отмены текущего запуска bootstrap (None — bootstrap не идёт).
        # У каждого запуска свой Event, поэтому teardown не влияет на scale
        # и следующие запуски.
        self._boot_cancel: threading.Event | None = None
        self._boot_thread: threading.Thread | None = None
        self._boot: JsonDict = {
            "phase": "idle",
            "running": False,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "runs": 0,
        }

    # --- redis
    def redis(self) -> common.RedisLike:
        """Возвращает клиента Redis, создавая его при первом вызове."""
        with self._redis_lock:
            if self._redis is None:
                self._redis = self.redis_factory()
            return self._redis

    # --- идемпотентное создание
    def ensure(self, body: JsonDict) -> str:
        """Создаёт объект или заменяет существующий.

        create; при 409 — read-modify-replace: GET текущего объекта,
        перенос clusterIP-полей Service'а (см. :func:`carry_over`;
        resourceVersion не передаётся — обновление безусловное), replace.
        Объект приводится точно к body (у Service, например, исчезают
        старые порты). Если replace всё же ответил 409, GET и replace
        повторяются, всего до ENSURE_REPLACE_ATTEMPTS попыток, затем 409
        пробрасывается. Если объект исчез (GET вернул None) — create.
        Возвращает "created" или "replaced".
        """
        try:
            self.k8s.create(body)
            return "created"
        except K8sApiError as exc:
            if exc.status != 409:
                raise
        kind, name = body["kind"], body["metadata"]["name"]
        for attempt in range(1, ENSURE_REPLACE_ATTEMPTS + 1):
            current = self.k8s.get(kind, name)
            if current is None:
                self.k8s.create(body)
                return "created"
            try:
                self.k8s.replace(carry_over(body, current))
                return "replaced"
            except K8sApiError as exc:
                if exc.status != 409 or attempt == ENSURE_REPLACE_ATTEMPTS:
                    raise
                log.info(
                    "%s %s: 409 при replace, попытка %d из %d",
                    kind,
                    name,
                    attempt + 1,
                    ENSURE_REPLACE_ATTEMPTS,
                )
        # Недостижимо: последняя попытка возвращает или бросает.
        raise AssertionError("ensure: попытки replace исчерпаны")

    # --- ожидания
    @staticmethod
    def _check_cancel(cancel: threading.Event | None) -> None:
        """Бросает CancelledError, если флаг отмены установлен."""
        if cancel is not None and cancel.is_set():
            raise CancelledError("bootstrap прерван (teardown)")

    def _wait(
        self,
        what: str,
        timeout: float,
        done: Callable[[], bool],
        cancel: threading.Event | None = None,
    ) -> None:
        """Опрашивает done() с шагом poll_interval до True.

        Бросает TimeoutError через timeout секунд и CancelledError при
        отмене; what — описание ожидания для сообщения об ошибке.
        """
        deadline = self.clock() + timeout
        while True:
            self._check_cancel(cancel)
            if done():
                return
            if self.clock() >= deadline:
                raise TimeoutError(f"{what}: не дождались за {timeout:.0f} с")
            self.sleep(self.poll_interval)

    def wait_deployment_ready(
        self,
        name: str,
        timeout: float = REDIS_READY_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> None:
        """Ждёт readyReplicas >= 1 у Deployment name."""

        def ready() -> bool:
            """Возвращает True, если у Deployment есть готовая реплика."""
            d = self.k8s.get("Deployment", name)
            if not d:
                return False
            status = d.get("status") or {}
            return int(status.get("readyReplicas") or 0) >= 1

        self._wait(f"готовность Deployment {name}", timeout, ready, cancel)

    def wait_gone(
        self,
        kind: str,
        name: str,
        timeout: float = JOB_GONE_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> None:
        """Ждёт, пока объект kind/name исчезнет из API."""
        self._wait(
            f"удаление {kind} {name}",
            timeout,
            lambda: self.k8s.get(kind, name) is None,
            cancel,
        )

    def wait_job(
        self,
        name: str,
        timeout: float = JOB_DONE_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> None:
        """Ждёт завершения Job name (succeeded >= 1).

        Ошибка — по условию Failed=True (его ставит Job-контроллер при
        исчерпании backoffLimit) или, на всякий случай, если
        failed > backoffLimit.
        """

        def done() -> bool:
            """Проверяет Job: True — успех, False — ещё выполняется.

            Бросает RuntimeError, если Job исчез или провален.
            """
            job = self.k8s.get("Job", name)
            if not job:
                raise RuntimeError(f"Job {name} исчез")
            st = job.get("status") or {}
            if int(st.get("succeeded") or 0) >= 1:
                return True
            limit = int((job.get("spec") or {}).get("backoffLimit", 6))
            failed_cond = any(
                c.get("type") == "Failed" and c.get("status") == "True"
                for c in st.get("conditions") or []
            )
            if failed_cond or int(st.get("failed") or 0) > limit:
                raise RuntimeError(
                    f"Job {name} завершился ошибкой "
                    f"(failed={st.get('failed')})"
                )
            return False

        self._wait(f"завершение Job {name}", timeout, done, cancel)

    # --- worker'ы
    def create_workers(
        self, indices: Iterable[int], cancel: threading.Event | None = None
    ) -> list[str]:
        """Создаёт (ensure) worker'ы с номерами indices пачками.

        Размер пачки — BATCH_SIZE, пауза между пачками — BATCH_DELAY_SEC.
        cancel передаёт только bootstrap; scale не отменяется.
        Возвращает имена созданных worker'ов.
        """
        created: list[str] = []
        for k, batch in enumerate(batches(indices, self.cfg.batch_size)):
            if k > 0:
                self.sleep(self.cfg.batch_delay_sec)
            self._check_cancel(cancel)
            for i in batch:
                self._check_cancel(cancel)
                self.ensure(m.worker_deployment(self.cfg, i))
                svc = m.worker_service(self.cfg, i)
                if svc is not None:
                    self._check_cancel(cancel)
                    self.ensure(svc)
                created.append(m.worker_name(i))
            log.info(
                "пачка %d: %s",
                k + 1,
                ", ".join(m.worker_name(i) for i in batch),
            )
        return created

    def _delete_worker_objects(self, name: str) -> dict[str, bool]:
        """Удаляет Deployment и Service worker'а; что было удалено."""
        return {
            "deployment": self.k8s.delete("Deployment", name),
            "service": self.k8s.delete("Service", name),
        }

    def scale(self, count: Any) -> JsonDict:
        """Приводит число worker'ов к count (rt-worker-001..count).

        Лишние worker'ы и осиротевшие Service удаляются, недостающие
        создаются пачками. Возвращает {"count", "created", "deleted"}.
        Бросает BadRequestError при некорректном count и ConflictError,
        если нужно создать worker'ов, а шины (Deployment redis-bus) нет —
        например, после teardown: worker'ы без шины бесполезны, сначала
        нужен bootstrap. Тогда ничего не создаётся и не удаляется.
        Уменьшение (создавать никого не нужно) без шины разрешено.
        """
        count = validate_count(count, self.max_workers)
        with self._scale_lock:
            deps = [
                _name(d)
                for d in self.k8s.list("Deployment", m.WORKER_SELECTOR)
            ]
            to_create, to_delete = plan_scale(deps, count)
            if to_create and self.k8s.get("Deployment", m.REDIS_NAME) is None:
                raise ConflictError(BUS_MISSING_HINT)
            svcs = [
                _name(s) for s in self.k8s.list("Service", m.WORKER_SELECTOR)
            ]
            _, orphan_svcs = plan_scale(set(svcs) - set(deps), count)
            for name in to_delete:
                self._delete_worker_objects(name)
            for name in orphan_svcs:
                self.k8s.delete("Service", name)
            created = self.create_workers(to_create)
        log.info(
            "масштабирование до %d: создано %d, удалено %d",
            count,
            len(created),
            len(to_delete),
        )
        return {"count": count, "created": created, "deleted": to_delete}

    def delete_worker(self, name: str) -> JsonDict:
        """Удаляет worker'а name (Deployment и Service).

        BadRequestError — имя не rt-worker-NNN; NotFoundError — нечего
        удалять.
        """
        if parse_worker_index(name) is None:
            raise BadRequestError(f"недопустимое имя worker'а: {name!r}")
        with self._scale_lock:
            res = self._delete_worker_objects(name)
        if not any(res.values()):
            raise NotFoundError(f"worker {name} не найден")
        return dict(res, name=name)

    def delete_pod(self, name: str) -> JsonDict:
        """Удаляет pod name, если он относится к rt-demo.

        BadRequestError — недопустимое имя или чужой pod;
        NotFoundError — pod'а нет.
        """
        if not name or len(name) > 253 or not K8S_NAME_RE.match(name):
            raise BadRequestError(f"недопустимое имя pod'а: {name!r}")
        pod = self.k8s.get("Pod", name)
        if pod is None:
            raise NotFoundError(f"pod {name} не найден")
        if (_meta(pod).get("labels") or {}).get(
            m.PART_OF_KEY
        ) != m.PART_OF_VALUE:
            raise BadRequestError(f"pod {name} не относится к rt-demo")
        self.k8s.delete("Pod", name)
        log.info("удалён pod %s", name)
        return {"deleted": name}

    def broadcast(self, cmd: Any) -> JsonDict:
        """Публикует команду cmd (ping/touch) в rt:commands.

        Возвращает {"cmd", "receivers"} — число подписчиков, получивших
        команду. BadRequestError — неизвестная команда.
        """
        if cmd not in BROADCAST_COMMANDS:
            raise BadRequestError(
                f"cmd должен быть одним из {', '.join(BROADCAST_COMMANDS)}"
            )
        receivers = self.redis().publish(
            common.COMMANDS_CHANNEL, json.dumps({"cmd": cmd})
        )
        return {"cmd": cmd, "receivers": int(receivers)}

    def teardown(self) -> JsonDict:
        """Удаляет Deployment'ы, Service'ы и Job'ы rt-demo, кроме launcher'а.

        Идущий bootstrap отменяется, и teardown ждёт (до
        teardown_join_timeout секунд) завершения его потока: иначе
        bootstrap мог бы создать объект между ensure() уже после того,
        как teardown перечислил объекты, и тот пережил бы teardown.
        Если поток не остановился вовремя — ConflictError, ничего не
        удаляется. После удаления фаза bootstrap — "torn-down" (ошибка
        сброшена): шины больше нет, и до bootstrap scale отвечает 409
        на любой запрос, требующий создать worker'ов.
        Возвращает {"deleted": {kind: имена}}.
        """
        with self._boot_lock:
            cancel = self._boot_cancel
            thread = self._boot_thread
        if cancel is not None:
            # текущий bootstrap остановится на ближайшей проверке
            cancel.set()
        if (
            thread is not None
            and thread is not threading.current_thread()
            and thread.is_alive()
        ):
            thread.join(self.teardown_join_timeout)
            if thread.is_alive():
                raise ConflictError(
                    "bootstrap ещё выполняется: не остановился за "
                    f"{self.teardown_join_timeout:.0f} с, повторите teardown"
                )
        deleted: dict[str, list[str]] = {}
        with self._scale_lock:
            for kind in ("Deployment", "Service", "Job"):
                names = [
                    _name(o) for o in self.k8s.list(kind, m.TEARDOWN_SELECTOR)
                ]
                deleted[kind] = [n for n in names if self.k8s.delete(kind, n)]
        with self._boot_lock:
            # Новый bootstrap, запущенный во время удаления, не затираем.
            if not self._boot["running"]:
                self._boot.update(phase="torn-down", error=None)
        log.info("teardown: %s", deleted)
        return {"deleted": deleted}

    # --- bootstrap
    def _set_phase(self, phase: str) -> None:
        """Записывает текущую фазу bootstrap в статус."""
        log.info("bootstrap: %s", phase)
        with self._boot_lock:
            self._boot["phase"] = phase

    def bootstrap(self, cancel: threading.Event | None = None) -> None:
        """Полный bootstrap; ошибки записываются в статус (не пробрасываются).

        cancel — флаг отмены этого запуска (teardown); по умолчанию — новый.
        """
        if cancel is None:
            cancel = threading.Event()
            with self._boot_lock:
                self._boot_cancel = cancel
        try:
            # start_bootstrap запускает поток уже после выхода из
            # _boot_lock, поэтому teardown может взвести cancel раньше,
            # чем поток начнёт работу: проверяем флаг перед каждым
            # созданием объекта.
            self._check_cancel(cancel)
            self._set_phase("redis")
            self._check_cancel(cancel)
            self.ensure(m.redis_deployment(self.cfg))
            self._check_cancel(cancel)
            self.ensure(m.redis_service(self.cfg))
            self.wait_deployment_ready(m.REDIS_NAME, cancel=cancel)

            self._set_phase("bus-init")
            self._check_cancel(cancel)
            if self.k8s.delete("Job", m.BUS_INIT_NAME):
                self.wait_gone("Job", m.BUS_INIT_NAME, cancel=cancel)
            self._check_cancel(cancel)
            self.k8s.create(m.bus_init_job(self.cfg))
            self.wait_job(m.BUS_INIT_NAME, cancel=cancel)

            self._set_phase("workers")
            with self._scale_lock:
                self.create_workers(
                    range(1, self.cfg.total_workers + 1), cancel=cancel
                )
            self._finish("done", None)
        except Exception as exc:  # статус показывается в дашборде
            log.error("bootstrap: ошибка: %s", exc)
            self._finish(
                "cancelled" if isinstance(exc, CancelledError) else "error",
                str(exc),
            )
        finally:
            with self._boot_lock:
                if self._boot_cancel is cancel:
                    self._boot_cancel = None

    def _finish(self, phase: str, error: str | None) -> None:
        """Отмечает окончание bootstrap с итоговой фазой и ошибкой."""
        with self._boot_lock:
            self._boot.update(
                phase=phase,
                error=error,
                running=False,
                finished_at=common.iso_now(),
            )
        log.info("bootstrap: %s", phase)

    def start_bootstrap(self) -> bool:
        """Запускает bootstrap в фоновом потоке; False, если он уже идёт."""
        with self._boot_lock:
            if self._boot["running"]:
                return False
            self._boot.update(
                running=True,
                phase="starting",
                error=None,
                started_at=common.iso_now(),
                finished_at=None,
            )
            self._boot["runs"] += 1
            cancel = threading.Event()
            self._boot_cancel = cancel
            t = threading.Thread(
                target=self.bootstrap,
                args=(cancel,),
                name="bootstrap",
                daemon=True,
            )
            self._boot_thread = t
        t.start()
        return True

    def bootstrap_status(self) -> JsonDict:
        """Возвращает копию статуса bootstrap."""
        with self._boot_lock:
            return dict(self._boot)

    # --- статус
    def status(self) -> JsonDict:
        """Собирает статус для API и дашборда.

        Ошибки Kubernetes API и шины не пробрасываются, а попадают в поля
        "k8s_error" и "bus". "events_seq" — seq последнего принятого
        события (0, если событий не было), "events_epoch" — идентификатор
        буфера событий (меняется при перезапуске launcher'а, вместе с ним
        начинается заново нумерация seq). Список общей папки ("shared")
        берётся из кэша :class:`SharedCache`, без обращения к файловой
        системе.
        """
        events = self.events.recent()
        out: JsonDict = {
            "namespace": self.cfg.namespace,
            "total_workers": self.cfg.total_workers,
            "bootstrap": self.bootstrap_status(),
            "pods": [],
            "worker_deployments": [],
            "k8s_error": None,
            "bus": "ok",
            "workers_alive": [],
            "events": events,
            # Из того же снимка, что и "events": согласовано с ними.
            "events_seq": events[0]["seq"] if events else 0,
            "events_epoch": self.events.epoch,
            # Только кэш: зависший NFS не блокирует статус (I2).
            "shared": self.shared.snapshot(),
        }
        try:
            out["pods"] = sorted(
                (pod_summary(p) for p in self.k8s.list("Pod", POD_SELECTOR)),
                key=lambda p: str(p["name"]),
            )
            out["worker_deployments"] = sorted(
                _name(d)
                for d in self.k8s.list("Deployment", m.WORKER_SELECTOR)
            )
        except Exception as exc:  # дашборд работает и без API
            out["k8s_error"] = str(exc)
        try:
            prefix = common.hb_key("")
            out["workers_alive"] = sorted(
                k[len(prefix) :]
                for k in self.redis().scan_iter(match=prefix + "*")
            )
        except Exception as exc:  # дашборд работает и без шины
            out["bus"] = f"down: {exc}"
        return out


# HTTP-статусы для ошибок бизнес-логики (проверяются без Flask).
# Тело JSON-ответа 500: без текста исключения (он пишется в лог).
INTERNAL_ERROR_MESSAGE = "внутренняя ошибка сервера, подробности в логе"

ERROR_STATUS: dict[type[Exception], int] = {
    BadRequestError: 400,
    ForbiddenError: 403,
    NotFoundError: 404,
    ConflictError: 409,
    CancelledError: 409,  # операция прервана teardown'ом
    K8sApiError: 502,
}


def http_status(exc: BaseException) -> int:
    """Возвращает HTTP-статус для исключения (500 для неизвестных)."""
    for cls, code in ERROR_STATUS.items():
        if isinstance(exc, cls):
            return code
    return 500


def csrf_error(method: str, header: str | None) -> str | None:
    """Проверяет изменяющий запрос на заголовок X-RT-Demo: 1.

    method — HTTP-метод, header — значение заголовка CSRF_HEADER (None,
    если его нет). Возвращает текст ошибки для ответа 403 или None, если
    запрос допустим. Безопасные методы (GET, HEAD, OPTIONS) проходят
    всегда.

    Это защита только от CSRF: браузер не добавит собственный заголовок
    к кросс-сайтовой форме или «простому» запросу, а fetch с ним с чужого
    сайта требует CORS-preflight, который launcher не разрешает. Это НЕ
    аутентификация: любой, кто достучится до NodePort, пошлёт заголовок
    сам.
    """
    if method.upper() in SAFE_METHODS:
        return None
    if (header or "").strip() == CSRF_VALUE:
        return None
    return (
        f"изменяющий запрос требует заголовок {CSRF_HEADER}: {CSRF_VALUE} "
        "(защита от CSRF)"
    )


def error_message(exc: BaseException) -> str:
    """Возвращает текст ошибки для ответа API."""
    return (
        f"Kubernetes API: {exc}" if isinstance(exc, K8sApiError) else str(exc)
    )


# --- Flask ----------------------------------------------------------------


def _typed_route(decorator: Any) -> Callable[[_View], _View]:
    """Придаёт тип декоратору маршрута Flask.

    flask импортируется лениво и без заглушек типов, поэтому
    ``app.get(...)`` имеет тип Any, и mypy (strict) считает
    декорированную функцию нетипизированной. Декоратор Flask
    регистрирует функцию и возвращает её же — это и выражает тип.
    """
    typed: Callable[[_View], _View] = decorator
    return typed


def create_app(launcher: Launcher) -> Any:
    """Создаёт Flask-приложение launcher'а (HTTP API и дашборд).

    Маршруты: GET /healthz, GET /api/status, GET / (HTML),
    POST /api/bootstrap, POST /api/workers, DELETE /api/workers/<name>,
    POST /api/pods/<name>/delete, POST /api/bus/broadcast,
    POST /api/teardown. Изменяющие запросы (не GET/HEAD/OPTIONS) без
    заголовка ``X-RT-Demo: 1`` отклоняются с 403 (:func:`csrf_error`).
    Ошибки бизнес-логики отображаются в HTTP-коды по ERROR_STATUS,
    ошибки werkzeug (404, 405) и непредусмотренные исключения (500) тоже
    возвращаются как JSON ``{"error": ...}``. Возвращает flask.Flask
    (тип Any: flask не импортируется на уровне модуля).
    """
    # Ленивый импорт (Ruling R1): модуль импортируется и без flask.
    from flask import Flask, Response, jsonify, request
    from werkzeug.exceptions import HTTPException

    from rt_demo import dashboard

    app = Flask("rt_demo.launcher")

    def body() -> JsonDict:
        """Возвращает JSON-тело запроса или {} для не-объекта."""
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def _error(exc: Exception) -> Any:
        """Ответ {"error": ...} с HTTP-кодом по типу исключения."""
        return jsonify(error=error_message(exc)), http_status(exc)

    for exc_cls in ERROR_STATUS:
        app.register_error_handler(exc_cls, _error)

    def _http_error(exc: HTTPException) -> Any:
        """Ответ {"error": ...} для ошибок werkzeug (404, 405 и т. п.)."""
        # Ответ werkzeug сохраняет код и заголовки (например, Allow у
        # 405); заменяем только HTML-тело на JSON.
        resp = exc.get_response()
        resp.set_data(
            json.dumps({"error": f"{exc.code} {exc.name}: {exc.description}"})
        )
        resp.mimetype = "application/json"
        return resp

    def _internal_error(exc: Exception) -> Any:
        """JSON 500 для непредусмотренных исключений (а не HTML Flask)."""
        # Текст исключения может раскрыть внутренности — он идёт только
        # в лог (с traceback), клиенту — фиксированное сообщение.
        log.exception("необработанная ошибка: %s", exc)
        return jsonify(error=INTERNAL_ERROR_MESSAGE), 500

    app.register_error_handler(HTTPException, _http_error)
    app.register_error_handler(Exception, _internal_error)

    @_typed_route(app.before_request)
    def check_csrf() -> None:
        """Отклоняет изменяющий запрос без X-RT-Demo: 1 (403).

        Запросы, для которых маршрут не найден или метод не разрешён,
        пропускаются: их ошибку (404/405) сообщит сам Flask.
        """
        if request.routing_exception is not None:
            return
        err = csrf_error(request.method, request.headers.get(CSRF_HEADER))
        if err is not None:
            raise ForbiddenError(err)

    @_typed_route(app.get("/healthz"))
    def healthz() -> Any:
        """Проверка живости процесса (liveness/readiness probe)."""
        return Response("ok", mimetype="text/plain")

    @_typed_route(app.get("/api/status"))
    def api_status() -> Any:
        """Полный статус launcher'а в JSON."""
        return jsonify(launcher.status())

    @_typed_route(app.get("/"))
    def index() -> Any:
        """HTML-дашборд."""
        return Response(
            dashboard.render(launcher.status()), mimetype="text/html"
        )

    @_typed_route(app.post("/api/bootstrap"))
    def api_bootstrap() -> Any:
        """Запускает bootstrap в фоне (202) или 409, если он уже идёт."""
        if not launcher.start_bootstrap():
            raise ConflictError("bootstrap уже выполняется")
        return jsonify(started=True), 202

    @_typed_route(app.post("/api/workers"))
    def api_scale() -> Any:
        """Масштабирует worker'ов до {"count": N}."""
        return jsonify(launcher.scale(body().get("count")))

    @_typed_route(app.delete("/api/workers/<name>"))
    def api_delete_worker(name: str) -> Any:
        """Удаляет worker'а name."""
        return jsonify(launcher.delete_worker(name))

    @_typed_route(app.post("/api/pods/<name>/delete"))
    def api_delete_pod(name: str) -> Any:
        """Удаляет pod name."""
        return jsonify(launcher.delete_pod(name))

    @_typed_route(app.post("/api/bus/broadcast"))
    def api_broadcast() -> Any:
        """Рассылает {"cmd": ...}; 503 с подсказкой, если шина недоступна."""
        try:
            return jsonify(launcher.broadcast(body().get("cmd")))
        except BadRequestError:
            raise
        except Exception as exc:  # шина недоступна
            return (
                jsonify(
                    error=(
                        f"шина недоступна: {exc}. Если шина не развёрнута, "
                        "выполните POST /api/bootstrap"
                    )
                ),
                503,
            )

    @_typed_route(app.post("/api/teardown"))
    def api_teardown() -> Any:
        """Удаляет объекты демо, кроме launcher'а."""
        return jsonify(launcher.teardown())

    return app


def _on_sigterm(signum: int, _frame: FrameType | None) -> None:
    """Быстро завершает процесс по SIGTERM.

    Launcher работает PID 1 в контейнере: без обработчика SIGTERM
    игнорируется и pod ждёт terminationGracePeriodSeconds до SIGKILL.
    Обработчик выполняется в главном потоке, где werkzeug крутит
    serve_forever (select с шагом 0.5 с); SystemExit прерывает его,
    finally в main гасит подписчика, остальные потоки — daemon.
    """
    log.info("получен сигнал %d, launcher завершается", signum)
    raise SystemExit(0)


def main() -> int:
    """Точка входа процесса launcher'а; возвращает код выхода."""
    common.setup_logging("rt_demo.launcher")
    signal.signal(signal.SIGTERM, _on_sigterm)
    cfg = Config.from_env()
    k8s = make_k8s(cfg)
    redis_factory: RedisFactory = functools.partial(common.connect_redis, cfg)
    launcher = Launcher(k8s, cfg, redis_factory)
    stop = threading.Event()
    threading.Thread(
        target=run_subscriber,
        args=(redis_factory, launcher.events, stop),
        name="events",
        daemon=True,
    ).start()
    launcher.shared.start(stop)
    launcher.start_bootstrap()
    app = create_app(launcher)
    log.info("HTTP на 0.0.0.0:%d", HTTP_PORT)
    try:
        app.run(host="0.0.0.0", port=HTTP_PORT, threaded=True)
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
