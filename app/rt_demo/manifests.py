"""Чистые функции, строящие манифесты Kubernetes в виде dict.

Содержимое модуля:

* константы меток (part-of, role), имён объектов и селекторов;
* :func:`labels`, :func:`selector` — метки и селектор объекта;
* ``_security_context`` — securityContext всех контейнеров
  (allowPrivilegeEscalation: false);
* :func:`redis_deployment`, :func:`redis_service` — Redis-шина;
* :func:`bus_init_job` — Job bus-initializer;
* :func:`worker_name`, :func:`has_port`, :func:`worker_port`,
  :func:`worker_deployment`, :func:`worker_service` — worker'ы.

Модуль не импортирует kubernetes: результат передаётся в API-клиент
(launcher) или сериализуется в JSON/YAML.
"""

from typing import Any

from rt_demo.config import Config

# Манифест Kubernetes или его фрагмент: произвольный JSON-объект.
Manifest = dict[str, Any]

PART_OF_KEY = "app.kubernetes.io/part-of"
PART_OF_VALUE = "rt-demo"
ROLE_KEY = "rt-demo/role"

ROLE_BUS = "bus"
ROLE_BUS_INIT = "bus-init"
ROLE_WORKER = "worker"
ROLE_LAUNCHER = "launcher"

REDIS_NAME = "redis-bus"
BUS_INIT_NAME = "bus-initializer"
SHARED_VOLUME = "shared"

# Все объекты демо, кроме самого launcher'а (используется при teardown).
TEARDOWN_SELECTOR = (
    f"{PART_OF_KEY}={PART_OF_VALUE},{ROLE_KEY}!={ROLE_LAUNCHER}"
)
WORKER_SELECTOR = f"{PART_OF_KEY}={PART_OF_VALUE},{ROLE_KEY}={ROLE_WORKER}"

WORKER_TOLERATION_SECONDS = 10


def labels(name: str, role: str) -> dict[str, str]:
    """Метки объекта и шаблона pod'а: app=<name>, part-of, role."""
    return {"app": name, PART_OF_KEY: PART_OF_VALUE, ROLE_KEY: role}


def selector(name: str) -> dict[str, str]:
    """Возвращает селектор pod'ов объекта name: ``{"app": name}``."""
    return {"app": name}


def _metadata(cfg: Config, name: str, role: str) -> Manifest:
    """Возвращает metadata объекта: имя, namespace и метки."""
    return {
        "name": name,
        "namespace": cfg.namespace,
        "labels": labels(name, role),
    }


def _deployment(
    cfg: Config, name: str, role: str, pod_spec: Manifest
) -> Manifest:
    """Возвращает Deployment на 1 реплику с шаблоном pod'а pod_spec."""
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": _metadata(cfg, name, role),
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": selector(name)},
            "template": {
                "metadata": {"labels": labels(name, role)},
                "spec": pod_spec,
            },
        },
    }


def _shared_volume(cfg: Config) -> Manifest:
    """Возвращает том общей папки (PVC cfg.pvc_name)."""
    return {
        "name": SHARED_VOLUME,
        "persistentVolumeClaim": {"claimName": cfg.pvc_name},
    }


def _shared_mount(cfg: Config) -> Manifest:
    """Возвращает монтирование общей папки в cfg.shared_dir."""
    return {"name": SHARED_VOLUME, "mountPath": cfg.shared_dir}


def _security_context() -> Manifest:
    """Возвращает securityContext контейнера демо.

    allowPrivilegeEscalation: false — процессы не могут получить больше
    прав, чем при запуске (setuid и т. п.). readOnlyRootFilesystem не
    включён: не проверен на живом кластере (возможное усиление).
    """
    return {"allowPrivilegeEscalation": False}


def _bus_env(cfg: Config) -> list[Manifest]:
    """Возвращает переменные окружения для подключения к шине."""
    return [
        {"name": "REDIS_HOST", "value": cfg.redis_host},
        {"name": "REDIS_PORT", "value": str(cfg.redis_port)},
        {"name": "SHARED_DIR", "value": cfg.shared_dir},
    ]


def _downward_env() -> list[Manifest]:
    """Возвращает POD_NAME и NODE_NAME из downward API."""
    return [
        {
            "name": "POD_NAME",
            "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
        },
        {
            "name": "NODE_NAME",
            "valueFrom": {"fieldRef": {"fieldPath": "spec.nodeName"}},
        },
    ]


# --- Redis-шина ---------------------------------------------------------


