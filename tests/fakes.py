"""In-memory заменители Redis и Kubernetes API для модульных тестов.

``FakeRedis`` — минимальная замена ``redis.Redis(decode_responses=True)``.
Поддерживает только то, что использует rt_demo: ping, set(ex=), get, sadd,
srem, smembers, scard, hset(mapping=), hgetall, delete, scan_iter(match=),
keys, publish (сообщения записываются в ``.published``) и простой
pubsub(). Структурно совместим с протоколом ``rt_demo.common.RedisLike``.
Флаг ``down=True`` имитирует недоступную шину: любой вызов бросает
``FakeConnectionError``.

``FakeClock`` — управляемые часы (sleep/time) без реального ожидания.

``FakeK8s`` — замена ``rt_demo.launcher.K8sOps`` (протокол
``rt_demo.launcher.K8sClient``): хранит объекты в словаре и записывает
все вызовы в ``.calls``. Как настоящий API, назначает resourceVersion
и clusterIP Service'а, отвергает replace с устаревшим resourceVersion
(409) или изменённым clusterIP (422); replace без resourceVersion —
безусловный.
"""

import collections
import copy
import fnmatch
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any

# Манифест / объект Kubernetes в виде JSON-словаря.
JsonDict = dict[str, Any]
# Ключ объекта в FakeK8s: (kind, name).
ObjKey = tuple[str, str]
# Хук изменения status при n-м get: (kind, name, obj, n).
StatusHook = Callable[[str, str, JsonDict, int], object]
# Псевдонимы нужны внутри классов, где методы set/list заслоняют
# встроенные типы с теми же именами.
StrSet = set[str]
StrList = list[str]
JsonList = list[JsonDict]


class FakeClock:
    """Управляемые часы: sleep() не ждёт, а сдвигает текущее время.

    Передаётся в код вместо time.sleep / time.monotonic; запрошенные
    паузы копятся в ``sleeps``.
    """

    def __init__(self) -> None:
        """Создаёт часы с временем 0.0 и пустым журналом пауз."""
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        """Возвращает текущее «время» в секундах."""
        return self.now

    def monotonic(self) -> float:
        """То же, что time(): часы для rt_ops (протокол Clock)."""
        return self.now

    def sleep(self, sec: float) -> None:
        """Записывает паузу и мгновенно сдвигает время на sec секунд."""
        self.sleeps.append(sec)
        self.now += sec


class FakeConnectionError(Exception):
    """Ошибка соединения, которую бросает FakeRedis в режиме ``down``."""


def _s(value: object) -> str:
    """Приводит значение к str, как redis-py с decode_responses=True."""
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


class FakePubSub:
    """Подписка FakeRedis (совместима с ``rt_demo.common.PubSubLike``).

    Сообщения складываются во внутреннюю очередь и выдаются get_message().
    """

    def __init__(
        self, redis: "FakeRedis", ignore_subscribe_messages: bool = False
    ) -> None:
        """Создаёт подписку на шине ``redis``.

        Аргументы: ignore_subscribe_messages — не класть в очередь
        служебные сообщения о подписке (как в redis-py).
        """
        self._redis = redis
        self._ignore = ignore_subscribe_messages
        self._queue: collections.deque[dict[str, Any]] = collections.deque()
        self.channels: set[str] = set()
        self.closed = False

    def subscribe(self, *channels: str | bytes) -> None:
        """Подписывается на каналы и регистрируется у FakeRedis."""
        self._redis._check()
        for ch in channels:
            self.channels.add(_s(ch))
            with self._redis._lock:
                self._redis._subscribers.setdefault(_s(ch), []).append(self)
            if not self._ignore:
                self._queue.append(
                    {"type": "subscribe", "channel": _s(ch), "data": 1}
                )

    def get_message(self, timeout: float = 0.0) -> dict[str, Any] | None:
        """Возвращает очередное сообщение или None, если очередь пуста."""
        self._redis._check()
        if self._queue:
            return self._queue.popleft()
        if timeout:
            # Как настоящий клиент: не крутимся вхолостую.
            time.sleep(min(timeout, 0.01))
        return None

    def _deliver(self, channel: str, message: str) -> None:
        """Кладёт опубликованное сообщение в очередь подписки."""
        self._queue.append(
            {"type": "message", "channel": channel, "data": message}
        )

    def close(self) -> None:
        """Закрывает подписку и отписывается от всех каналов."""
        self.closed = True
        with self._redis._lock:
            for ch in self.channels:
                subs = self._redis._subscribers.get(ch, [])
                if self in subs:
                    subs.remove(self)


