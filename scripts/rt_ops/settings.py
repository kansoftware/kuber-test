"""Числовые настройки из переменных окружения (таймауты, число попыток).

В bash такие значения шли в арифметику ``$((…))`` без проверки; здесь
нецелое значение — :class:`~rt_ops.errors.OpsError` до обращения к
кластеру. Пустое значение — значение по умолчанию (как ``${X:-N}``).
"""

import re
from collections.abc import Mapping

from rt_ops.errors import OpsError

_DIGITS = re.compile("[0-9]+")


def env_int(
    env: Mapping[str, str], name: str, default: int, unit: str = ""
) -> int:
    """Целое >= 0 из env[name]; пусто — default; иначе — OpsError.

    unit дописывается к тексту ошибки: «целым числом<unit>», например
    «целым числом секунд». Ведущие нули не делают число восьмеричным.
    """
    value = env.get(name, "")
    if not value:
        return default
    if not _DIGITS.fullmatch(value):
        suffix = f" {unit}" if unit else ""
        raise OpsError(
            f"{name} должно быть целым числом{suffix}, получено '{value}'"
        )
    return int(value, 10)


def env_seconds(env: Mapping[str, str], name: str, default: int) -> int:
    """Таймаут в секундах: :func:`env_int` с текстом «целым числом секунд»."""
    return env_int(env, name, default, "секунд")
