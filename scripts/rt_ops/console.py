"""Вывод сценариев rt_ops: тексты и цвета как в bash-хелперах.

:class:`Console` повторяет ``say`` (deploy.sh, teardown.sh), ``step``,
``note`` и строку команды ``$ …`` (demo.sh), предупреждения
``ПРЕДУПРЕЖДЕНИЕ: …`` и ``read -r -p`` (приглашение в stderr).
:class:`Checks` повторяет ``check``/``finish`` из demo.sh.
Цвета включаются, только если stdout — терминал (``[ -t 1 ]``).
Каждая запись сопровождается flush: вывод перемежается с выводом
дочерних процессов (kubectl), наследующих stdout/stderr.
"""

from typing import TextIO

from rt_ops.runtime import Runtime

BOLD = "\x1b[1m"
CYAN = "\x1b[36m"
YELLOW = "\x1b[33m"
GREEN = "\x1b[32m"
RED = "\x1b[31m"
RESET = "\x1b[0m"


class Console:
    """Печать сообщений сценария в stdout/stderr Runtime'а."""

    def __init__(self, rt: Runtime) -> None:
        """Привязывает консоль к потокам rt; счётчик шагов — 0."""
        self._rt = rt
        self._color = rt.is_tty
        self._step = 0

    def paint(self, color: str, text: str) -> str:
        """Оборачивает text в color..RESET, если цвета включены."""
        return f"{color}{text}{RESET}" if self._color else text

    def _write(self, stream: TextIO, text: str) -> None:
        """Пишет text в stream и сразу сбрасывает буфер."""
        stream.write(text)
        stream.flush()

    def print(self, text: str = "", color: str = "") -> None:
        """Печатает строку в stdout (с цветом color, если он задан)."""
        line = self.paint(color, text) if color else text
        self._write(self._rt.stdout, line + "\n")

    def eprint(self, text: str) -> None:
        """Печатает строку в stderr без цвета."""
        self._write(self._rt.stderr, text + "\n")

    def say(self, text: str) -> None:
        """Заголовок этапа: пустая строка и ``==> text``."""
        self.print(f"\n==> {text}")

    def step(self, title: str) -> None:
        """Заголовок шага demo: ``========== Шаг N. title ==========``."""
        self._step += 1
        self._write(self._rt.stdout, "\n")
        self.print(f"========== Шаг {self._step}. {title} ==========", BOLD)

    def note(self, text: str) -> None:
        """Пояснение: ``# text`` (жёлтым)."""
        self.print(f"# {text}", YELLOW)

    def cmd(self, text: str) -> None:
        """Показ выполняемой команды: ``$ text`` (голубым)."""
        self.print(f"$ {text}", CYAN)

    def warn(self, text: str) -> None:
        """Предупреждение в stderr: ``ПРЕДУПРЕЖДЕНИЕ: text``."""
        self.eprint(f"ПРЕДУПРЕЖДЕНИЕ: {text}")

    def ask(self, prompt: str) -> str | None:
        """Читает ответ как ``read -r -p prompt``; EOF — None (отказ).

        Приглашение печатается в stderr, только если stdin — терминал.
        Пробелы, табуляции и CR по краям отбрасываются. Строка без
        перевода строки перед EOF — тоже None: в bash ``read`` при этом
        завершается с ошибкой и ответ считается пустым.
        """
        if self._rt.stdin_is_tty:
            self._write(self._rt.stderr, prompt)
        line = self._rt.stdin.readline()
        if not line.endswith("\n"):
            return None
        return line[:-1].strip(" \t\r")


class Checks:
    """Проверки ✓/✗ сценария demo: ✗ копятся и не прерывают сценарий."""

    def __init__(self, con: Console) -> None:
        """Создаёт пустой набор проверок, печатающий через con."""
        self._con = con
        self.total = 0
        self.failed: list[str] = []

    def check(self, desc: str, ok: bool) -> bool:
        """Печатает ``✓ desc`` или ``✗ desc``; возвращает ok."""
        self.total += 1
        if ok:
            self._con.print(f"✓ {desc}", GREEN)
        else:
            self.failed.append(desc)
            self._con.print(f"✗ {desc}", RED)
        return ok

    def finish(self) -> int:
        """Печатает итог и список ✗; код 1, если были ✗, иначе 0."""
        self._con.print()
        self._con.print(
            f"Проверок: {self.total}, ошибок: {len(self.failed)}", BOLD
        )
        for desc in self.failed:
            self._con.print(f"  ✗ {desc}", RED)
        return 1 if self.failed else 0
