"""Командная строка rt_ops: ``rt-ops.py <deploy|demo|teardown> [аргументы]``.

:func:`run` выбирает подкоманду по первому аргументу и передаёт ей
остальные. Коды выхода: код обработчика; ``OpsError`` — его code
(``ОШИБКА: …`` в stderr); Ctrl+C — 130; нет подкоманды или она
неизвестна — 2. :func:`main` запускает run с :meth:`Runtime.real`.
"""

import sys
from collections.abc import Callable, Sequence

from rt_ops import deploy
from rt_ops.errors import CommandFailedError, OpsError, UsageError
from rt_ops.runtime import Runtime

# Обработчик подкоманды: (аргументы после имени, runtime) -> код выхода.
Handler = Callable[[Sequence[str], Runtime], int]

USAGE = """\
Использование: rt-ops.py <подкоманда> [аргументы]

Подкоманды:
  deploy     развернуть демо в кластере (scripts/deploy.sh)
  demo       пошаговая демонстрация (scripts/demo.sh)
  teardown   удалить демо из кластера (scripts/teardown.sh)
"""


def _not_ported(name: str) -> Handler:
    """Заглушка подкоманды, которая ещё не перенесена на Python."""

    def handler(args: Sequence[str], rt: Runtime) -> int:
        raise OpsError(f"подкоманда {name} ещё не перенесена на Python")

    return handler


COMMANDS: dict[str, Handler] = {
    "deploy": deploy.run,
    "demo": _not_ported("demo"),
    "teardown": _not_ported("teardown"),
}


def _dispatch(argv: Sequence[str], rt: Runtime) -> int:
    """Разбирает имя подкоманды и вызывает её обработчик."""
    if not argv:
        raise UsageError(
            "не указана подкоманда (допустимо: " + ", ".join(COMMANDS) + ")"
        )
    name, args = argv[0], argv[1:]
    if name in ("-h", "--help"):
        rt.stdout.write(USAGE)
        rt.stdout.flush()
        return 0
    handler = COMMANDS.get(name)
    if handler is None:
        raise UsageError(
            f"неизвестная подкоманда: {name} (допустимо: "
            + ", ".join(COMMANDS)
            + ")"
        )
    return handler(args, rt)


def run(argv: Sequence[str], rt: Runtime) -> int:
    """Выполняет подкоманду из argv и возвращает код выхода."""
    try:
        return _dispatch(argv, rt)
    except OpsError as exc:
        rt.stdout.flush()
        rt.stderr.write(f"ОШИБКА: {exc.message}\n")
        rt.stderr.flush()
        return exc.code
    except CommandFailedError as exc:
        rt.stdout.flush()
        rt.stderr.flush()
        return exc.code
    except KeyboardInterrupt:
        return 130


def main() -> None:
    """Точка входа процесса: run(sys.argv[1:]) и выход с его кодом."""
    sys.exit(run(sys.argv[1:], Runtime.real()))
