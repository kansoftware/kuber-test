"""Модульные тесты каркаса rt_ops: константы, консоль, ожидание, CLI.

Проверяются: NS совпадает с namespace по умолчанию rt_demo.Config,
формат вывода Console и Checks (как say/note/step/check/finish в
bash-скриптах), poll на виртуальных часах, разбор подкоманд и коды
выхода cli.run. Сеть, кластер и окружение разработчика не используются.
"""

import http.client
import io
import os
import signal
import sys
import tempfile
import unittest
import urllib.error
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import _path  # noqa: F401  # импорт ради побочного эффекта: app/ в sys.path
from fakes import FakeClock
from rt_demo.config import MAX_WORKERS, Config
from rt_demo.manifests import (
    BUS_INIT_NAME,
    REDIS_NAME,
    TEARDOWN_SELECTOR,
    WORKER_SELECTOR,
)
from rt_ops import cli, constants
from rt_ops.console import Checks, Console
from rt_ops.errors import OpsError, UsageError
from rt_ops.handler import Handler
from rt_ops.runtime import (
    Completed,
    HttpResult,
    Runtime,
    SubprocessRunner,
    UrllibTransport,
)
from rt_ops.waiting import poll


class _NoRunner:
    """CommandRunner, который падает при любом вызове."""

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Запуск команд в этих тестах запрещён."""
        raise AssertionError(f"неожиданный запуск: {list(argv)}")

    def which(self, name: str) -> bool:
        """Поиск команд в этих тестах запрещён."""
        raise AssertionError(f"неожиданный which: {name}")


class _NoTransport:
    """Transport, который падает при любом запросе."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """HTTP в этих тестах запрещён."""
        raise AssertionError(f"неожиданный HTTP: {method} {url}")


class _NoTcp:
    """TcpConnector, который падает при любом соединении."""

    def exchange(
        self, host: str, port: int, data: str, timeout: float
    ) -> str | None:
        """TCP в этих тестах запрещён."""
        raise AssertionError(f"неожиданный TCP: {host}:{port}")


def make_rt(
    *, is_tty: bool = False, stdin: str = "", stdin_is_tty: bool = False
) -> Runtime:
    """Runtime на StringIO и фейках, без доступа к внешнему миру."""
    return Runtime(
        env={},
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        stdin=io.StringIO(stdin),
        clock=FakeClock(),
        utcnow=lambda: datetime(2026, 1, 1, tzinfo=UTC),
        runner=_NoRunner(),
        transport=_NoTransport(),
        tcp=_NoTcp(),
        repo_root=Path("/nonexistent-repo"),
        is_tty=is_tty,
        stdin_is_tty=stdin_is_tty,
    )


def out(rt: Runtime) -> str:
    """Всё, что записано в stdout runtime'а."""
    assert isinstance(rt.stdout, io.StringIO)
    return rt.stdout.getvalue()


def err(rt: Runtime) -> str:
    """Всё, что записано в stderr runtime'а."""
    assert isinstance(rt.stderr, io.StringIO)
    return rt.stderr.getvalue()


class ConstantsTest(unittest.TestCase):
    """Константы rt_ops согласованы с rt_demo."""

    def test_ns_matches_config_default(self) -> None:
        """NS совпадает с namespace по умолчанию из rt_demo.Config."""
        self.assertEqual(constants.NS, Config.from_env({}).namespace)

    def test_values(self) -> None:
        """Порт launcher'а, заголовок CSRF и ре-экспорт из rt_demo."""
        self.assertEqual(constants.LAUNCHER_PORT, 10080)
        self.assertEqual(constants.CSRF_HEADER, ("X-RT-Demo", "1"))
        self.assertEqual(constants.MAX_WORKERS, MAX_WORKERS)
        self.assertEqual(constants.TEARDOWN_SELECTOR, TEARDOWN_SELECTOR)
        self.assertEqual(constants.WORKER_SELECTOR, WORKER_SELECTOR)
        self.assertEqual(constants.REDIS_NAME, REDIS_NAME)
        self.assertEqual(constants.BUS_INIT_NAME, BUS_INIT_NAME)


