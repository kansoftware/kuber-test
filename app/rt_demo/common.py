"""Общие помощники процессов rt-demo: Redis, события шины, логи.

Содержимое модуля:

* имена каналов и ключей Redis-шины (``EVENTS_CHANNEL``,
  ``COMMANDS_CHANNEL``, ``WORKERS_SET``, ``BUS_READY_KEY``) и функции
  построения ключей (:func:`hb_key`, :func:`worker_key`);
* протоколы :class:`PubSubLike` и :class:`RedisLike` — минимальный
  интерфейс клиента redis, который используют launcher, worker и
  bus_init (настоящий ``redis.Redis`` и тестовые фейки ему соответствуют);
* :func:`connect_redis` — создание клиента redis;
* :func:`event_message` — JSON-сообщение для канала ``rt:events``;
* :func:`format_line`, :func:`append_line` — строки логов общей папки
  (запись под ``fcntl.lockf``: ``O_APPEND`` на NFS не атомарен);
* :func:`setup_logging` — настройка логирования процесса в stdout.

Пакет redis импортируется лениво (Ruling R1), поэтому модуль
импортируется на хосте, где redis не установлен.
"""

import datetime
import errno
import fcntl
import importlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Iterator
from typing import Any, Protocol

from rt_demo.config import Config

EVENTS_CHANNEL = "rt:events"
COMMANDS_CHANNEL = "rt:commands"
WORKERS_SET = "rt:workers"
BUS_READY_KEY = "rt:bus:ready"

_log = logging.getLogger("rt_demo.common")

# Предупреждение о ENOLCK в append_line уже выведено (один раз на процесс).
_lock_unsupported_warned = False

# Блокировки fcntl.lockf принадлежат процессу, а не потоку: потоки одного
# процесса ими не разделяются (второй поток «захватывает» уже взятую
# процессом блокировку, а LOCK_UN одного потока снимает её и у другого).
# Поэтому append_line держит ещё и замок потоков на время open, lockf,
# write и close. Замок — свой для каждого файла (ключ — os.path.abspath),
# чтобы зависшая запись в один файл (например, events.log на NFS) не
# блокировала запись в другой (worker.log). _append_locks_guard защищает
# только сам словарь.
_append_locks: dict[str, threading.Lock] = {}
_append_locks_guard = threading.Lock()


def _append_lock_for(path: str) -> threading.Lock:
    """Возвращает замок потоков для файла path (создаёт при первом вызове)."""
    key = os.path.abspath(path)
    with _append_locks_guard:
        lock = _append_locks.get(key)
        if lock is None:
            lock = _append_locks[key] = threading.Lock()
        return lock


class PubSubLike(Protocol):
    """Подписка Redis (подмножество ``redis.client.PubSub``)."""

    def subscribe(self, *channels: str) -> Any:
        """Подписывается на каналы."""

    def get_message(self, timeout: float = 0.0) -> dict[str, Any] | None:
        """Возвращает очередное сообщение или None по таймауту."""

    def close(self) -> Any:
        """Закрывает подписку и её соединение."""


class RedisLike(Protocol):
    """Клиент Redis (подмножество ``redis.Redis`` с decode_responses).

    Перечислены только команды, которые вызывает rt-demo. Возвращаемые
    значения описаны как Any: у настоящего клиента они зависят от
    настроек соединения, а вызывающий код приводит их явно.
    """

    def ping(self) -> Any:
        """Проверяет соединение (PING)."""

    def set(self, name: str, value: str, ex: int | None = None) -> Any:
        """Записывает строковое значение (SET), ex — TTL в секундах."""

    def delete(self, *names: str) -> Any:
        """Удаляет ключи (DEL); возвращает число удалённых."""

    def scan_iter(self, match: str | None = None) -> Iterator[Any]:
        """Итерирует ключи по шаблону (SCAN)."""

    def sadd(self, name: str, *values: str) -> Any:
        """Добавляет элементы в множество (SADD)."""

    def srem(self, name: str, *values: str) -> Any:
        """Удаляет элементы из множества (SREM)."""

    def hset(self, name: str, *, mapping: dict[str, str]) -> Any:
        """Записывает поля хеша (HSET)."""

    def publish(self, channel: str, message: str) -> Any:
        """Публикует сообщение (PUBLISH); возвращает число получателей."""

    def pubsub(self, ignore_subscribe_messages: bool = False) -> PubSubLike:
        """Создаёт объект подписки."""


