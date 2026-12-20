"""Разбор /api/status: готовность демо и краткая сводка.

* :func:`ready_problems` — проверка готовности прежнего bash-демо:
  невыполненные условия готовности в том же порядке и с теми же
  текстами; пусто — всё готово.
* :func:`summary_lines` — сводка прежнего bash-демо: строки, которые печатал
  Python-однострочник (``print`` с несколькими аргументами, ``dict``
  в repr).
* :func:`alive_names` — alive_names: живые по heartbeat, сортированы.
"""

import collections
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

Status = Mapping[str, Any]
ProblemKind = Literal[
    "unavailable", "running", "phase", "bus_ready", "bus", "deps", "alive"
]


@dataclass(frozen=True)
class Problem:
    """Невыполненное условие готовности: вид и текст для вывода."""

    kind: ProblemKind
    text: str


def ready_problems(status: Status | None, redis_ready: int) -> list[Problem]:
    """Невыполненные условия готовности (как в прежнем bash-демо).

    status — /api/status (None — недоступен), redis_ready — readyReplicas
    Deployment'а redis-bus. Пустой список — демо готово.
    """
    if status is None:
        return [Problem("unavailable", "статус launcher'а недоступен")]
    b = status.get("bootstrap") or {}
    total = int(status.get("total_workers") or 0)
    deps = len(status.get("worker_deployments") or [])
    alive = len(status.get("workers_alive") or [])
    bad: list[Problem] = []
    if b.get("running"):
        bad.append(
            Problem(
                "running", f"bootstrap выполняется (фаза {b.get('phase')})"
            )
        )
    elif b.get("phase") != "done":
        bad.append(
            Problem("phase", f"фаза bootstrap: {b.get('phase')} (нужна done)")
        )
    if redis_ready < 1:
        bad.append(Problem("bus_ready", "redis-bus не Ready"))
    if status.get("bus") != "ok":
        bad.append(Problem("bus", f"шина: {status.get('bus')}"))
    if deps != total:
        bad.append(
            Problem("deps", f"worker Deployment'ов: {deps} (нужно {total})")
        )
    if alive < total:
        bad.append(
            Problem("alive", f"живых по heartbeat: {alive} (нужно >= {total})")
        )
    return bad


def only_alive_missing(problems: list[Problem]) -> bool:
    """Не хватает только heartbeat: структурно всё готово, pod'ы стартуют."""
    return [p.kind for p in problems] == ["alive"]


def alive_names(status: Status | None) -> list[str]:
    """Имена живых по heartbeat, сортированы, без повторов."""
    if status is None:
        return []
    return sorted(set(status.get("workers_alive") or []))


def summary_lines(status: Status) -> list[str]:
    """Строки краткой сводки (как в прежнем bash-демо)."""
    s = status
    b = s.get("bootstrap") or {}
    pods = s.get("pods") or []
    phases = collections.Counter(p.get("phase") for p in pods)
    nodes = collections.Counter(
        p.get("node") or "-" for p in pods if p.get("role") == "worker"
    )
    sh = s.get("shared") or {}
    lines = [
        f"bootstrap: {b.get('phase', b)}",
        f"шина: {s.get('bus')}",
        f"worker Deployment'ов: {len(s.get('worker_deployments') or [])}"
        f" из {s.get('total_workers')}",
        f"живых worker'ов (heartbeat): {len(s.get('workers_alive') or [])}",
        f"pod'ов: {len(pods)} {dict(phases)}",
        f"worker'ы по узлам: {dict(nodes)}",
        f"файлов в {sh.get('dir')} : {len(sh.get('files') or [])}",
    ]
    if sh.get("available") is False:
        lines.append(f"общая папка недоступна: {sh.get('unavailable')}")
    if s.get("k8s_error"):
        lines.append(f"ошибка K8s: {s['k8s_error']}")
    return lines
