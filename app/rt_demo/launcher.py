"""Launcher rt-demo: оркестратор внутри кластера.

* bootstrap: Redis-шина -> Job bus-initializer -> worker'ы пачками;
* масштабирование, удаление pod'ов/worker'ов, рассылка команд, teardown;
* HTTP API и HTML-дашборд (Flask) на :8080.

kubernetes, redis и flask импортируются лениво (Ruling R1): модуль импортируется
на хосте без этих пакетов. Вся работа с Kubernetes API сосредоточена в K8sOps;
бизнес-логика (Launcher) получает k8s/redis через параметры и тестируется с фейками.
"""

import collections
import copy
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence

from rt_demo import common
from rt_demo import manifests as m
from rt_demo.config import Config

log = logging.getLogger("rt_demo.launcher")

HTTP_PORT = 8080
MAX_WORKERS = 200
EVENTS_MAXLEN = 50
SHARED_LIST_CAP = 200
REDIS_READY_TIMEOUT = 180.0
JOB_GONE_TIMEOUT = 60.0
JOB_DONE_TIMEOUT = 300.0
POLL_INTERVAL = 2.0

WORKER_NAME_RE = re.compile(r"^rt-worker-(\d{3,})$")
# Имя объекта Kubernetes (DNS-1123 subdomain).
K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")
BROADCAST_COMMANDS = ("ping", "touch")
# Pod'ы на дашборде: только объекты демо (включая сам launcher).
POD_SELECTOR = f"{m.PART_OF_KEY}={m.PART_OF_VALUE}"


# --- ошибки ------------------------------------------------------------------


class K8sApiError(Exception):
    """Ошибка Kubernetes API, не зависящая от пакета kubernetes."""

    def __init__(self, status: int, reason: str = ""):
        super().__init__(f"{status} {reason}".strip())
        self.status = status
        self.reason = reason


class BadRequestError(ValueError):
    """Некорректный запрос (HTTP 400)."""


class NotFoundError(LookupError):
    """Объект не найден (HTTP 404)."""


class ConflictError(RuntimeError):
    """Операция уже выполняется (HTTP 409)."""


class CancelledError(RuntimeError):
    """Bootstrap прерван (teardown)."""


# --- чистые функции ------------------------------------------------------------


def parse_worker_index(name: str) -> int | None:
    mt = WORKER_NAME_RE.match(name or "")
    if not mt:
        return None
    i = int(mt.group(1))
    return i if i >= 1 else None


def plan_scale(
    existing: Iterable[str], count: int
) -> tuple[list[int], list[str]]:
    """Что создать и что удалить, чтобы worker'ов стало ровно 1..count.

    Возвращает (номера для создания по возрастанию, имена для удаления — с конца).
    Имена, не похожие на rt-worker-NNN, игнорируются.
    """
    by_index = {}
    for name in existing:
        i = parse_worker_index(name)
        if i is not None:
            by_index[i] = name
    to_create = [i for i in range(1, count + 1) if i not in by_index]
    to_delete = [
        by_index[i] for i in sorted(by_index, reverse=True) if i > count
    ]
    return to_create, to_delete


def batches(items: Sequence, size: int) -> list[list]:
    size = max(1, int(size))
    items = list(items)
    return [items[k : k + size] for k in range(0, len(items), size)]


def validate_count(value, maximum: int = MAX_WORKERS) -> int:
    if isinstance(value, bool):
        raise BadRequestError("count должен быть целым числом")
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int):
        raise BadRequestError("count должен быть целым числом")
    if not 0 <= value <= maximum:
        raise BadRequestError(f"count должен быть в диапазоне 0..{maximum}")
    return value


def _meta(obj: dict) -> dict:
    return (obj or {}).get("metadata") or {}


def _name(obj: dict) -> str:
    return _meta(obj).get("name", "")


def pod_summary(pod: dict) -> dict:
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


