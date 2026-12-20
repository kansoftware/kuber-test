"""Константы стенда rt-demo, общие для deploy, demo и teardown.

``NS`` и ``LAUNCHER_PORT`` объявлены здесь (тест сверяет NS с namespace
по умолчанию rt_demo.Config). ``MAX_WORKERS`` и селекторы
ре-экспортируются из rt_demo: модули config и manifests используют только
stdlib, поэтому импорт не тянет redis, kubernetes и flask.
"""

from rt_demo.config import MAX_WORKERS
from rt_demo.manifests import (
    BUS_INIT_NAME,
    REDIS_NAME,
    TEARDOWN_SELECTOR,
    WORKER_SELECTOR,
)

__all__ = [
    "BUS_INIT_NAME",
    "CSRF_HEADER",
    "LAUNCHER_PORT",
    "MAX_WORKERS",
    "NS",
    "REDIS_NAME",
    "TEARDOWN_SELECTOR",
    "WORKER_SELECTOR",
]

NS = "rt-system"
LAUNCHER_PORT = 10080
# Изменяющие запросы к API launcher'а шлют этот заголовок, иначе 403
# (защита от CSRF, не аутентификация).
CSRF_HEADER = ("X-RT-Demo", "1")
