"""События шины из /api/status: что считать новым (как в прежнем bash-демо).

База — :class:`Baseline` (events_epoch и events_seq, снятые перед
командой; в bash — строка «epoch:seq»). Не получена — ``None`` (в bash —
сентинел «-»): тогда новых событий нет, иначе старые события буфера
сошли бы за новые.

Новые — события с seq больше seq базы. Если events_epoch отличается от
epoch базы, launcher перезапущен (нумерация началась заново) — новыми
считаются все события буфера; то же, если events_seq меньше seq базы.
"""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from rt_ops.launcher_api import LauncherClient
from rt_ops.runtime import Clock

Status = Mapping[str, Any]
Event = Mapping[str, Any]

BASELINE_TRIES = 3
BASELINE_INTERVAL = 1
DEFAULT_LIMIT = 25

NO_BASE_TEXT = "(базовый seq не получен: события не засчитываются)"
UNAVAILABLE_TEXT = "(событий нет: статус недоступен)"
UNAVAILABLE_NOTE = "# статус launcher'а недоступен"
EPOCH_NOTE = (
    "# launcher перезапущен (events_epoch сменился): "
    "все события буфера считаются новыми"
)
GAP_NOTE = "# часть новых событий уже вытеснена из буфера launcher'а"


@dataclass(frozen=True)
class Baseline:
    """База отсчёта новых событий: epoch буфера и seq последнего события."""

    epoch: str
    seq: int

    @property
    def text(self) -> str:
        """Строка «epoch:seq» (как в прежнем bash-демо)."""
        return f"{self.epoch}:{self.seq}"


@dataclass(frozen=True)
class NewEvents:
    """Отобранные новые события (порядок — как в статусе) и примечания."""

    events: list[Event]
    restarted_note: str | None
    gap_note: str | None


@dataclass(frozen=True)
class Rendered:
    """Вывод режима show: строки stdout и примечания для stderr."""

    out: list[str]
    err: list[str]


def _int(value: object) -> int:
    """``int(value or 0)``, как в прежнем bash-демо.

    Может бросить ValueError/TypeError.
    """
    result: int = int(value or 0)  # type: ignore[call-overload]
    return result


def baseline_from(status: Status | None) -> Baseline | None:
    """База из статуса; статуса нет или поля битые — None."""
    if status is None:
        return None
    try:
        seq = _int(status.get("events_seq"))
    except (ValueError, TypeError):
        return None
    return Baseline(str(status.get("events_epoch") or ""), seq)


def take_baseline(client: LauncherClient, clock: Clock) -> Baseline | None:
    """База событий: до 3 попыток через 1 с; не удалось — None."""
    for attempt in range(1, BASELINE_TRIES + 1):
        base = baseline_from(client.status())
        if base is not None:
            return base
        if attempt < BASELINE_TRIES:
            clock.sleep(BASELINE_INTERVAL)
    return None


def seq_text(base: Baseline | None) -> str:
    """Номер seq базы для сообщений (``${seq0##*:}``); нет базы — «-»."""
    return "-" if base is None else str(base.seq)


def _since(status: Status, base: Baseline) -> tuple[int, str | None]:
    """Порог seq с учётом перезапуска launcher'а и примечание о нём."""
    since = base.seq
    cur = _int(status.get("events_seq"))
    epoch = status.get("events_epoch") or ""
    if base.epoch and epoch and epoch != base.epoch:
        return 0, EPOCH_NOTE
    if cur < since:
        note = (
            f"# launcher перезапущен (events_seq {cur} < {since}): "
            "все события буфера считаются новыми"
        )
        return 0, note
    return since, None


def _check_types(types: Sequence[str]) -> None:
    """Типы — последовательность строк, не одна строка.

    Строка тоже Sequence[str]: ``"stopping,started"`` молча стала бы
    набором символов, и ни одно событие не прошло бы фильтр.
    """
    if isinstance(types, str):
        raise TypeError(
            f"types: нужна последовательность типов, а не строка {types!r}"
        )


def select_new(
    status: Status | None,
    base: Baseline | None,
    types: Sequence[str] = (),
    worker: str = "",
    skip_pod: str = "",
) -> NewEvents:
    """Новые события после base с фильтрами (пустой фильтр — любой).

    types — допустимые типы (пустые строки игнорируются), worker — имя
    worker'а, skip_pod — pod, события которого не считаются. Статус
    недоступен или базы нет — пустой результат без примечаний.
    Строка вместо последовательности types — TypeError.
    """
    _check_types(types)
    if status is None or base is None:
        return NewEvents([], None, None)
    since, restarted = _since(status, base)
    evs: list[Event] = list(status.get("events") or [])
    new = [e for e in evs if _int(e.get("seq")) > since]
    gap = None
    if since and new and min(_int(e.get("seq")) for e in new) > since + 1:
        gap = GAP_NOTE
    wanted = {t for t in types if t}
    out = [
        e
        for e in new
        if (not wanted or e.get("type") in wanted)
        and (not worker or e.get("worker") == worker)
        and (not skip_pod or e.get("pod") != skip_pod)
    ]
    return NewEvents(out, restarted, gap)


def count_workers(new: NewEvents) -> int:
    """Число разных worker'ов среди событий (режим count)."""
    return len({e.get("worker") for e in new.events})


def worker_names(new: NewEvents) -> list[str]:
    """Имена worker'ов, сортированы, без пустых (режим workers)."""
    return sorted({e.get("worker") or "" for e in new.events} - {""})


def format_event(e: Event) -> str:
    """Строка события; время — UTC."""
    ts = time.strftime("%H:%M:%S", time.gmtime(float(e.get("ts") or 0)))
    seq = str(e.get("seq", "?"))
    type_ = str(e.get("type", "?"))
    worker = str(e.get("worker", ""))
    return (
        f"{ts} UTC #{seq:<5} {type_:<9} {worker:<14} "
        f"pod={e.get('pod', '')} node={e.get('node', '')}"
    )


def summary_line(shown: int, total: int) -> str:
    """Итог показа событий."""
    return f"(новых событий: показано {shown} из {total}; время UTC)"


def render(
    status: Status | None,
    base: Baseline | None,
    types: Sequence[str] = (),
    worker: str = "",
    limit: int = DEFAULT_LIMIT,
) -> Rendered:
    """Режим show (events_since): limit новейших, по возрастанию seq.

    Примечания (перезапуск, вытеснение, статус недоступен) — в err.
    Строка вместо последовательности types — TypeError.
    """
    _check_types(types)
    if base is None:
        return Rendered([NO_BASE_TEXT], [])
    if status is None:
        return Rendered([UNAVAILABLE_TEXT], [UNAVAILABLE_NOTE])
    new = select_new(status, base, types, worker)
    err = [n for n in (new.restarted_note, new.gap_note) if n is not None]
    shown = new.events[:limit]
    lines = [format_event(e) for e in reversed(shown)]
    lines.append(summary_line(len(shown), len(new.events)))
    return Rendered(lines, err)