def list_shared(base: str, cap: int = SHARED_LIST_CAP) -> dict:
    """Файлы base и base/workers: [{"path","size","mtime","dir"}], не больше cap на каталог."""
    result = {"dir": base, "files": [], "truncated": False, "error": None}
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
            result["files"].append(
                {
                    "path": os.path.join(sub, n) if sub else n,
                    "size": 0 if is_dir else st.st_size,
                    "mtime": st.st_mtime,
                    "dir": is_dir,
                }
            )
    return result


# --- адаптер Kubernetes API -------------------------------------------------------

_KINDS = {
    # kind -> (группа API, суффикс методов *_namespaced_<suffix>)
    "Deployment": ("apps", "deployment"),
    "Service": ("core", "service"),
    "Job": ("batch", "job"),
    "Pod": ("core", "pod"),
}


class K8sOps:
    """Тонкий адаптер над kubernetes.client.

    Все вызовы делаются с _preload_content=False, ответ разбирается как JSON
    в обычные dict: клиент 22.6 не десериализует объекты сервера 1.37.
    ApiException превращается в K8sApiError.
    """

    def __init__(self, apis: dict, namespace: str, api_exception=Exception):
        self.apis = (
            apis  # {"apps": AppsV1Api, "core": CoreV1Api, "batch": BatchV1Api}
        )
        self.namespace = namespace
        self.api_exception = api_exception

    def _call(self, verb: str, kind: str, *args, **kwargs):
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
    def _json(resp) -> dict:
        data = getattr(resp, "data", resp)
        if isinstance(data, (bytes, bytearray)):
            data = data.decode("utf-8")
        if isinstance(data, str):
            return json.loads(data) if data.strip() else {}
        return data or {}

    def create(self, body: dict) -> dict:
        return self._json(
            self._call("create", body["kind"], self.namespace, body)
        )

    def replace(self, body: dict) -> dict:
        kind, name = body["kind"], body["metadata"]["name"]
        body = copy.deepcopy(body)
        current = self.get(kind, name)
        if current is None:
            raise K8sApiError(404, "NotFoundError")
        rv = _meta(current).get("resourceVersion")
        if rv:
            body["metadata"]["resourceVersion"] = rv
        return self._json(
            self._call("replace", kind, name, self.namespace, body)
        )

    def patch(self, body: dict) -> dict:
        kind, name = body["kind"], body["metadata"]["name"]
        return self._json(
            self._call("patch", kind, name, self.namespace, body)
        )

    def get(self, kind: str, name: str) -> dict | None:
        try:
            return self._json(self._call("read", kind, name, self.namespace))
        except K8sApiError as exc:
            if exc.status == 404:
                return None
            raise

    def delete(self, kind: str, name: str) -> bool:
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

    def list(self, kind: str, selector: str | None = None) -> list[dict]:
        kwargs = {"label_selector": selector} if selector else {}
        return list(
            self._json(self._call("list", kind, self.namespace, **kwargs)).get(
                "items"
            )
            or []
        )


def make_k8s(cfg: Config) -> K8sOps:
    """K8sOps на in-cluster конфигурации (ленивый импорт kubernetes)."""
    from kubernetes import client  # noqa: WPS433 — Ruling R1
    from kubernetes import config as kconfig
    from kubernetes.client.rest import ApiException  # noqa: WPS433

    kconfig.load_incluster_config()
    api = client.ApiClient()
    apis = {
        "apps": client.AppsV1Api(api),
        "core": client.CoreV1Api(api),
        "batch": client.BatchV1Api(api),
    }
    return K8sOps(apis, cfg.namespace, ApiException)


# --- события шины -------------------------------------------------------------------


