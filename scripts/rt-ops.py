#!/usr/bin/env python3
"""Точка входа rt_ops: ``rt-ops.py <deploy|demo|teardown> [аргументы]``.

Проверяет версию Python (>= 3.11), кладёт ``<repo>/app`` (rt_demo) и
``<repo>/scripts`` (rt_ops) в начало sys.path — пути вычисляются от
__file__, поэтому запуск возможен из любого каталога — и вызывает
rt_ops.cli.main().
"""

import os
import sys

if sys.version_info < (3, 11):  # noqa: UP036  # проверка для старых python3
    sys.stderr.write("ОШИБКА: нужен Python >= 3.11\n")
    sys.exit(1)

_SCRIPTS = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_SCRIPTS)
sys.path[:0] = [os.path.join(_REPO, "app"), _SCRIPTS]

from rt_ops.cli import main  # noqa: E402  # после настройки sys.path

if __name__ == "__main__":
    main()
