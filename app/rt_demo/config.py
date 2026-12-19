"""Конфигурация rt-demo из переменных окружения.

Содержимое модуля:

* ``MAX_WORKERS`` — верхний предел числа worker'ов (единственный
  источник: его используют и Config, и launcher);
* :class:`Config` — неизменяемый набор настроек (namespace, образ,
  число worker'ов, параметры пачек, адрес Redis, общая папка, порты);
  согласованность значений проверяется при создании (``__post_init__``);
* :meth:`Config.from_env` — чтение настроек из окружения;
* ``_get_str``, ``_get_int``, ``_get_float`` — разбор отдельных
  переменных с проверкой.

Пустая или отсутствующая переменная означает значение по умолчанию.
Числовые значения проверяются: мусор и отрицательные числа -> ValueError.
Кроме того (ValueError с русским сообщением при старте процесса):

* TOTAL_WORKERS <= MAX_WORKERS, PORT_WORKERS <= TOTAL_WORKERS;
* REDIS_PORT, NODE_PORT_MIN, NODE_PORT_MAX — в 1..65535,
  NODE_PORT_MIN <= NODE_PORT_MAX;
* порты worker'ов BASE_PORT+1..BASE_PORT+PORT_WORKERS лежат в
  NODE_PORT_MIN..NODE_PORT_MAX (диапазон --service-node-port-range
  кластера; по умолчанию 10000..20000).
"""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass

# Предел числа worker'ов (TOTAL_WORKERS и count в API масштабирования).
MAX_WORKERS = 200
# Наибольший номер TCP-порта.
MAX_PORT = 65535


def _get_str(env: Mapping[str, str], key: str, default: str) -> str:
    """Возвращает строку env[key] без пробелов по краям или default."""
    raw = env.get(key)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _get_int(
    env: Mapping[str, str],
    key: str,
    default: int,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """Возвращает целое env[key] или default.

    Бросает ValueError, если значение не целое, меньше minimum или
    больше maximum (если maximum задан).
    """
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
    if maximum is not None and value > maximum:
        raise ValueError(
            f"{key}: значение должно быть <= {maximum}, получено {value}"
        )
    return value


def _get_float(env: Mapping[str, str], key: str, default: float) -> float:
    """Возвращает неотрицательное конечное число env[key] или default.

    Бросает ValueError для нечисловых, бесконечных и отрицательных значений.
    """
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
    """Настройки rt-demo; значения по умолчанию совпадают с манифестами.

    Атрибуты соответствуют переменным окружения NAMESPACE, IMAGE,
    TOTAL_WORKERS, BATCH_SIZE, BATCH_DELAY_SEC, PORT_WORKERS, REDIS_HOST,
    REDIS_PORT, SHARED_DIR, BASE_PORT, PVC_NAME, NODE_PORT_MIN,
    NODE_PORT_MAX. Ограничения между полями проверяет
    :meth:`__post_init__`.
    """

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
    # Диапазон NodePort кластера (--service-node-port-range).
    node_port_min: int = 10000
    node_port_max: int = 20000

    def __post_init__(self) -> None:
        """Проверяет согласованность настроек.

        Бросает ValueError (с именем переменной окружения), если
        TOTAL_WORKERS > MAX_WORKERS, PORT_WORKERS > TOTAL_WORKERS,
        REDIS_PORT или границы NodePort вне 1..65535, NODE_PORT_MIN >
        NODE_PORT_MAX либо порты worker'ов не попадают в диапазон NodePort.
        """
        if not 0 <= self.total_workers <= MAX_WORKERS:
            raise ValueError(
                f"TOTAL_WORKERS: значение должно быть в 0..{MAX_WORKERS}, "
                f"получено {self.total_workers}"
            )
        if not 0 <= self.port_workers <= self.total_workers:
            raise ValueError(
                "PORT_WORKERS: значение должно быть в 0..TOTAL_WORKERS "
                f"({self.total_workers}), получено {self.port_workers}"
            )
        for key, port in (
            ("REDIS_PORT", self.redis_port),
            ("NODE_PORT_MIN", self.node_port_min),
            ("NODE_PORT_MAX", self.node_port_max),
        ):
            if not 1 <= port <= MAX_PORT:
                raise ValueError(
                    f"{key}: порт должен быть в 1..{MAX_PORT}, получено {port}"
                )
        if self.node_port_min > self.node_port_max:
            raise ValueError(
                f"NODE_PORT_MIN ({self.node_port_min}) больше "
                f"NODE_PORT_MAX ({self.node_port_max})"
            )
        if self.port_workers > 0:
            first = self.base_port + 1
            last = self.base_port + self.port_workers
            if first < self.node_port_min or last > self.node_port_max:
                raise ValueError(
                    f"BASE_PORT: порты worker'ов {first}..{last} "
                    "(BASE_PORT+1..BASE_PORT+PORT_WORKERS) должны лежать "
                    f"в диапазоне NodePort {self.node_port_min}.."
                    f"{self.node_port_max} (NODE_PORT_MIN..NODE_PORT_MAX)"
                )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        """Создаёт Config из env (по умолчанию — os.environ).

        Бросает ValueError при некорректных числовых значениях и
        нарушении ограничений между ними (см. :meth:`__post_init__`).
        """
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
            redis_port=_get_int(
                env, "REDIS_PORT", d.redis_port, minimum=1, maximum=MAX_PORT
            ),
            shared_dir=_get_str(env, "SHARED_DIR", d.shared_dir),
            base_port=_get_int(env, "BASE_PORT", d.base_port, minimum=1),
            pvc_name=_get_str(env, "PVC_NAME", d.pvc_name),
            node_port_min=_get_int(
                env, "NODE_PORT_MIN", d.node_port_min, minimum=1
            ),
            node_port_max=_get_int(
                env, "NODE_PORT_MAX", d.node_port_max, minimum=1
            ),
        )
