"""Исключения rt_ops, завершающие подкоманду с кодом выхода.

cli.run перехватывает :class:`OpsError`, печатает ``ОШИБКА: <message>``
в stderr и возвращает ``code`` (как ``die`` и ``exit N`` в bash).
:class:`CommandFailedError` — команда, которая в bash обрывала скрипт по
``set -e``: cli.run молча возвращает её код (свой вывод она уже
напечатала).
"""


class CommandFailedError(Exception):
    """Внешняя команда завершилась с ошибкой: выход с её кодом."""

    def __init__(self, code: int) -> None:
        """Запоминает код выхода команды."""
        super().__init__(f"команда завершилась с кодом {code}")
        self.code = code


class OpsError(Exception):
    """Ошибка сценария: ``ОШИБКА: <message>`` в stderr и код выхода."""

    def __init__(self, message: str, code: int = 1) -> None:
        """Запоминает текст ошибки и код выхода (по умолчанию 1)."""
        super().__init__(message)
        self.message = message
        self.code = code


class UsageError(OpsError):
    """Ошибка аргументов командной строки: тот же вывод, код 2."""

    def __init__(self, message: str) -> None:
        """Запоминает текст ошибки; код выхода всегда 2."""
        super().__init__(message, code=2)
