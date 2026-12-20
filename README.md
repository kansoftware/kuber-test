# rt-demo — демо-приложение Kubernetes (Astra Linux 1.8)

Демонстрация на кластере kubeadm из трёх узлов: 1 control-plane + 2 worker. Имена и
адреса узлов задаются в `cluster.env` (см. [Конфигурация стенда](#конфигурация-стенда));
на примерном стенде (значения `cluster.env.example`) это `astra-58550` (192.168.122.60,
API `https://192.168.122.60:6443`), `astra-worker1` и `astra-worker2`:

1. создание и удаление подов, самовосстановление через Deployment;
2. общая папка для подов на разных узлах (NFS, ReadWriteMany);
3. подключение подов к общей шине данных Redis;
4. основной сервис (лаунчер), который запускает всё остальное.

Все компоненты собраны в один образ `rt-demo:1.0` на базе `astralinux:1.8`. Пакеты
ставятся только из репозиториев Astra через apt, pip не используется. Роль контейнера
задаёт его команда.

## Документация

| Документ | Содержание |
|----------|------------|
| [docs/deployment.md](docs/deployment.md) | **Руководство по развертыванию**: требования к кластеру и узлам, сеть и порты, подготовка (образ, NFS, загрузка образа), развертывание, проверка, обновление образа, параметры, удаление, диагностика |
| [docs/developer.md](docs/developer.md) | **Документация программиста**: архитектура, модули `app/rt_demo`, протокол Redis-шины, метки и RBAC, HTTP API, потоки и блокировки, тесты, ruff и mypy, как добавить команду, endpoint или роль, известные ограничения |

## Архитектура

Вручную (через `scripts/deploy.sh`) применяются только манифесты из `k8s/`: namespace,
PV/PVC, RBAC и Deployment+Service лаунчера. Всё остальное лаунчер создаёт сам через
Kubernetes API (in-cluster config, ServiceAccount `rt-launcher`).

```mermaid
flowchart TB
    user([Браузер / curl / scripts/demo.sh]) -- "NodePort 10080" --> L

    subgraph ns["namespace rt-system"]
        L["Deployment rt-launcher<br/>Flask :8080, дашборд и API"]
        R["Deployment + Service redis-bus<br/>:6379"]
        J["Job bus-initializer"]
        W["30 × Deployment rt-worker-NNN<br/>(001–003: Service NodePort 10001–10003)"]
        PVC[("PVC rt-shared<br/>/shared")]
    end
    PV[("PV rt-shared-pv<br/>NFS NFS_SERVER:NFS_PATH")]

    L -- "1. создаёт, ждёт готовности" --> R
    L -- "2. создаёт, ждёт Complete" --> J
    L -- "3. создаёт пачками по 5" --> W
    J -- "очистка rt:*, rt:bus:ready" --> R
    W -- "pub/sub rt:events / rt:commands,<br/>heartbeat rt:hb:*" --> R
    L -- "подписка rt:events,<br/>publish rt:commands" --> R
    L & J & W --- PVC --- PV
```

Порядок запуска (bootstrap лаунчера):

1. Deployment и Service `redis-bus` (`redis-server` без сохранения на диск), ожидание готовности.
2. Job `bus-initializer`: ждёт ответа Redis, удаляет ключи `rt:*`, ставит `rt:bus:ready`,
   публикует событие `bus-ready`, создаёт `/shared/workers/` и `/shared/events.log`.
3. Воркеры `rt-worker-001` … `rt-worker-030` пачками по 5 с паузой 0,5 с. Каждый воркер:
   - регистрируется на шине (`rt:workers`, `rt:worker:<name>`) и публикует `started`;
   - каждые 5 с обновляет heartbeat `rt:hb:<name>` и пишет строку в `/shared/workers/<name>.log`;
   - по команде `ping` отвечает событием `pong`, по команде `touch` создаёт `/shared/workers/<name>.touch`;
   - при SIGTERM публикует `stopping`, поэтому удаление пода видно на шине;
   - первые три слушают TCP 10001–10003 (NodePort с тем же номером) и отвечают строкой
     `RT-SYSTEM-OK: Hello from <name> pod=<pod> node=<node> bus=<ok|down> shared_files=<N>`.

Все объекты помечены метками `app.kubernetes.io/part-of=rt-demo` и
`rt-demo/role=launcher|bus|bus-init|worker`. Очистка выполняется по этим меткам.
Подробнее: [docs/developer.md](docs/developer.md).

## Структура репозитория

| Путь | Назначение |
|------|------------|
| `app/rt_demo/` | код: `launcher.py`, `worker.py`, `bus_init.py`, `manifests.py`, `config.py`, `dashboard.py`, `common.py` |
| `tests/` | unit-тесты (stdlib `unittest`, без кластера и без redis/kubernetes; HTTP-тестам `test_http.py` нужен flask, они выполняются в образе); `fakes.py` — FakeRedis и FakeK8s; `test_ops_*.py` и `ops_fakes.py` — тесты `scripts/rt_ops` (deploy/demo/teardown) с фейковыми кластером, TCP и часами |
| `docs/deployment.md` | руководство по развертыванию |
| `docs/developer.md` | документация программиста |
| `Dockerfile` | образ `rt-demo:1.0` (FROM `astralinux:1.8`) |
| `pyproject.toml` | настройки ruff (PEP 8, 79 символов, docstring, аннотации) и mypy (strict) |
| `k8s/00-namespace.yaml` | namespace `rt-system` |
| `k8s/10-shared-storage.yaml` | PV `rt-shared-pv` (NFS) и PVC `rt-shared` |
| `k8s/20-rbac.yaml` | ServiceAccount, Role и RoleBinding `rt-launcher` |
| `k8s/30-launcher.yaml` | Deployment `rt-launcher` и Service NodePort 10080 |
| `k8s/40-networkpolicy.yaml` | NetworkPolicy: к Redis-шине (6379) только поды демо (flannel её не применяет, см. [docs/deployment.md, 2.2](docs/deployment.md#22-networkpolicy-для-redis-шины)) |
| `scripts/build-image.sh` | сборка образа (обычный пользователь, docker) |
| `cluster.env.example` | образец `cluster.env`: имена и IP узлов стенда, пользователь ssh, параметры NFS (сам `cluster.env` в git не хранится) |
| `scripts/lib/config.sh` | загрузка `cluster.env` для root-скриптов `setup-nfs.sh` и `load-image.sh` (библиотека, подключается через `source`; сам `cluster.env` не исполняется) |
| `scripts/setup-nfs.sh` | **root:** NFS-сервер на control-plane узле (`CONTROL_HOST`) и `nfs-common` на всех узлах |
| `scripts/load-image.sh` | **root:** импорт образа в containerd на всех узлах |
| `scripts/deploy.sh` | развёртывание и ожидание готовности |
| `scripts/demo.sh` | пошаговый сценарий демонстрации |
| `scripts/teardown.sh` | удаление демо |
| `scripts/rt-ops.py`, `scripts/rt_ops/` | реализация `deploy.sh`, `demo.sh` и `teardown.sh` (эти три — тонкие обёртки над `python3 -E scripts/rt-ops.py <команда>`; пакет на stdlib, см. [docs/developer.md, 9.4](docs/developer.md#94-пакет-scriptsrt_ops-deploy-demo-teardown)) |
| `legacy/` | прежние `launcher_sim.py` и `redis-test.yaml`, сохранены для истории и не используются |

## Требования

Кратко (полностью: [docs/deployment.md, раздел 1–2](docs/deployment.md#1-требования)):

- Кластер kubeadm v1.37 на Astra Linux 1.8 с runtime containerd; `kubectl` у пользователя
  настроен на кластер. Диапазон NodePort `10000-20000`, порты 10001–10003 и 10080 должны
  быть свободны.
- На control-plane узле (`CONTROL_HOST`): docker и образ `astralinux:1.8`, доступ к
  `dl.astralinux.ru` при сборке.
- Права root (sudo) на всех трёх узлах. SSH с control-plane узла на `WORKER1_HOST` и
  `WORKER2_HOST` под пользователем `SSH_USER` (по паролю или по ключу).
- `kubectl` и `python3` 3.11 или новее (только stdlib) на машине, где запускаются `deploy.sh`,
  `demo.sh` и `teardown.sh`; `curl` и `nc` не нужны. PyYAML (`python3-yaml`) необязателен:
  `deploy.sh` читает им `TOTAL_WORKERS` из манифеста, без него предупреждает и ждёт 30 воркеров.
- Память: около 1,5 Gi на 30 воркеров, redis и лаунчер.

## Быстрый старт

Все команды выполняются из корня репозитория на control-plane узле (`CONTROL_HOST`). Что
делает каждый скрипт и какие пароли он запрашивает, описано в
[docs/deployment.md, разделы 3–4](docs/deployment.md#3-подготовка).

```bash
cp cluster.env.example cluster.env   # 0. адреса стенда; впишите свои значения
scripts/build-image.sh          # 1. docker build -t rt-demo:1.0 . и проверка образа
sudo scripts/setup-nfs.sh       # 2. NFS-сервер (NFS_PATH) и nfs-common на узлах (ssh)
sudo scripts/load-image.sh      # 3. образ в containerd всех узлов (ssh/scp; пароли ssh и sudo)
scripts/deploy.sh               # 4. применение k8s/ (PV с NFS_SERVER/NFS_PATH) и ожидание bootstrap
scripts/demo.sh                 # 5. сценарий демонстрации (DEMO_AUTO=1 — без пауз)
scripts/teardown.sh             # 6. удаление (--all — также PV)
```

Пояснения к шагам:

- Шаг 0 обязателен: встроенных адресов в скриптах нет, без `cluster.env` (или
  переменных окружения) они завершаются с ошибкой. Ключи описаны в разделе
  [Конфигурация стенда](#конфигурация-стенда).

- Шаг 3 нужно повторять после каждой пересборки образа: в манифестах стоит
  `imagePullPolicy: Never`, поэтому образ должен быть на **каждом** узле. Порядок
  обновления: [docs/deployment.md, раздел 6](docs/deployment.md#6-обновление-образа-и-повторный-деплой).
- `deploy.sh` ждёт rollout лаунчера, завершения Job `bus-initializer` и создания всех
  Deployment'ов воркеров. В конце он выводит `kubectl -n rt-system get pods -o wide`.
- `deploy.sh` применяет PV из `k8s/10-shared-storage.yaml` с подставленными
  `NFS_SERVER`/`NFS_PATH`. Не применяйте `k8s/` вручную (`kubectl apply -f k8s/`): в
  этом файле вместо адреса NFS стоят плейсхолдеры `__NFS_SERVER__`/`__NFS_PATH__`,
  их подставляет только `deploy.sh`.
- Дашборд: `http://<LAUNCHER_HOST>:10080/` (NodePort доступен на любом узле). Страница
  обновляется каждые 3 с и показывает поды, живых воркеров (по heartbeat),
  последние события шины и файлы в `/shared`. Список `/shared` обновляет фоновый
  поток лаунчера раз в 3 с; если NFS не отвечает больше 10 с, дашборд пишет
  «Общая папка недоступна» и показывает последний известный список (сам дашборд
  при этом не зависает).
- `teardown.sh` сохраняет данные в `NFS_PATH` на NFS-сервере (PV с `Retain`). Повторный
  `deploy.sh` сам снимает старую привязку PV.

> **Внимание:** порт 10080 входит в список «небезопасных» портов браузеров. Chrome, Edge и
> Firefox откажутся открывать `http://…:10080/` с ошибкой `ERR_UNSAFE_PORT` («This address is
> restricted»). `curl`, API и скрипты при этом работают. Обход для браузера:
>
> ```bash
> kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080
> ```
>
> Затем откройте `http://<адрес машины с kubectl>:8080/`. Флаг `--address 0.0.0.0` открывает API
> (без авторизации) на всех интерфейсах. Другие варианты: Chrome с флагом
> `--explicitly-allowed-ports=10080`, Firefox `about:config` →
> `network.security.ports.banned.override` = `10080`.

Перед шагами `demo.sh` проверяет готовность (preflight): фаза bootstrap `done`, Deployment
`redis-bus` Ready, шина `ok`, Deployment'ов воркеров столько же, сколько `total_workers`, и
не меньше `total_workers` живых по heartbeat. Если не хватает только живых (сразу после
`deploy.sh` Deployment'ы уже созданы, а поды ещё стартуют или стартуют медленно), скрипт
ждёт heartbeat до `READY_TIMEOUT` секунд без bootstrap и при успехе печатает `preflight OK`.
Если живые так и не появились, скрипт завершается с кодом 1 и сообщением «Deployment'ы
есть, поды не прислали heartbeat» (смотрите `kubectl -n rt-system get pods` и
`kubectl describe pod`); bootstrap в этом случае не запускается — он бы не помог.
Bootstrap предлагается только при структурной причине: фаза bootstrap не `done` (например,
`torn-down` после teardown), `redis-bus` нет или не Ready, шина недоступна, Deployment'ов
воркеров не `total_workers`. Скрипт перечисляет невыполненные условия, показывает
состояние и предлагает выполнить `POST /api/bootstrap` (при `DEMO_AUTO=1` выполняет без
вопроса). Затем ждёт готовности до `READY_TIMEOUT` секунд. При отказе или таймауте скрипт
завершается с кодом 1.

Шаги `demo.sh` (время событий выводится в UTC):

1. статус: `kubectl get pods -o wide`, сводка `/api/status`, `SCARD rt:workers`;
2. TCP-подключение к `<NODE_IP>:10001` (а также 10002 и 10003; вручную — `echo | nc <NODE_IP> 10001`), ответ `RT-SYSTEM-OK …`;
3. удаление пода `rt-worker-001` через API; Deployment пересоздаёт его, на шине видны `stopping` и `started`;
4. масштабирование от фактического числа (30) до 10 воркеров;
5. масштабирование до 20 воркеров;
6. broadcast `ping`: каждый живой воркер отвечает `pong`;
7. broadcast `touch`: каждый живой воркер отвечает `touched` (файлы `/shared/workers/*.touch`);
8. `ls /shared/workers` из двух подов на разных узлах: содержимое одинаковое;
9. teardown — та же процедура, что у `scripts/teardown.sh` (с подтверждением).

Ожидаемые результаты проверяются, по каждой проверке печатается `✓` или `✗`:

- шаг 3 — события `stopping` и `started` от `rt-worker-001` (`started` — от нового пода,
  события удалённого пода не засчитываются);
- шаги 4–5 — число Deployment'ов воркеров равно цели;
- шаги 6–7 — перед broadcast живых по heartbeat не меньше цели масштабирования (20;
  ожидание до `ALIVE_WAIT` секунд); затем все воркеры, живые на момент команды, ответили
  `pong` (шаг 6) / `touched` (шаг 7). Непосредственно перед broadcast скрипт запоминает
  имена из `workers_alive` и ждёт (до `REPLY_WAIT` секунд), пока среди новых ответов
  появятся все эти имена. Не ответившие перечисляются (`✗`). Лишние ответившие — например,
  завершающийся после уменьшения под, чей heartbeat ещё не истёк (TTL 15 с), — выводятся
  примечанием и ошибкой не считаются;
- каждый `POST` к API — успешный HTTP-ответ (например, `503` у broadcast — это `✗`).

Критерий «живых достаточно» везде один — живых по heartbeat не меньше цели: в preflight
(`total_workers`), после масштабирования и перед broadcast.

Учитываются только новые события. Перед командой скрипт запоминает `events_epoch` и
`events_seq` из `/api/status` и затем считает события с `seq` больше запомненного. Поэтому
старые события из буфера лаунчера не засчитываются. Если `events_epoch` сменился,
лаунчер перезапущен (нумерация `seq` началась заново) — новыми считаются все события
буфера; сравнения `seq` для этого недостаточно, новый лаунчер мог уже набрать столько же
событий. Если `/api/status` недоступен при запоминании, события не засчитываются (`✗`)
и скрипт не ждёт их зря. При `✗` сценарий продолжается. В конце выводится
строка `Проверок: N, ошибок: M` со списком ошибок. Если были `✗`, код выхода 1.

Переменные `demo.sh`:

| Переменная | По умолчанию / источник (ключ cluster.env) | Назначение |
|------------|--------------|------------|
| `LAUNCHER_HOST` | `LAUNCHER_HOST`, иначе `CONTROL_IP` | узел с NodePort 10080 лаунчера |
| `NODE_IP` | `NODE_IP`, иначе `WORKER1_IP` | узел для TCP-проверки NodePort 10001..10003 |
| `DEMO_AUTO` | `0` | `1` — без пауз; bootstrap в preflight и teardown без подтверждения |
| `DEMO_TEARDOWN` | `1` | `0` — не удалять демо на шаге 9 |
| `READY_TIMEOUT` | `300` | ожидание готовности в preflight (heartbeat без bootstrap или после bootstrap), секунд |
| `ALIVE_WAIT` | `60` | ожидание heartbeat от воркеров после масштабирования и перед broadcast на шагах 6–7, секунд |
| `EVENT_WAIT` | `30` | ожидание `stopping`/`started` на шаге 3, секунд |
| `REPLY_WAIT` | `10` | ожидание `pong`/`touched` на шагах 6–7, секунд |
| `LOG_DIR` | `/tmp` | каталог для логов лаунчера, которые сохраняет `teardown.sh` |

Таймауты скриптов (`READY_TIMEOUT`, `ALIVE_WAIT`, `EVENT_WAIT`, `REPLY_WAIT` у `demo.sh`;
`JOB_APPEAR_TIMEOUT`, `JOB_TIMEOUT`, `WORKERS_TIMEOUT`, `BOOTSTRAP_GRACE` у `deploy.sh`;
`WAIT_TIMEOUT`, `TEARDOWN_RETRIES` у `teardown.sh`) — целые неотрицательные числа;
арифметика вида `2*60` не принимается, ошибка выводится до обращения к кластеру.
`deploy.sh`, `demo.sh` и `teardown.sh` понимают `-h`/`--help`; неизвестный аргумент —
ошибка с кодом 2 (`teardown.sh` принимает только `--all`).

HTTP-запросы и TCP-проверку `demo.sh` выполняет сам, поэтому в строках `$ …` для них
печатаются описания: `$ GET /api/status (сводка)`, `$ события шины после seq N: …`,
`$ tcp IP:P (аналог: echo | nc -w 3 IP P)`.

Перед удалением `teardown.sh` сохраняет логи лаунчера в
`${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log`, а если контейнер перезапускался, то и в
`…-previous.log`. Так логи не пропадают вместе с namespace. Если сохранить не удалось,
выводится только предупреждение.

## Конфигурация стенда

Имена узлов, IP, пользователь ssh и параметры NFS собраны в одном файле `cluster.env` в
корне репозитория. Файл не хранится в git (есть в `.gitignore`); образец —
`cluster.env.example`:

```bash
cp cluster.env.example cluster.env   # затем впишите адреса своего стенда
```

`cluster.env` не исполняется: `scripts/lib/config.sh` (для `setup-nfs.sh` и `load-image.sh`,
они работают от root) и `scripts/rt_ops/clusterenv.py` (для `deploy.sh`, `demo.sh`,
`teardown.sh`) читают его построчно по одним правилам. Формат: пустые строки,
комментарии `#`, строки `KEY=value` (пробелы вокруг `=` допустимы; значение с
пробелами — в `"..."` или `'...'`, содержимое берётся буквально, `$VAR` и `$(...)`
не раскрываются). Принимаются только ключи из таблиц ниже; неизвестный ключ или
другая строка — ошибка с номером строки. Файл, доступный на запись группе или
остальным (`chmod go-w cluster.env`) либо принадлежащий постороннему пользователю
(не текущему, не root и не `$SUDO_USER`), отклоняется.

Встроенных значений по умолчанию для хостов и IP в скриптах нет. Значения ниже —
**пример** (значения `cluster.env.example`, примерный стенд):

| Ключ | Пример | Назначение |
|------|--------|------------|
| `CONTROL_HOST` | `astra-58550` | имя control-plane узла (NFS-сервер, сборка образа, запуск скриптов) |
| `CONTROL_IP` | `192.168.122.60` | IP control-plane узла |
| `WORKER1_HOST`, `WORKER1_IP` | `astra-worker1`, `192.168.122.95` | первый worker |
| `WORKER2_HOST`, `WORKER2_IP` | `astra-worker2`, `192.168.122.238` | второй worker |
| `SSH_USER` | `kan` | пользователь для ssh/scp на worker'ы (`setup-nfs.sh`, `load-image.sh`) |
| `NFS_PATH` | `/srv/rt-shared` | экспортируемый каталог NFS на control-plane узле |
| `NFS_NET` | `192.168.122.0/24` | сеть клиентов NFS в `/etc/exports` |

Производные значения вычисляются, если не заданы явно (их можно указать в `cluster.env`
или в окружении):

| Переменная | Выводится из | Скрипты | Назначение |
|------------|--------------|---------|------------|
| `NFS_SERVER` | `CONTROL_IP` | `deploy.sh` | NFS-сервер для PV `rt-shared-pv` |
| `LAUNCHER_HOST` | `CONTROL_IP` | `deploy.sh`, `demo.sh`, `teardown.sh` | узел, на котором вызывается NodePort 10080 лаунчера (API и дашборд) |
| `NODE_IP` | `WORKER1_IP` | `demo.sh` | узел для TCP-проверки NodePort 10001..10003 |
| `NODES` | `"WORKER1_HOST WORKER2_HOST"` | `setup-nfs.sh`, `load-image.sh` | удалённые узлы для ssh/scp |

Какие значения нужны скриптам (источник — ключ cluster.env или переменная окружения):

| Скрипт | Требует |
|--------|---------|
| `deploy.sh` | `LAUNCHER_HOST`, `NFS_SERVER`, `NFS_PATH` |
| `demo.sh` | `LAUNCHER_HOST`, `NODE_IP` |
| `teardown.sh` | `LAUNCHER_HOST` (`--help` работает без `cluster.env`) |
| `setup-nfs.sh` | `SSH_USER`, `NODES`, `EXPORT_DIR` (иначе `NFS_PATH`), `EXPORT_NET` (иначе `NFS_NET`) |
| `load-image.sh` | `SSH_USER`, `NODES` |

Правила:

- **Приоритет:** непустая переменная окружения > `cluster.env`. Пустая переменная
  окружения не переопределяет файл. Пример: `LAUNCHER_HOST=10.0.0.5 scripts/demo.sh`.
- **Путь к файлу:** `${RT_CONFIG:-<repo>/cluster.env}`, корень репозитория определяется по
  расположению скрипта, а не по текущему каталогу. Другой файл:
  `RT_CONFIG=/путь/cluster.env scripts/deploy.sh`.
- **Нет значения** — скрипт завершается с кодом 1 до обращения к кластеру или узлам и
  подсказывает `cp cluster.env.example cluster.env`. Формат проверяется только у значений,
  которые использует скрипт: хосты и IP — `^[A-Za-z0-9.:-]+$` (также каждый узел в `NODES`),
  `NFS_PATH`/`EXPORT_DIR` — абсолютный путь из `[A-Za-z0-9._/-]`, не `/` и без компонентов
  `.` и `..`, `NFS_NET`/`EXPORT_NET` — `^[0-9./]+$`, `SSH_USER` — `^[a-z_][a-z0-9_-]*$`.
- **sudo:** `setup-nfs.sh` и `load-image.sh` сами читают `cluster.env`. Обычный `sudo`
  не передаёт `RT_CONFIG` из окружения пользователя, поэтому читается
  `<repo>/cluster.env`. Другой файл: `sudo RT_CONFIG=/путь/cluster.env scripts/setup-nfs.sh`
  или `sudo -E` при экспортированном `RT_CONFIG`. Если `SSH_USER` не задан, эти скрипты
  берут `$SUDO_USER`.
- `deploy.sh` подставляет `NFS_SERVER`/`NFS_PATH` вместо плейсхолдеров
  `__NFS_SERVER__`/`__NFS_PATH__` из `k8s/10-shared-storage.yaml` при `kubectl apply`
  (файл не меняется). Подробнее: [docs/deployment.md, 4.1](docs/deployment.md#41-scriptsdeploysh).

## HTTP API лаунчера

Базовый адрес: `http://<LAUNCHER_HOST>:10080` (`LAUNCHER_HOST` — см. [Конфигурация стенда](#конфигурация-стенда)). Тела запросов в JSON
(`Content-Type: application/json`). Каждый изменяющий запрос (все `POST` и `DELETE`)
должен содержать заголовок **`X-RT-Demo: 1`**, иначе ответ `403 {"error": …}`. Дашборд
и скрипты отправляют его сами. Это защита только от CSRF (чужая веб-страница в браузере
не сможет вызвать API), **а не аутентификация**: любой, кто видит NodePort 10080, может
вызвать API, добавив заголовок. Форматы ответов и коды ошибок описаны в
[docs/developer.md, раздел 7](docs/developer.md#7-http-api-лаунчера).

| Метод и путь | Тело | Действие |
|--------------|------|----------|
| `GET /` | — | HTML-дашборд |
| `GET /healthz` | — | `ok` (liveness/readiness) |
| `GET /api/status` | — | JSON: bootstrap, поды, Deployment'ы воркеров, живые воркеры, события шины (у каждого — номер приёма `seq`), `events_seq` (номер последнего события), `events_epoch` (идентификатор буфера событий, меняется при перезапуске лаунчера), файлы `/shared` |
| `POST /api/bootstrap` | — | повторный bootstrap (redis → Job → воркеры); 409, если уже выполняется |
| `POST /api/workers` | `{"count": N}` | масштабирование (0..200): создать недостающие или удалить лишние воркеры с конца; 409, если нужно создавать воркеров, а шины (Deployment `redis-bus`) нет — сначала `POST /api/bootstrap` (уменьшение без шины разрешено) |
| `DELETE /api/workers/<name>` | — | удалить Deployment и Service воркера |
| `POST /api/pods/<pod>/delete` | — | удалить под (Deployment пересоздаст его) |
| `POST /api/bus/broadcast` | `{"cmd": "ping"}` или `{"cmd": "touch"}` | команда всем воркерам через `rt:commands`; 503 с подсказкой про `POST /api/bootstrap`, если шина недоступна |
| `POST /api/teardown` | — | остановить идущий bootstrap и удалить всё с `part-of=rt-demo`, кроме самого лаунчера; после этого фаза bootstrap — `torn-down`; 409, если bootstrap не остановился за 60 с |

Примеры:

```bash
curl -s http://<LAUNCHER_HOST>:10080/api/status | python3 -m json.tool | less
curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":10}' http://<LAUNCHER_HOST>:10080/api/workers
curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"cmd":"ping"}' http://<LAUNCHER_HOST>:10080/api/bus/broadcast
```

## Конфигурация

Параметры задаются переменными окружения контейнера лаунчера в `k8s/30-launcher.yaml`.
Лаунчер передаёт нужные из них воркерам и Job'у. После изменения выполните
`kubectl apply -f k8s/30-launcher.yaml`: лаунчер перезапустится и повторит bootstrap.
Основные параметры: `TOTAL_WORKERS` (30), `BATCH_SIZE` (5), `BATCH_DELAY_SEC` (0.5),
`PORT_WORKERS` (3), `BASE_PORT` (10000), `IMAGE` (`rt-demo:1.0`), `REDIS_HOST`
(`redis-bus`), `SHARED_DIR` (`/shared`), `NODE_PORT_MIN`/`NODE_PORT_MAX` (10000/20000 —
диапазон NodePort кластера). Значения проверяются при старте: `TOTAL_WORKERS` ≤ 200,
`PORT_WORKERS` ≤ `TOTAL_WORKERS`, порты воркеров внутри диапазона NodePort и т. д.;
при нарушении лаунчер не стартует (`CrashLoopBackOff`, причина — в `kubectl logs`).
Полная таблица и особенности (уменьшение числа воркеров, смена портов):
[docs/deployment.md, раздел 7](docs/deployment.md#7-изменение-параметров).

## Проверка

Команды и ожидаемый вывод: [docs/deployment.md, раздел 5](docs/deployment.md#5-проверка-после-развертывания).

- [ ] `python3 -m unittest discover -s tests` — тесты проходят на хосте.
- [ ] `kubectl -n rt-system get pods -o wide`: redis-bus Running, Job `bus-initializer`
      Completed, 30 воркеров Running минимум на двух узлах.
- [ ] `echo | nc <NODE_IP> 10001` возвращает строку `RT-SYSTEM-OK …`.
- [ ] `kubectl -n rt-system exec deploy/redis-bus -- redis-cli SCARD rt:workers` возвращает `30`.
- [ ] `kubectl exec` в два воркера на разных узлах: `ls /shared/workers` показывает одинаковое содержимое.
- [ ] `POST /api/pods/<pod>/delete`: на шине событие `stopping`, через несколько секунд новый под и событие `started`.
- [ ] `POST /api/workers {"count":10}` → 10 Deployment'ов; затем `{"count":30}` → снова 30.
- [ ] `kubectl -n rt-system delete pod -l app=rt-launcher`: лаунчер поднимается и не дублирует ресурсы.
- [ ] `scripts/teardown.sh`: в `rt-system` ничего не остаётся. PV удаляется отдельно
      (`scripts/teardown.sh --all` или `kubectl delete pv rt-shared-pv`), данные
      в `NFS_PATH` на NFS-сервере сохраняются.

## Диагностика проблем

Частые случаи (полная таблица: [docs/deployment.md, раздел 9](docs/deployment.md#9-диагностика)):

| Симптом | Причина и решение |
|---------|-------------------|
| Браузер: `ERR_UNSAFE_PORT` на `:10080` | используйте `kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080` (см. выше) |
| `ErrImageNeverPull` | образа нет в containerd на узле: `sudo scripts/load-image.sh` |
| `ContainerCreating`, `mount failed` / `wrong fs type` | на узле нет `nfs-common` или NFS не работает: `sudo scripts/setup-nfs.sh`, `showmount -e <NFS_SERVER>` |
| `deploy.sh`: namespace `Terminating` | `kubectl wait --for=delete namespace/rt-system --timeout=300s`, затем снова `scripts/deploy.sh` |
| `Insufficient memory` / `OOMKilled` | уменьшите `TOTAL_WORKERS` в `k8s/30-launcher.yaml`, выполните `kubectl apply`, затем `POST /api/workers {"count":15}` |
| Лаунчер в `CrashLoopBackOff` | `kubectl -n rt-system logs deploy/rt-launcher --previous`; проверьте RBAC и env |
| Дашборд: шина `down`, живых по heartbeat 0; `POST /api/workers` (увеличение) → 409 «шина не развёрнута», broadcast → 503 «шина недоступна… Если шина не развёрнута, выполните POST /api/bootstrap» | шины нет (например, после `POST /api/teardown`, фаза `torn-down`): `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/bootstrap`. `demo.sh` предлагает это сам |
| `demo.sh` завершился с кодом 1 | в конце вывода есть строка `Проверок: N, ошибок: M` и список `✗`; разберите шаги, отмеченные `✗` |
| `ОШИБКА: … должно быть целым числом секунд, получено '…'` (у `TEARDOWN_RETRIES` — `… должно быть целым числом, получено '…'`) | таймаут или число попыток задано не целым числом (например, `2*60`); укажите `120` |
| `ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)` | `deploy.sh`, `demo.sh` и `teardown.sh` работают через `python3` 3.11+; установите его |
| Нужны логи лаунчера после teardown | `teardown.sh` сохраняет их в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log` |
| В `events.log` NUL-байты или пропавшие строки | так было до блокировки записей (`fcntl.lockf`). Старый файл можно очистить: `sudo truncate -s0 <NFS_PATH>/events.log` (bus-initializer его только дописывает) |

## Разработка

```bash
python3 -m unittest discover -s tests       # unit-тесты (stdlib, без кластера)
# HTTP-тесты (tests/test_http.py) требуют flask и на хосте пропускаются; в образе
# выполняются все тесты:
docker run --rm -v "$PWD:/src" -w /src rt-demo:1.0 python3 -m unittest discover -s tests
~/.local/bin/ruff check app tests scripts           # PEP 8, docstring, аннотации
~/.local/bin/ruff format --check app tests scripts
python3 -m mypy -p rt_demo && python3 -m mypy -p rt_ops   # mypy strict
python3 -m mypy tests scripts/rt-ops.py
```

Пакеты redis, kubernetes и flask на хосте не нужны: код импортирует их лениво. Правила
оформления кода и порядок расширения: [docs/developer.md](docs/developer.md).

## legacy/

`legacy/launcher_sim.py` (прежний хостовый симулятор) и `legacy/redis-test.yaml`
(`redis:7-alpine`) сохранены для истории. Они не используются: воркеры теперь создаёт
лаунчер внутри кластера, а Redis запускается из образа `rt-demo:1.0`.
