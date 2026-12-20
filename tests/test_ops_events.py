"""Тесты rt_ops.events: отбор новых событий шины (как в прежнем bash-демо)."""

import unittest
from typing import Any

import _path  # noqa: F401  # импорт ради побочного эффекта: sys.path
import ops_fakes
from fakes import FakeClock
from rt_ops import events
from rt_ops.events import Baseline, NewEvents
from rt_ops.launcher_api import LauncherClient


def ev(
    seq: int,
    type_: str = "pong",
    worker: str = "rt-worker-001",
    pod: str = "p",
    node: str = "node-a",
    ts: float = 0.0,
) -> dict[str, Any]:
    """Событие шины в формате /api/status."""
    return {
        "seq": seq,
        "type": type_,
        "worker": worker,
        "pod": pod,
        "node": node,
        "ts": ts,
    }


def status(
    evs: list[dict[str, Any]], seq: int | None = None, epoch: str | None = "e1"
) -> dict[str, Any]:
    """Статус: events новые первыми, как у launcher'а."""
    s: dict[str, Any] = {"events": list(reversed(evs))}
    s["events_seq"] = (
        seq if seq is not None else (max((e["seq"] for e in evs), default=0))
    )
    if epoch is not None:
        s["events_epoch"] = epoch
    return s


def seqs(new: NewEvents) -> list[int]:
    """Номера seq отобранных событий (в порядке статуса)."""
    return [e["seq"] for e in new.events]


class BaselineTest(unittest.TestCase):
    """Baseline из статуса и take_baseline с повторами (как в bash-демо)."""

    def test_from_status(self) -> None:
        """events_epoch/events_seq; нет — '' и 0; мусор — None."""
        self.assertEqual(
            events.baseline_from({"events_epoch": "e1", "events_seq": 7}),
            Baseline("e1", 7),
        )
        self.assertEqual(events.baseline_from({}), Baseline("", 0))
        self.assertEqual(
            events.baseline_from({"events_epoch": None, "events_seq": None}),
            Baseline("", 0),
        )
        self.assertIsNone(events.baseline_from(None))
        self.assertIsNone(events.baseline_from({"events_seq": "x"}))
        self.assertIsNone(events.baseline_from({"events_seq": [1]}))

    def test_text(self) -> None:
        """Baseline.text — «epoch:seq»; seq_text — None → «-»."""
        self.assertEqual(Baseline("e1", 7).text, "e1:7")
        self.assertEqual(events.seq_text(Baseline("e1", 7)), "7")
        self.assertEqual(events.seq_text(None), "-")

    def test_take_baseline_retries(self) -> None:
        """3 попытки через 1 с; все неудачны — None."""
        cluster = ops_fakes.FakeCluster(status_fail=2, seq=5)
        clock = cluster.clock
        client = LauncherClient("http://stub:10080", cluster)
        self.assertEqual(
            events.take_baseline(client, clock), Baseline("e1", 0)
        )
        self.assertEqual(clock.sleeps, [1, 1])
        cluster.st["status_fail"] = 3
        clock2 = FakeClock()
        self.assertIsNone(events.take_baseline(client, clock2))
        self.assertEqual(clock2.sleeps, [1, 1])


