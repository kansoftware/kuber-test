"""Job bus-initializer: подготовка Redis-шины и общей папки.

Порядок работы (:func:`main`):

1. PING до успеха (:func:`wait_for_bus`; таймаут 120 с, по таймауту —
   выход с кодом 1, и Job перезапустит pod);
2. удалить ключи rt:*, SET rt:bus:ready 1, PUBLISH rt:events
   ``{"type": "bus-ready"}`` (:func:`reset_bus`);
3. создать <shared>/workers/ и <shared>/events.log, дописать строку
   "bus initialized" (:func:`prepare_shared`).

Запуск: ``python3 -m rt_demo.bus_init`` (контейнер Job bus-initializer).
"""

import logging
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping
from types import FrameType

from rt_demo import common
from rt_demo.config import Config

log = logging.getLogger("rt_demo.bus_init")

PING_TIMEOUT_SEC = 120
PING_INTERVAL_SEC = 2


def wait_for_bus(
    r: common.RedisLike,
    timeout: float = PING_TIMEOUT_SEC,
    interval: float = PING_INTERVAL_SEC,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Повторяет PING с паузой interval до успешного ответа Redis.

    По истечении timeout секунд бросает TimeoutError. sleep и clock
    подменяются в тестах, чтобы не ждать реального времени.
    """
    deadline = clock() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            if r.ping():
                log.info("redis отвечает на PING (попытка %d)", attempt)
                return
        except Exception as exc:  # любая ошибка соединения — повторяем
            log.info("redis недоступен (попытка %d): %s", attempt, exc)
        if clock() >= deadline:
            raise TimeoutError(f"redis не ответил на PING за {timeout} с")
        sleep(interval)


def reset_bus(
    r: common.RedisLike, pod: str | None = None, node: str | None = None
) -> int:
    """Очищает шину и объявляет её готовой.

    Удаляет ключи rt:*, ставит флаг rt:bus:ready и публикует событие
    bus-ready (pod и node — откуда выполнена инициализация).
    Возвращает число удалённых ключей.
    """
    keys = list(r.scan_iter(match="rt:*"))
    deleted = int(r.delete(*keys)) if keys else 0
    r.set(common.BUS_READY_KEY, "1")
    r.publish(
        common.EVENTS_CHANNEL,
        common.event_message("bus-ready", pod=pod, node=node),
    )
    log.info(
        "удалено ключей rt:*: %d; rt:bus:ready=1; опубликовано bus-ready",
        deleted,
    )
    return deleted


def prepare_shared(shared_dir: str, pod: str = "-", node: str = "-") -> None:
    """Создаёт каталог workers/ и дописывает "bus initialized" в events.log."""
    os.makedirs(os.path.join(shared_dir, "workers"), exist_ok=True)
    common.append_line(
        os.path.join(shared_dir, "events.log"),
        common.format_line(
            "bus initialized", worker="bus-initializer", pod=pod, node=node
        ),
    )
    log.info("общая папка %s подготовлена", shared_dir)


def main(
    env: Mapping[str, str] | None = None,
    redis_factory: Callable[[Config], common.RedisLike] = (
        common.connect_redis
    ),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Выполняет инициализацию шины; возвращает код выхода процесса.

    env — окружение (по умолчанию os.environ), redis_factory создаёт
    клиента по Config. Возвращает 0 при успехе и 1, если Redis не
    ответил за PING_TIMEOUT_SEC.
    """
    if env is None:
        env = os.environ
    cfg = Config.from_env(env)
    pod = env.get("POD_NAME") or "-"
    node = env.get("NODE_NAME") or "-"
    log.info(
        "bus-initializer: redis=%s:%d shared=%s pod=%s node=%s",
        cfg.redis_host,
        cfg.redis_port,
        cfg.shared_dir,
        pod,
        node,
    )
    r = redis_factory(cfg)
    try:
        wait_for_bus(r, sleep=sleep, clock=clock)
    except TimeoutError as exc:
        log.error("%s", exc)
        return 1
    reset_bus(r, pod=pod, node=node)
    prepare_shared(cfg.shared_dir, pod=pod, node=node)
    log.info("шина инициализирована")
    return 0


def _on_sigterm(signum: int, _frame: FrameType | None) -> None:
    """Завершает процесс с кодом 1 по SIGTERM.

    Процесс работает PID 1 в pod'е Job: без обработчика SIGTERM
    игнорируется, и pod ждёт grace period. Код 1 — работа не завершена,
    Job при необходимости перезапустит pod.
    """
    log.info("получен сигнал %d, bus-initializer прерван", signum)
    sys.exit(1)


if __name__ == "__main__":
    common.setup_logging("rt_demo.bus_init")
    signal.signal(signal.SIGTERM, _on_sigterm)
    sys.exit(main())