def redis_deployment(cfg: Config) -> Manifest:
    """Возвращает Deployment Redis-шины (без сохранения на диск).

    Если порт не 6379, readinessProbe вызывает redis-cli с -p.
    """
    port = cfg.redis_port
    probe = ["redis-cli", "ping"]
    if port != 6379:
        probe = ["redis-cli", "-p", str(port), "ping"]
    c = {
        "name": "redis",
        "image": cfg.image,
        "imagePullPolicy": "Never",
        "securityContext": _security_context(),
        "command": [
            "redis-server",
            "--bind",
            "0.0.0.0",
            "--port",
            str(port),
            "--protected-mode",
            "no",
            "--save",
            "",
            "--appendonly",
            "no",
        ],
        "ports": [{"name": "redis", "containerPort": port, "protocol": "TCP"}],
        "readinessProbe": {
            "exec": {"command": probe},
            "initialDelaySeconds": 2,
            "periodSeconds": 3,
        },
    }
    return _deployment(cfg, REDIS_NAME, ROLE_BUS, {"containers": [c]})


def redis_service(cfg: Config) -> Manifest:
    """Возвращает Service ClusterIP Redis-шины."""
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": _metadata(cfg, REDIS_NAME, ROLE_BUS),
        "spec": {
            "type": "ClusterIP",
            "selector": selector(REDIS_NAME),
            "ports": [
                {
                    "name": "redis",
                    "port": cfg.redis_port,
                    "targetPort": cfg.redis_port,
                    "protocol": "TCP",
                }
            ],
        },
    }


# --- Job инициализации шины ----------------------------------------------


def bus_init_job(cfg: Config) -> Manifest:
    """Возвращает Job bus-initializer (restartPolicy OnFailure)."""
    c = {
        "name": "bus-init",
        "image": cfg.image,
        "imagePullPolicy": "Never",
        "securityContext": _security_context(),
        "command": ["python3", "-m", "rt_demo.bus_init"],
        "env": _bus_env(cfg) + _downward_env(),
        "volumeMounts": [_shared_mount(cfg)],
    }
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": _metadata(cfg, BUS_INIT_NAME, ROLE_BUS_INIT),
        "spec": {
            "backoffLimit": 6,
            "template": {
                "metadata": {"labels": labels(BUS_INIT_NAME, ROLE_BUS_INIT)},
                "spec": {
                    "restartPolicy": "OnFailure",
                    "containers": [c],
                    "volumes": [_shared_volume(cfg)],
                },
            },
        },
    }


# --- Worker'ы --------------------------------------------------------------


def worker_name(i: int) -> str:
    """Возвращает имя worker'а i вида rt-worker-001.

    Бросает ValueError, если i < 1.
    """
    if i < 1:
        raise ValueError(f"номер worker'а должен быть >= 1, получено {i}")
    return f"rt-worker-{i:03d}"


def has_port(cfg: Config, i: int) -> bool:
    """Возвращает True, если worker i получает TCP-порт и Service."""
    return 1 <= i <= cfg.port_workers


def worker_port(cfg: Config, i: int) -> int:
    """Порт worker'а i (0, если порт ему не положен)."""
    return cfg.base_port + i if has_port(cfg, i) else 0


def worker_deployment(cfg: Config, i: int) -> Manifest:
    """Возвращает Deployment worker'а i.

    Pod'ы терпят not-ready/unreachable узла WORKER_TOLERATION_SECONDS,
    чтобы быстрее переезжать на живой узел. Порт контейнера
    объявляется, только если worker'у положен порт.
    """
    name = worker_name(i)
    port = worker_port(cfg, i)
    c = {
        "name": "worker",
        "image": cfg.image,
        "imagePullPolicy": "Never",
        "securityContext": _security_context(),
        "command": ["python3", "-m", "rt_demo.worker"],
        "env": [
            {"name": "WORKER_NAME", "value": name},
            {"name": "LISTEN_PORT", "value": str(port)},
        ]
        + _bus_env(cfg)
        + _downward_env(),
        "resources": {
            "requests": {"cpu": "10m", "memory": "32Mi"},
            "limits": {"memory": "128Mi"},
        },
        "volumeMounts": [_shared_mount(cfg)],
    }
    if port:
        c["ports"] = [
            {"name": "tcp", "containerPort": port, "protocol": "TCP"}
        ]
    pod_spec = {
        "tolerations": [
            {
                "key": key,
                "operator": "Exists",
                "effect": "NoExecute",
                "tolerationSeconds": WORKER_TOLERATION_SECONDS,
            }
            for key in (
                "node.kubernetes.io/not-ready",
                "node.kubernetes.io/unreachable",
            )
        ],
        "containers": [c],
        "volumes": [_shared_volume(cfg)],
    }
    return _deployment(cfg, name, ROLE_WORKER, pod_spec)


def worker_service(cfg: Config, i: int) -> Manifest | None:
    """Service NodePort для первых PORT_WORKERS worker'ов, иначе None."""
    if not has_port(cfg, i):
        return None
    name = worker_name(i)
    port = worker_port(cfg, i)
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": _metadata(cfg, name, ROLE_WORKER),
        "spec": {
            "type": "NodePort",
            "selector": selector(name),
            "ports": [
                {
                    "name": "tcp",
                    "port": port,
                    "targetPort": port,
                    "nodePort": port,
                    "protocol": "TCP",
                }
            ],
        },
    }
