# Документация программиста rt-demo

Документ описывает устройство кода `app/rt_demo/`, протокол Redis-шины, HTTP API,
тесты, правила качества кода и порядок расширения. Установка и эксплуатация
описаны в [deployment.md](deployment.md).

## Содержание

1. [Архитектура](#1-архитектура)
2. [Структура репозитория](#2-структура-репозитория)
3. [Модули app/rt_demo](#3-модули-apprt_demo)
4. [Протокол Redis-шины](#4-протокол-redis-шины)
5. [Метки, селекторы и манифесты Kubernetes](#5-метки-селекторы-и-манифесты-kubernetes)
6. [RBAC](#6-rbac)
7. [HTTP API лаунчера](#7-http-api-лаунчера)
8. [Потоки и синхронизация](#8-потоки-и-синхронизация)
9. [Тестирование](#9-тестирование)
10. [Качество кода](#10-качество-кода)
11. [Как расширять](#11-как-расширять)
12. [Известные ограничения](#12-известные-ограничения)

---

## 1. Архитектура

Все роли собраны в одном образе `rt-demo:1.0`. Роль контейнера задаёт его
команда:

| Роль | Команда контейнера | Кто создаёт |
|------|--------------------|-------------|
| лаунчер | `python3 -m rt_demo.launcher` | `k8s/30-launcher.yaml` (`kubectl apply`) |
| Redis-шина | `redis-server --bind 0.0.0.0 --port 6379 --protected-mode no --save "" --appendonly no` | лаунчер |
| bus-initializer | `python3 -m rt_demo.bus_init` | лаунчер (Job) |
| воркер | `python3 -m rt_demo.worker` | лаунчер (Deployment на каждого воркера) |

### 1.1. Компоненты

```mermaid
flowchart TB
    user([Браузер / curl / scripts/*.sh]) -- "HTTP, NodePort 10080" --> SVC_L
    client([nc]) -- "TCP, NodePort 10001–10003" --> SVC_W

    subgraph ns["namespace rt-system"]
        SVC_L["Service rt-launcher<br/>NodePort 10080 → 8080"] --> L
        subgraph L["под rt-launcher (rt_demo.launcher)"]
            FL["Flask: API + dashboard.render"]
            LG["Launcher<br/>bootstrap / scale / teardown"]
            K8["K8sOps<br/>(kubernetes.client)"]
            EB["EventBuffer ← run_subscriber"]
            FL --> LG --> K8
            FL --> EB
        end
        R["Deployment redis-bus<br/>+ Service ClusterIP :6379"]
        J["Job bus-initializer<br/>(rt_demo.bus_init)"]
        W["Deployment rt-worker-NNN × TOTAL_WORKERS<br/>(rt_demo.worker)"]
        SVC_W["Service rt-worker-001..003<br/>NodePort 10001–10003"] --> W
        PVC[("PVC rt-shared → /shared")]
    end
    API[("kube-apiserver")]
    PV[("PV rt-shared-pv<br/>NFS NFS_SERVER:NFS_PATH")]

    K8 -- "REST (ServiceAccount rt-launcher)" --> API
    API -. "создаёт поды" .-> R & J & W
    J -- "DEL rt:*, SET rt:bus:ready,<br/>PUBLISH bus-ready" --> R
    W -- "SADD/HSET/SET hb,<br/>PUBLISH rt:events,<br/>SUBSCRIBE rt:commands" --> R
    LG -- "PUBLISH rt:commands,<br/>SCAN rt:hb:*" --> R
    EB -- "SUBSCRIBE rt:events" --> R
    L & J & W --- PVC --- PV
```

### 1.2. Bootstrap

`Launcher.bootstrap()` запускается в фоновом потоке `bootstrap` при старте
процесса (`main()` → `start_bootstrap()`) и по `POST /api/bootstrap`.

```mermaid
sequenceDiagram
    autonumber
    participant M as main()
    participant L as Launcher (поток bootstrap)
    participant K as kube-apiserver
    participant R as redis-bus
    participant J as Job bus-initializer
    participant W as rt-worker-NNN

    M->>L: start_bootstrap() → phase=starting
    Note over L: phase=redis
    L->>K: ensure(Deployment redis-bus), ensure(Service redis-bus)
    loop каждые POLL_INTERVAL=2 с, до 180 с
        L->>K: get Deployment redis-bus
        K-->>L: status.readyReplicas
    end
    Note over L: phase=bus-init
    L->>K: delete Job bus-initializer (если был)
    loop пока объект виден, до 60 с
        L->>K: get Job
    end
    L->>K: create Job bus-initializer
    K->>J: под
    J->>R: PING (каждые 2 с, до 120 с)
    J->>R: SCAN rt:* → DEL, SET rt:bus:ready 1
    J->>R: PUBLISH rt:events {"type":"bus-ready",...}
    J->>J: mkdir /shared/workers, дописать /shared/events.log
    loop до 300 с
        L->>K: get Job → status.succeeded ≥ 1 ? / Failed ?
    end
    Note over L: phase=workers (под _scale_lock)
    loop пачки по BATCH_SIZE, пауза BATCH_DELAY_SEC
        L->>K: ensure(Deployment rt-worker-i), ensure(Service rt-worker-i) для i ≤ PORT_WORKERS
    end
    K->>W: поды
    W->>R: SADD rt:workers, HSET rt:worker:<name>, PUBLISH started
    loop каждые 5 с
        W->>R: SADD/HSET (повторная регистрация), SET rt:hb:<name> EX 15
    end
    Note over L: phase=done (или error / cancelled)
```

Между шагами и на каждой итерации ожидания вызывается `_check_cancel(cancel)`.
`teardown()` выставляет `cancel`, и bootstrap завершается с
`phase=cancelled`. Когда teardown удалит объекты, фаза становится
`torn-down` (если за это время не запущен новый bootstrap).

---

## 2. Структура репозитория

```
.
├── app/rt_demo/            код (копируется в образ в /app, PYTHONPATH=/app)
│   ├── __init__.py         описание пакета
│   ├── config.py           Config из переменных окружения
│   ├── common.py           константы шины, протоколы Redis, события, логи
│   ├── manifests.py        чистые функции → манифесты Kubernetes (dict)
│   ├── bus_init.py         процесс Job bus-initializer
│   ├── worker.py           процесс воркера
│   ├── launcher.py         оркестратор: K8sOps, Launcher, Flask API
│   └── dashboard.py        HTML-дашборд (чистая функция status → html)
├── tests/                  unittest: fakes.py, ops_fakes.py, _path.py, test_*.py;
│                           test_ops_*.py — тесты scripts/rt_ops (deploy/demo/teardown)
├── k8s/                    манифесты, применяемые через scripts/deploy.sh (00–40)
├── scripts/                build-image, setup-nfs, load-image (bash);
│   │                       deploy, demo, teardown — обёртки над rt-ops.py
│   ├── rt-ops.py           точка входа: rt-ops.py <deploy|demo|teardown> [аргументы]
│   ├── rt_ops/             пакет на stdlib: подкоманды deploy/demo/teardown (см. 9.4)
│   └── lib/config.sh       загрузка cluster.env для root-скриптов (подключается через source)
├── cluster.env.example     образец cluster.env: узлы, IP, SSH_USER, NFS (cluster.env — в .gitignore)
├── docs/                   deployment.md, developer.md
├── legacy/                 прежние launcher_sim.py и redis-test.yaml (не используются)
├── Dockerfile              образ rt-demo:1.0 (FROM astralinux:1.8)
├── .dockerignore           tests/, k8s/, scripts/, legacy/, README.md не попадают в образ
├── pyproject.toml          настройки ruff и mypy (пакет через pip не ставится)
└── README.md               точка входа: кратко, быстрый старт, ссылки на docs/
```

Граф импортов внутри пакета:

```mermaid
flowchart LR
    config --> common
    config --> manifests
    common --> bus_init
    config --> bus_init
    common --> worker
    config --> worker
    common --> launcher
    config --> launcher
    manifests --> launcher
    dashboard -. "лениво, в create_app" .-> launcher
```

`config`, `manifests` и `dashboard` не зависят от сторонних пакетов. Сторонние
пакеты `redis`, `kubernetes` и `flask` импортируются только внутри функций (см.
[3.8](#38-ленивые-импорты)).

---

## 3. Модули app/rt_demo

### 3.1. `config.py`

Назначение: неизменяемые настройки из переменных окружения.

- `MAX_WORKERS = 200` — предел числа воркеров, единственное определение
  (его импортирует `launcher` для `validate_count`); `MAX_PORT = 65535`.
- `Config` — `@dataclass(frozen=True)` с полями `namespace`, `image`,
  `total_workers`, `batch_size`, `batch_delay_sec`, `port_workers`,
  `redis_host`, `redis_port`, `shared_dir`, `base_port`, `pvc_name`,
  `node_port_min`, `node_port_max`. Значения по умолчанию приведены в
  [deployment.md, раздел 7](deployment.md#7-изменение-параметров).
- `Config.__post_init__` проверяет связи между полями и бросает `ValueError`
  с именем переменной окружения: `TOTAL_WORKERS` в 0..`MAX_WORKERS`,
  `PORT_WORKERS` в 0..`TOTAL_WORKERS`, `REDIS_PORT`/`NODE_PORT_MIN`/
  `NODE_PORT_MAX` в 1..65535, `NODE_PORT_MIN ≤ NODE_PORT_MAX`, а при
  `PORT_WORKERS > 0` порты `BASE_PORT+1 … BASE_PORT+PORT_WORKERS` внутри
  `NODE_PORT_MIN … NODE_PORT_MAX` (диапазон `--service-node-port-range`).
  Проверка срабатывает и при создании `Config(...)` в коде и тестах.
- `Config.from_env(env=None)` читает `os.environ` или переданный `Mapping`.
- `_get_str`, `_get_int(…, minimum=0, maximum=None)`, `_get_float`: пустое
  значение или отсутствие переменной даёт значение по умолчанию; мусор,
  отрицательные числа, `inf`/`nan` дают `ValueError` с именем переменной.
  Минимум 1 у `BATCH_SIZE`, `REDIS_PORT`, `BASE_PORT`, `NODE_PORT_MIN`,
  `NODE_PORT_MAX`; максимум 65535 у `REDIS_PORT`.

Зависимости: только stdlib.

### 3.2. `common.py`

Назначение: общие помощники всех процессов.

- Константы шины: `EVENTS_CHANNEL = "rt:events"`, `COMMANDS_CHANNEL =
  "rt:commands"`, `WORKERS_SET = "rt:workers"`, `BUS_READY_KEY = "rt:bus:ready"`;
  функции ключей `hb_key(name)` → `rt:hb:<name>`, `worker_key(name)` →
  `rt:worker:<name>`.
- `PubSubLike`, `RedisLike` (`typing.Protocol`) — минимальный интерфейс
  клиента redis, который используется в коде: `ping`, `set(ex=)`, `delete`,
  `scan_iter(match=)`, `sadd`, `srem`, `hset(mapping=)`, `publish`, `pubsub`.
  Ему соответствуют настоящий `redis.Redis` и `tests/fakes.FakeRedis`.
- `connect_redis(cfg, timeout=3.0)` создаёт `redis.Redis(decode_responses=True,
  socket_timeout, socket_connect_timeout, health_check_interval=30)`.
  Соединение устанавливается лениво, при первой команде.
- `event_message(type_, **fields)` формирует JSON для `rt:events` (см.
  [раздел 4](#4-протокол-redis-шины)).
- `iso_now()` — время UTC в ISO 8601 до секунд; `format_line(event, worker,
  pod, node)` — строка лога общей папки; `append_line(path, line)` дописывает
  строку в файл и создаёт каталоги при необходимости. Файл открывается через
  `os.open(O_WRONLY|O_APPEND|O_CREAT)`, строка пишется одним `os.write` под
  эксклюзивной `fcntl.lockf(LOCK_EX)`; блокировка снимается в `finally`.
  Блокировки `lockf` принадлежат процессу и потоки одного процесса не
  разделяют, поэтому open, `lockf`, запись и close выполняются ещё и под
  `threading.Lock` этого файла: замки хранятся в словаре по
  `os.path.abspath(path)` (сам словарь защищён отдельным маленьким замком).
  Замок свой для каждого файла, чтобы зависшая запись в один файл (например,
  `events.log` на NFS) не блокировала запись в другой (`worker.log`).
  Зачем: в `events.log` одновременно пишут поды с разных узлов, а `O_APPEND`
  на NFS не атомарен между клиентами — каждый клиент сам вычисляет конец
  файла, и параллельные записи затирают друг друга (NUL-байты, пропавшие
  строки). Блокировки NFSv4 встроены в протокол и действуют между клиентами
  (rpc.statd не нужен). Если `lockf` возвращает `ENOLCK`, строка пишется без
  блокировки, а предупреждение логируется один раз на процесс.
- `setup_logging(name)` настраивает корневой логгер: stdout, INFO, формат
  `%(asctime)s %(name)s %(levelname)s %(message)s`.

Зависимости: `config`, stdlib; `redis` загружается лениво через
`importlib.import_module("redis")`. Так сделано, чтобы mypy не требовал
заглушек `types-redis`, которых нет в репозиториях Astra.

### 3.3. `manifests.py`

Назначение: **чистые** функции `Config → dict` (тип `Manifest = dict[str,
Any]`), которые строят манифесты объектов, создаваемых лаунчером. Модуль не
импортирует `kubernetes`, поэтому манифесты проверяются тестами без кластера.

- Константы меток и имён: `PART_OF_KEY/VALUE`, `ROLE_KEY`, `ROLE_*`,
  `REDIS_NAME = "redis-bus"`, `BUS_INIT_NAME = "bus-initializer"`,
  `TEARDOWN_SELECTOR`, `WORKER_SELECTOR`, `WORKER_TOLERATION_SECONDS = 10`.
- `labels(name, role)`, `selector(name)` ([раздел 5](#5-метки-селекторы-и-манифесты-kubernetes)).
- `redis_deployment`, `redis_service` — Redis без сохранения на диск,
  readinessProbe `redis-cli ping` (с `-p`, если порт не 6379).
- `bus_init_job` — Job с `backoffLimit: 6`, `restartPolicy: OnFailure`, общей
  папкой и env `REDIS_*`, `SHARED_DIR`, `POD_NAME`, `NODE_NAME`.
- `worker_name(i)` → `rt-worker-%03d` (`i ≥ 1`, иначе `ValueError`);
  `has_port(cfg, i)` — `1 ≤ i ≤ PORT_WORKERS`; `worker_port(cfg, i)` →
  `BASE_PORT + i` или 0.
- `worker_deployment(cfg, i)` — Deployment воркера: env `WORKER_NAME`,
  `LISTEN_PORT`, `REDIS_HOST/PORT`, `SHARED_DIR`, `POD_NAME`, `NODE_NAME`;
  requests `cpu 10m / memory 32Mi`, limit `memory 128Mi`; tolerations
  `node.kubernetes.io/not-ready` и `unreachable` (NoExecute, 10 с), чтобы поды
  упавшего узла быстрее переезжали; `containerPort`, только если у воркера
  есть порт.
- `worker_service(cfg, i)` — Service NodePort (`port = targetPort = nodePort =
  BASE_PORT + i`) или `None`.

Во всех контейнерах `imagePullPolicy: Never` и `securityContext:
{allowPrivilegeEscalation: false}` (`_security_context()`; у лаунчера то же
задано в `k8s/30-launcher.yaml`). `readOnlyRootFilesystem` не задаётся: на
кластере не проверялся (возможное усиление, см.
[deployment.md, раздел 10](deployment.md#10-безопасность)).

### 3.4. `bus_init.py`

Назначение: процесс Job `bus-initializer`.

- `wait_for_bus(r, timeout=120, interval=2, sleep, clock)` повторяет `PING` до
  успеха; по таймауту бросает `TimeoutError`.
- `reset_bus(r, pod, node)`: `SCAN rt:*` → `DEL`, `SET rt:bus:ready 1`,
  `PUBLISH rt:events bus-ready`; возвращает число удалённых ключей.
- `prepare_shared(shared_dir, pod, node)` создаёт `<shared>/workers/` и
  дописывает строку `bus initialized` в `<shared>/events.log`.
- `main(env, redis_factory, sleep, clock)` возвращает код выхода: 0 при
  успехе, 1 при таймауте PING (Job перезапустит под).
- `_on_sigterm` завершает процесс с кодом 1. Процесс работает как PID 1 в
  контейнере, и без обработчика SIGTERM был бы проигнорирован.

Зависимости: `common`, `config`. `sleep`, `clock` и `redis_factory` внедряются
для тестов.

### 3.5. `worker.py`

Назначение: процесс воркера.

- `parse_command(payload)` принимает JSON `{"cmd": "ping"|"touch"}` или голую
  строку `ping`/`touch` (str или bytes); для всего остального возвращает
  `None`. Константа `KNOWN_COMMANDS = ("ping", "touch")`.
- `Worker(name, pod, node, shared_dir, redis)`:
  - `register()` — идемпотентная регистрация (`SADD`, `HSET`); `started`
    публикуется, только если `SADD` вернул 1. Метод вызывается при старте и на
    каждом heartbeat, поэтому воркер восстанавливает регистрацию после
    перезапуска Redis или очистки `rt:*` bus-initializer'ом. Ошибки шины не
    пробрасываются (`registered = False`, возвращает `False`).
  - `start()` создаёт `workers/`, пишет `started` в `events.log`, вызывает
    `register()`.
  - `heartbeat()` пишет строку в `workers/<name>.log` и выполняет
    `register()`; при успехе — `SET rt:hb:<name> <unix-ts> EX 15`.
  - `shutdown()`: `PUBLISH stopping`, `SREM rt:workers`, `DEL rt:hb:<name>`,
    строка `stopping` в `events.log`.
  - `handle_command(payload)`: `ping` → `PUBLISH pong`; `touch` → перезапись
    `workers/<name>.touch` и `PUBLISH touched`.
  - `listen_commands(stop)` — цикл `SUBSCRIBE rt:commands` с
    `get_message(timeout=1.0)`; при ошибке повтор через `retry_sec` (2 с).
  - `bus_ok()` (`PING`), `shared_files()` (число записей в `workers/`).
  - `refresh_status()` — обновляет кэш TCP-ответа (`bus_ok()` и
    `shared_files()` под `_status_lock`); вызывается из `start()` и в конце
    каждого `heartbeat()` (раз в 5 с, основной цикл).
  - `tcp_response()` — строка ответа **только из кэша**: обработчик TCP не
    обращается ни к Redis, ни к NFS, поэтому зависшая шина или общая папка не
    задерживают ответ и не занимают слоты сервера. Значения отстают не больше
    чем на период heartbeat; до первого обновления — `bus=down shared_files=0`.
- `make_tcp_server(worker, port, host="", drain_timeout=2.0,
  max_handlers=16)` — `ThreadingTCPServer` (`_Server`, `allow_reuse_address`,
  `daemon_threads`). Обработчик сразу отправляет строку `RT-SYSTEM-OK: Hello
  from <name> pod=<pod> node=<node> bus=<ok|down> shared_files=<N>\n`, делает
  `shutdown(SHUT_WR)` и дочитывает вход клиента до EOF. Иначе ядро ответит
  RST, и `echo | nc` потеряет ответ. Ограничения против медленных клиентов:
  - один дедлайн `TCP_DRAIN_TIMEOUT = 2.0` с (`time.monotonic()`) на всё
    подключение — отправку и дочитывание; клиент, присылающий по байту, будет
    отключён по дедлайну, а не по таймауту каждого `recv`;
  - не больше `TCP_MAX_HANDLERS = 16` одновременных подключений
    (`BoundedSemaphore` в `_Server.process_request`); лишние закрываются сразу,
    без ответа и без нового потока. Слот освобождается по завершении
    обработчика.
- `run(worker, stop, listen_port)` — основной цикл: `start()`, поток
  `commands`, поток `tcp` (если `listen_port > 0`), `heartbeat()` каждые 5 с
  до `stop`, затем `finally`: остановка сервера и `shutdown()`.
- `worker_from_env(env, redis_factory)` возвращает `(Worker, port)`. Имя
  берётся из `WORKER_NAME`, иначе из hostname. `LISTEN_PORT` проверяется на
  диапазон 0..65535.
- `main()` ставит обработчики SIGTERM/SIGINT. Обработчик не вызывает
  `stop.set()` напрямую, а запускает его в отдельном потоке: главный поток
  может держать внутренний Lock `Event` внутри `stop.wait()`, и прямой вызов
  привёл бы к самоблокировке.

Недоступность Redis не роняет воркер: запись в общую папку продолжается,
регистрация и подписка повторяются.

### 3.6. `launcher.py`

Назначение: оркестратор и HTTP-сервер.

| Группа | Состав |
|--------|--------|
| Исключения | `K8sApiError(status, reason)`, `BadRequestError(ValueError)`, `ForbiddenError(Exception)`, `NotFoundError(LookupError)`, `ConflictError(RuntimeError)`, `CancelledError(RuntimeError)`; `ERROR_STATUS`, `http_status()`, `error_message()` |
| CSRF | `CSRF_HEADER = "X-RT-Demo"`, `CSRF_VALUE = "1"`, `SAFE_METHODS = {GET, HEAD, OPTIONS}`; `csrf_error(method, header)` — чистая функция: текст ошибки 403 или `None` ([раздел 7](#7-http-api-лаунчера)) |
| Чистые функции | `parse_worker_index(name)` (`rt-worker-(\d{3,})` → int ≥ 1 или None), `plan_scale(existing, count)` → (номера для создания по возрастанию, имена для удаления по убыванию), `batches(items, size)`, `validate_count(value, maximum=MAX_WORKERS)` (int или строка ASCII-цифр, пробелы по краям допускаются, не bool, 0..200; любая ошибка — только `BadRequestError`, например для `'²'`, `'٣'`, `'-1'`, `'1e3'`), `carry_over(body, current)` (копия body без `metadata.resourceVersion` — замена безусловная; у Service из текущего объекта переносятся `clusterIP`, `clusterIPs`, `ipFamilies`, `ipFamilyPolicy` — `SERVICE_KEEP_FIELDS`), `pod_summary(pod)` (name, node, phase — `Terminating` при `deletionTimestamp`, restarts, role), `list_shared(base, cap=200)` (файлы `base` и `base/workers`) |
| Kubernetes | `K8sClient` (Protocol: `create`, `replace`, `get`, `delete`, `list`; `replace` — один PUT, без внутреннего GET); `K8sOps` — реализация поверх `kubernetes.client` для kind `Deployment`, `Service`, `Job`, `Pod` (таблица `_KINDS` → методы `<verb>_namespaced_<kind>`); `make_k8s(cfg)` — in-cluster config |
| Общая папка | `SharedCache(base, lister=list_shared, clock=time.monotonic, interval=3.0, stale_after=10.0)`: `start(stop)` запускает один daemon-поток `shared-cache`, который раз в `SHARED_REFRESH_SEC = 3` с вызывает `refresh()`; `snapshot()` только читает кэш и никогда не обращается к ФС ([раздел 8.1](#81-лаунчер)) |
| События | `EventBuffer` — потокобезопасная `deque(maxlen=50)`, `recent()` возвращает события, новые первыми; не-JSON сохраняется как `{"type":"raw","data":…}`. `run_subscriber(redis_factory, events, stop)` — `SUBSCRIBE rt:events` с экспоненциальной паузой 1→30 с при ошибках |
| Бизнес-логика | `Launcher` (см. ниже) |
| HTTP | `create_app(launcher)` — Flask; `_typed_route` — типизация декораторов Flask для mypy |
| Точка входа | `main()`: логирование, SIGTERM → `SystemExit(0)`, `Config.from_env()`, `make_k8s`, `Launcher`, поток `events`, `launcher.shared.start(stop)`, `start_bootstrap()`, `app.run(host="0.0.0.0", port=8080, threaded=True)` — встроенный сервер werkzeug |

Методы `Launcher`:

- `redis()` — один кэшированный клиент (создаётся под `_redis_lock`).
- `ensure(body)`: `create`; при `409` для всех kind — read-modify-replace:
  `get` текущего объекта, `carry_over` (у Service перенос `clusterIP`,
  `clusterIPs`, `ipFamilies`, `ipFamilyPolicy`; `resourceVersion` не передаётся —
  безусловная замена, Deployment и Service это допускают), `replace`. Объект
  приводится точно к манифесту (у Service исчезают порты, которых нет в
  манифесте). Если `replace` всё же ответил `409`, `get` и `replace`
  повторяются, всего до `ENSURE_REPLACE_ATTEMPTS` (3) попыток, затем `409`
  пробрасывается. Если объект пропал (`get` вернул `None`), выполняется
  повторный `create`. Возвращает `"created"` или `"replaced"`.
- `_wait`, `wait_deployment_ready` (`readyReplicas ≥ 1`, 180 с), `wait_gone`
  (60 с), `wait_job` (`succeeded ≥ 1`; ошибка при условии `Failed=True` или
  `failed > backoffLimit`; 300 с). Опрос каждые `poll_interval` (2 с), время
  берётся из внедряемых `clock`/`sleep`.
- `create_workers(indices, cancel)` создаёт воркеров через `ensure` пачками.
- `scale(count)` под `_scale_lock`: удаляет лишних воркеров (Deployment и
  Service) с конца, удаляет «осиротевшие» Service без Deployment с номером
  больше `count`, создаёт недостающих. Возвращает `{"count", "created",
  "deleted"}`. Если нужно создать хотя бы одного воркера, а Deployment
  `redis-bus` отсутствует (после teardown или до первого bootstrap), бросает
  `ConflictError(BUS_MISSING_HINT)` («шина не развёрнута, выполните POST
  /api/bootstrap», `409`) и ничего не создаёт и не удаляет: воркеры без шины
   бесполезны. Если создавать никого не нужно (все Deployment'ы
   `rt-worker-001..count` уже есть; например, уменьшение или `count=0`),
   scale без шины разрешён. С пропусками в нумерации (есть 001 и 003,
   `count=2`) нужно создать 002, поэтому ответ `409`.
- `delete_worker(name)`, `delete_pod(name)` (только поды с `part-of=rt-demo`),
  `broadcast(cmd)`.
- `teardown()`: выставляет флаг отмены текущего bootstrap и ждёт его поток
  (`join` с таймаутом `teardown_join_timeout`, по умолчанию
  `TEARDOWN_JOIN_TIMEOUT = 60` с, внедряется в конструктор). Если поток жив
  после таймаута — `ConflictError` (`409`), ничего не удаляется. Затем под
  `_scale_lock` удаляет Deployment, Service и Job по `TEARDOWN_SELECTOR`. Без
  ожидания bootstrap мог бы создать объект между своими `ensure()` уже после
  того, как teardown перечислил объекты, и тот пережил бы teardown. После
  удаления под `_boot_lock` выставляется `phase="torn-down"` (ошибка
  сбрасывается), если новый bootstrap не успел запуститься.
- `bootstrap(cancel)`, `start_bootstrap()`, `bootstrap_status()`, `status()`.

Ошибки bootstrap не пробрасываются, а записываются в `_boot["error"]`.
`status()` не падает при недоступности Kubernetes или Redis: ошибка
попадает в `k8s_error` или в `bus = "down: …"`. Поле `shared` берётся из
`SharedCache.snapshot()`, поэтому `status()` (а с ним дашборд и
`/api/status`) не блокируется зависшим NFS.

### 3.7. `dashboard.py`

Назначение: `render(status) → str`, HTML-дашборд на чистом stdlib.

- Все значения экранируются через `esc()` (`html.escape`). Имя пода для
  кнопки удаления передаётся в `data-pod`, а не в текст JS: так исключается
  инъекция в скрипт.
- Разделы: шапка («Пространство имён», «Развёртывание» — фаза bootstrap, число
  запусков, «Шина»), «Управление» (кнопки «Развернуть», «Масштабировать»,
  «Разослать ping», «Разослать touch», «Удалить всё»), «Поды», «Живые воркеры
  по сигналу жизни (heartbeat)», «Последние события шины», «Общая папка».
  Если `shared.available` ложно, над списком выводится красная строка «Общая
  папка недоступна: <причина>. Показан последний известный список.»
- Все подписи на русском. Известные значения статуса переводятся по словарям
  модуля: `BOOT_PHASES` (фаза bootstrap), `POD_PHASES` (фаза пода), `ROLES`
  (роль), `EVENT_TYPES` (тип события); шина `ok` показывается как «работает»,
  `down: …` — как «недоступна: …». Хелпер `_label()` выводит перевод в
  `<span title="исходное значение">`, так что оригинал виден во всплывающей
  подсказке; неизвестное значение выводится как есть. Логика (кнопка удаления,
  класс `ok`/`err` шины) работает с исходными значениями. Перевод касается
  только HTML: JSON `/api/status` и остальные ответы API **не переводятся**,
  сырые тексты ошибок (`bootstrap.error`, `k8s_error`, `shared.error`)
  выводятся как есть.
- JS (`_SCRIPT`) вызывает API через `fetch()` с заголовками
  `Content-Type: application/json` и `X-RT-Demo: 1` и показывает код и тело
  ответа.
  Страница перезагружается каждые `REFRESH_SEC = 3` с, кроме моментов, когда
  фокус в поле ввода или идёт запрос. Без JS работает `<noscript>` meta
  refresh.

### 3.8. Ленивые импорты

Пакеты `redis`, `kubernetes` и `flask` есть **только в образе** (из apt Astra).
На машине разработчика их нет, а pip не используется. Поэтому:

- на уровне модулей они не импортируются; `import rt_demo.launcher` на хосте
  работает (это проверяет `ImportTest.test_no_heavy_imports`);
- `redis` загружается в `common.connect_redis`, `kubernetes` — в
  `launcher.make_k8s`, `flask` — в `launcher.create_app`;
- типы выражены через `Protocol` (`RedisLike`, `PubSubLike`, `K8sClient`) и
  `Any`, а не через импорты под `TYPE_CHECKING`;
- в `pyproject.toml` для mypy задано `ignore_missing_imports = true`.

Не добавляйте импорты этих пакетов на уровень модуля: тесты на хосте перестанут
запускаться.

---

## 4. Протокол Redis-шины

Redis 7 без сохранения на диск (`--save "" --appendonly no`) работает в
Deployment `redis-bus`. Клиенты подключаются к `REDIS_HOST:REDIS_PORT`
(`redis-bus:6379`) с `decode_responses=True`.

### 4.1. Ключи

| Ключ | Тип | Кто пишет | Содержимое | Время жизни |
|------|-----|-----------|------------|-------------|
| `rt:bus:ready` | string | bus-initializer | `"1"` | до следующей очистки `rt:*` |
| `rt:workers` | set | воркер (`SADD` при регистрации и на каждом heartbeat, `SREM` при остановке) | имена `rt-worker-NNN` | — |
| `rt:worker:<name>` | hash | воркер (`HSET` при регистрации и heartbeat) | `pod`, `node`, `started` (ISO 8601 UTC, время старта процесса) | не удаляется при остановке; очищается bus-initializer'ом |
| `rt:hb:<name>` | string | воркер, каждые 5 с | unix-время (`str(time.time())`) | `EX 15`; удаляется при остановке |

Читатели: лаунчер перечисляет `rt:hb:*` (`SCAN`) для `workers_alive` в
`/api/status`; `scripts/demo.sh` и чек-лист используют `SCARD rt:workers`.
`rt:bus:ready` и `rt:worker:<name>` в коде никто не читает: это информационные
ключи для `redis-cli`.

Bus-initializer при каждом bootstrap удаляет **все** ключи `rt:*`. Работающие
воркеры восстанавливают свои ключи на следующем heartbeat и снова публикуют
`started`, потому что `SADD` вернёт 1.

### 4.2. Каналы

#### `rt:events` — события (публикуют bus-initializer и воркеры, слушает лаунчер)

Формат (`common.event_message`): JSON-объект, `ensure_ascii=False`.

```json
{"type": "<тип>", "worker": "rt-worker-001", "pod": "rt-worker-001-7c9…", "node": "astra-worker1", "ts": 1797665410.123}
```

- `type` — обязательное поле;
- `ts` — unix-время (float), подставляется при публикации;
- поля со значением `None` не включаются.

| `type` | Кто | Поля кроме `type`, `ts` | Когда |
|--------|-----|--------------------------|-------|
| `bus-ready` | bus-initializer | `pod`, `node` | после очистки шины |
| `started` | воркер | `worker`, `pod`, `node` | первая регистрация или повторная после очистки шины |
| `stopping` | воркер | `worker`, `pod`, `node` | SIGTERM/SIGINT |
| `pong` | воркер | `worker`, `pod`, `node` | ответ на команду `ping` |
| `touched` | воркер | `worker`, `pod`, `node` | файл `.touch` записан |

Лаунчер (`EventBuffer.add`) хранит 50 последних событий. Сообщение, которое
не является JSON-объектом, сохраняется как `{"type": "raw", "data": "<текст>",
"ts": …}`. Под `_lock` каждому событию ставится поле `seq` — монотонный номер
приёма в этом процессе лаунчера (1, 2, …; поле `seq` из сообщения
заменяется). Нумерация не сбрасывается при вытеснении старых событий из
кольца, но начинается заново при перезапуске лаунчера. У буфера есть
`epoch` — `uuid4().hex`, созданный один раз на буфер (то есть на процесс
лаунчера); в `/api/status` он отдаётся как `events_epoch`. Клиент
запоминает `events_epoch` и `events_seq` из `/api/status` и затем берёт
только события с большим `seq`; если `events_epoch` сменился, лаунчер
перезапущен, и новыми считаются все события буфера (одного сравнения `seq`
мало: новый лаунчер мог уже набрать столько же событий). Так делает
`scripts/demo.sh`. В отличие от `ts`, `seq` не зависит от часов
узлов. Дашборд `seq` не показывает.

Pub/sub в Redis не хранит сообщения: события, опубликованные, пока лаунчер
не подписан (например, во время его перезапуска), теряются.

#### `rt:commands` — команды (публикует лаунчер, слушают воркеры)

Лаунчер публикует `json.dumps({"cmd": "<cmd>"})`, например `{"cmd": "ping"}`.
Воркер принимает также голую строку `ping` / `touch`, поэтому команду можно
отправить вручную:

```bash
kubectl -n rt-system exec deploy/redis-bus -- redis-cli PUBLISH rt:commands ping
```

| `cmd` | Действие воркера |
|-------|-------------------|
| `ping` | `PUBLISH rt:events {"type":"pong",…}` |
| `touch` | перезаписать `/shared/workers/<name>.touch` строкой лога, затем `PUBLISH rt:events {"type":"touched",…}` |

Неизвестные команды и некорректный JSON воркер записывает в лог и
игнорирует. `POST /api/bus/broadcast` возвращает `receivers` — число
подписчиков `rt:commands`, получивших сообщение (результат `PUBLISH`).

### 4.3. Общая папка `/shared`

| Путь | Кто пишет | Формат |
|------|-----------|--------|
| `events.log` | bus-initializer (`bus initialized`), воркер (`started`, `stopping`) | строки `format_line` |
| `workers/<name>.log` | воркер, каждые 5 с (`heartbeat`) | строки `format_line` |
| `workers/<name>.touch` | воркер по команде `touch` (перезапись) | одна строка `format_line` |

Формат строки: `<ISO 8601 UTC> worker=<name> pod=<pod> node=<node> event=<event>`.

Файлы только дописываются, ротации нет. Каждая строка дописывается под
`fcntl.lockf` (см. `append_line` в [разделе 3.2](#32-commonpy)).

---

## 5. Метки, селекторы и манифесты Kubernetes

Каждый объект демо и шаблон его пода получают метки:

| Метка | Значение |
|-------|----------|
| `app` | имя объекта (`redis-bus`, `bus-initializer`, `rt-worker-001`, `rt-launcher`) |
| `app.kubernetes.io/part-of` | `rt-demo` |
| `rt-demo/role` | `launcher`, `bus`, `bus-init`, `worker` |

PV, PVC, Namespace и NetworkPolicy `redis-bus-ingress` помечены только
`part-of`. Селекторы:

| Где | Селектор | Назначение |
|-----|----------|------------|
| `spec.selector` Deployment и Service | `app=<имя>` | связь объекта со своим подом |
| `manifests.WORKER_SELECTOR` | `app.kubernetes.io/part-of=rt-demo,rt-demo/role=worker` | список воркеров (scale, status) |
| `manifests.TEARDOWN_SELECTOR` (`Launcher.teardown()` и fallback в `scripts/rt_ops/teardown.py`) | `app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher` | всё, кроме лаунчера |
| `launcher.POD_SELECTOR` | `app.kubernetes.io/part-of=rt-demo` | поды на дашборде |
| `deploy.sh`, `demo.sh` | `rt-demo/role=worker` | подсчёт воркеров |

Поды Job получают от Job-контроллера ещё и собственные метки
(`job-name=…`, `controller-uid=…`), но фильтрация в коде на них не опирается.

---

## 6. RBAC

`k8s/20-rbac.yaml`: ServiceAccount `rt-launcher`, Role и RoleBinding в
namespace `rt-system`. Других прав у лаунчера нет: ClusterRole не создаётся,
PV и Namespace лаунчер не трогает.

Role выдаёт ровно те глаголы, которые вызывает код. Все вызовы идут через
`K8sOps._call(verb, kind)` → метод `<verb>_namespaced_<kind>` клиента;
`read_*` соответствует глаголу RBAC `get`, `replace_*` — `update`.

| apiGroup | Ресурс | Глаголы | Методы клиента и где используются |
|----------|--------|---------|-----------------------------------|
| `apps` | deployments | create, get, list, update, delete | `create`/`read`/`replace` — `ensure` (read-modify-replace при 409); `read` — `wait_deployment_ready`; `list` — scale, teardown, status; `delete` — scale, `delete_worker`, teardown |
| `""` | services | create, get, list, update, delete | `create`/`read`/`replace` — `ensure`; `list` — scale, teardown; `delete` — scale, `delete_worker`, teardown |
| `batch` | jobs | create, get, list, delete | `create`, `delete` — bootstrap (Job пересоздаётся, а не заменяется, поэтому `update` не нужен); `read` — `wait_job`, `wait_gone`; `list`, `delete` — teardown |
| `""` | pods | get, list, delete | `read` — `delete_pod` (проверка принадлежности к rt-demo); `list` — status; `delete` — `delete_pod` |

`patch`, `watch` и `pods/log` не используются и не выдаются (раньше Role
включала их «на будущее»; это отличие от первоначального плана сделано
намеренно, по принципу минимальных прав).

Если добавляется работа с новым kind (ConfigMap и т. п.) или новый вызов API
(например, `patch` или `watch`), добавьте правило или глагол в Role и строку в
`launcher._KINDS`. Без этого вызов на кластере вернёт `403 Forbidden`
(в API лаунчера — `502`); unit-тесты с `FakeK8s` этого не заметят.

---

## 7. HTTP API лаунчера

Flask на `0.0.0.0:8080` в поде (встроенный сервер werkzeug,
`app.run(threaded=True)`: для демо достаточно, для production не
предназначен), снаружи — `http://<узел>:10080`. Тела запросов
читаются через `request.get_json(silent=True)`: заголовок
`Content-Type: application/json` обязателен, иначе тело считается пустым `{}`.
Ответы — JSON, кроме `/` (HTML) и `/healthz` (text/plain).

**Заголовок `X-RT-Demo: 1`.** Хук `before_request` (`check_csrf`) вызывает
`csrf_error(request.method, request.headers.get("X-RT-Demo"))`. Для любого
метода, кроме `GET`, `HEAD` и `OPTIONS` (то есть для всех `POST` и `DELETE`
ниже), заголовок должен иметь значение `1` (пробелы по краям допускаются),
иначе ответ `403 {"error": "изменяющий запрос требует заголовок X-RT-Demo: 1
(защита от CSRF)"}` и обработчик не вызывается. Запросы к несуществующему
маршруту или с неразрешённым методом хук пропускает, и они получают `404`/
`405`, а не `403`. Это защита **только от CSRF**: браузер не добавит
собственный заголовок к кросс-сайтовой форме, а `fetch` с ним с чужого сайта
требует CORS-preflight, который лаунчер не разрешает. Это **не
аутентификация**: любой клиент в сети добавит заголовок сам
([deployment.md, раздел 10](deployment.md#10-безопасность)). Дашборд и скрипты
отправляют заголовок сами.

```bash
curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' \
     -d '{"count":10}' http://<LAUNCHER_HOST>:10080/api/workers
curl -X DELETE -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/workers/rt-worker-010
curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/teardown
```

Во всех строках с `POST`/`DELETE` возможен также `403` — нет заголовка
`X-RT-Demo: 1`.

| Метод и путь | Тело запроса | Успешный ответ | Ошибки |
|--------------|--------------|----------------|--------|
| `GET /healthz` | — | `200 ok` | — |
| `GET /` | — | `200` HTML-дашборд | — |
| `GET /api/status` | — | `200` статус (см. ниже) | ошибки k8s/Redis передаются в полях `k8s_error`/`bus`, а не кодом ответа |
| `POST /api/bootstrap` | — | `202 {"started": true}` | `409` — bootstrap уже выполняется |
| `POST /api/workers` | `{"count": N}`, N — int или строка ASCII-цифр, 0..200 (`config.MAX_WORKERS`) | `200 {"count": N, "created": ["rt-worker-011", …], "deleted": ["rt-worker-030", …]}` | `400` — некорректный count, `409` — нужно создать воркеров, а Deployment `redis-bus` нет («шина не развёрнута, выполните POST /api/bootstrap», ничего не изменено; уменьшение, в том числе до `count=0`, без шины разрешено), `502` — ошибка Kubernetes API |
| `DELETE /api/workers/<name>` | — | `200 {"deployment": bool, "service": bool, "name": "<name>"}` | `400` — имя не `rt-worker-NNN`, `404` — нет ни Deployment, ни Service |
| `POST /api/pods/<pod>/delete` | — | `200 {"deleted": "<pod>"}` | `400` — недопустимое имя или под не из rt-demo, `404` — под не найден |
| `POST /api/bus/broadcast` | `{"cmd": "ping"}` или `{"cmd": "touch"}` | `200 {"cmd": "ping", "receivers": N}` | `400` — неизвестная cmd, `503` — шина недоступна (`"шина недоступна: <ошибка>. Если шина не развёрнута, выполните POST /api/bootstrap"`) |
| `POST /api/teardown` | — | `200 {"deleted": {"Deployment": […], "Service": […], "Job": […]}}` после остановки идущего bootstrap; фаза bootstrap становится `torn-down` | `409` — bootstrap не остановился за 60 с («bootstrap ещё выполняется…», ничего не удалено; повторите), `502` |

Формат ошибки: `{"error": "<текст>"}`. Соответствие исключений и кодов задано в
`ERROR_STATUS`:

| Исключение | Код |
|------------|-----|
| `BadRequestError` | 400 |
| `ForbiddenError` (нет `X-RT-Demo: 1`) | 403 |
| `NotFoundError` | 404 |
| `ConflictError` | 409 |
| `CancelledError` | 409 |
| `K8sApiError` | 502, текст `Kubernetes API: <status> <reason>` |
| ошибки маршрутизации werkzeug (`HTTPException`) | их код: `404` (нет маршрута), `405` (метод не разрешён, заголовок `Allow` сохраняется); тело `{"error": "<код> <имя>: <описание>"}` |
| любые другие исключения | `500 {"error": "внутренняя ошибка сервера, подробности в логе"}` (`INTERNAL_ERROR_MESSAGE`; текст исключения клиенту не отдаётся), исключение с трассировкой пишется в лог лаунчера |

Обработчики регистрируются для каждого класса из `ERROR_STATUS`, для
`HTTPException` и для `Exception`, поэтому **все** ошибки API — JSON (раньше
404/405/500 отдавались HTML-страницей Flask).

Ответ `GET /api/status`:

```json
{
  "namespace": "rt-system",
  "total_workers": 30,
  "bootstrap": {"phase": "done", "running": false, "error": null,
                "started_at": "2026-12-19T12:00:00+00:00",
                "finished_at": "2026-12-19T12:00:40+00:00", "runs": 1},
  "pods": [{"name": "…", "node": "astra-worker1", "phase": "Running",
            "restarts": 0, "role": "worker"}],
  "worker_deployments": ["rt-worker-001", "…"],
  "k8s_error": null,
  "bus": "ok",
  "workers_alive": ["rt-worker-001", "…"],
  "events": [{"type": "pong", "worker": "rt-worker-001", "pod": "…", "node": "…", "ts": 1797665410.1,
              "seq": 42}],
  "events_seq": 42,
  "events_epoch": "3f2a…",
  "shared": {"dir": "/shared", "files": [{"path": "workers/rt-worker-001.log", "size": 1234,
             "mtime": 1797665410.0, "dir": false}], "truncated": false, "error": null,
             "available": true, "age": 1.2, "unavailable": null}
}
```

`shared` — снимок кэша `SharedCache` (обновляется фоновым потоком раз в 3 с):
`age` — секунд с последнего успешного чтения (`null`, если чтений ещё не
было); `available` ложно, если успешного чтения не было или оно старше 10 с
(`SHARED_STALE_SEC`); тогда `unavailable` содержит причину (`"список ещё не
получен"` или `"NFS не отвечает: последнее успешное чтение 42 с назад"`), а
`files` — последний известный список. `error` — ошибка чтения: исключение
последней попытки или ошибка, которую `list_shared` записала при последнем
успешном обновлении (иначе `null`).

`bootstrap.phase` принимает значения `idle` (bootstrap ни разу не
запускался), `starting`, `redis`, `bus-init`, `workers`, `done`, `error`,
`cancelled`, `torn-down` (объекты удалены `POST /api/teardown`, шины нет;
`POST /api/workers`, который создал бы воркеров, отвечает `409` до
`POST /api/bootstrap`; уменьшение разрешено). `bus` — `"ok"`
или `"down: <ошибка>"`. `events` упорядочены от новых к старым, у каждого
есть `seq` ([раздел 4](#4-протокол-redis-шины)). `events_seq` — `seq`
последнего принятого события (`0`, если событий не было); берётся из того же
снимка буфера, что и `events`. `events_epoch` — идентификатор буфера событий
(`uuid4` hex); меняется только при перезапуске лаунчера.

---

## 8. Потоки и синхронизация

### 8.1. Лаунчер

| Поток | Создаётся | Работа |
|-------|-----------|--------|
| главный | — | `app.run(threaded=True)` (werkzeug); обработчик SIGTERM бросает `SystemExit(0)`, `finally` выставляет `stop` |
| запросы HTTP | werkzeug, по потоку на запрос | методы `Launcher` |
| `events` (daemon) | `main()` | `run_subscriber`: `rt:events` → `EventBuffer` |
| `bootstrap` (daemon) | `start_bootstrap()` | `Launcher.bootstrap(cancel)` |
| `shared-cache` (daemon) | `main()` → `launcher.shared.start(stop)` | `SharedCache._loop`: `refresh()` (список `/shared`) раз в 3 с до `stop` |

Блокировки `Launcher`:

| Lock | Защищает | Кто берёт |
|------|----------|-----------|
| `_boot_lock` | `_boot` (фаза, running, error, времена, runs), `_boot_cancel`, `_boot_thread` | `start_bootstrap`, `_set_phase`, `_finish`, `bootstrap_status`, `teardown` (только чтобы прочитать `_boot_cancel`) |
| `_scale_lock` | изменение набора воркеров | `scale`, `delete_worker`, `teardown`, фаза `workers` в `bootstrap` |
| `_redis_lock` | ленивое создание общего клиента Redis | `redis()` |
| `EventBuffer._lock` | `deque` событий и счётчик `seq` | `add`, `recent` |
| `SharedCache._lock` | кэш списка `/shared` (список, время успеха, ошибка, поток) | `refresh` (только запись результата, не на время `listdir`), `snapshot`, `start` |

Правила:

- Только один bootstrap одновременно: `start_bootstrap()` под `_boot_lock`
  проверяет `running` и возвращает `False`, в API это даёт `409`.
- У каждого запуска bootstrap свой `threading.Event` для отмены. `teardown()`
  выставляет флаг текущего запуска, ждёт (`join`, до 60 с) завершения потока
  bootstrap и только затем под `_scale_lock` удаляет объекты. Bootstrap
  проверяет отмену между шагами и при каждом опросе в ожиданиях (раз в 2 с).
  Если поток не завершился за таймаут, teardown отвечает `409` и ничего не
  удаляет. Поток не ждёт сам себя (`thread is not current_thread()`).
- Список `/shared` строит только поток `shared-cache`, последовательно: в
  каждый момент идёт не больше одного чтения. Зависший на NFS `listdir`
  блокирует только этот поток (новые не создаются); HTTP-потоки читают
  `snapshot()` под коротким `_lock` и не ждут ФС. `/healthz` кэш не
  использует.
- `scale` не отменяется teardown'ом (ему `cancel` не передаётся), но
  сериализован с ним через `_scale_lock`.
- Блокировки не вкладываются друг в друга с ожиданием
  (`_boot_lock` берётся и отпускается до `_scale_lock`), поэтому взаимных
  блокировок нет.
- Клиент `redis.Redis` потокобезопасен (пул соединений), поэтому один клиент
  используется из всех потоков запросов. Подписчик `events` создаёт собственный
  клиент через `redis_factory()`.

### 8.2. Воркер

| Поток | Работа |
|-------|--------|
| главный | `run()`: heartbeat каждые 5 с через `stop.wait(5)` |
| `commands` (daemon) | `listen_commands(stop)` |
| `tcp` (daemon) | `server.serve_forever()`, на каждое соединение отдельный daemon-поток (`ThreadingTCPServer`), но не больше 16 одновременно (`BoundedSemaphore`; лишние подключения закрываются сразу), каждый живёт не дольше 2 с |
| `signal-<N>` (daemon) | `stop.set()` из обработчика сигнала |

Общее состояние — флаг `stop` (`threading.Event`) и клиент Redis. Явных
блокировок в воркере нет: `Worker.registered` пишет только главный поток.

### 8.3. bus_init

Однопоточный процесс.

---

## 9. Тестирование

### 9.1. Устройство

- Только stdlib `unittest`, без кластера, сети и пакетов
  `redis`/`kubernetes`. Исключение — `tests/test_http.py`: ему нужен flask,
  поэтому на хосте (где flask нет) все его тесты пропускаются
  (`unittest.skipUnless`), а **выполняются они только в образе**
  `rt-demo:1.0` (см. [9.2](#92-запуск)). Тесты `scripts/rt_ops` тоже не
  используют сеть; единственное исключение — loopback-сервер на `127.0.0.1` в
  `tests/test_ops_launcher_api.py`.
- `tests/_path.py` добавляет `<repo>/app` и `<repo>/scripts` в `sys.path`.
  Каждый тестовый модуль начинается с `import _path  # noqa: F401`:
  `unittest discover -s tests` запускает тесты как модули верхнего уровня, и
  пакеты `rt_demo` и `rt_ops` иначе не найдутся.
- `tests/fakes.py`:
  - `FakeRedis` — in-memory замена `redis.Redis(decode_responses=True)`:
    `ping`, `set(ex=)`, `get`, `delete`, `keys`, `scan_iter(match=)`, `sadd`,
    `srem`, `smembers`, `scard`, `hset(mapping=)`, `hgetall`, `publish`,
    `pubsub`, `flushall`. Все публикации записываются в `.published` (список
    пар `(канал, сообщение)`). Флаг `down = True` имитирует недоступную шину:
    любой вызов бросает `FakeConnectionError`.
  - `FakePubSub` — `subscribe`, `get_message(timeout)`, `close`; сообщения
    доставляются через очередь.
  - `FakeK8s(error_cls)` — in-memory замена `K8sOps`: объекты по `(kind,
    name)`, журнал вызовов `.calls`, `create` существующего → `error_cls(409)`,
    `get`/`delete` отсутствующего → `None`/`False`, `list` с селектором вида
    `a=b,c!=d`. `status_hook(kind, name, obj, n)` меняет `status` при n-м `get`
    (имитация готовности Deployment или завершения Job);
    `lingering[(kind, name)] = k` оставляет объект видимым ещё `k` вызовов
    `get` после `delete`. `create_hook(body)` вызывается в начале каждого
    `create` (так тест приостанавливает bootstrap между `ensure()`).
    Как настоящий API, `FakeK8s` назначает `resourceVersion` и `clusterIP`/
    `clusterIPs` Service'а; `replace` с устаревшим `resourceVersion` в body даёт
    `409` (без `resourceVersion` — безусловная замена), Service с изменённым
    `clusterIP` — `422`. `conflict_replace = n` — следующие `n` вызовов
    `replace` отвечают `409` (гонка с контроллером).
    `names(kind)` возвращает имена объектов.
- Время в тестах лаунчера и bus_init подменяется `FakeClock` (внедряемые
  `sleep`/`clock`), поэтому ожидания по 180–300 с проходят мгновенно.
- Логгер `rt_demo` заглушается в `setUpModule` (NullHandler), `assertLogs`
  при этом работает.

| Файл | Что проверяет |
|------|---------------|
| `test_config.py` | значения по умолчанию, разбор env, ошибки, ограничения между полями (`MAX_WORKERS`, `PORT_WORKERS`, диапазон NodePort, `REDIS_PORT`) |
| `test_manifests.py` | метки, Redis, Job, Deployment и Service воркеров |
| `test_common.py` | `append_line`: потоки и процессы пишут в один файл (строки целы, NUL нет), потоки одного процесса не пишут одновременно, занятый замок одного файла не мешает записи в другой, блокировка снимается при ошибке записи, `ENOLCK` → запись без блокировки с одним предупреждением |
| `test_bus_init.py` | `wait_for_bus`, `reset_bus`, `prepare_shared`, `main` |
| `test_worker.py` | `parse_command`, регистрация/heartbeat/перерегистрация, команды, TCP-сервер (реальный сокет на localhost; медленный клиент отключается по дедлайну, предел одновременных подключений), shutdown, `run`, сигналы, `worker_from_env` |
| `test_launcher.py` | отсутствие тяжёлых импортов, `plan_scale`, `ensure`, пачки, scale, удаление, broadcast, bootstrap (включая отмену и ошибки Job), teardown → фаза `torn-down` и `409` у scale без `redis-bus` (только при создании; уменьшение разрешено), status (`events_seq`, `events_epoch`), EventBuffer (монотонный `seq`, в том числе после вытеснения и из нескольких потоков)/подписчик, `K8sOps` с поддельным API, `http_status` |
| `test_dashboard.py` | содержимое и экранирование HTML, заголовок `X-RT-Demo` в `fetch()`, предупреждение о недоступной общей папке |
| `test_http.py` | **только в образе** (нужен flask): `create_app` через `test_client()` — карта маршрутов и методов, JSON-ошибки 400/403/404/405/409/500/502/503, `403` без `X-RT-Demo: 1` на всех изменяющих маршрутах (без побочных эффектов), `202`/`409` у `/api/bootstrap`, `409` у `/api/workers` после teardown (увеличение; уменьшение до 0 — `200`), `events_epoch` в `/api/status`, `/healthz`, HTML `/` |
| `test_ops_core.py` | каркас `rt_ops`: константы, `Console`/`Checks` (формат `say`/`note`/`step`/`check`/`finish`), `poll` на виртуальных часах, `SubprocessRunner`, `UrllibTransport`, разбор подкоманд и коды выхода `cli.run` |
| `test_ops_clusterenv.py` | `rt_ops.clusterenv` по таблице случаев и **паритет** с `scripts/lib/config.sh`: каждый случай прогоняется через bash (`source config.sh`) и через Python, stdout, код выхода и stderr должны совпасть (без bash класс пропускается); проверка владельца файла |
| `test_ops_kubectl.py` | `rt_ops.kubectl` и kubectl-часть `FakeCluster` |
| `test_ops_launcher_api.py` | `UrllibTransport` на loopback-сервере (единственный настоящий сокет в тестах `rt_ops`), `LauncherClient` (заголовок `X-RT-Demo: 1`, нет ответа — код `000`) |
| `test_ops_events.py` | отбор новых событий шины по базе `epoch`/`seq` (раньше — встроенный Python-скрипт в `demo.sh`) |
| `test_ops_status.py` | `ready_problems` (условия готовности preflight), имена живых воркеров, сводка `/api/status` |
| `test_ops_deploy.py` | `deploy`: успешный прогон, `TOTAL_WORKERS` (PyYAML и без него), проверки таймаутов и аргументов, preflight, шаблон PV, apply и rollout, появление и завершение Job, обёртка `deploy.sh` |
| `test_ops_demo.py` | `demo`: все сценарии прежнего bash stub-теста (те же ожидаемые тексты), вывод псевдокоманд, конфиг, обёртка `demo.sh` |
| `test_ops_teardown.py` | `teardown`: логи лаунчера, `POST /api/teardown` с повторами при `409`, ожидание и удаление, конфиг и аргументы, обёртка `teardown.sh` |
| `test_ops_wrappers.py` | smoke-тесты `scripts/rt-ops.py` и обёрток `scripts/{deploy,demo,teardown}.sh` отдельными процессами из `cwd=/`; импорт `rt_ops.constants` под `python3 -E` не тянет redis/kubernetes/flask; в обёртках нет `curl`, `nc` и heredoc |

`test_launcher.py` проверяет также `csrf_error`, `carry_over` и
read-modify-replace в `ensure` (включая повтор при `409` на replace), `SharedCache` (snapshot не трогает ФС, зависший
lister не плодит потоки, устаревание через 10 с) и ожидание bootstrap в
`teardown` (включая `409` по таймауту). `make_k8s` (kubernetes) unit-тестами
не покрыт; он проверяется на кластере (чек-лист из
[deployment.md, раздел 5](deployment.md#5-проверка-после-развертывания)).

### 9.2. Запуск

Из корня репозитория:

```bash
python3 -m unittest discover -s tests                 # все тесты (test_http.py пропускается: нет flask)
python3 -m unittest discover -s tests -p 'test_worker.py' -v
python3 -m unittest discover -s tests -k BootstrapTest   # фильтр по имени (с учётом регистра)
```

Внутри образа (Python и библиотеки той же версии, что на кластере, включая
flask). **HTTP-тесты `tests/test_http.py` выполняются только здесь**; на хосте
в выводе они видны как `skipped`. Тесты в образ не копируются, поэтому
монтируется весь репозиторий:

```bash
docker run --rm -v "$PWD:/src:ro" -w /src rt-demo:1.0 \
    python3 -m unittest discover -s tests
```

Ожидаемый результат: `OK` без `skipped`. Монтируйте именно корень репозитория, а не только `tests/`: `_path.py` берёт
`app/` рядом с `tests/`. Если смонтировать один каталог `tests/`, тесты
импортируют `rt_demo` из `/app` образа, то есть из версии кода на момент сборки
образа.

Скрипты `scripts/deploy.sh`, `scripts/demo.sh` и `scripts/teardown.sh`
проверяются без кластера тестами `tests/test_ops_*.py`; они входят в общий
прогон `python3 -m unittest discover -s tests`:

```bash
python3 -m unittest discover -s tests -p 'test_ops_*.py'      # только тесты rt_ops
python3 -m unittest discover -s tests -p 'test_ops_demo.py' -v
```

Сценарии подкоманд идут в том же процессе через `cli.run([...], runtime)`.
Внешний мир заменяет `tests/ops_fakes.py`: `FakeCluster` — одновременно
лаунчер (`Transport` для `http://HOST:10080`) и `kubectl` (`CommandRunner`) с
общим состоянием, `FakeTcp` — NodePort воркеров; время — виртуальные часы,
поэтому ожидания проходят мгновенно. Конфиг — фиктивный `cluster.env` во
временном каталоге (`RT_CONFIG`) или явный env, настоящий `cluster.env` и
окружение разработчика не используются. `test_ops_demo.py` переносит все
сценарии прежнего bash stub-теста (удалён вместе с каталогом `tests/scripts/`):
всё готово; шина down / фаза `torn-down` (preflight с bootstrap при
`DEMO_AUTO=1`, отказ «N», таймаут готовности); broadcast → `503`; в буфере
только старые события; перезапуск лаунчера (`events_epoch` сменился); сбой
`/api/status` при снятии базового `seq`; сразу после `deploy.sh` живых меньше
`total_workers`; медленные поды; 19 живых из 20; `started` только от удалённого
пода; лишний и не ответившие воркеры; шина пропала после preflight; сбой
`kubectl logs` в teardown; запуск без конфига (код 1 и подсказка
`cp cluster.env.example cluster.env`).

### 9.3. Конфигурация стенда в скриптах: `scripts/lib/config.sh`

Имена узлов и IP есть только в `cluster.env` (образец — `cluster.env.example`); в
`scripts/` и `k8s/` литералов адресов стенда нет. Каждый скрипт, которому нужны
адреса, подключает библиотеку и вызывает три функции:

```bash
source "$(dirname "${BASH_SOURCE[0]}")/lib/config.sh"
rt_load_config
rt_require LAUNCHER_HOST NODE_IP   # ключи, нужные этому скрипту
rt_validate LAUNCHER_HOST NODE_IP  # формат тех же ключей
```

- `rt_load_config` — читает файл `${RT_CONFIG:-<repo>/cluster.env}` (если он есть)
  **без исполнения**: построчный разбор `KEY=value`, только ключи из белого списка
  (`_RT_KEYS`, `_RT_DERIVED`), значения буквальные (кавычки `"..."`/`'...'` снимаются,
  `$VAR`/`$(...)` не раскрываются), любая другая строка — `exit 1` с `файл:строка`.
  Перед разбором проверяются права: файл не должен быть доступен на запись группе и
  остальным, владелец — текущий пользователь, root или `$SUDO_UID`. Ключ, заданный
  непустым в окружении, из файла не присваивается: env > файл, пустая переменная
  окружения файл не переопределяет. Поскольку присваиваются только ключи из списка,
  переменные скрипта (`TOTAL_WORKERS`, `NS`, `PATH` и т. п.) файлом не меняются. Затем вычисляет незаданные производные: `NFS_SERVER` и
  `LAUNCHER_HOST` ← `CONTROL_IP`, `NODE_IP` ← `WORKER1_IP`, `NODES` ←
  `"WORKER1_HOST WORKER2_HOST"`. `<repo>` — от `BASH_SOURCE` библиотеки
  (`scripts/lib/../..`, без влияния `CDPATH`), а не от текущего каталога. Разбор без
  `source` важен потому, что `setup-nfs.sh` и `load-image.sh` работают от root.
- `rt_require VAR...` — для каждой пустой переменной печатает
  `ОШИБКА: не задано VAR (в <файл> нет VAR | файл <файл> не найден); скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)`
  и завершает скрипт с `exit 1`.
- `rt_validate [VAR...]` — проверяет формат непустых значений перечисленных
  переменных (скрипт передаёт те, что использует; без аргументов — все ключи; имя
  вне таблицы `_RT_TYPE` — `exit 1`): хосты и IP (`CONTROL_*`, `WORKER*_HOST/IP`,
  `NFS_SERVER`, `LAUNCHER_HOST`, `NODE_IP` и каждый узел из `NODES`) —
  `^[A-Za-z0-9.:-]+$`, `NFS_PATH`/`EXPORT_DIR` — абсолютный путь из `[A-Za-z0-9._/-]`,
  не `/` и без компонентов `.`/`..` (в `setup-nfs.sh` путь уходит в `mkdir -p` и
  `chmod 0777` от root), `NFS_NET`/`EXPORT_NET` — `^[0-9./]+$`, `SSH_USER` —
  `^[a-z_][a-z0-9_-]*$`; ошибка — `exit 1`. Это же
  гарантирует, что подстановка `NFS_SERVER`/`NFS_PATH` в YAML-шаблон PV в
  `deploy.sh` не ломает его разметку.
- `rt_is_local_node NODE` — истина, если `NODE` — текущая машина (`hostname -s`,
  `hostname`, `CONTROL_HOST` или `CONTROL_IP`); используют `setup-nfs.sh` и
  `load-image.sh`, чтобы обработать локальный узел без ssh.

Внутренние имена библиотеки — с префиксом `_rt_`/`_RT_`, переменные подключающего
скрипта (в том числе `ROOT`) не затрагиваются; библиотека работает под
`set -euo pipefail`.

Особенности скриптов:

- `deploy.sh` подставляет `NFS_SERVER`/`NFS_PATH` вместо плейсхолдеров
  `__NFS_SERVER__`/`__NFS_PATH__` в `k8s/10-shared-storage.yaml` (результат
  подаётся на stdin `kubectl apply -f -`, файл не меняется). Применять этот файл или весь `k8s/`
  через `kubectl apply` напрямую нельзя.
- `setup-nfs.sh` берёт `EXPORT_DIR`/`EXPORT_NET` из окружения, иначе из `NFS_PATH`/
  `NFS_NET`; `setup-nfs.sh` и `load-image.sh` берут `SSH_USER` из конфига, иначе
  `$SUDO_USER`.
- Под обычным `sudo` `RT_CONFIG` пользователя не передаётся и читается
  `<repo>/cluster.env`; другой файл — `sudo RT_CONFIG=/путь/cluster.env …` или
  `sudo -E`.
- `deploy.sh --help`, `demo.sh --help` и `teardown.sh --help` работают без
  `cluster.env`.

Для `deploy.sh`, `demo.sh` и `teardown.sh` та же логика продублирована на Python
в `scripts/rt_ops/clusterenv.py` (`config_path`, `load`, `require`, `validate`;
тексты ошибок дословно совпадают). `config.sh` остаётся для root-скриптов
`setup-nfs.sh` и `load-image.sh`. **Менять оба файла вместе:** расхождение ловит
тест паритета `tests/test_ops_clusterenv.py` (класс `ConfigShParity` прогоняет
таблицу случаев через `source scripts/lib/config.sh` и через Python и сравнивает
stdout, код выхода и stderr). Таблица покрывает то же, что прежний bash-тест библиотеки
(удалён): чтение файла, приоритет env над файлом
(в том числе пустая переменная окружения), производные значения, разбор без
исполнения (`$(...)` не выполняется, строки-команды, неизвестные ключи, `export`,
незакрытые кавычки — ошибка), проверка прав файла, сообщения `rt_require` (нет
файла / нет ключа), форматы `rt_validate` (только переданные ключи, `SSH_USER`,
`NFS_NET`, пути `/` и `..`). Проверки владельца файла (`OwnerCheck`) выполняются
только для Python: в bash их не воспроизвести без root.

### 9.4. Пакет `scripts/rt_ops` (deploy, demo, teardown)

`scripts/deploy.sh`, `scripts/demo.sh` и `scripts/teardown.sh` — тонкие обёртки:
проверяют, что `python3` есть в `PATH`, и выполняют
`exec python3 -E scripts/rt-ops.py <команда> "$@"` (`-E` — переменные `PYTHON*`
окружения не влияют). Нужен Python 3.11 или новее, только stdlib; PyYAML
необязателен (импортируется через `importlib`, без него `TOTAL_WORKERS` = 30 с
предупреждением). `curl`, `nc` и heredoc-Python больше не используются.
`rt-ops.py` без подкоманды или с неизвестной — код 2.

| Модуль | Назначение |
|--------|------------|
| `cli.py` | выбор подкоманды, коды выхода: код обработчика; `OpsError` — его код и `ОШИБКА: …` в stderr; Ctrl+C — 130 |
| `handler.py` | `run_guarded`, `help_only` — разбор аргументов (`-h`/`--help`, неизвестный аргумент — `UsageError`, код 2) |
| `runtime.py` | `Runtime`: env, `repo_root`, часы (`Clock`), запуск команд (`CommandRunner`, реализация `SubprocessRunner`), HTTP (`Transport`, реализация `UrllibTransport`), TCP (`TcpConnector`, реализация `SocketTcp`); в тестах подменяются фейками |
| `console.py` | вывод: `Console` (`$ …`, шаги, примечания, предупреждения, вопросы) и `Checks` (`✓`/`✗`, итог) |
| `errors.py` | `OpsError`, `UsageError`, `CommandFailedError` |
| `settings.py` | `env_int`, `env_seconds`: целые неотрицательные значения из env |
| `waiting.py` | `poll` — ожидание условия с таймаутом |
| `clusterenv.py` | `cluster.env`, дубль `scripts/lib/config.sh` (см. 9.3) |
| `kubectl.py` | обёртка `kubectl` |
| `launcher_api.py` | `LauncherClient`: запросы к API лаунчера (`X-RT-Demo: 1`), нет ответа — код `000` |
| `events.py` | новые события шины относительно базы `Baseline` (`epoch`, `seq`) |
| `status.py` | `ready_problems` (условия готовности), сводка `/api/status` |
| `constants.py` | `NS`, порт лаунчера, `MAX_WORKERS`, селекторы |
| `deploy.py`, `demo.py`, `teardown.py` | подкоманды |

Имена команд, аргументы, переменные окружения, порядок шагов, тексты сообщений
и коды выхода сохранены. Отличия от прежних bash-версий:

- `-h`/`--help` — справка и код 0. Неизвестный аргумент — код 2 и
  `ОШИБКА: неизвестный аргумент: X (допустимо: -h, --help)` (`deploy`, `demo`)
  или `ОШИБКА: неизвестный аргумент: X (допустимо: --all)` (`teardown`). Раньше
  лишние аргументы молча игнорировали `deploy` и `demo`; `teardown` и в
  bash-версии завершался с кодом 2.
- Таймауты и число попыток (`JOB_APPEAR_TIMEOUT`, `JOB_TIMEOUT`,
  `WORKERS_TIMEOUT`, `BOOTSTRAP_GRACE`, `READY_TIMEOUT`, `ALIVE_WAIT`,
  `EVENT_WAIT`, `REPLY_WAIT`, `WAIT_TIMEOUT`, `TEARDOWN_RETRIES`) — целые
  неотрицательные числа, пустое значение — по умолчанию. Проверка идёт до
  обращения к кластеру: `ОШИБКА: JOB_TIMEOUT должно быть целым числом секунд,
  получено '2*60'` или `ОШИБКА: TEARDOWN_RETRIES должно быть целым числом,
  получено '…'` (код 1). Bash-арифметика вида `2*60` больше не принимается.
- В строках `$ …` у `demo.sh` вместо имён внутренних bash-функций и вызова
  `nc` печатаются описания: `$ GET /api/status (сводка)`,
  `$ события шины после seq N: <типы> <воркер>`,
  `$ tcp IP:P (аналог: echo | nc -w 3 IP P)` (см.
  [deployment.md, 5.1](deployment.md#51-scriptsdemosh)).
- Шаг 9 `demo.sh` вызывает teardown в том же процессе; код проверки — как у
  `scripts/teardown.sh`.

Bash-протоколы заменены типами: строки и код готовности — `status.ready_problems`, строка
`"epoch:seq"` с сентинелом `-` — `events.Baseline` или `None`, разбор
`curl -w '%{http_code}'` — `HttpResult`, конвейеры `jsonpath | awk` — методы
`Kubectl`, команда, обрывавшая скрипт по `set -e`, — `CommandFailedError` с её
кодом.

---

## 10. Качество кода

Настройки находятся в `pyproject.toml`. Ослаблять их нельзя.

| Инструмент | Команда (из корня репозитория) | Ожидаемый вывод |
|------------|--------------------------------|-----------------|
| ruff (линтер) | `~/.local/bin/ruff check app tests scripts` | `All checks passed!` |
| ruff (формат) | `~/.local/bin/ruff format --check app tests scripts` | `N files already formatted` |
| mypy (код) | `python3 -m mypy -p rt_demo && python3 -m mypy -p rt_ops` | `Success: no issues found` (дважды) |
| mypy (тесты и точка входа) | `python3 -m mypy tests scripts/rt-ops.py` | `Success: no issues found` |
| тесты (хост) | `python3 -m unittest discover -s tests` | `OK (skipped=N)` — пропущены только HTTP-тесты |
| тесты (образ) | `docker run --rm -v "$PWD:/src:ro" -w /src rt-demo:1.0 python3 -m unittest discover -s tests` | `OK`, без пропусков |

Автоисправление: `~/.local/bin/ruff check --fix app tests scripts` и
`~/.local/bin/ruff format app tests scripts`.

Настройки:

- ruff: `target-version = "py311"`, `line-length = 79`, правила `E`, `W`
  (pycodestyle / PEP 8), `F` (pyflakes), `I` (порядок импортов,
  `known-first-party = ["rt_demo", "rt_ops"]`; `src = ["app", "tests", "scripts"]`), `N` (pep8-naming), `D` (pydocstyle,
  `convention = "pep257"`), `ANN` (аннотации; `ANN401` отключено — `Any`
  допустим для манифестов и JSON), `UP`, `B`. Каталог `legacy/` исключён.
- mypy: `strict = true`, `python_version = "3.11"`, `mypy_path = "app:tests:scripts"`,
  `ignore_missing_imports = true` (redis/kubernetes/flask на хосте нет). Для
  тестовых модулей (`test_*`, `fakes`, `_path`) отключены
  `disallow_any_generics` и `warn_return_any`.

Соглашения:

- PEP 8, строки не длиннее 79 символов. Длинные строки переносятся неявной
  конкатенацией в скобках, без `\`.
- У каждого модуля есть docstring на русском: назначение и перечень содержимого.
- У каждой функции, метода и класса, включая приватные, есть docstring на
  русском в стиле pep257: однострочное резюме с точкой в конце, пустая строка,
  подробности (аргументы и результат прозой или в разделах
  «Аргументы:/Возвращает:»).
- Комментарии пишутся на русском и объясняют неочевидное («почему», а не «что»).
- Полные аннотации типов в синтаксисе PEP 604/585: `X | None`, `list[str]`,
  `collections.abc.Callable`. Внедряемые зависимости описываются через
  `typing.Protocol` (`RedisLike`, `K8sClient`). Для JSON и манифестов
  используются `dict[str, Any]` (`JsonDict`, `Manifest`).
- Исключения называются с суффиксом `Error` (N818).
- `# noqa` и `# type: ignore` ставятся только там, где без них не обойтись, и
  с коротким комментарием на русском (например, `import _path  # noqa: F401`).
  Отключать проверки для целых файлов или в `pyproject.toml` нельзя.
- Широкие `except Exception` допустимы только на границах с шиной и API
  (переподключение, статус) и сопровождаются комментарием.
- Сторонние пакеты импортируются только лениво ([3.8](#38-ленивые-импорты)).

---

## 11. Как расширять

### 11.1. Новая команда шины (например, `report`)

1. `worker.py`: добавьте имя в `KNOWN_COMMANDS` и ветку в
   `Worker.handle_command`. Действие должно быть идемпотентным и не бросать
   исключений наружу: внутри уже есть `try/except`. Результат публикуйте
   событием через `self._event("<тип>")`.
2. `launcher.py`: добавьте имя в `BROADCAST_COMMANDS`, иначе
   `POST /api/bus/broadcast` ответит `400`.
3. `dashboard.py`: при необходимости добавьте кнопку
   `<button onclick="broadcast('report')">…</button>` в `render`. Новый тип
   события добавьте в словарь `EVENT_TYPES` (так же новые фазы и роли — в
   `BOOT_PHASES`, `POD_PHASES`, `ROLES`), иначе дашборд покажет его
   по-английски.
4. Тесты: `test_worker.ParseCommandTest` и `CommandTest` (проверьте
   `FakeRedis.published`), `test_launcher.SingleOpsTest.test_broadcast`.
5. Опишите команду и новый тип события в [разделе 4](#4-протокол-redis-шины).
6. Пересоберите и загрузите образ, перезапустите воркеров
   ([deployment.md, 6.2](deployment.md#62-порядок-обновления)).

### 11.2. Новый endpoint HTTP API

1. Логику оформите методом `Launcher`, без Flask, чтобы её можно было
   тестировать с `FakeK8s`/`FakeRedis`. Ошибки бросайте через
   `BadRequestError`, `NotFoundError` или `ConflictError`: коды ответа
   назначатся автоматически по `ERROR_STATUS`. Если метод меняет набор
   воркеров, берите `_scale_lock`.
2. В `create_app` добавьте маршрут:

   ```python
   @_typed_route(app.post("/api/something"))
   def api_something() -> Any:
       """Краткое описание на русском."""
       return jsonify(launcher.something(body().get("arg")))
   ```

   `_typed_route` нужен для mypy strict: без него декоратор Flask имеет тип
   `Any`.
3. Новый класс ошибки добавьте в `ERROR_STATUS`: обработчики регистрируются по
   этому словарю.
4. Если нужны новые права Kubernetes, обновите `k8s/20-rbac.yaml`
   ([раздел 6](#6-rbac)).
5. Тесты в `test_launcher.py` пишите для метода `Launcher` и для
   `http_status`, если появилось новое исключение.
6. Обновите таблицу API в [разделе 7](#7-http-api-лаунчера) и краткую
   таблицу в `README.md`.

### 11.3. Новая роль (новый тип пода)

Пример: роль `collector`, которая читает `rt:events` и пишет сводку в `/shared`.

1. `app/rt_demo/collector.py`: модуль с docstring, `main() -> int`, логирование
   через `common.setup_logging("rt_demo.collector")`, конфигурация через
   `Config.from_env()`, клиент через `common.connect_redis(cfg)`. Обработайте
   SIGTERM: процесс работает как PID 1 (см. `bus_init._on_sigterm` и
   `worker.main`). Внедряйте `redis_factory`, `sleep`, `clock` параметрами для
   тестов. Сторонние пакеты импортируйте только лениво.
2. `manifests.py`: константы `ROLE_COLLECTOR = "collector"`, имя объекта и
   функция `collector_deployment(cfg)` на основе `_deployment(…)`; добавьте
   `_bus_env(cfg)`, `_downward_env()`, `_shared_volume`/`_shared_mount`, если
   они нужны; `imagePullPolicy: Never`; команда
   `["python3", "-m", "rt_demo.collector"]`.
3. `launcher.py`: вызовите `self.ensure(m.collector_deployment(self.cfg))` в
   `bootstrap()` на нужной фазе (с `_set_phase` и `_check_cancel`). Teardown
   удалит объект автоматически: на нём метка `part-of=rt-demo`, а роль не
   `launcher`.
4. Если нужен новый kind (например, StatefulSet или ConfigMap), добавьте его в
   `launcher._KINDS`, в Role (`k8s/20-rbac.yaml`, только нужные глаголы), в цикл kind'ов в
   `Launcher.teardown()` (`app/rt_demo/launcher.py`) и в fallback-удаление по
   меткам в `scripts/rt_ops/teardown.py` (`_Teardown`, `kubectl delete
   deploy,svc,job,…`).
5. Тесты: `tests/test_collector.py` (с `import _path`), проверки манифеста в
   `test_manifests.py`, шаг bootstrap в `test_launcher.BootstrapTest`.
6. Новые env-параметры добавьте в `Config` и `from_env`, в таблицы в
   `README.md` и `deployment.md` и при необходимости в `k8s/30-launcher.yaml`.
7. Проверьте `ruff`, `mypy` и тесты ([раздел 10](#10-качество-кода)), соберите
   образ и выполните `load-image.sh` и rollout.

### 11.4. Новый параметр конфигурации

1. Поле в `Config` с значением по умолчанию и разбор в `from_env` через
   `_get_str`/`_get_int`/`_get_float`.
2. Если параметр нужен Job или воркерам, передайте его через env в
   `manifests.py` (например, в `_bus_env`).
3. Ограничения между полями — в `Config.__post_init__` (`ValueError` с именем
   переменной).
4. Тест в `test_config.py`; описание в таблицах `README.md` и
   `docs/deployment.md`.

---

## 12. Известные ограничения

- **`python3-kubernetes` 22.6 и сервер v1.37.** Клиент из репозитория Astra
  намного старше сервера, и его модели не десериализуют часть объектов сервера
  (новые поля и enum'ы). Поэтому `K8sOps` вызывает все методы API с
  `_preload_content=False` и сам разбирает JSON-ответ в обычные `dict`.
  Объекты для `create`/`replace` передаются как `dict`, а не как модели
  клиента.
- **Replace Service.** При `409` Service заменяется целиком (PUT), а не
  patch'ем: иначе strategic-merge сохранял бы порты, которых уже нет в
  манифесте. Поля, назначенные сервером (`clusterIP`, `clusterIPs`,
  `ipFamilies`, `ipFamilyPolicy`) переносятся из текущего объекта
  (`carry_over`); `resourceVersion` не передаётся (безусловная замена: с ним
  любое обновление status контроллером между GET и PUT давало бы `409`); поля,
  которые сервер заполняет по умолчанию (например, `sessionAffinity`), он
  заполнит снова.
- **Нет авторизации и TLS в API.** Любой, кто видит NodePort 10080 (или
  `port-forward --address 0.0.0.0`), может удалять поды и выполнять teardown.
  Заголовок `X-RT-Demo: 1` защищает только от CSRF, не от прямых запросов.
  Используйте только в изолированной демо-сети.
- **Flask dev server** (`app.run(threaded=True)`, встроенный сервер werkzeug).
  Он не предназначен для production, но для одного лаунчера в демо его
  достаточно. В логе пода при старте появляется предупреждение werkzeug о
  development server.
- **NetworkPolicy не применяется.** `k8s/40-networkpolicy.yaml` ограничивает
  доступ к Redis только подами демо, но CNI кластера — flannel, которая
  NetworkPolicy игнорирует ([deployment.md, 2.2](deployment.md#22-networkpolicy-для-redis-шины)).
- **Один лаунчер.** Deployment с `replicas: 1` и `strategy: Recreate`. Состояние
  bootstrap и буфер событий хранятся в памяти и теряются при перезапуске.
  Bootstrap идемпотентен, поэтому повторный запуск безопасен.
- **Bootstrap не удаляет лишних воркеров** и не перезапускает существующие
  поды при неизменном манифесте ([deployment.md, 6.1](deployment.md#61-как-ведёт-себя-лаунчер-при-повторном-bootstrap)).
- **Шина без гарантий доставки.** Redis pub/sub без хранения; Redis без
  сохранения на диск, и при его перезапуске данные шины пропадают (воркеры
  восстанавливают регистрацию сами).
- **Bootstrap очищает шину при каждом перезапуске лаунчера.** Так задумано
  (поведение из плана): каждый bootstrap, в том числе автоматический при
  старте нового пода лаунчера, пересоздаёт Job `bus-initializer`, а тот
  удаляет все ключи `rt:*`. Последствия: до следующего heartbeat (≤ 5 с)
  `workers_alive` и `SCARD rt:workers` показывают меньше воркеров; затем
  каждый работающий воркер заново регистрируется (`SADD` вернул 1) и
  публикует лишнее событие `started`, хотя его под не перезапускался.
- **Общая папка растёт без ограничений**: логи только дописываются.
  `list_shared` показывает не больше 200 записей на каталог.
- **Лимит масштабирования** — `config.MAX_WORKERS = 200` (константа в коде,
  ограничивает и `TOTAL_WORKERS`, и `count` в API). Реальный предел задают
  память узлов.
- **NodePort равен номеру порта воркера** (`BASE_PORT + i`), поэтому
  `BASE_PORT + 1 … BASE_PORT + PORT_WORKERS` должны попадать в диапазон
  NodePort кластера. Лаунчер проверяет это при старте по `NODE_PORT_MIN`/
  `NODE_PORT_MAX` (по умолчанию 10000/20000); сам диапазон кластера он не
  читает, поэтому переменные нужно согласовать с `--service-node-port-range`.
- **`imagePullPolicy: Never`**: образ нужно вручную загрузить на каждый узел,
  включая узлы, добавленные позже.
