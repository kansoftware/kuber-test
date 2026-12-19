"""Конфигурация rt-demo из переменных окружения.

Пустая или отсутствующая переменная означает значение по умолчанию.
Числовые значения проверяются: мусор и отрицательные числа -> ValueError.
"""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass


def _get_str(env: Mapping[str, str], key: str, default: str) -> str:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _get_int(
    env: Mapping[str, str], key: str, default: int, minimum: int = 0
) -> int:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(
            f"{key}: ожидается целое число, получено {raw!r}"
        ) from None
    if value < minimum:
        raise ValueError(
            f"{key}: значение должно быть >= {minimum}, получено {value}"
        )
    return value


def _get_float(env: Mapping[str, str], key: str, default: float) -> float:
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        raise ValueError(f"{key}: ожидается число, получено {raw!r}") from None
    if not math.isfinite(value) or value < 0:
        raise ValueError(
            f"{key}: значение должно быть конечным и >= 0, получено {raw!r}"
        )
    return value


@dataclass(frozen=True)
class Config:
    namespace: str = "rt-system"
    image: str = "rt-demo:1.0"
    total_workers: int = 30
    batch_size: int = 5
    batch_delay_sec: float = 0.5
    port_workers: int = 3
    redis_host: str = "redis-bus"
    redis_port: int = 6379
    shared_dir: str = "/shared"
    base_port: int = 10000  # worker i слушает base_port + i
    pvc_name: str = "rt-shared"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        if env is None:
            env = os.environ
        d = cls()
        return cls(
            namespace=_get_str(env, "NAMESPACE", d.namespace),
            image=_get_str(env, "IMAGE", d.image),
            total_workers=_get_int(env, "TOTAL_WORKERS", d.total_workers),
            batch_size=_get_int(env, "BATCH_SIZE", d.batch_size, minimum=1),
            batch_delay_sec=_get_float(
                env, "BATCH_DELAY_SEC", d.batch_delay_sec
            ),
            port_workers=_get_int(env, "PORT_WORKERS", d.port_workers),
            redis_host=_get_str(env, "REDIS_HOST", d.redis_host),
            redis_port=_get_int(env, "REDIS_PORT", d.redis_port, minimum=1),
            shared_dir=_get_str(env, "SHARED_DIR", d.shared_dir),
            base_port=_get_int(env, "BASE_PORT", d.base_port, minimum=1),
            pvc_name=_get_str(env, "PVC_NAME", d.pvc_name),
        )
