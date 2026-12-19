"""Кладёт <repo>/app в sys.path, чтобы тесты могли импортировать rt_demo.

Импортируется каждым тестовым модулем: `import _path  # noqa: F401`.
(unittest discover -s tests запускает тесты как модули верхнего уровня.)
"""

import os
import sys

APP_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), os.pardir, "app")
)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)
