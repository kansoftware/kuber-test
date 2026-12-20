"""Командная строка rt_ops: ``rt-ops.py <deploy|demo|teardown> [аргументы]``.

:func:`run` выбирает подкоманду по первому аргументу и передаёт ей
остальные. Коды выхода: код обработчика; ``OpsError`` — его code
(``ОШИБКА: …`` в stderr); Ctrl+C — 130; нет подкоманды или она
неизвестна — 2; закрытый stdout (BrokenPipeError) — 141.
:func:`main` запускает run с :meth:`Runtime.real`.
"""

import os
import sys
from collections.abc import Sequence

from rt_ops import demo, deploy, teardown
from rt_ops.errors import UsageError
from rt_ops.handler import Handler, run_guarded
from rt_ops.runtime import Runtime

# Код выхода при закрытом stdout: 128 + SIGPIPE(13), как в shell.
RC_SIGPIPE = 141

USAGE = """\
Использование: rt-ops.py <подкоманда> [аргументы]

Подкоманды:
  deploy     развернуть демо в кластере (scripts/deploy.sh)
  demo       пошаговая демонстрация (scripts/demo.sh)
  teardown   удалить демо из кластера (scripts/teardown.sh)
"""


COMMANDS: dict[str, Handler] = {
    "deploy": deploy.run,
    "demo": demo.run,
    "teardown": teardown.run,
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
        return run_guarded(_dispatch, argv, rt)
    except KeyboardInterrupt:
        return 130


def main() -> None:
    """Точка входа процесса: run(sys.argv[1:]) и выход с его кодом.

    Читатель stdout закрыл канал (``demo.sh --help | head -c1``) — тихий
    выход с кодом 141 (128+SIGPIPE), как у shell-скрипта, убитого
    SIGPIPE: stdout перенаправляется в /dev/null, чтобы финальный flush
    интерпретатора не напечатал traceback.
    """
    try:
        code = run(sys.argv[1:], Runtime.real())
        sys.stdout.flush()
    except BrokenPipeError:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
        code = RC_SIGPIPE
    sys.exit(code)