class ErrorsTest(unittest.TestCase):
    """Коды выхода исключений."""

    def test_codes(self) -> None:
        """OpsError — код 1 по умолчанию, UsageError — код 2."""
        self.assertEqual(OpsError("x").code, 1)
        self.assertEqual(OpsError("x", code=3).code, 3)
        self.assertEqual(UsageError("x").code, 2)
        self.assertIsInstance(UsageError("x"), OpsError)
        self.assertEqual(str(OpsError("текст")), "текст")


class ConsoleTest(unittest.TestCase):
    """Форматы say/note/step/cmd/warn/ask."""

    def test_plain_output_without_tty(self) -> None:
        """Без терминала цветов нет; тексты как в bash-хелперах."""
        rt = make_rt()
        con = Console(rt)
        con.say("Применяю манифесты")
        con.step("Статус")
        con.note("подсказка")
        con.cmd("kubectl get pods")
        con.step("Порты")
        con.warn("что-то не так")
        self.assertEqual(
            out(rt),
            "\n==> Применяю манифесты\n"
            "\n========== Шаг 1. Статус ==========\n"
            "# подсказка\n"
            "$ kubectl get pods\n"
            "\n========== Шаг 2. Порты ==========\n",
        )
        self.assertEqual(err(rt), "ПРЕДУПРЕЖДЕНИЕ: что-то не так\n")

    def test_colors_on_tty(self) -> None:
        """На терминале step/note/cmd окрашены, say и warn — нет."""
        rt = make_rt(is_tty=True)
        con = Console(rt)
        con.say("s")
        con.step("t")
        con.note("n")
        con.cmd("c")
        con.warn("w")
        self.assertEqual(
            out(rt),
            "\n==> s\n"
            "\n\x1b[1m========== Шаг 1. t ==========\x1b[0m\n"
            "\x1b[33m# n\x1b[0m\n"
            "\x1b[36m$ c\x1b[0m\n",
        )
        self.assertEqual(err(rt), "ПРЕДУПРЕЖДЕНИЕ: w\n")

    def test_ask_prompt_on_tty_stdin(self) -> None:
        """Stdin — терминал: приглашение в stderr, ответ без перевода."""
        rt = make_rt(stdin="да\nлишнее\n", stdin_is_tty=True)
        self.assertEqual(Console(rt).ask("Продолжить? [y/N] "), "да")
        self.assertEqual(err(rt), "Продолжить? [y/N] ")

    def test_ask_no_prompt_without_tty_stdin(self) -> None:
        """Stdin не терминал: приглашение не печатается (как read -p)."""
        rt = make_rt(stdin="y\n")
        self.assertEqual(Console(rt).ask("Продолжить? [y/N] "), "y")
        self.assertEqual(err(rt), "")

    def test_ask_strips_blanks(self) -> None:
        """Пробелы, табуляции и CR по краям отбрасываются (IFS read)."""
        rt = make_rt(stdin=" \t y \r\n")
        self.assertEqual(Console(rt).ask("? "), "y")

    def test_ask_eof_is_none(self) -> None:
        """EOF на stdin — None (отказ)."""
        rt = make_rt(stdin="")
        self.assertIsNone(Console(rt).ask("? "))

    def test_ask_partial_last_line_is_none(self) -> None:
        """Нет перевода строки перед EOF — read падает: отказ (None)."""
        rt = make_rt(stdin="y")
        self.assertIsNone(Console(rt).ask("? "))


class ChecksTest(unittest.TestCase):
    """Формат check/finish как в demo.sh."""

    def test_all_ok(self) -> None:
        """Без ✗ — итог с нулём ошибок и код 0."""
        rt = make_rt()
        checks = Checks(Console(rt))
        checks.check("первая", True)
        checks.check("вторая", True)
        self.assertEqual(checks.finish(), 0)
        self.assertEqual(
            out(rt),
            "✓ первая\n✓ вторая\n\nПроверок: 2, ошибок: 0\n",
        )

    def test_failures_listed(self) -> None:
        """✗ копятся, перечисляются в итоге, код 1."""
        rt = make_rt()
        checks = Checks(Console(rt))
        checks.check("а", False)
        checks.check("б", True)
        checks.check("в", False)
        self.assertEqual(checks.finish(), 1)
        self.assertEqual(
            out(rt),
            "✗ а\n✓ б\n✗ в\n\nПроверок: 3, ошибок: 2\n  ✗ а\n  ✗ в\n",
        )

    def test_colors_on_tty(self) -> None:
        """На терминале ✓ зелёный, ✗ красный, итог жирный."""
        rt = make_rt(is_tty=True)
        checks = Checks(Console(rt))
        checks.check("ok", True)
        checks.check("bad", False)
        checks.finish()
        self.assertEqual(
            out(rt),
            "\x1b[32m✓ ok\x1b[0m\n"
            "\x1b[31m✗ bad\x1b[0m\n"
            "\n\x1b[1mПроверок: 2, ошибок: 1\x1b[0m\n"
            "\x1b[31m  ✗ bad\x1b[0m\n",
        )


