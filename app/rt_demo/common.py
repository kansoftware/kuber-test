"""Общие помощники для процессов rt-demo: подключение к Redis, события, логи.

redis импортируется лениво (Ruling R1), поэтому модуль импортируется на хосте без redis.
"""
import datetime
import json
import logging
import os
import sys
import time

EVENTS_CHANNEL = "rt:events"
COMMANDS_CHANNEL = "rt:commands"
WORKERS_SET = "rt:workers"
BUS_READY_KEY = "rt:bus:ready"


def hb_key(name: str) -> str:
    return f"rt:hb:{name}"


def worker_key(name: str) -> str:
    return f"rt:worker:{name}"


def connect_redis(cfg, timeout: float = 3.0):
    """Создаёт клиента redis (ленивый импорт). Соединение устанавливается при первом вызове."""
    import redis  # noqa: WPS433 — ленивый импорт, см. Ruling R1

    return redis.Redis(
        host=cfg.redis_host,
        port=cfg.redis_port,
        decode_responses=True,
        socket_timeout=timeout,
        socket_connect_timeout=timeout,
        health_check_interval=30,
    )


def iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def event_message(type_: str, **fields) -> str:
    """JSON для rt:events (Ruling R2): {"type": ..., <fields>, "ts": unix}."""
    msg = {"type": type_}
    msg.update({k: v for k, v in fields.items() if v is not None})
    msg.setdefault("ts", time.time())
    return json.dumps(msg, ensure_ascii=False)


def format_line(event: str, worker: str = "-", pod: str = "-", node: str = "-") -> str:
    """Одна человекочитаемая строка лога общей папки (без перевода строки)."""
    return f"{iso_now()} worker={worker} pod={pod} node={node} event={event}"


def append_line(path: str, line: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")


def setup_logging(name: str) -> logging.Logger:
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        force=True,
    )
    return logging.getLogger(name)
