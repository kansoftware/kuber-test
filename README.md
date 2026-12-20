# rt-demo — демо-приложение Kubernetes (Astra Linux 1.8)

Демонстрация на кластере kubeadm (`https://192.168.122.60:6443`, узлы `astra-58550`,
`astra-worker1`, `astra-worker2`):

1. создание и удаление pod'ов, самовосстановление через Deployment;
2. общая папка для pod'ов на разных узлах (NFS, ReadWriteMany);
3. подключение pod'ов к общей шине данных Redis;
4. основной сервис (launcher), который запускает всё остальное.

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
PV/PVC, RBAC и Deployment+Service launcher'а. Всё остальное launcher создаёт сам через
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
    PV[("PV rt-shared-pv<br/>NFS 192.168.122.60:/srv/rt-shared")]

    L -- "1. создаёт, ждёт готовности" --> R
    L -- "2. создаёт, ждёт Complete" --> J
    L -- "3. создаёт пачками по 5" --> W
    J -- "очистка rt:*, rt:bus:ready" --> R
    W -- "pub/sub rt:events / rt:commands,<br/>heartbeat rt:hb:*" --> R
    L -- "подписка rt:events,<br/>publish rt:commands" --> R
    L & J & W --- PVC --- PV
```

Порядок запуска (bootstrap launcher'а):

1. Deployment и Service `redis-bus` (`redis-server` без сохранения на диск), ожидание готовности.
2. Job `bus-initializer`: ждёт ответа Redis, удаляет ключи `rt:*`, ставит `rt:bus:ready`,
   публикует событие `bus-ready`, создаёт `/shared/workers/` и `/shared/events.log`.
3. Worker'ы `rt-worker-001` … `rt-worker-030` пачками по 5 с паузой 0,5 с. Каждый worker:
   - регистрируется на шине (`rt:workers`, `rt:worker:<name>`) и публикует `started`;
   - каждые 5 с обновляет heartbeat `rt:hb:<name>` и пишет строку в `/shared/workers/<name>.log`;
   - по команде `ping` отвечает событием `pong`, по команде `touch` создаёт `/shared/workers/<name>.touch`;
   - при SIGTERM публикует `stopping`, поэтому удаление pod'а видно на шине;
   - первые три слушают TCP 10001–10003 (NodePort с тем же номером) и отвечают строкой
     `RT-SYSTEM-OK: Hello from <name> pod=<pod> node=<node> bus=<ok|down> shared_files=<N>`.

Все объекты помечены метками `app.kubernetes.io/part-of=rt-demo` и
`rt-demo/role=launcher|bus|bus-init|worker`. Очистка выполняется по этим меткам.
Подробнее: [docs/developer.md](docs/developer.md).

## Структура репозитория

| Путь | Назначение |
|------|------------|
| `app/rt_demo/` | код: `launcher.py`, `worker.py`, `bus_init.py`, `manifests.py`, `config.py`, `dashboard.py`, `common.py` |
| `tests/` | unit-тесты (stdlib `unittest`, без кластера и без redis/kubernetes; HTTP-тестам `test_http.py` нужен flask, они выполняются в образе); `fakes.py` — FakeRedis и FakeK8s |
| `docs/deployment.md` | руководство по развертыванию |
| `docs/developer.md` | документация программиста |
| `Dockerfile` | образ `rt-demo:1.0` (FROM `astralinux:1.8`) |
| `pyproject.toml` | настройки ruff (PEP 8, 79 символов, docstring, аннотации) и mypy (strict) |
| `k8s/00-namespace.yaml` | namespace `rt-system` |
| `k8s/10-shared-storage.yaml` | PV `rt-shared-pv` (NFS) и PVC `rt-shared` |
| `k8s/20-rbac.yaml` | ServiceAccount, Role и RoleBinding `rt-launcher` |
| `k8s/30-launcher.yaml` | Deployment `rt-launcher` и Service NodePort 10080 |
| `k8s/40-networkpolicy.yaml` | NetworkPolicy: к Redis-шине (6379) только pod'ы демо (flannel её не применяет, см. [docs/deployment.md, 2.2](docs/deployment.md#22-networkpolicy-для-redis-шины)) |
| `scripts/build-image.sh` | сборка образа (обычный пользователь, docker) |
| `scripts/setup-nfs.sh` | **root:** NFS-сервер на astra-58550 и `nfs-common` на всех узлах |
| `scripts/load-image.sh` | **root:** импорт образа в containerd на всех узлах |
| `scripts/deploy.sh` | развёртывание и ожидание готовности |
| `scripts/demo.sh` | пошаговый сценарий демонстрации |
| `scripts/teardown.sh` | удаление демо |
| `legacy/` | прежние `launcher_sim.py` и `redis-test.yaml`, сохранены для истории и не используются |

## Требования

Кратко (полностью: [docs/deployment.md, раздел 1–2](docs/deployment.md#1-требования)):

- Кластер kubeadm v1.37 на Astra Linux 1.8 с runtime containerd; `kubectl` у пользователя
  настроен на кластер. Диапазон NodePort `10000-20000`, порты 10001–10003 и 10080 должны
  быть свободны.
- На `astra-58550`: docker и образ `astralinux:1.8`, доступ к `dl.astralinux.ru` при сборке.
- Права root (sudo) на всех трёх узлах. SSH с `astra-58550` на `astra-worker1` и
  `astra-worker2` (по паролю или по ключу).
- `curl`, `nc` (netcat) и `python3` на машине, где запускается `demo.sh`; `deploy.sh` читает
  `TOTAL_WORKERS` из манифеста через `python3` с PyYAML (без них ждёт 30 worker'ов).
- Память: около 1,5 Gi на 30 worker'ов, redis и launcher.

## Быстрый старт

Все команды выполняются из корня репозитория на `astra-58550`. Что делает каждый
скрипт и какие пароли он запрашивает, описано в
[docs/deployment.md, разделы 3–4](docs/deployment.md#3-подготовка).

```bash
scripts/build-image.sh          # 1. docker build -t rt-demo:1.0 . и проверка образа
sudo scripts/setup-nfs.sh       # 2. NFS-сервер (/srv/rt-shared) и nfs-common на узлах (ssh)
sudo scripts/load-image.sh      # 3. образ в containerd всех узлов (ssh/scp; пароли ssh и sudo)
scripts/deploy.sh               # 4. применение k8s/ (PV с NFS_SERVER/NFS_PATH) и ожидание bootstrap
scripts/demo.sh                 # 5. сценарий демонстрации (DEMO_AUTO=1 — без пауз)
scripts/teardown.sh             # 6. удаление (--all — также PV)
```

Пояснения к шагам:

- Шаг 3 нужно повторять после каждой пересборки образа: в манифестах стоит
  `imagePullPolicy: Never`, поэтому образ должен быть на **каждом** узле. Порядок
  обновления: [docs/deployment.md, раздел 6](docs/deployment.md#6-обновление-образа-и-повторный-деплой).
- `deploy.sh` ждёт rollout launcher'а, завершения Job `bus-initializer` и создания всех
  Deployment'ов worker'ов. В конце он выводит `kubectl -n rt-system get pods -o wide`.
- `deploy.sh` применяет PV из `k8s/10-shared-storage.yaml` с подставленными
  `NFS_SERVER`/`NFS_PATH`. Не применяйте `k8s/` вручную (`kubectl apply -f k8s/`), если
  NFS-сервер или каталог отличаются от значений по умолчанию (`192.168.122.60:/srv/rt-shared`).
- Дашборд: <http://192.168.122.60:10080/> (NodePort доступен на любом узле). Страница
  обновляется каждые 3 с и показывает pod'ы, живые worker'ы по heartbeat, последние
  события шины и файлы в `/shared`. Список `/shared` обновляет фоновый поток launcher'а
  раз в 3 с; если NFS не отвечает больше 10 с, дашборд пишет «Общая папка недоступна»
  и показывает последний известный список (сам дашборд при этом не зависает).
- `teardown.sh` сохраняет данные в `/srv/rt-shared` (PV с `Retain`). Повторный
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
`redis-bus` Ready, шина `ok`, Deployment'ов worker'ов столько же, сколько `total_workers`, и
не меньше `total_workers` живых по heartbeat. Если не хватает только живых (сразу после
`deploy.sh` Deployment'ы уже созданы, а pod'ы ещё стартуют или стартуют медленно), скрипт
ждёт heartbeat до `READY_TIMEOUT` секунд без bootstrap и при успехе печатает `preflight OK`.
Если живые так и не появились, скрипт завершается с кодом 1 и сообщением «Deployment'ы
есть, pod'ы не прислали heartbeat» (смотрите `kubectl -n rt-system get pods` и
`kubectl describe pod`); bootstrap в этом случае не запускается — он бы не помог.
Bootstrap предлагается только при структурной причине: фаза bootstrap не `done` (например,
`torn-down` после teardown), `redis-bus` нет или не Ready, шина недоступна, Deployment'ов
worker'ов не `total_workers`. Скрипт перечисляет невыполненные условия, показывает
состояние и предлагает выполнить `POST /api/bootstrap` (при `DEMO_AUTO=1` выполняет без
вопроса). Затем ждёт готовности до `READY_TIMEOUT` секунд. При отказе или таймауте скрипт
завершается с кодом 1.

Шаги `demo.sh` (время событий выводится в UTC):

1. статус: `kubectl get pods -o wide`, сводка `/api/status`, `SCARD rt:workers`;
2. `echo | nc 192.168.122.95 10001` (а также 10002 и 10003), ответ `RT-SYSTEM-OK …`;
3. удаление pod'а `rt-worker-001` через API; Deployment пересоздаёт его, на шине видны `stopping` и `started`;
4. масштабирование от фактического числа (30) до 10 worker'ов;
5. масштабирование до 20 worker'ов;
6. broadcast `ping`: каждый живой worker отвечает `pong`;
7. broadcast `touch`: каждый живой worker отвечает `touched` (файлы `/shared/workers/*.touch`);
8. `ls /shared/workers` из двух pod'ов на разных узлах: содержимое одинаковое;
9. teardown через `scripts/teardown.sh` (с подтверждением).

Ожидаемые результаты проверяются, по каждой проверке печатается `✓` или `✗`:

- шаг 3 — события `stopping` и `started` от `rt-worker-001` (`started` — от нового pod'а,
  события удалённого pod'а не засчитываются);
- шаги 4–5 — число Deployment'ов worker'ов равно цели;
- шаги 6–7 — перед broadcast живых по heartbeat не меньше цели масштабирования (20;
  ожидание до `ALIVE_WAIT` секунд); затем все worker'ы, живые на момент команды, ответили
  `pong` (шаг 6) / `touched` (шаг 7). Непосредственно перед broadcast скрипт запоминает
  имена из `workers_alive` и ждёт (до `REPLY_WAIT` секунд), пока среди новых ответов
  появятся все эти имена. Не ответившие перечисляются (`✗`). Лишние ответившие — например,
  завершающийся после уменьшения pod, чей heartbeat ещё не истёк (TTL 15 с), — выводятся
  примечанием и ошибкой не считаются;
- каждый `POST` к API — успешный HTTP-ответ (например, `503` у broadcast — это `✗`).

Критерий «живых достаточно» везде один — живых по heartbeat не меньше цели: в preflight
(`total_workers`), после масштабирования и перед broadcast.

Учитываются только новые события. Перед командой скрипт запоминает `events_epoch` и
`events_seq` из `/api/status` и затем считает события с `seq` больше запомненного. Поэтому
старые события из буфера launcher'а не засчитываются. Если `events_epoch` сменился,
launcher перезапущен (нумерация `seq` началась заново) — новыми считаются все события
буфера; сравнения `seq` для этого недостаточно, новый launcher мог уже набрать столько же
событий. Если `/api/status` недоступен при запоминании, события не засчитываются (`✗`)
и скрипт не ждёт их зря. При `✗` сценарий продолжается. В конце выводится
строка `Проверок: N, ошибок: M` со списком ошибок. Если были `✗`, код выхода 1.

Переменные `demo.sh`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `LAUNCHER_HOST` | `192.168.122.60` | узел с NodePort 10080 launcher'а |
| `NODE_IP` | `192.168.122.95` | узел для `nc` на NodePort 10001..10003 |
| `DEMO_AUTO` | `0` | `1` — без пауз; bootstrap в preflight и teardown без подтверждения |
| `DEMO_TEARDOWN` | `1` | `0` — не удалять демо на шаге 9 |
| `READY_TIMEOUT` | `300` | ожидание готовности в preflight (heartbeat без bootstrap или после bootstrap), секунд |
| `ALIVE_WAIT` | `60` | ожидание heartbeat от worker'ов после масштабирования и перед broadcast на шагах 6–7, секунд |
| `EVENT_WAIT` | `30` | ожидание `stopping`/`started` на шаге 3, секунд |
| `REPLY_WAIT` | `10` | ожидание `pong`/`touched` на шагах 6–7, секунд |
| `LOG_DIR` | `/tmp` | каталог для логов launcher'а, которые сохраняет `teardown.sh` |

Перед удалением `teardown.sh` сохраняет логи launcher'а в
`${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log`, а если контейнер перезапускался, то и в
`…-previous.log`. Так логи не пропадают вместе с namespace. Если сохранить не удалось,
выводится только предупреждение.

Адреса кластера в скриптах можно переопределить переменными окружения:

| Переменная | По умолчанию | Скрипты | Назначение |
|------------|--------------|---------|------------|
| `LAUNCHER_HOST` | `192.168.122.60` | `deploy.sh`, `demo.sh`, `teardown.sh` | узел, на котором вызывается NodePort 10080 launcher'а (API и дашборд) |
| `NFS_SERVER` | `192.168.122.60` | `deploy.sh` | NFS-сервер для PV `rt-shared-pv` |
| `NFS_PATH` | `/srv/rt-shared` | `deploy.sh` | экспортируемый каталог NFS |

`deploy.sh` подставляет `NFS_SERVER`/`NFS_PATH` вместо значений по умолчанию из
`k8s/10-shared-storage.yaml` при `kubectl apply` (файл не меняется). Подробнее:
[docs/deployment.md, 4.1](docs/deployment.md#41-scriptsdeploysh).

## HTTP API launcher'а

Базовый адрес: `http://192.168.122.60:10080`. Тела запросов в JSON
(`Content-Type: application/json`). Каждый изменяющий запрос (все `POST` и `DELETE`)
должен содержать заголовок **`X-RT-Demo: 1`**, иначе ответ `403 {"error": …}`. Дашборд
и скрипты отправляют его сами. Это защита только от CSRF (чужая веб-страница в браузере
не сможет вызвать API), **а не аутентификация**: любой, кто видит NodePort 10080, может
вызвать API, добавив заголовок. Форматы ответов и коды ошибок описаны в
[docs/developer.md, раздел 7](docs/developer.md#7-http-api-launcherа).

| Метод и путь | Тело | Действие |
|--------------|------|----------|
| `GET /` | — | HTML-дашборд |
| `GET /healthz` | — | `ok` (liveness/readiness) |
| `GET /api/status` | — | JSON: bootstrap, pod'ы, Deployment'ы worker'ов, живые worker'ы, события шины (у каждого — номер приёма `seq`), `events_seq` (номер последнего события), `events_epoch` (идентификатор буфера событий, меняется при перезапуске launcher'а), файлы `/shared` |
| `POST /api/bootstrap` | — | повторный bootstrap (redis → Job → worker'ы); 409, если уже выполняется |
| `POST /api/workers` | `{"count": N}` | масштабирование (0..200): создать недостающие или удалить лишние worker'ы с конца; 409, если нужно создавать worker'ов, а шины (Deployment `redis-bus`) нет — сначала `POST /api/bootstrap` (уменьшение без шины разрешено) |
| `DELETE /api/workers/<name>` | — | удалить Deployment и Service worker'а |
| `POST /api/pods/<pod>/delete` | — | удалить pod (Deployment пересоздаст его) |
| `POST /api/bus/broadcast` | `{"cmd": "ping"}` или `{"cmd": "touch"}` | команда всем worker'ам через `rt:commands`; 503 с подсказкой про `POST /api/bootstrap`, если шина недоступна |
| `POST /api/teardown` | — | остановить идущий bootstrap и удалить всё с `part-of=rt-demo`, кроме самого launcher'а; после этого фаза bootstrap — `torn-down`; 409, если bootstrap не остановился за 60 с |

Примеры:

```bash
curl -s http://192.168.122.60:10080/api/status | python3 -m json.tool | less
curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":10}' http://192.168.122.60:10080/api/workers
curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"cmd":"ping"}' http://192.168.122.60:10080/api/bus/broadcast
```

## Конфигурация

Параметры задаются переменными окружения контейнера launcher'а в `k8s/30-launcher.yaml`.
Launcher передаёт нужные из них worker'ам и Job'у. После изменения выполните
`kubectl apply -f k8s/30-launcher.yaml`: launcher перезапустится и повторит bootstrap.
Основные параметры: `TOTAL_WORKERS` (30), `BATCH_SIZE` (5), `BATCH_DELAY_SEC` (0.5),
`PORT_WORKERS` (3), `BASE_PORT` (10000), `IMAGE` (`rt-demo:1.0`), `REDIS_HOST`
(`redis-bus`), `SHARED_DIR` (`/shared`), `NODE_PORT_MIN`/`NODE_PORT_MAX` (10000/20000 —
диапазон NodePort кластера). Значения проверяются при старте: `TOTAL_WORKERS` ≤ 200,
`PORT_WORKERS` ≤ `TOTAL_WORKERS`, порты worker'ов внутри диапазона NodePort и т. д.;
при нарушении launcher не стартует (`CrashLoopBackOff`, причина — в `kubectl logs`).
Полная таблица и особенности (уменьшение числа worker'ов, смена портов):
[docs/deployment.md, раздел 7](docs/deployment.md#7-изменение-параметров).

## Проверка

Команды и ожидаемый вывод: [docs/deployment.md, раздел 5](docs/deployment.md#5-проверка-после-развертывания).

- [ ] `python3 -m unittest discover -s tests` — тесты проходят на хосте.
- [ ] `kubectl -n rt-system get pods -o wide`: redis-bus Running, Job `bus-initializer`
      Completed, 30 worker'ов Running минимум на двух узлах.
- [ ] `echo | nc 192.168.122.95 10001` возвращает строку `RT-SYSTEM-OK …`.
- [ ] `kubectl -n rt-system exec deploy/redis-bus -- redis-cli SCARD rt:workers` возвращает `30`.
- [ ] `kubectl exec` в два worker'а на разных узлах: `ls /shared/workers` показывает одинаковое содержимое.
- [ ] `POST /api/pods/<pod>/delete`: на шине событие `stopping`, через несколько секунд новый pod и событие `started`.
- [ ] `POST /api/workers {"count":10}` → 10 Deployment'ов; затем `{"count":30}` → снова 30.
- [ ] `kubectl -n rt-system delete pod -l app=rt-launcher`: launcher поднимается и не дублирует ресурсы.
- [ ] `scripts/teardown.sh`: в `rt-system` ничего не остаётся. PV удаляется отдельно
      (`scripts/teardown.sh --all` или `kubectl delete -f k8s/10-shared-storage.yaml --ignore-not-found`), данные
      в `/srv/rt-shared` сохраняются.

## Диагностика проблем

Частые случаи (полная таблица: [docs/deployment.md, раздел 9](docs/deployment.md#9-диагностика)):

| Симптом | Причина и решение |
|---------|-------------------|
| Браузер: `ERR_UNSAFE_PORT` на `:10080` | используйте `kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080` (см. выше) |
| `ErrImageNeverPull` | образа нет в containerd на узле: `sudo scripts/load-image.sh` |
| `ContainerCreating`, `mount failed` / `wrong fs type` | на узле нет `nfs-common` или NFS не работает: `sudo scripts/setup-nfs.sh`, `showmount -e 192.168.122.60` |
| `deploy.sh`: namespace `Terminating` | `kubectl wait --for=delete namespace/rt-system --timeout=300s`, затем снова `scripts/deploy.sh` |
| `Insufficient memory` / `OOMKilled` | уменьшите `TOTAL_WORKERS` в `k8s/30-launcher.yaml`, выполните `kubectl apply`, затем `POST /api/workers {"count":15}` |
| Launcher в `CrashLoopBackOff` | `kubectl -n rt-system logs deploy/rt-launcher --previous`; проверьте RBAC и env |
| Дашборд: шина `down`, живых по heartbeat 0; `POST /api/workers` (увеличение) → 409 «шина не развёрнута», broadcast → 503 «шина недоступна… Если шина не развёрнута, выполните POST /api/bootstrap» | шины нет (например, после `POST /api/teardown`, фаза `torn-down`): `curl -X POST -H 'X-RT-Demo: 1' http://192.168.122.60:10080/api/bootstrap`. `demo.sh` предлагает это сам |
| `demo.sh` завершился с кодом 1 | в конце вывода есть строка `Проверок: N, ошибок: M` и список `✗`; разберите шаги, отмеченные `✗` |
| Нужны логи launcher'а после teardown | `teardown.sh` сохраняет их в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log` |
| В `events.log` NUL-байты или пропавшие строки | так было до блокировки записей (`fcntl.lockf`). Старый файл можно очистить: `sudo truncate -s0 /srv/rt-shared/events.log` (bus-initializer его только дописывает) |

## Разработка

```bash
python3 -m unittest discover -s tests       # unit-тесты (stdlib, без кластера)
# HTTP-тесты (tests/test_http.py) требуют flask и на хосте пропускаются; в образе
# выполняются все тесты:
docker run --rm -v "$PWD:/src" -w /src rt-demo:1.0 python3 -m unittest discover -s tests
~/.local/bin/ruff check app tests           # PEP 8, docstring, аннотации
~/.local/bin/ruff format --check app tests
python3 -m mypy -p rt_demo                  # mypy strict
python3 -m mypy tests
```

Пакеты redis, kubernetes и flask на хосте не нужны: код импортирует их лениво. Правила
оформления кода и порядок расширения: [docs/developer.md](docs/developer.md).

## legacy/

`legacy/launcher_sim.py` (прежний хостовый симулятор) и `legacy/redis-test.yaml`
(`redis:7-alpine`) сохранены для истории. Они не используются: worker'ы теперь создаёт
launcher внутри кластера, а Redis запускается из образа `rt-demo:1.0`.
