"""Ожидание условия с таймаутом (вместо циклов с ``SECONDS``/``sleep``).

Семантика bash-циклов ``deadline=$((SECONDS + T))``: проверить, при
успехе выйти; если время вышло — сдаться; иначе пауза и снова.
"""

from collections.abc import Callable
from typing import TypeVar

from rt_ops.runtime import Clock

T = TypeVar("T")


def poll(
    clock: Clock, timeout: float, interval: float, fn: Callable[[], T | None]
) -> T | None:
    """Вызывает fn, пока она не вернёт не-None, но не дольше timeout.

    Возвращает первый не-None результат fn или None, если к моменту
    очередной неудачной попытки прошло timeout секунд. Между попытками —
    clock.sleep(interval).
    """
    deadline = clock.monotonic() + timeout
    while True:
        result = fn()
        if result is not None:
            return result
        if clock.monotonic() >= deadline:
            return None
        clock.sleep(interval)
