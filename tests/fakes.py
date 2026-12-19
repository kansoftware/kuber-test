"""Минимальный in-memory заменитель redis.Redis(decode_responses=True) для тестов.

Поддерживает только то, что использует rt_demo: ping, set(ex=), get, sadd, srem,
smembers, scard, hset(mapping=), hgetall, delete, scan_iter(match=), keys,
publish (сообщения записываются в .published) и простой pubsub().

Флаг `down=True` имитирует недоступную шину: любой вызов бросает FakeConnectionError.
"""

import collections
import fnmatch
import threading
import time


class FakeConnectionError(Exception):
    pass


def _s(value):
    """Приводит значение к str, как redis-py с decode_responses=True."""
    if isinstance(value, bytes):
        return value.decode()
    return str(value)


class FakePubSub:
    def __init__(self, redis, ignore_subscribe_messages=False):
        self._redis = redis
        self._ignore = ignore_subscribe_messages
        self._queue = collections.deque()
        self.channels = set()
        self.closed = False

    def subscribe(self, *channels):
        self._redis._check()
        for ch in channels:
            self.channels.add(_s(ch))
            with self._redis._lock:
                self._redis._subscribers.setdefault(_s(ch), []).append(self)
            if not self._ignore:
                self._queue.append(
                    {"type": "subscribe", "channel": _s(ch), "data": 1}
                )

    def get_message(self, timeout=0.0):
        self._redis._check()
        if self._queue:
            return self._queue.popleft()
        if timeout:
            time.sleep(
                min(timeout, 0.01)
            )  # как настоящий клиент: не крутимся вхолостую
        return None

    def _deliver(self, channel, message):
        self._queue.append(
            {"type": "message", "channel": channel, "data": message}
        )

    def close(self):
        self.closed = True
        with self._redis._lock:
            for ch in self.channels:
                subs = self._redis._subscribers.get(ch, [])
                if self in subs:
                    subs.remove(self)


class FakeRedis:
    def __init__(self):
        self.down = False
        self.data = {}  # str -> str
        self.sets = {}  # str -> set
        self.hashes = {}  # str -> dict
        self.expiry = {}  # str -> seconds (ex=)
        self.published = []  # [(channel, message)]
        self._subscribers = {}
        self._lock = threading.Lock()

    def _check(self):
        if self.down:
            raise FakeConnectionError("fake redis is down")

    # --- базовые
    def ping(self):
        self._check()
        return True

    def set(self, name, value, ex=None):
        self._check()
        with self._lock:
            name = _s(name)
            self.data[name] = _s(value)
            if ex is not None:
                self.expiry[name] = ex
            else:
                self.expiry.pop(name, None)
        return True

    def get(self, name):
        self._check()
        return self.data.get(_s(name))

    def delete(self, *names):
        self._check()
        n = 0
        with self._lock:
            for name in names:
                name = _s(name)
                for store in (self.data, self.sets, self.hashes):
                    if name in store:
                        del store[name]
                        n += 1
                self.expiry.pop(name, None)
        return n

    def _all_keys(self):
        return set(self.data) | set(self.sets) | set(self.hashes)

    def keys(self, pattern="*"):
        self._check()
        return sorted(
            k for k in self._all_keys() if fnmatch.fnmatchcase(k, pattern)
        )

    def scan_iter(self, match=None, count=None):
        self._check()
        return iter(self.keys(match or "*"))

    # --- множества
    def sadd(self, name, *values):
        self._check()
        with self._lock:
            s = self.sets.setdefault(_s(name), set())
            before = len(s)
            s.update(_s(v) for v in values)
            return len(s) - before

    def srem(self, name, *values):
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

    def smembers(self, name):
        self._check()
        return set(self.sets.get(_s(name), set()))

    def scard(self, name):
        self._check()
        return len(self.sets.get(_s(name), set()))

    # --- хэши
    def hset(self, name, key=None, value=None, mapping=None):
        self._check()
        with self._lock:
            h = self.hashes.setdefault(_s(name), {})
            added = 0
            items = dict(mapping or {})
            if key is not None:
                items[key] = value
            for k, v in items.items():
                if _s(k) not in h:
                    added += 1
                h[_s(k)] = _s(v)
            return added

    def hgetall(self, name):
        self._check()
        return dict(self.hashes.get(_s(name), {}))

    # --- pub/sub
    def publish(self, channel, message):
        self._check()
        channel, message = _s(channel), _s(message)
        self.published.append((channel, message))
        with self._lock:
            subs = list(self._subscribers.get(channel, []))
        for sub in subs:
            sub._deliver(channel, message)
        return len(subs)

    def pubsub(self, ignore_subscribe_messages=False):
        self._check()
        return FakePubSub(self, ignore_subscribe_messages)

    def flushall(self):
        """Имитация рестарта Redis без персистентности: все данные пропадают."""
        with self._lock:
            self.data.clear()
            self.sets.clear()
            self.hashes.clear()
            self.expiry.clear()
        return True

    def close(self):
        pass