class EventBuffer:
    """Кольцевой буфер последних событий rt:events (потокобезопасный)."""

    def __init__(self, maxlen: int = EVENTS_MAXLEN):
        self._items = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, raw) -> dict:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        try:
            ev = json.loads(raw)
            if not isinstance(ev, dict):
                raise ValueError
        except (TypeError, ValueError):
            ev = {"type": "raw", "data": str(raw)}
        ev.setdefault("ts", time.time())
        with self._lock:
            self._items.append(ev)
        return ev

    def recent(self) -> list[dict]:
        """События, новые первыми."""
        with self._lock:
            return list(reversed(self._items))


def run_subscriber(
    redis_factory: Callable,
    events: EventBuffer,
    stop: threading.Event,
    backoff_initial: float = 1.0,
    backoff_max: float = 30.0,
) -> None:
    """Подписка на rt:events до stop; при ошибках — переподключение с backoff."""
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
        except Exception as exc:  # noqa: BLE001 — шина может быть недоступна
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
                except Exception:  # noqa: BLE001
                    pass


# --- бизнес-логика ----------------------------------------------------------------------


class Launcher:
    def __init__(
        self,
        k8s,
        cfg: Config,
        redis_factory: Callable,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        events: EventBuffer | None = None,
        max_workers: int = MAX_WORKERS,
        poll_interval: float = POLL_INTERVAL,
    ):
        self.k8s = k8s
        self.cfg = cfg
        self.redis_factory = redis_factory
        self.sleep = sleep
        self.clock = clock
        self.events = events or EventBuffer()
        self.max_workers = max_workers
        self.poll_interval = poll_interval
        self._redis = None
        self._redis_lock = threading.Lock()
        self._scale_lock = threading.Lock()
        self._boot_lock = threading.Lock()
        # Флаг отмены текущего запуска bootstrap (None — bootstrap не идёт).
        # У каждого запуска свой Event, поэтому teardown не влияет на scale и следующие запуски.
        self._boot_cancel: threading.Event | None = None
        self._boot_thread = None
        self._boot = {
            "phase": "idle",
            "running": False,
            "error": None,
            "started_at": None,
            "finished_at": None,
            "runs": 0,
        }

    # --- redis
    def redis(self):
        with self._redis_lock:
            if self._redis is None:
                self._redis = self.redis_factory()
            return self._redis

    # --- идемпотентное создание
    def ensure(self, body: dict) -> str:
        """create; при 409 — patch для Service, replace для остального."""
        try:
            self.k8s.create(body)
            return "created"
        except K8sApiError as exc:
            if exc.status != 409:
                raise
        if body["kind"] == "Service":
            self.k8s.patch(body)
            return "patched"
        self.k8s.replace(body)
        return "replaced"

    # --- ожидания
    @staticmethod
    def _check_cancel(cancel: threading.Event | None):
        if cancel is not None and cancel.is_set():
            raise CancelledError("bootstrap прерван (teardown)")

    def _wait(
        self,
        what: str,
        timeout: float,
        done: Callable[[], bool],
        cancel: threading.Event | None = None,
    ) -> None:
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
        def ready():
            d = self.k8s.get("Deployment", name)
            return (
                bool(d)
                and int((d.get("status") or {}).get("readyReplicas") or 0) >= 1
            )

        self._wait(f"готовность Deployment {name}", timeout, ready, cancel)

    def wait_gone(
        self,
        kind: str,
        name: str,
        timeout: float = JOB_GONE_TIMEOUT,
        cancel: threading.Event | None = None,
    ) -> None:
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
        """Ждёт succeeded>=1. Ошибка — по условию Failed=True (его ставит Job-контроллер
        при исчерпании backoffLimit) или, на всякий случай, если failed > backoffLimit.
        """

        def done():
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
                    f"Job {name} завершился ошибкой (failed={st.get('failed')})"
                )
            return False

        self._wait(f"завершение Job {name}", timeout, done, cancel)

    # --- worker'ы
    def create_workers(
        self, indices: Sequence[int], cancel: threading.Event | None = None
    ) -> list[str]:
        """Создаёт (ensure) worker'ы пачками BATCH_SIZE с паузой BATCH_DELAY_SEC.

        cancel передаёт только bootstrap; scale не отменяется.
        """
        created = []
        for k, batch in enumerate(batches(indices, self.cfg.batch_size)):
            if k > 0:
                self.sleep(self.cfg.batch_delay_sec)
            self._check_cancel(cancel)
            for i in batch:
                self.ensure(m.worker_deployment(self.cfg, i))
                svc = m.worker_service(self.cfg, i)
                if svc is not None:
                    self.ensure(svc)
                created.append(m.worker_name(i))
            log.info(
                "пачка %d: %s",
                k + 1,
                ", ".join(m.worker_name(i) for i in batch),
            )
        return created

    def _delete_worker_objects(self, name: str) -> dict:
        return {
            "deployment": self.k8s.delete("Deployment", name),
            "service": self.k8s.delete("Service", name),
        }

    def scale(self, count) -> dict:
        count = validate_count(count, self.max_workers)
        with self._scale_lock:
            deps = [
                _name(d)
                for d in self.k8s.list("Deployment", m.WORKER_SELECTOR)
            ]
            svcs = [
                _name(s) for s in self.k8s.list("Service", m.WORKER_SELECTOR)
            ]
            to_create, to_delete = plan_scale(deps, count)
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

    def delete_worker(self, name: str) -> dict:
        if parse_worker_index(name) is None:
            raise BadRequestError(f"недопустимое имя worker'а: {name!r}")
        with self._scale_lock:
            res = self._delete_worker_objects(name)
        if not any(res.values()):
            raise NotFoundError(f"worker {name} не найден")
        return dict(res, name=name)

    def delete_pod(self, name: str) -> dict:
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

    def broadcast(self, cmd) -> dict:
        if cmd not in BROADCAST_COMMANDS:
            raise BadRequestError(
                f"cmd должен быть одним из {', '.join(BROADCAST_COMMANDS)}"
            )
        receivers = self.redis().publish(
            common.COMMANDS_CHANNEL, json.dumps({"cmd": cmd})
        )
        return {"cmd": cmd, "receivers": receivers}

    def teardown(self) -> dict:
        """Удаляет Deployment'ы, Service'ы и Job'ы rt-demo, кроме launcher'а."""
        with self._boot_lock:
            cancel = self._boot_cancel
        if cancel is not None:
            cancel.set()  # текущий bootstrap остановится на ближайшей проверке
        deleted = {}
        with self._scale_lock:
            for kind in ("Deployment", "Service", "Job"):
                names = [
                    _name(o) for o in self.k8s.list(kind, m.TEARDOWN_SELECTOR)
                ]
                deleted[kind] = [n for n in names if self.k8s.delete(kind, n)]
        log.info("teardown: %s", deleted)
        return {"deleted": deleted}

    # --- bootstrap
    def _set_phase(self, phase: str) -> None:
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
            self._set_phase("redis")
            self.ensure(m.redis_deployment(self.cfg))
            self.ensure(m.redis_service(self.cfg))
            self.wait_deployment_ready(m.REDIS_NAME, cancel=cancel)

            self._set_phase("bus-init")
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
        except Exception as exc:  # noqa: BLE001 — статус показывается в дашборде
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

    def bootstrap_status(self) -> dict:
        with self._boot_lock:
            return dict(self._boot)

    # --- статус
    def status(self) -> dict:
        out = {
            "namespace": self.cfg.namespace,
            "total_workers": self.cfg.total_workers,
            "bootstrap": self.bootstrap_status(),
            "pods": [],
            "worker_deployments": [],
            "k8s_error": None,
            "bus": "ok",
            "workers_alive": [],
            "events": self.events.recent(),
            "shared": list_shared(self.cfg.shared_dir),
        }
        try:
            out["pods"] = sorted(
                (pod_summary(p) for p in self.k8s.list("Pod", POD_SELECTOR)),
                key=lambda p: p["name"],
            )
            out["worker_deployments"] = sorted(
                _name(d)
                for d in self.k8s.list("Deployment", m.WORKER_SELECTOR)
            )
        except Exception as exc:  # noqa: BLE001
            out["k8s_error"] = str(exc)
        try:
            prefix = common.hb_key("")
            out["workers_alive"] = sorted(
                k[len(prefix) :]
                for k in self.redis().scan_iter(match=prefix + "*")
            )
        except Exception as exc:  # noqa: BLE001
            out["bus"] = f"down: {exc}"
        return out