def hb_key(name: str) -> str:
    """Возвращает ключ heartbeat worker'а ``rt:hb:<name>``."""
    return f"rt:hb:{name}"


def worker_key(name: str) -> str:
    """Возвращает ключ хеша сведений о worker'е ``rt:worker:<name>``."""
    return f"rt:worker:{name}"


def connect_redis(cfg: Config, timeout: float = 3.0) -> RedisLike:
    """Создаёт клиента redis по настройкам cfg (ленивый импорт redis).

    Соединение устанавливается при первой команде, а не здесь.
    timeout — таймаут соединения и операций сокета в секундах.
    """
    # Ленивый импорт (Ruling R1): на хосте без redis модуль common должен
    # импортироваться. import_module вместо оператора import: для redis
    # mypy требует пакет заглушек types-redis, которого в образе нет,
    # а результат import_module типизирован как модуль с Any-атрибутами.
    redis = importlib.import_module("redis")

    client: RedisLike = redis.Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        decode_responses=True,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        health_check_interval=30,
    )
    return client


def iso_now() -> str:
    """Возвращает текущее время UTC в ISO 8601 с точностью до секунд."""
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")


def event_message(type_: str, **fields: Any) -> str:
    """Формирует JSON-сообщение для канала rt:events (Ruling R2).

    Формат: ``{"type": type_, <fields>, "ts": unix-время}``. Поля со
    значением None отбрасываются; ``ts`` подставляется, если не передан.
    """
    msg: dict[str, Any] = {"type": type_}
    msg.update({k: v for k, v in fields.items() if v is not None})
    msg.setdefault("ts", time.time())
    return json.dumps(msg, ensure_ascii=False)


def format_line(
    event: str, worker: str = "-", pod: str = "-", node: str = "-"
) -> str:
    """Возвращает человекочитаемую строку лога общей папки.

    Строка не содержит перевода строки в конце.
    """
    return f"{iso_now()} worker={worker} pod={pod} node={node} event={event}"


def append_line(path: str, line: str) -> None:
    """Дописывает строку line в файл path, создавая каталоги при нужде.

    Запись идёт под эксклюзивной блокировкой ``fcntl.lockf`` на весь
    файл, строка пишется одним ``os.write``. Причина: в events.log
    одновременно пишут pod'ы с разных узлов, а ``O_APPEND`` на NFS не
    атомарен между клиентами — смещение конца файла каждый клиент
    вычисляет сам, и параллельные записи затирают друг друга (в файле
    появляются NUL-байты и пропадают строки). Блокировки NFSv4 входят
    в протокол и действуют между клиентами. Блокировка снимается в
    ``finally``, даже если запись завершилась ошибкой.

    ``lockf`` действует между процессами, но не между потоками одного
    процесса, поэтому open, lockf, запись и close выполняются ещё и под
    ``threading.Lock`` этого файла (свой замок на каждый путь, ключ —
    ``os.path.abspath``: запись в один файл не ждёт запись в другой).

    Если сервер не поддерживает блокировки (``lockf`` → ``ENOLCK``),
    строка пишется без блокировки; предупреждение логируется один раз
    на процесс.
    """
    global _lock_unsupported_warned
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = (line.rstrip("\n") + "\n").encode("utf-8")
    # open/close тоже под замком: закрытие любого fd файла снимает все
    # lockf-блокировки процесса на нём, в том числе взятую другим потоком.
    with _append_lock_for(path):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            locked = True
            try:
                # Явное начало 0 и длина 0: блокируется весь файл, включая
                # будущий конец, независимо от текущего смещения fd.
                fcntl.lockf(fd, fcntl.LOCK_EX, 0, 0, os.SEEK_SET)
            except OSError as exc:
                if exc.errno != errno.ENOLCK:
                    raise
                locked = False
                if not _lock_unsupported_warned:
                    _lock_unsupported_warned = True
                    _log.warning(
                        "lockf не поддерживается (%s): %s и дальнейшие "
                        "строки пишутся без блокировки",
                        exc,
                        path,
                    )
            try:
                os.write(fd, data)
            finally:
                if locked:
                    fcntl.lockf(fd, fcntl.LOCK_UN, 0, 0, os.SEEK_SET)
        finally:
            os.close(fd)


def setup_logging(name: str) -> logging.Logger:
    """Настраивает корневой логгер (stdout, INFO) и возвращает логгер name."""
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        force=True,
    )
    return logging.getLogger(name)
