"""Окружение выполнения rt_ops: всё, что сценарий берёт из внешнего мира.

:class:`Runtime` собирает env, потоки ввода-вывода, часы, запуск команд,
HTTP и TCP. Сценарии получают Runtime параметром, поэтому тесты
подставляют фейки (StringIO, FakeClock, фейковые runner/transport/tcp),
а :meth:`Runtime.real` — настоящие реализации на stdlib:

* :class:`SubprocessRunner` — subprocess.run и shutil.which;
* :class:`UrllibTransport` — urllib.request; нет ответа -> status None;
* :class:`SocketTcp` — socket.create_connection: отправить данные и
  читать до EOF или таймаута (замена ``echo | nc -w 3 IP P``).
"""

import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, TextIO

# Код выхода, если команда не найдена или превысила таймаут (как в shell).
RC_NOT_FOUND = 127
RC_TIMEOUT = 124


@dataclass(frozen=True)
class Completed:
    """Результат команды: код выхода и захваченные stdout/stderr."""

    rc: int
    out: str
    err: str


@dataclass(frozen=True)
class HttpResult:
    """Результат HTTP-запроса; ``status`` None — ответа нет."""

    status: int | None
    body: str


class Clock(Protocol):
    """Часы: монотонное время и пауза."""

    def monotonic(self) -> float:
        """Текущее монотонное время в секундах."""
        ...

    def sleep(self, sec: float) -> None:
        """Пауза на sec секунд."""
        ...


class CommandRunner(Protocol):
    """Запуск внешних команд (kubectl и т. п.)."""

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Запускает argv; при capture=False stdout/stderr наследуются."""
        ...

    def which(self, name: str) -> bool:
        """Проверяет, есть ли команда name в PATH."""
        ...


class Transport(Protocol):
    """HTTP-клиент."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """Выполняет запрос; любой HTTP-статус — HttpResult со статусом."""
        ...


class TcpConnector(Protocol):
    """Обмен строкой по TCP."""

    def exchange(
        self, host: str, port: int, data: str, timeout: float
    ) -> str | None:
        """Отправляет data и читает ответ; None — соединиться не удалось."""
        ...


class _SystemClock:
    """Настоящие часы: time.monotonic и time.sleep."""

    def monotonic(self) -> float:
        """Возвращает time.monotonic()."""
        return time.monotonic()

    def sleep(self, sec: float) -> None:
        """Вызывает time.sleep(sec)."""
        time.sleep(sec)


class SubprocessRunner:
    """CommandRunner на subprocess.run (env наследуется)."""

    def run(
        self,
        argv: Sequence[str],
        *,
        stdin_text: str | None = None,
        capture: bool = True,
        timeout: float | None = None,
    ) -> Completed:
        """Запускает команду; не найдена — 127, таймаут — 124."""
        try:
            res = subprocess.run(
                list(argv),
                input=stdin_text,
                capture_output=capture,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            return Completed(RC_NOT_FOUND, "", f"{exc}\n")
        except subprocess.TimeoutExpired:
            return Completed(RC_TIMEOUT, "", "")
        return Completed(res.returncode, res.stdout or "", res.stderr or "")

    def which(self, name: str) -> bool:
        """Ищет команду через shutil.which."""
        return shutil.which(name) is not None


class UrllibTransport:
    """Transport на urllib.request."""

    def request(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout: float,
    ) -> HttpResult:
        """Выполняет запрос; сетевая ошибка или таймаут — status None."""
        data = body.encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read().decode("utf-8", "replace")
                return HttpResult(resp.status, text)
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            return HttpResult(exc.code, text)
        except (OSError, ValueError):
            return HttpResult(None, "")


class SocketTcp:
    """TcpConnector на socket.create_connection."""

    def exchange(
        self, host: str, port: int, data: str, timeout: float
    ) -> str | None:
        """Отправляет data, читает до EOF или таймаута; ошибка — None."""
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except OSError:
            return None
        chunks: list[bytes] = []
        with sock:
            try:
                sock.sendall(data.encode())
                while chunk := sock.recv(4096):
                    chunks.append(chunk)
            except OSError:
                pass
        return b"".join(chunks).decode("utf-8", "replace")


def _utcnow() -> datetime:
    """Текущее время в UTC."""
    return datetime.now(UTC)


@dataclass
class Runtime:
    """Внешний мир сценария: env, потоки, часы, команды, HTTP, TCP."""

    env: Mapping[str, str]
    stdout: TextIO
    stderr: TextIO
    stdin: TextIO
    clock: Clock
    utcnow: Callable[[], datetime]
    runner: CommandRunner
    transport: Transport
    tcp: TcpConnector
    repo_root: Path
    is_tty: bool

    @classmethod
    def real(cls) -> "Runtime":
        """Runtime процесса: os.environ, sys.std*, настоящие реализации.

        repo_root вычисляется от расположения пакета
        (``<repo>/scripts/rt_ops``), а не от текущего каталога.
        """
        return cls(
            env=os.environ,
            stdout=sys.stdout,
            stderr=sys.stderr,
            stdin=sys.stdin,
            clock=_SystemClock(),
            utcnow=_utcnow,
            runner=SubprocessRunner(),
            transport=UrllibTransport(),
            tcp=SocketTcp(),
            repo_root=Path(__file__).resolve().parents[2],
            is_tty=sys.stdout.isatty(),
        )
