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
* :func:`format_line`, :func:`append_line` — строки логов общей папки;
* :func:`setup_logging` — настройка логирования процесса в stdout.

Пакет redis импортируется лениво (Ruling R1), поэтому модуль
импортируется на хосте, где redis не установлен.
"""

import datetime
import importlib
import json
import logging
import os
import sys
import time
from collections.abc import Iterator
from typing import Any, Protocol

from rt_demo.config import Config

EVENTS_CHANNEL = "rt:events"
COMMANDS_CHANNEL = "rt:commands"
WORKERS_SET = "rt:workers"
BUS_READY_KEY = "rt:bus:ready"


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
    """Дописывает строку line в файл path, создавая каталоги при нужде."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


def setup_logging(name: str) -> logging.Logger:
    """Настраивает корневой логгер (stdout, INFO) и возвращает логгер name."""
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        force=True,
    )
    return logging.getLogger(name)
