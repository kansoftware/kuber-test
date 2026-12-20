"""Запуск обработчика подкоманды и общий разбор аргументов.

:func:`run_guarded` переводит исключения в код выхода;
:func:`help_only` — аргументы подкоманд без опций, кроме справки.

Общий для :mod:`rt_ops.cli` и шага 9 demo, который вызывает teardown
в том же процессе (в bash — ``"$ROOT/scripts/teardown.sh" || td_rc=$?``).
"""

from collections.abc import Callable, Sequence

from rt_ops.errors import CommandFailedError, OpsError, UsageError
from rt_ops.runtime import Runtime

# Обработчик подкоманды: (аргументы после имени, runtime) -> код выхода.
Handler = Callable[[Sequence[str], Runtime], int]


def run_guarded(handler: Handler, args: Sequence[str], rt: Runtime) -> int:
    """Вызывает handler(args, rt) и возвращает код выхода.

    ``OpsError`` — ``ОШИБКА: <message>`` в stderr и его code;
    ``CommandFailedError`` — код упавшей команды без сообщения (её вывод
    уже напечатан). Остальные исключения не перехватываются.
    """
    try:
        return handler(args, rt)
    except OpsError as exc:
        rt.stdout.flush()
        rt.stderr.write(f"ОШИБКА: {exc.message}\n")
        rt.stderr.flush()
        return exc.code
    except CommandFailedError as exc:
        rt.stdout.flush()
        rt.stderr.flush()
        return exc.code


def help_only(args: Sequence[str]) -> bool:
    """Аргументы без опций: True — справка; любой другой — UsageError."""
    for arg in args:
        if arg in ("-h", "--help"):
            return True
        raise UsageError(
            f"неизвестный аргумент: {arg} (допустимо: -h, --help)"
        )
    return False