# HTTP-статусы для ошибок бизнес-логики (проверяются без Flask).
ERROR_STATUS = {
    BadRequestError: 400,
    NotFoundError: 404,
    ConflictError: 409,
    CancelledError: 409,  # операция прервана teardown'ом
    K8sApiError: 502,
}


def http_status(exc: BaseException) -> int:
    for cls, code in ERROR_STATUS.items():
        if isinstance(exc, cls):
            return code
    return 500


def error_message(exc: BaseException) -> str:
    return (
        f"Kubernetes API: {exc}" if isinstance(exc, K8sApiError) else str(exc)
    )


# --- Flask ------------------------------------------------------------------------------------


def create_app(launcher: Launcher):
    from flask import Flask, Response, jsonify, request  # noqa: WPS433 — Ruling R1

    from rt_demo import dashboard

    app = Flask("rt_demo.launcher")

    def body() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def _error(exc):
        return jsonify(error=error_message(exc)), http_status(exc)

    for exc_cls in ERROR_STATUS:
        app.register_error_handler(exc_cls, _error)

    @app.get("/healthz")
    def healthz():
        return Response("ok", mimetype="text/plain")

    @app.get("/api/status")
    def api_status():
        return jsonify(launcher.status())

    @app.get("/")
    def index():
        return Response(
            dashboard.render(launcher.status()), mimetype="text/html"
        )

    @app.post("/api/bootstrap")
    def api_bootstrap():
        if not launcher.start_bootstrap():
            raise ConflictError("bootstrap уже выполняется")
        return jsonify(started=True), 202

    @app.post("/api/workers")
    def api_scale():
        return jsonify(launcher.scale(body().get("count")))

    @app.delete("/api/workers/<name>")
    def api_delete_worker(name):
        return jsonify(launcher.delete_worker(name))

    @app.post("/api/pods/<name>/delete")
    def api_delete_pod(name):
        return jsonify(launcher.delete_pod(name))

    @app.post("/api/bus/broadcast")
    def api_broadcast():
        try:
            return jsonify(launcher.broadcast(body().get("cmd")))
        except BadRequestError:
            raise
        except Exception as exc:  # noqa: BLE001 — шина недоступна
            return jsonify(error=f"шина недоступна: {exc}"), 503

    @app.post("/api/teardown")
    def api_teardown():
        return jsonify(launcher.teardown())

    return app


def _on_sigterm(signum, _frame):
    """SIGTERM -> быстрый выход.

    Launcher работает PID 1 в контейнере: без обработчика SIGTERM игнорируется и pod
    ждёт terminationGracePeriodSeconds до SIGKILL. Обработчик выполняется в главном
    потоке, где werkzeug крутит serve_forever (select с шагом 0.5 с); SystemExit
    прерывает его, finally в main гасит подписчика, остальные потоки — daemon.
    """
    log.info("получен сигнал %d, launcher завершается", signum)
    raise SystemExit(0)


def main() -> int:
    common.setup_logging("rt_demo.launcher")
    signal.signal(signal.SIGTERM, _on_sigterm)
    cfg = Config.from_env()
    k8s = make_k8s(cfg)
    redis_factory = lambda: common.connect_redis(cfg)  # noqa: E731
    launcher = Launcher(k8s, cfg, redis_factory)
    stop = threading.Event()
    threading.Thread(
        target=run_subscriber,
        args=(redis_factory, launcher.events, stop),
        name="events",
        daemon=True,
    ).start()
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