# --- Kubernetes -------------------------------------------------------------


class FakeK8s:
    """In-memory заменитель rt_demo.launcher.K8sOps.

    Хранит объекты как dict по (kind, name), записывает вызовы в .calls,
    create существующего -> K8sApiError(409), get/delete отсутствующего -> None/False.
    `status_hook(kind, name, obj, n)` позволяет менять status при n-м get (имитация
    готовности Deployment'а / завершения Job). `lingering[(kind, name)] = k` —
    объект остаётся видимым ещё k вызовов get после delete.
    """

    def __init__(self, error_cls):
        self.error_cls = error_cls
        self.objects = {}
        self.calls = []
        self.get_counts = {}
        self.status_hook = None
        self.lingering = {}
        self.fail_create = {}  # (kind, name) -> status, create бросает ошибку

    @staticmethod
    def _key(body):
        return body["kind"], body["metadata"]["name"]

    def create(self, body):
        key = self._key(body)
        self.calls.append(("create",) + key)
        if key in self.fail_create:
            raise self.error_cls(self.fail_create[key], "boom")
        if key in self.objects:
            raise self.error_cls(409, "AlreadyExists")
        obj = dict(body)
        obj.setdefault("status", {})
        self.objects[key] = obj
        return obj

    def replace(self, body):
        key = self._key(body)
        self.calls.append(("replace",) + key)
        if key not in self.objects:
            raise self.error_cls(404, "NotFoundError")
        self.objects[key] = dict(
            body, status=self.objects[key].get("status", {})
        )
        return self.objects[key]

    def patch(self, body):
        key = self._key(body)
        self.calls.append(("patch",) + key)
        if key not in self.objects:
            raise self.error_cls(404, "NotFoundError")
        self.objects[key].update(
            {k: v for k, v in body.items() if k != "status"}
        )
        return self.objects[key]

    def get(self, kind, name):
        key = (kind, name)
        self.calls.append(("get",) + key)
        n = self.get_counts[key] = self.get_counts.get(key, 0) + 1
        if self.lingering.get(key, 0) > 0:
            self.lingering[key] -= 1
            return {"kind": kind, "metadata": {"name": name}, "status": {}}
        obj = self.objects.get(key)
        if obj is not None and self.status_hook:
            self.status_hook(kind, name, obj, n)
        return obj

    def delete(self, kind, name):
        key = (kind, name)
        self.calls.append(("delete",) + key)
        return self.objects.pop(key, None) is not None

    def list(self, kind, selector=None):
        self.calls.append(("list", kind, selector))
        out = []
        for (k, _name), obj in sorted(self.objects.items()):
            if k == kind and _matches(
                obj.get("metadata", {}).get("labels", {}), selector
            ):
                out.append(obj)
        return out

    def names(self, kind):
        return sorted(n for k, n in self.objects if k == kind)


def _matches(labels, selector):
    """Поддержка селекторов вида a=b,c!=d (как TEARDOWN_SELECTOR/WORKER_SELECTOR)."""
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
