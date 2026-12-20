"""Модульные тесты rt_demo.common.append_line (запись под блокировкой).

Проверяются: целостность строк при одновременной записи из многих
потоков и процессов (нет NUL, нет склеенных и потерянных строк), снятие
блокировки при ошибке записи, запись без блокировки при ENOLCK с
однократным предупреждением и проброс остальных ошибок lockf.
"""

import errno
import fcntl
import logging
import multiprocessing
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from rt_demo import common

_THREADS = 8
_PROCS = 4
_LINES = 200
# Длинная строка: запись заметно больше одного слова, склейка видна сразу.
_PAD = "x" * 300


def _line(writer: str, i: int) -> str:
    """Строка с автором и номером, по которой проверяется целостность."""
    return f"writer={writer} i={i} pad={_PAD}"


def _write_many(path: str, writer: str) -> None:
    """Пишет _LINES строк от имени writer (тело потока и процесса)."""
    for i in range(_LINES):
        common.append_line(path, _line(writer, i))


class AppendLineTest(unittest.TestCase):
    """append_line: формат, конкурентная запись, блокировка, ENOLCK."""

    def setUp(self) -> None:
        """Создаёт временный каталог и сбрасывает флаг предупреждения."""
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "sub", "events.log")
        patcher = mock.patch.object(common, "_lock_unsupported_warned", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self) -> bytes:
        """Возвращает содержимое файла как байты."""
        with open(self.path, "rb") as f:
            return f.read()

    def assert_intact(self, writers: list[str]) -> None:
        """Проверяет: нет NUL, каждая строка ровно одна и целая."""
        data = self.read()
        self.assertNotIn(b"\0", data)
        self.assertTrue(data.endswith(b"\n"))
        lines = data.decode("utf-8").splitlines()
        expected = sorted(_line(w, i) for w in writers for i in range(_LINES))
        self.assertEqual(sorted(lines), expected)

    def test_appends_single_line_and_creates_dirs(self) -> None:
        """Каталоги создаются, перевод строки не удваивается."""
        common.append_line(self.path, "one\n")
        common.append_line(self.path, "two")
        self.assertEqual(self.read(), b"one\ntwo\n")

    def test_concurrent_threads_and_processes(self) -> None:
        """Потоки и процессы пишут в один файл: все строки целы."""
        ctx = multiprocessing.get_context("fork")
        procs = [
            ctx.Process(target=_write_many, args=(self.path, f"p{n}"))
            for n in range(_PROCS)
        ]
        threads = [
            threading.Thread(target=_write_many, args=(self.path, f"t{n}"))
            for n in range(_THREADS)
        ]
        os.makedirs(os.path.dirname(self.path))
        for p in procs:
            p.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        for p in procs:
            p.join(timeout=30)
            self.assertEqual(p.exitcode, 0)
        writers = [f"p{n}" for n in range(_PROCS)]
        writers += [f"t{n}" for n in range(_THREADS)]
        self.assert_intact(writers)

    def test_threads_of_one_process_are_serialized(self) -> None:
        """Потоки одного процесса не пишут одновременно (lockf их не делит)."""
        real_write = os.write
        guard = threading.Lock()
        state = {"inside": 0, "max": 0}

        def slow_write(fd: int, data: bytes) -> int:
            with guard:
                state["inside"] += 1
                state["max"] = max(state["max"], state["inside"])
            try:
                time.sleep(0.002)
                return real_write(fd, data)
            finally:
                with guard:
                    state["inside"] -= 1

        def worker(name: str) -> None:
            for i in range(20):
                common.append_line(self.path, _line(name, i))

        threads = [
            threading.Thread(target=worker, args=(f"t{n}",))
            for n in range(_THREADS)
        ]
        with mock.patch.object(os, "write", side_effect=slow_write):
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
        self.assertEqual(state["max"], 1)
        self.assertEqual(len(self.read().splitlines()), _THREADS * 20)

    def test_lock_of_one_file_does_not_block_another(self) -> None:
        """Занятый замок файла A не мешает записи в файл B (замки по путям)."""
        other = os.path.join(self._tmp.name, "worker.log")
        done = threading.Event()

        def write_other() -> None:
            common.append_line(other, "b")
            done.set()

        lock_a = common._append_lock_for(self.path)
        with lock_a:  # будто запись в A зависла (NFS)
            t = threading.Thread(target=write_other)
            t.start()
            self.assertTrue(done.wait(5), "запись в B ждала замок A")
            t.join(5)
        with open(other, "rb") as f:
            self.assertEqual(f.read(), b"b\n")
        # Один и тот же файл под разными написаниями пути — один замок.
        alias = os.path.join(self._tmp.name, "sub", ".", "events.log")
        self.assertIs(common._append_lock_for(alias), lock_a)

    def test_lock_released_when_write_fails(self) -> None:
        """Ошибка os.write: исключение проброшено, блокировка снята."""
        real_lockf = fcntl.lockf
        with (
            mock.patch.object(fcntl, "lockf", side_effect=real_lockf) as lockf,
            mock.patch.object(
                os, "write", side_effect=OSError(errno.EIO, "boom")
            ),
            self.assertRaises(OSError),
        ):
            common.append_line(self.path, "lost")
        ops = [c.args[1] for c in lockf.call_args_list]
        self.assertEqual(ops, [fcntl.LOCK_EX, fcntl.LOCK_UN])
        # Файл свободен: неблокирующий захват из другого процесса удаётся.
        ctx = multiprocessing.get_context("fork")
        p = ctx.Process(target=_try_lock, args=(self.path,))
        p.start()
        p.join(timeout=10)
        self.assertEqual(p.exitcode, 0)

    def test_enolck_writes_without_lock_and_warns_once(self) -> None:
        """ENOLCK: строки пишутся без блокировки, предупреждение одно."""
        err = OSError(errno.ENOLCK, "No locks available")
        with (
            mock.patch.object(fcntl, "lockf", side_effect=err) as lk,
            self.assertLogs("rt_demo.common", logging.WARNING) as logs,
        ):
            common.append_line(self.path, "a")
            common.append_line(self.path, "b")
        self.assertEqual(self.read(), b"a\nb\n")
        self.assertEqual(len(logs.records), 1)
        # Снятие блокировки не вызывается: она не была взята.
        self.assertEqual(lk.call_count, 2)

    def test_other_lock_errors_propagate(self) -> None:
        """Иная ошибка lockf пробрасывается, строка не пишется."""
        err = OSError(errno.EIO, "I/O error")
        with (
            mock.patch.object(fcntl, "lockf", side_effect=err),
            self.assertRaises(OSError),
        ):
            common.append_line(self.path, "a")
        self.assertEqual(self.read(), b"")


def _try_lock(path: str) -> None:
    """Неблокирующе захватывает файл; при неудаче процесс выходит с 1."""
    fd = os.open(path, os.O_WRONLY)
    try:
        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os._exit(1)
    finally:
        os.close(fd)


if __name__ == "__main__":
    unittest.main()