class FakeRedis:
    """In-memory заменитель ``redis.Redis(decode_responses=True)``.

    Хранит строки, множества и хэши в словарях; публикации пишет
    в ``published`` и доставляет активным подпискам FakePubSub.
    """

    def __init__(self) -> None:
        """Создаёт пустую доступную шину."""
        self.down = False
        self.data: dict[str, str] = {}
        self.sets: dict[str, set[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        # Ключ -> TTL в секундах (аргумент ex= команды SET).
        self.expiry: dict[str, int] = {}
        # Журнал публикаций: [(channel, message)].
        self.published: list[tuple[str, str]] = []
        self._subscribers: dict[str, list[FakePubSub]] = {}
        self._lock = threading.Lock()

    def _check(self) -> None:
        """Бросает FakeConnectionError, если шина «упала» (down=True)."""
        if self.down:
            raise FakeConnectionError("fake redis is down")

    # --- базовые команды
    def ping(self) -> bool:
        """Проверяет соединение (PING)."""
        self._check()
        return True

    def set(
        self, name: str | bytes, value: object, ex: int | None = None
    ) -> bool:
        """Записывает строку (SET); ex — TTL в секундах."""
        self._check()
        with self._lock:
            key = _s(name)
            self.data[key] = _s(value)
            if ex is not None:
                self.expiry[key] = ex
            else:
                self.expiry.pop(key, None)
        return True

    def get(self, name: str | bytes) -> str | None:
        """Возвращает строковое значение ключа или None (GET)."""
        self._check()
        return self.data.get(_s(name))

    def delete(self, *names: str | bytes) -> int:
        """Удаляет ключи любых типов (DEL); возвращает число удалённых."""
        self._check()
        n = 0
        with self._lock:
            for raw in names:
                name = _s(raw)
                stores: tuple[dict[str, Any], ...] = (
                    self.data,
                    self.sets,
                    self.hashes,
                )
                for store in stores:
                    if name in store:
                        del store[name]
                        n += 1
                self.expiry.pop(name, None)
        return n

    def _all_keys(self) -> StrSet:
        """Возвращает множество всех существующих ключей."""
        return set(self.data) | set(self.sets) | set(self.hashes)

    def keys(self, pattern: str = "*") -> StrList:
        """Возвращает отсортированные ключи по glob-шаблону (KEYS)."""
        self._check()
        return sorted(
            k for k in self._all_keys() if fnmatch.fnmatchcase(k, pattern)
        )

    def scan_iter(
        self, match: str | None = None, count: int | None = None
    ) -> Iterator[str]:
        """Итерирует ключи по шаблону (SCAN); count игнорируется."""
        self._check()
        return iter(self.keys(match or "*"))

    # --- множества
    def sadd(self, name: str | bytes, *values: object) -> int:
        """Добавляет элементы в множество; возвращает число новых (SADD)."""
        self._check()
        with self._lock:
            s = self.sets.setdefault(_s(name), set())
            before = len(s)
            s.update(_s(v) for v in values)
            return len(s) - before

    def srem(self, name: str | bytes, *values: object) -> int:
        """Удаляет элементы из множества; пустое множество удаляется."""
        self._check()
        with self._lock:
            s = self.sets.get(_s(name), set())
            n = 0
            for v in values:
                if _s(v) in s:
                    s.discard(_s(v))
                    n += 1
            if not s:
                self.sets.pop(_s(name), None)
            return n

    def smembers(self, name: str | bytes) -> StrSet:
        """Возвращает копию множества (SMEMBERS)."""
        self._check()
        return set(self.sets.get(_s(name), set()))

    def scard(self, name: str | bytes) -> int:
        """Возвращает размер множества (SCARD)."""
        self._check()
        return len(self.sets.get(_s(name), set()))

    # --- хэши
    def hset(
        self,
        name: str | bytes,
        key: str | bytes | None = None,
        value: object = None,
        mapping: Mapping[str, object] | None = None,
    ) -> int:
        """Записывает поля хэша (HSET); возвращает число новых полей."""
        self._check()
        with self._lock:
            h = self.hashes.setdefault(_s(name), {})
            added = 0
            items: dict[str, object] = dict(mapping or {})
            if key is not None:
                items[_s(key)] = value
            for k, v in items.items():
                if _s(k) not in h:
                    added += 1
                h[_s(k)] = _s(v)
            return added

    def hgetall(self, name: str | bytes) -> dict[str, str]:
        """Возвращает копию хэша (HGETALL)."""
        self._check()
        return dict(self.hashes.get(_s(name), {}))

    # --- pub/sub
    def publish(self, channel: str | bytes, message: object) -> int:
        """Публикует сообщение; возвращает число получателей (PUBLISH)."""
        self._check()
        ch, msg = _s(channel), _s(message)
        self.published.append((ch, msg))
        with self._lock:
            subs = list(self._subscribers.get(ch, []))
        for sub in subs:
            sub._deliver(ch, msg)
        return len(subs)

    def pubsub(self, ignore_subscribe_messages: bool = False) -> FakePubSub:
        """Создаёт объект подписки FakePubSub."""
        self._check()
        return FakePubSub(self, ignore_subscribe_messages)

    def flushall(self) -> bool:
        """Имитация рестарта Redis без персистентности: данные пропадают."""
        with self._lock:
            self.data.clear()
            self.sets.clear()
            self.hashes.clear()
            self.expiry.clear()
        return True

    def close(self) -> None:
        """Закрывает соединение (в фейке ничего не делает)."""


# --- Kubernetes -------------------------------------------------------------


class FakeK8s:
    """In-memory заменитель rt_demo.launcher.K8sOps.

    Хранит объекты как dict по (kind, name), записывает вызовы в .calls,
    create существующего -> K8sApiError(409), get/delete отсутствующего ->
    None/False. ``status_hook(kind, name, obj, n)`` позволяет менять status
    при n-м get (имитация готовности Deployment'а / завершения Job).
    ``lingering[(kind, name)] = k`` — объект остаётся видимым ещё k вызовов
    get после delete. ``create_hook(body)`` вызывается в начале каждого
    create (например, чтобы приостановить bootstrap между ensure()).
    """

    def __init__(self, error_cls: Callable[[int, str], Exception]) -> None:
        """Создаёт пустой «кластер».

        Аргументы: error_cls — класс ошибки API (обычно
        ``launcher.K8sApiError``), конструируется как ``error_cls(status,
        reason)``.
        """
        self.error_cls = error_cls
        self.objects: dict[ObjKey, JsonDict] = {}
        # Журнал вызовов: ("create", kind, name), ("list", kind, selector)…
        self.calls: list[tuple[str, str, str | None]] = []
        self.get_counts: dict[ObjKey, int] = {}
        self.status_hook: StatusHook | None = None
        self.lingering: dict[ObjKey, int] = {}
        # (kind, name) -> HTTP-статус: create бросает ошибку с этим статусом.
        self.fail_create: dict[ObjKey, int] = {}
        self.create_hook: Callable[[JsonDict], object] | None = None
        # Сколько следующих replace ответят 409 Conflict.
        self.conflict_replace = 0
        # Счётчики resourceVersion и выданных clusterIP.
        self._rv = 0
        self._ip = 0

    @staticmethod
    def _key(body: JsonDict) -> ObjKey:
        """Возвращает ключ (kind, name) манифеста."""
        return body["kind"], body["metadata"]["name"]

    def create(self, body: JsonDict) -> JsonDict:
        """Создаёт объект; 409, если он уже существует."""
        if self.create_hook is not None:
            self.create_hook(body)
        key = self._key(body)
        self.calls.append(("create", *key))
        if key in self.fail_create:
            raise self.error_cls(self.fail_create[key], "boom")
        if key in self.objects:
            raise self.error_cls(409, "AlreadyExists")
        obj = copy.deepcopy(body)
        obj.setdefault("status", {})
        obj["metadata"]["resourceVersion"] = self._next_rv()
        if obj["kind"] == "Service":
            # Как API: сервер назначает неизменяемый clusterIP.
            self._ip += 1
            ip = f"10.96.0.{self._ip}"
            spec = obj.setdefault("spec", {})
            spec["clusterIP"] = ip
            spec["clusterIPs"] = [ip]
        self.objects[key] = obj
        return obj

    def _next_rv(self) -> str:
        """Возвращает следующий resourceVersion (строка, как у API)."""
        self._rv += 1
        return str(self._rv)

    def replace(self, body: JsonDict) -> JsonDict:
        """Заменяет объект целиком, сохраняя status.

        Как API: 404 — объекта нет; 409 — resourceVersion в body не
        совпадает с текущим (без resourceVersion обновление безусловное,
        как у Deployment и Service с AllowUnconditionalUpdate); 422 — у
        Service изменён clusterIP. Пока conflict_replace > 0, каждый
        вызов отвечает 409 (имитация гонки с контроллером) и уменьшает
        счётчик.
        """
        key = self._key(body)
        self.calls.append(("replace", *key))
        current = self.objects.get(key)
        if current is None:
            raise self.error_cls(404, "NotFound")
        if self.conflict_replace > 0:
            self.conflict_replace -= 1
            raise self.error_cls(409, "Conflict")
        rv = body["metadata"].get("resourceVersion")
        if rv is not None and rv != current["metadata"]["resourceVersion"]:
            raise self.error_cls(409, "Conflict")
        if body["kind"] == "Service" and (body.get("spec") or {}).get(
            "clusterIP"
        ) != (current.get("spec") or {}).get("clusterIP"):
            raise self.error_cls(422, "spec.clusterIP: field is immutable")
        obj = copy.deepcopy(body)
        obj["status"] = current.get("status", {})
        obj["metadata"]["resourceVersion"] = self._next_rv()
        self.objects[key] = obj
        return obj

    def get(self, kind: str, name: str) -> JsonDict | None:
        """Возвращает объект или None; вызывает status_hook при наличии."""
        key = (kind, name)
        self.calls.append(("get", *key))
        n = self.get_counts[key] = self.get_counts.get(key, 0) + 1
        if self.lingering.get(key, 0) > 0:
            self.lingering[key] -= 1
            return {"kind": kind, "metadata": {"name": name}, "status": {}}
        obj = self.objects.get(key)
        if obj is not None and self.status_hook:
            self.status_hook(kind, name, obj, n)
        return obj

    def delete(self, kind: str, name: str) -> bool:
        """Удаляет объект; возвращает False, если его не было."""
        key = (kind, name)
        self.calls.append(("delete", *key))
        return self.objects.pop(key, None) is not None

    def list(self, kind: str, selector: str | None = None) -> JsonList:
        """Возвращает объекты вида kind, подходящие под label selector."""
        self.calls.append(("list", kind, selector))
        out = []
        for (k, _name), obj in sorted(self.objects.items()):
            if k == kind and _matches(
                obj.get("metadata", {}).get("labels", {}), selector
            ):
                out.append(obj)
        return out

    def names(self, kind: str) -> StrList:
        """Возвращает отсортированные имена объектов вида kind."""
        return sorted(n for k, n in self.objects if k == kind)


def _matches(labels: Mapping[str, str], selector: str | None) -> bool:
    """Проверяет метки по селектору вида ``a=b,c!=d``.

    Поддерживаются только равенство и неравенство — этого достаточно для
    TEARDOWN_SELECTOR / WORKER_SELECTOR; пустой селектор подходит всем.
    """
    if not selector:
        return True
    for part in selector.split(","):
        if "!=" in part:
            k, v = part.split("!=", 1)
            if labels.get(k) == v:
                return False
        else:
            k, v = part.split("=", 1)
            if labels.get(k) != v:
                return False
    return True
