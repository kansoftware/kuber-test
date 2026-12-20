"""HTML-дашборд лаунчера: чистая функция status -> html (stdlib).

Содержимое модуля:

* :func:`render` — HTML-страница по словарю статуса лаунчера
  (результат ``Launcher.status()``);
* ``_pods``, ``_events``, ``_shared`` — таблицы подов, событий шины и
  файлов общей папки;
* :func:`esc`, ``_ts``, ``_table`` — экранирование, время, таблица;
* ``BOOT_PHASES``, ``POD_PHASES``, ``ROLES``, ``EVENT_TYPES`` и
  :func:`_label`, ``_bus`` — перевод известных значений статуса на русский;
* ``_SCRIPT``, ``_STYLE`` — встроенные JavaScript и CSS страницы.

Все динамические значения экранируются через html.escape. Действия
выполняются через fetch() к API лаунчера с заголовком ``X-RT-Demo: 1``
(без него изменяющие запросы отвергаются, защита от CSRF). Страница
перезагружается JS-таймером каждые 3 с, кроме моментов, когда фокус в поле
ввода или идёт запрос; без JS — <noscript> meta refresh.

Известные значения статуса (фазы, роли, типы событий, состояние шины)
показываются по-русски, исходное значение — во всплывающей подсказке
``title``; неизвестные выводятся как есть. Перевод касается только HTML:
JSON ``/api/status`` и остальные ответы API не меняются, логика страницы
работает с исходными значениями.
"""

import datetime
import html
import json
from collections.abc import Sequence
from typing import Any

REFRESH_SEC = 3

# Фазы bootstrap (launcher.py: _set_phase, _finish, teardown).
BOOT_PHASES = {
    "idle": "ожидание",
    "redis": "запуск шины (Redis)",
    "bus-init": "инициализация шины",
    "workers": "запуск воркеров",
    "done": "готово",
    "error": "ошибка",
    "cancelled": "отменено",
    "torn-down": "удалено",
}

# Фазы пода (Kubernetes и launcher._pod_info).
POD_PHASES = {
    "Pending": "Ожидает",
    "Running": "Работает",
    "Succeeded": "Завершён",
    "Failed": "Сбой",
    "Unknown": "Неизвестно",
    "Terminating": "Удаляется",
}

# Роли подов (manifests.ROLE_*).
ROLES = {
    "bus": "шина",
    "bus-init": "инициализация шины",
    "worker": "воркер",
    "launcher": "лаунчер",
}

# Префикс недоступной шины в поле bus (launcher.py: Launcher.status()).
BUS_DOWN_PREFIX = "down:"

# Типы событий шины (worker.py, bus_init.py, launcher.py).
EVENT_TYPES = {
    "started": "запущен",
    "stopping": "останавливается",
    "pong": "ответ (pong)",
    "touched": "файл записан (touch)",
    "bus-ready": "шина готова",
    "raw": "необработанное",
}


def esc(value: object) -> str:
    """Экранирует значение для HTML (None -> пустая строка)."""
    return html.escape("" if value is None else str(value), quote=True)


def _label(mapping: dict[str, str], value: Any) -> str:
    """Возвращает экранированный HTML известного значения по-русски.

    При совпадении — ``<span title="исходное">перевод</span>``, иначе
    значение как есть (экранированное); None — пустая строка.
    """
    if value is None:
        return ""
    ru = mapping.get(value) if isinstance(value, str) else None
    if ru is None:
        return esc(value)
    return f'<span title="{esc(value)}">{esc(ru)}</span>'


def _bus(bus: str) -> str:
    """Состояние шины: класс ok/err по исходному значению, текст по-русски."""
    if bus == "ok":
        return '<span class="ok" title="ok">работает</span>'
    # Формат f"down: {exc}" задаёт Launcher.status() (launcher.py); если он
    # изменится, перевод отключится и покажется исходный текст.
    if bus.startswith(BUS_DOWN_PREFIX):
        text = "недоступна:" + bus[len(BUS_DOWN_PREFIX) :]
        return f'<span class="err" title="{esc(bus)}">{esc(text)}</span>'
    return f'<span class="err">{esc(bus)}</span>'


