"""Кладёт <repo>/app и <repo>/scripts в sys.path для тестов.

Так тесты могут импортировать rt_demo и rt_ops. Импортируется каждым
тестовым модулем: `import _path  # noqa: F401`.
(unittest discover -s tests запускает тесты как модули верхнего уровня.)
"""

import os
import sys

_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
APP_DIR = os.path.join(_REPO, "app")
SCRIPTS_DIR = os.path.join(_REPO, "scripts")
for _dir in (SCRIPTS_DIR, APP_DIR):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