class PollTest(unittest.TestCase):
    """poll на виртуальных часах."""

    def test_success_after_retries(self) -> None:
        """Возвращает первый не-None результат; между попытками — паузы."""
        clock = FakeClock()
        answers: list[int | None] = [None, None, 7]
        result = poll(clock, 60, 2, lambda: answers.pop(0))
        self.assertEqual(result, 7)
        self.assertEqual(clock.sleeps, [2, 2])

    def test_immediate_success_no_sleep(self) -> None:
        """Готово сразу — без пауз; 0 тоже считается результатом."""
        clock = FakeClock()
        self.assertEqual(poll(clock, 10, 5, lambda: 0), 0)
        self.assertEqual(clock.sleeps, [])

    def test_timeout(self) -> None:
        """Не дождались за timeout — None; последняя попытка на дедлайне."""
        clock = FakeClock()
        calls: list[float] = []

        def fn() -> None:
            calls.append(clock.now)

        self.assertIsNone(poll(clock, 10, 3, fn))
        self.assertEqual(calls, [0, 3, 6, 9, 12])
        self.assertEqual(clock.sleeps, [3, 3, 3, 3])


class SubprocessRunnerTest(unittest.TestCase):
    """Коды выхода SubprocessRunner при ошибках запуска, как в shell."""

    def test_not_executable_is_126(self) -> None:
        """Файл без права на исполнение — rc 126."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "noexec")
            with open(path, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(path, 0o644)
            self.assertEqual(SubprocessRunner().run([path]).rc, 126)

    def test_not_a_directory_is_126(self) -> None:
        """Путь через обычный файл (NotADirectoryError) — rc 126."""
        with tempfile.NamedTemporaryFile() as f:
            res = SubprocessRunner().run([os.path.join(f.name, "x")])
        self.assertEqual(res.rc, 126)

    def test_missing_is_127(self) -> None:
        """Несуществующая команда — rc 127."""
        res = SubprocessRunner().run(["/nonexistent-dir/no-such-cmd"])
        self.assertEqual(res.rc, 127)

    def test_non_utf8_output_replaced(self) -> None:
        """Байт не из UTF-8 в выводе — U+FFFD, а не UnicodeDecodeError."""
        code = (
            "import sys; sys.stdout.buffer.write(b'a\\xffb');"
            " sys.stderr.buffer.write(b'\\xfe')"
        )
        res = SubprocessRunner().run([sys.executable, "-c", code])
        self.assertEqual(res.rc, 0)
        self.assertEqual(res.out, "a\ufffdb")
        self.assertEqual(res.err, "\ufffd")

    def test_killed_by_signal_is_128_plus_n(self) -> None:
        """Дочерний процесс убит сигналом N — rc 128+N, как в shell."""
        code = "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"
        res = SubprocessRunner().run([sys.executable, "-c", code])
        self.assertEqual(res.rc, 128 + signal.SIGKILL)
        res = SubprocessRunner().run(
            [sys.executable, "-c", code], capture=False
        )
        self.assertEqual(res.rc, 128 + signal.SIGKILL)


class _Resp:
    """Ответ urlopen, у которого read() бросает IncompleteRead."""

    status = 200

    def __enter__(self) -> "_Resp":
        """Возвращает себя."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Ничего не освобождает."""

    def read(self) -> bytes:
        """Обрыв тела ответа."""
        raise http.client.IncompleteRead(b"par")