def _ts(value: Any) -> str:
    """Форматирует unix-время как ЧЧ:ММ:СС (локальное время).

    Нечисловое значение возвращается экранированным как есть.
    """
    try:
        # float() принимает и числа, и строки; ошибки перехватываются ниже.
        ts = float(value)
        return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")
    except (TypeError, ValueError, OverflowError, OSError):
        return esc(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Строит HTML-таблицу.

    Заголовки экранируются здесь, а ячейки rows должны быть уже
    экранированы (в них бывает разметка, например кнопки).
    """
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    if not rows:
        return (
            f"<table><tr>{head}</tr>"
            f'<tr><td colspan="{len(headers)}">нет данных</td></tr></table>'
        )
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in r) + "</tr>"
        for r in rows
    )
    return f"<table><tr>{head}</tr>{body}</table>"


def _pods(status: dict[str, Any]) -> str:
    """Таблица подов с кнопкой удаления (кроме пода лаунчера)."""
    rows: list[list[str]] = []
    for p in status.get("pods") or []:
        name = esc(p.get("name"))
        # Имя передаётся через data-атрибут, а не в текст JS: так
        # экранирования HTML достаточно и нет инъекции в скрипт.
        btn = (
            f'<button data-pod="{name}" '
            'onclick="delPod(this.dataset.pod)">удалить</button>'
            if p.get("role") != "launcher"
            else ""
        )
        rows.append(
            [
                name,
                esc(p.get("node")),
                _label(POD_PHASES, p.get("phase")),
                esc(p.get("restarts")),
                _label(ROLES, p.get("role")),
                btn,
            ]
        )
    return _table(["Под", "Узел", "Фаза", "Рестарты", "Роль", ""], rows)


def _events(status: dict[str, Any]) -> str:
    """Таблица последних событий шины; лишние поля — JSON в «Прочее».

    Служебный номер приёма "seq" (для клиентов API) не показывается.
    """
    rows: list[list[str]] = []
    for ev in status.get("events") or []:
        extra = {
            k: v
            for k, v in ev.items()
            if k not in ("type", "worker", "pod", "node", "ts", "seq")
        }
        rows.append(
            [
                _ts(ev.get("ts")),
                _label(EVENT_TYPES, ev.get("type")),
                esc(ev.get("worker")),
                esc(ev.get("pod")),
                esc(ev.get("node")),
                esc(json.dumps(extra, ensure_ascii=False)) if extra else "",
            ]
        )
    return _table(["Время", "Тип", "Воркер", "Под", "Узел", "Прочее"], rows)


def _shared(status: dict[str, Any]) -> str:
    """Список файлов общей папки с пометками о сокращении и ошибке.

    Если кэш списка устарел (available=False, например NFS не отвечает),
    выводится предупреждение с причиной и последний известный список.
    """
    sh = status.get("shared") or {}
    rows = [
        [
            esc(f.get("path") + ("/" if f.get("dir") else "")),
            esc(f.get("size")),
            _ts(f.get("mtime")),
        ]
        for f in sh.get("files") or []
    ]
    note = ""
    # available отсутствует в старом статусе — тогда папку не помечаем.
    if sh.get("available") is False:
        note += (
            '<p class="err">Общая папка недоступна: '
            f"{esc(sh.get('unavailable'))}. Показан последний известный "
            "список.</p>"
        )
    if sh.get("truncated"):
        note += "<p>Список сокращён.</p>"
    if sh.get("error"):
        note += f'<p class="err">{esc(sh.get("error"))}</p>'
    return f"<p>Каталог: <code>{esc(sh.get('dir'))}</code></p>{note}" + _table(
        ["Файл", "Размер", "Изменён"], rows
    )


_SCRIPT = """
let inFlight = 0;
function busy() {
  const el = document.activeElement;
  const typing = el && ['INPUT', 'SELECT', 'TEXTAREA'].includes(el.tagName);
  return inFlight > 0 || typing;
}
// Автообновление: пропускаем, пока пользователь вводит число или идёт запрос.
setInterval(function () { if (!busy()) location.reload(); }, REFRESH_MS);
async function call(method, url, body) {
  inFlight++;
  try {
    const opts = {
      method: method,
      // X-RT-Demo: защита от CSRF (кросс-сайтовая форма не может
      // добавить свой заголовок); это не аутентификация.
      headers: {'Content-Type': 'application/json', 'X-RT-Demo': '1'},
    };
    if (body !== undefined) opts.body = JSON.stringify(body);
    const r = await fetch(url, opts);
    const t = await r.text();
    document.getElementById('result').textContent = r.status + ' ' + t;
  } catch (e) {
    document.getElementById('result').textContent = 'ошибка: ' + e;
  } finally {
    inFlight--;
  }
}
function delPod(name) {
  if (confirm('Удалить под ' + name + '?'))
    call('POST', '/api/pods/' + encodeURIComponent(name) + '/delete');
}
function scale() {
  const n = parseInt(document.getElementById('count').value, 10);
  call('POST', '/api/workers', {count: n});
}
function broadcast(cmd) { call('POST', '/api/bus/broadcast', {cmd: cmd}); }
function bootstrap() { call('POST', '/api/bootstrap'); }
function teardown() {
  if (confirm('Удалить все объекты rt-demo, кроме лаунчера?'))
    call('POST', '/api/teardown');
}
"""

_STYLE = """
body{font-family:sans-serif;margin:1em;font-size:14px}
table{border-collapse:collapse;margin-bottom:1em}
td,th{border:1px solid #bbb;padding:2px 6px;text-align:left}
th{background:#eee}.err{color:#b00}.ok{color:#070}
section{margin-bottom:1.5em}button{margin-right:4px}
"""


def render(status: dict[str, Any]) -> str:
    """Возвращает HTML-страницу дашборда по словарю статуса лаунчера."""
    boot = status.get("bootstrap") or {}
    bus = str(status.get("bus") or "")
    alive = status.get("workers_alive") or []
    deps = status.get("worker_deployments") or []
    k8s_err = status.get("k8s_error")
    boot_err = (
        f'<p class="err">Ошибка: {esc(boot.get("error"))}</p>'
        if boot.get("error")
        else ""
    )
    k8s_err_html = (
        f'<p class="err">Kubernetes API: {esc(k8s_err)}</p>' if k8s_err else ""
    )
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<noscript><meta http-equiv="refresh" content="{REFRESH_SEC}"></noscript>
<title>rt-demo: панель лаунчера</title>
<style>{_STYLE}</style>
<script>{_SCRIPT.replace("REFRESH_MS", str(REFRESH_SEC * 1000))}</script>
</head>
<body>
<h1>rt-demo: панель лаунчера</h1>
<p>Пространство имён: <code>{esc(status.get("namespace"))}</code>.
Развёртывание: <b>{_label(BOOT_PHASES, boot.get("phase"))}</b>
(запусков: {esc(boot.get("runs"))}, начат: {esc(boot.get("started_at"))},
завершён: {esc(boot.get("finished_at"))}).
Шина: {_bus(bus)}.</p>
{boot_err}{k8s_err_html}
<section>
<h2>Управление</h2>
<button onclick="bootstrap()">Развернуть</button>
<label>Воркеров:
<input id="count" type="number" min="0" value="{esc(len(deps))}"></label>
<button onclick="scale()">Масштабировать</button>
<button onclick="broadcast('ping')">Разослать ping</button>
<button onclick="broadcast('touch')">Разослать touch</button>
<button onclick="teardown()">Удалить всё</button>
<pre id="result"></pre>
</section>
<section>
<h2>Поды ({esc(len(status.get("pods") or []))})</h2>
{_pods(status)}
</section>
<section>
<h2>Живые воркеры по сигналу жизни (heartbeat):
{esc(len(alive))} из {esc(len(deps))} Deployment</h2>
<p>{esc(", ".join(alive)) or "нет"}</p>
</section>
<section>
<h2>Последние события шины</h2>
{_events(status)}
</section>
<section>
<h2>Общая папка</h2>
{_shared(status)}
</section>
</body>
</html>
"""