class SelectNewTest(unittest.TestCase):
    """select_new: seq, epoch, вытеснение, фильтры."""

    BASE = Baseline("e1", 10)

    def test_only_after_seq(self) -> None:
        """Новые — seq > базы; без рестарта и пропусков — без примечаний."""
        s = status([ev(9), ev(10), ev(11), ev(12)])
        new = events.select_new(s, self.BASE)
        self.assertEqual(seqs(new), [12, 11])
        self.assertIsNone(new.restarted_note)
        self.assertIsNone(new.gap_note)

    def test_epoch_changed(self) -> None:
        """Сменился epoch — все события буфера новые."""
        s = status([ev(1), ev(2)], epoch="e2")
        new = events.select_new(s, self.BASE)
        self.assertEqual(seqs(new), [2, 1])
        self.assertEqual(
            new.restarted_note,
            "# launcher перезапущен (events_epoch сменился): все события "
            "буфера считаются новыми",
        )
        self.assertIsNone(new.gap_note)

    def test_epoch_changed_seq_kept(self) -> None:
        """Сменился epoch, seq уже >= базы — всё равно все новые."""
        s = status([ev(11), ev(12)], epoch="e3")
        self.assertEqual(seqs(events.select_new(s, self.BASE)), [12, 11])

    def test_cur_less_than_since(self) -> None:
        """events_seq < базы (epoch тот же или нет) — все новые."""
        for epoch in ("e1", None):
            s = status([ev(3), ev(4)], epoch=epoch)
            new = events.select_new(s, self.BASE)
            self.assertEqual(seqs(new), [4, 3])
            self.assertEqual(
                new.restarted_note,
                "# launcher перезапущен (events_seq 4 < 10): все события "
                "буфера считаются новыми",
            )

    def test_no_epoch_in_base(self) -> None:
        """У базы нет epoch (старый launcher) — epoch статуса не важен."""
        s = status([ev(11)], epoch="e9")
        new = events.select_new(s, Baseline("", 10))
        self.assertEqual(seqs(new), [11])
        self.assertIsNone(new.restarted_note)

    def test_gap(self) -> None:
        """Первое новое > seq+1 — часть вытеснена из буфера."""
        new = events.select_new(status([ev(13), ev(14)]), self.BASE)
        self.assertEqual(
            new.gap_note,
            "# часть новых событий уже вытеснена из буфера launcher'а",
        )
        self.assertIsNone(
            events.select_new(status([ev(11), ev(13)]), self.BASE).gap_note
        )
        # since 0 (пустая база) — пропусков не бывает
        self.assertIsNone(
            events.select_new(status([ev(5)]), Baseline("e1", 0)).gap_note
        )

    def test_gap_counted_before_filters(self) -> None:
        """Вытеснение считается по всем новым, не по отфильтрованным."""
        s = status([ev(11, "pong"), ev(15, "touched")])
        new = events.select_new(s, self.BASE, types=["touched"])
        self.assertEqual(seqs(new), [15])
        self.assertIsNone(new.gap_note)

    def test_filters(self) -> None:
        """types, worker, skip_pod; пустые типы игнорируются."""
        s = status(
            [
                ev(11, "stopping", "rt-worker-001", "old"),
                ev(12, "started", "rt-worker-001", "old"),
                ev(13, "started", "rt-worker-001", "new"),
                ev(14, "started", "rt-worker-002", "x"),
            ]
        )
        self.assertEqual(
            seqs(
                events.select_new(
                    s,
                    self.BASE,
                    types=["started", ""],
                    worker="rt-worker-001",
                    skip_pod="old",
                )
            ),
            [13],
        )
        self.assertEqual(
            seqs(
                events.select_new(s, self.BASE, types=["stopping", "started"])
            ),
            [14, 13, 12, 11],
        )
        self.assertEqual(
            seqs(events.select_new(s, self.BASE, types=[""])),
            [14, 13, 12, 11],
        )

    def test_types_str_rejected(self) -> None:
        """Строка вместо списка типов — TypeError, а не набор символов."""
        s = status([ev(11, "stopping")])
        with self.assertRaises(TypeError):
            events.select_new(s, self.BASE, types="stopping,started")
        with self.assertRaises(TypeError):
            events.render(s, self.BASE, types="pong")
        # Даже если база не получена — ошибка вызова видна сразу.
        with self.assertRaises(TypeError):
            events.select_new(None, None, types="pong")

    def test_none_base_or_status(self) -> None:
        """База не получена или статус недоступен — событий нет."""
        s = status([ev(11)])
        self.assertEqual(events.select_new(s, None), NewEvents([], None, None))
        self.assertEqual(
            events.select_new(None, self.BASE), NewEvents([], None, None)
        )

    def test_bad_seq_values(self) -> None:
        """seq/events_seq отсутствуют или None — 0."""
        s = {
            "events": [{"type": "pong", "seq": None}, {"type": "pong"}],
            "events_seq": None,
        }
        self.assertEqual(events.select_new(s, Baseline("", 0)).events, [])

    def test_worker_counts(self) -> None:
        """count_workers — разные worker'ы; worker_names — сортированы."""
        s = status(
            [
                ev(11, worker="rt-worker-002"),
                ev(12, worker="rt-worker-001"),
                ev(13, worker="rt-worker-002"),
                ev(14, worker=""),
            ]
        )
        new = events.select_new(s, self.BASE)
        self.assertEqual(events.count_workers(new), 3)
        self.assertEqual(
            events.worker_names(new), ["rt-worker-001", "rt-worker-002"]
        )


class RenderTest(unittest.TestCase):
    """format_event, summary_line и render (режим show)."""

    def test_format_event_utc(self) -> None:
        """Время — UTC, поля выровнены как в прежнем bash-демо."""
        e = ev(
            7,
            "started",
            "rt-worker-001",
            "rt-worker-001-g2",
            "node-b",
            ts=1766160000.9,
        )
        self.assertEqual(
            events.format_event(e),
            "16:00:00 UTC #7     started   rt-worker-001  "
            "pod=rt-worker-001-g2 node=node-b",
        )

    def test_format_event_missing(self) -> None:
        """Нет полей — «?», пустые строки, ts 0 → 00:00:00."""
        self.assertEqual(
            events.format_event({}),
            "00:00:00 UTC #?     ?                        pod= node=",
        )

    def test_summary_line(self) -> None:
        """Строка итога."""
        self.assertEqual(
            events.summary_line(0, 0),
            "(новых событий: показано 0 из 0; время UTC)",
        )

    def test_render_limit_oldest_first(self) -> None:
        """Показываются limit новейших, по возрастанию seq."""
        s = status([ev(i, ts=1766160000 + i) for i in range(11, 16)])
        r = events.render(s, Baseline("e1", 10), limit=2)
        self.assertEqual(
            [line.split()[2] for line in r.out[:-1]], ["#14", "#15"]
        )
        self.assertEqual(
            r.out[-1], "(новых событий: показано 2 из 5; время UTC)"
        )
        self.assertEqual(r.err, [])

    def test_render_notes_to_err(self) -> None:
        """Примечания о рестарте и вытеснении — в err."""
        r = events.render(status([ev(1)], epoch="e2"), Baseline("e1", 10))
        self.assertEqual(len(r.err), 1)
        self.assertIn("events_epoch сменился", r.err[0])
        r = events.render(status([ev(20)]), Baseline("e1", 10))
        self.assertEqual(
            r.err, ["# часть новых событий уже вытеснена из буфера launcher'а"]
        )

    def test_render_no_base(self) -> None:
        """База не получена."""
        r = events.render(status([ev(11)]), None)
        self.assertEqual(
            r.out, ["(базовый seq не получен: события не засчитываются)"]
        )
        self.assertEqual(r.err, [])

    def test_render_unavailable(self) -> None:
        """Статус недоступен."""
        r = events.render(None, Baseline("e1", 1))
        self.assertEqual(r.out, ["(событий нет: статус недоступен)"])
        self.assertEqual(r.err, ["# статус launcher'а недоступен"])


if __name__ == "__main__":
    unittest.main()
