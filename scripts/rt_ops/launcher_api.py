"""HTTP API launcher'а: клиент поверх :class:`~rt_ops.runtime.Transport`.

Заменяет вызовы curl из demo.sh и teardown.sh:

* ``curl -fsS --max-time 5 $API/healthz`` — :meth:`LauncherClient.healthz`;
* ``api_status`` (``curl -fsS --max-time 15 $API/api/status``) —
  :meth:`LauncherClient.status`;
* ``post`` (``curl -sS --max-time 60 -X POST -H 'X-RT-Demo: 1' …
  -w '%{http_code}'``) — :meth:`LauncherClient.post`; код ответа — поле
  ``status`` результата, а не хвост вывода.

:class:`UrllibTransport` ре-экспортируется из :mod:`rt_ops.runtime`:
реализация одна, её же использует ``Runtime.real()``. HTTPError
превращается в его код и тело, URLError, таймаут и оборванный ответ —
в ``status=None``.
"""

import json as _json
from typing import Any

from rt_ops.constants import CSRF_HEADER, LAUNCHER_PORT
from rt_ops.runtime import HttpResult, Transport, UrllibTransport

__all__ = ["LauncherClient", "UrllibTransport", "succeeded"]

HEALTHZ_TIMEOUT = 5
STATUS_TIMEOUT = 15
POST_TIMEOUT = 60


def succeeded(res: HttpResult) -> bool:
    """Ответ получен и HTTP-код 2xx (как ``case 2??`` в post)."""
    return res.status is not None and 200 <= res.status < 300


def _ok_like_curl_f(res: HttpResult) -> bool:
    """Ответ, на котором ``curl -f`` не завершается ошибкой (< 400)."""
    return res.status is not None and res.status < 400


class LauncherClient:
    """Клиент API launcher'а по адресу base (``http://HOST:10080``)."""

    def __init__(self, base: str, transport: Transport) -> None:
        """Запоминает базовый URL (без «/» в конце) и транспорт."""
        self.base = base.rstrip("/")
        self._transport = transport

    @classmethod
    def for_host(cls, host: str, transport: Transport) -> "LauncherClient":
        """Клиент к NodePort launcher'а на узле host."""
        return cls(f"http://{host}:{LAUNCHER_PORT}", transport)

    def get(self, path: str, timeout: float) -> HttpResult:
        """GET base+path без дополнительных заголовков."""
        return self._transport.request(
            "GET", self.base + path, {}, None, timeout
        )

    def healthz(self) -> bool:
        """Launcher отвечает на /healthz (как ``curl -f`` с таймаутом 5 с)."""
        return _ok_like_curl_f(self.get("/healthz", HEALTHZ_TIMEOUT))

    def get_json(
        self, path: str, timeout: float = STATUS_TIMEOUT
    ) -> dict[str, Any] | None:
        """GET path и разбор JSON-объекта.

        None — нет ответа, HTTP >= 400 (``curl -f``), тело не JSON или
        не объект.
        """
        res = self.get(path, timeout)
        if not _ok_like_curl_f(res):
            return None
        try:
            data = _json.loads(res.body)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def status(self) -> dict[str, Any] | None:
        """/api/status как словарь; None — статус недоступен."""
        return self.get_json("/api/status", STATUS_TIMEOUT)

    def post(
        self,
        path: str,
        json: Any = None,  # noqa: ANN401  # любое JSON-значение
        timeout: float = POST_TIMEOUT,
    ) -> HttpResult:
        """POST base+path с JSON-телом (по умолчанию ``{}``).

        Всегда отправляет CSRF-заголовок ``X-RT-Demo: 1``: без него
        launcher отвечает 403 (защита от CSRF, не аутентификация).
        """
        name, value = CSRF_HEADER
        headers = {name: value, "Content-Type": "application/json"}
        body = "{}" if json is None else _json.dumps(json)
        return self._transport.request(
            "POST", self.base + path, headers, body, timeout
        )