class UrllibTransportTest(unittest.TestCase):
    """Битый или оборванный ответ — «нет ответа» (status None)."""

    URL = "http://127.0.0.1:9/x"

    def request(self) -> HttpResult:
        """GET через UrllibTransport (urlopen подменён в тесте)."""
        return UrllibTransport().request("GET", self.URL, {}, None, 5)

    def test_bad_status_line(self) -> None:
        """BadStatusLine из urlopen — HttpResult(None, "")."""
        exc = http.client.BadStatusLine("garbage")
        with mock.patch("urllib.request.urlopen", side_effect=exc):
            self.assertEqual(self.request(), HttpResult(None, ""))

    def test_incomplete_body(self) -> None:
        """IncompleteRead при чтении тела — HttpResult(None, "")."""
        with mock.patch("urllib.request.urlopen", return_value=_Resp()):
            self.assertEqual(self.request(), HttpResult(None, ""))

    def test_incomplete_error_body(self) -> None:
        """IncompleteRead при чтении тела HTTPError — HttpResult(None, "")."""
        exc = urllib.error.HTTPError(
            self.URL, 500, "err", http.client.HTTPMessage(), None
        )
        with (
            mock.patch.object(exc, "read", side_effect=_Resp().read),
            mock.patch("urllib.request.urlopen", side_effect=exc),
        ):
            self.assertEqual(self.request(), HttpResult(None, ""))


class CliTest(unittest.TestCase):
    """Разбор подкоманд и коды выхода cli.run."""

    def test_unknown_subcommand(self) -> None:
        """Неизвестная подкоманда — ОШИБКА в stderr, код 2."""
        rt = make_rt()
        self.assertEqual(cli.run(["bogus"], rt), 2)
        self.assertIn("ОШИБКА: неизвестная подкоманда: bogus", err(rt))

    def test_missing_subcommand(self) -> None:
        """Без подкоманды — код 2."""
        rt = make_rt()
        self.assertEqual(cli.run([], rt), 2)
        self.assertTrue(err(rt).startswith("ОШИБКА: "))

    def test_help(self) -> None:
        """-h печатает список подкоманд в stdout, код 0."""
        rt = make_rt()
        self.assertEqual(cli.run(["-h"], rt), 0)
        for name in ("deploy", "demo", "teardown"):
            self.assertIn(name, out(rt))

    def test_subcommands_registered(self) -> None:
        """deploy, demo и teardown зарегистрированы."""
        self.assertEqual(sorted(cli.COMMANDS), ["demo", "deploy", "teardown"])

    def test_dispatch_passes_args_and_code(self) -> None:
        """Обработчик получает остальные аргументы; его код — код выхода."""
        seen: list[list[str]] = []

        def handler(args: Sequence[str], rt: Runtime) -> int:
            seen.append(list(args))
            return 5

        rt = make_rt()
        with _patched_command("demo", handler):
            self.assertEqual(cli.run(["demo", "--x", "y"], rt), 5)
        self.assertEqual(seen, [["--x", "y"]])

    def test_ops_error(self) -> None:
        """OpsError из обработчика — ОШИБКА: <текст> и его код."""

        def handler(args: Sequence[str], rt: Runtime) -> int:
            raise OpsError("kubectl не найден", code=3)

        rt = make_rt()
        with _patched_command("deploy", handler):
            self.assertEqual(cli.run(["deploy"], rt), 3)
        self.assertEqual(err(rt), "ОШИБКА: kubectl не найден\n")

    def test_keyboard_interrupt(self) -> None:
        """Ctrl+C — код 130."""

        def handler(args: Sequence[str], rt: Runtime) -> int:
            raise KeyboardInterrupt

        rt = make_rt()
        with _patched_command("teardown", handler):
            self.assertEqual(cli.run(["teardown"], rt), 130)


class _patched_command:  # noqa: N801  # контекстный менеджер, как patch
    """Временно подменяет обработчик подкоманды в cli.COMMANDS."""

    def __init__(self, name: str, handler: Handler) -> None:
        """Запоминает имя и новый обработчик."""
        self._name = name
        self._handler = handler
        self._saved: Handler | None = None

    def __enter__(self) -> None:
        """Ставит новый обработчик."""
        self._saved = cli.COMMANDS[self._name]
        cli.COMMANDS[self._name] = self._handler

    def __exit__(self, *exc: object) -> None:
        """Возвращает прежний обработчик."""
        assert self._saved is not None
        cli.COMMANDS[self._name] = self._saved


if __name__ == "__main__":
    unittest.main()
