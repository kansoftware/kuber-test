# rt-demo — демо-приложение Kubernetes (Astra Linux 1.8)

Демонстрация на кластере kubeadm (`https://192.168.122.60:6443`, узлы `astra-58550`,
`astra-worker1`, `astra-worker2`):

1. создание и удаление pod'ов, самовосстановление через Deployment;
2. общая папка для pod'ов на разных узлах (NFS, ReadWriteMany);
3. подключение pod'ов к общей шине данных Redis;
4. основной сервис (launcher), который запускает всё остальное.

Все компоненты собраны в один образ `rt-demo:1.0` на базе `astralinux:1.8`. Пакеты
ставятся только из репозиториев Astra через apt, pip не используется. Роль контейнера
задаётся его командой.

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

## Структура репозитория

| Путь | Назначение |
|------|------------|
| `app/rt_demo/` | код: `launcher.py`, `worker.py`, `bus_init.py`, `manifests.py`, `config.py`, `dashboard.py`, `common.py` |
| `tests/` | unit-тесты (stdlib `unittest`, без кластера и без redis/kubernetes/flask) |
| `Dockerfile` | образ `rt-demo:1.0` (FROM `astralinux:1.8`) |
| `k8s/00-namespace.yaml` | namespace `rt-system` |
| `k8s/10-shared-storage.yaml` | PV `rt-shared-pv` (NFS) и PVC `rt-shared` |
| `k8s/20-rbac.yaml` | ServiceAccount, Role и RoleBinding `rt-launcher` |
| `k8s/30-launcher.yaml` | Deployment `rt-launcher` и Service NodePort 10080 |
| `scripts/build-image.sh` | сборка образа (обычный пользователь, docker) |
| `scripts/setup-nfs.sh` | **root:** NFS-сервер на astra-58550 и `nfs-common` на всех узлах |
| `scripts/load-image.sh` | **root:** импорт образа в containerd на всех узлах |
| `scripts/deploy.sh` | развёртывание и ожидание готовности |
| `scripts/demo.sh` | пошаговый сценарий демонстрации |
| `scripts/teardown.sh` | удаление демо |
| `legacy/` | прежние `launcher_sim.py` и `redis-test.yaml`, сохранены для истории и не используются |

## Требования

- Кластер kubeadm на Astra Linux 1.8 с runtime containerd; `kubectl` у пользователя настроен
  на кластер. Диапазон NodePort `10000-20000`, порты 10001–10003 и 10080 должны быть свободны.
- На `astra-58550`: docker и образ `astralinux:1.8`, доступ к `dl.astralinux.ru` при сборке.
- Права root (sudo) на всех трёх узлах. SSH с `astra-58550` на `astra-worker1` и
  `astra-worker2` (по паролю или по ключу).
- `curl`, `nc` (netcat) и `python3` на машине, где запускается `demo.sh`.
- Память: около 30–40 Mi на worker, всего примерно 1,5 Gi на 30 worker'ов, redis и launcher.

## Установка и запуск

Все команды выполняются из корня репозитория на `astra-58550`.

### 1. Сборка образа

```bash
scripts/build-image.sh          # docker build -t rt-demo:1.0 .
```

### 2. NFS (root)

```bash
sudo scripts/setup-nfs.sh
```

Скрипт ставит `nfs-kernel-server` на astra-58550, экспортирует `/srv/rt-shared` в
`192.168.122.0/24(rw,sync,no_subtree_check,no_root_squash)` и ставит `nfs-common` на все
узлы, включая удалённые, через ssh.

### 3. Загрузка образа на узлы (root)

```bash
sudo scripts/load-image.sh
```

Образ сохраняется через `docker save` и импортируется в containerd (`ctr -n k8s.io images
import`). На локальном узле это происходит напрямую. На `astra-worker1` и `astra-worker2`
файл копируется через `scp` и импортируется командой `ssh -t … sudo ctr …`.

- Для каждого удалённого узла будут запрошены **пароль SSH** (если нет ключей) и
  **пароль sudo на узле**. Пароль нужно вводить несколько раз, это нормально.
- Переменные: `NODES` — список удалённых узлов (по умолчанию `"astra-worker1 astra-worker2"`),
  `SSH_USER` — пользователь для ssh (по умолчанию тот, кто вызвал sudo, иначе `kan`),
  `IMAGE` — образ (по умолчанию `rt-demo:1.0`). Пример:
  `sudo NODES="astra-worker1" SSH_USER=kan scripts/load-image.sh`.
- В манифестах стоит `imagePullPolicy: Never`, поэтому образ должен быть на **каждом** узле.
  После пересборки образа этот шаг нужно повторить.

### 4. Развёртывание

```bash
scripts/deploy.sh
```

Скрипт проверяет доступ к кластеру и выполняет `kubectl apply -f k8s/`. Затем он ждёт
`rollout status deploy/rt-launcher`, появления Job `bus-initializer` и его завершения
(`kubectl wait --for=condition=complete`), а также создания всех 30 Deployment'ов
worker'ов. В конце выводит `kubectl -n rt-system get pods -o wide` и адрес дашборда.

### 5. Дашборд

<http://192.168.122.60:10080/> (NodePort доступен на любом узле). Страница обновляется
каждые 3 с и показывает pod'ы (имя, узел, фаза, рестарты), живые worker'ы по heartbeat,
последние 50 событий шины и файлы в `/shared`.

> **Внимание:** порт 10080 входит в список «небезопасных» портов браузеров. Chrome, Edge и
> Firefox откажутся открывать `http://…:10080/` с ошибкой `ERR_UNSAFE_PORT` («This address is
> restricted»). `curl`, API и `scripts/demo.sh` при этом работают напрямую. Обходные пути для браузера:
>
> - проброс порта (рекомендуется), затем открыть `http://<адрес машины с kubectl>:8080/`
>   (или `http://localhost:8080/` на ней самой):
>   ```bash
>   kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080
>   ```
>   `--address 0.0.0.0` открывает API (без авторизации) на всех интерфейсах этой машины — так же,
>   как NodePort; для доступа только с неё самой уберите этот флаг (по умолчанию `127.0.0.1`).
> - Chrome/Chromium/Edge: запуск с флагом `--explicitly-allowed-ports=10080`;
> - Firefox: `about:config` → создать строковый параметр
>   `network.security.ports.banned.override` со значением `10080`.

### 6. Демонстрация

```bash
scripts/demo.sh                 # интерактивно: Enter — следующий шаг
DEMO_AUTO=1 scripts/demo.sh     # без пауз и без подтверждения teardown
```

Шаги сценария:

1. статус: `kubectl get pods -o wide`, сводка `/api/status`, `SCARD rt:workers`;
2. `echo | nc 192.168.122.95 10001` (а также 10002 и 10003), ответ `RT-SYSTEM-OK …`;
3. удаление pod'а `rt-worker-001` через API; Deployment пересоздаёт его, на шине видны `stopping` и `started`;
4. масштабирование 30 → 10 → 20;
5. broadcast `ping` (ответы `pong`) и `touch` (файлы `/shared/workers/*.touch`);
6. `ls /shared/workers` из двух pod'ов на разных узлах: содержимое одинаковое;
7. teardown (с подтверждением).

Переменные: `LAUNCHER_HOST` (по умолчанию 192.168.122.60), `NODE_IP` — узел для `nc`
(по умолчанию 192.168.122.95).

### 7. Удаление

```bash
scripts/teardown.sh             # всё в rt-system и сам namespace; PV остаётся
scripts/teardown.sh --all       # то же плюс PV rt-shared-pv
```

Сначала вызывается `POST /api/teardown`: launcher удаляет worker'ы, redis и Job. Если
launcher недоступен, те же объекты удаляются через `kubectl` по метке
`app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher`. Затем удаляются launcher, RBAC,
PVC и namespace. Данные в `/srv/rt-shared` на NFS-сервере сохраняются в любом случае (PV с
`persistentVolumeReclaimPolicy: Retain`). Если после `teardown.sh` без `--all` снова
запустить `deploy.sh`, он сам снимет старую привязку PV (состояние `Released`).

## HTTP API launcher'а

Базовый адрес: `http://192.168.122.60:10080`.

| Метод и путь | Тело | Действие |
|--------------|------|----------|
| `GET /` | — | HTML-дашборд |
| `GET /healthz` | — | `ok` (liveness/readiness) |
| `GET /api/status` | — | JSON: bootstrap, pod'ы, Deployment'ы worker'ов, живые worker'ы, события шины, файлы `/shared` |
| `POST /api/bootstrap` | — | повторный bootstrap (redis → Job → worker'ы); 409, если уже выполняется |
| `POST /api/workers` | `{"count": N}` | масштабирование: создать недостающие или удалить лишние worker'ы с конца |
| `DELETE /api/workers/<name>` | — | удалить Deployment и Service worker'а |
| `POST /api/pods/<pod>/delete` | — | удалить pod (Deployment пересоздаст его) |
| `POST /api/bus/broadcast` | `{"cmd": "ping"}` или `{"cmd": "touch"}` | команда всем worker'ам через `rt:commands` |
| `POST /api/teardown` | — | удалить всё с `part-of=rt-demo`, кроме самого launcher'а |

Примеры:

```bash
curl -s http://192.168.122.60:10080/api/status | python3 -m json.tool | less
curl -X POST -H 'Content-Type: application/json' -d '{"count":10}' http://192.168.122.60:10080/api/workers
curl -X POST -H 'Content-Type: application/json' -d '{"cmd":"ping"}' http://192.168.122.60:10080/api/bus/broadcast
```

## Конфигурация

Параметры задаются переменными окружения контейнера launcher'а в `k8s/30-launcher.yaml`.
Launcher передаёт их worker'ам и Job'у. После изменения нужно выполнить
`kubectl apply -f k8s/30-launcher.yaml`; launcher перезапустится и повторит bootstrap.

| Переменная | По умолчанию | Описание |
|------------|--------------|----------|
| `NAMESPACE` | `rt-system` (в манифесте берётся из `metadata.namespace`) | namespace для всех объектов |
| `IMAGE` | `rt-demo:1.0` | образ для redis, Job и worker'ов |
| `TOTAL_WORKERS` | `30` | число worker'ов при bootstrap |
| `BATCH_SIZE` | `5` | размер пачки при создании worker'ов |
| `BATCH_DELAY_SEC` | `0.5` | пауза между пачками, с |
| `PORT_WORKERS` | `3` | сколько первых worker'ов слушают TCP и получают NodePort |
| `BASE_PORT` | `10000` | worker *i* слушает порт `BASE_PORT + i` (10001, 10002, …) |
| `REDIS_HOST` | `redis-bus` | имя Service шины |
| `REDIS_PORT` | `6379` | порт Redis |
| `SHARED_DIR` | `/shared` | точка монтирования общей папки |
| `PVC_NAME` | `rt-shared` | PVC общей папки |

Ресурсы worker'а: requests cpu 10m / memory 32Mi, limit memory 128Mi.

## Проверка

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

| Симптом | Причина и решение |
|---------|-------------------|
| Браузер не открывает `http://…:10080/`: `ERR_UNSAFE_PORT`, «This address is restricted» | порт 10080 заблокирован в браузерах. Используйте `kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080` и `http://<хост>:8080/`, либо Chrome `--explicitly-allowed-ports=10080`, либо Firefox `about:config` → `network.security.ports.banned.override` = `10080`. `curl` работает без обхода |
| `deploy.sh`: «namespace rt-system ещё удаляется (Terminating)» | предыдущий teardown не завершился. `kubectl wait --for=delete namespace/rt-system --timeout=300s`, затем снова `scripts/deploy.sh` |
| Pod'ы висят в `ContainerCreating`, в `kubectl -n rt-system describe pod <pod>` ошибка `mount failed` / `bad option` / `wrong fs type` | на узле нет `nfs-common` или NFS-сервер не работает. Запустите `sudo scripts/setup-nfs.sh` и проверьте `showmount -e 192.168.122.60` с узла |
| `ErrImageNeverPull` | образа `rt-demo:1.0` нет в containerd на узле. Выполните `sudo scripts/load-image.sh`; проверка на узле: `sudo ctr -n k8s.io images ls \| grep rt-demo` |
| PVC `rt-shared` в `Pending` | PV не создан или остался в `Released` после teardown. `kubectl get pv rt-shared-pv`; `deploy.sh` снимает `claimRef` автоматически |
| Pod'ы в `Pending` с `Insufficient memory` или `OOMKilled` | не хватает памяти. Нужны оба шага: 1) уменьшите `TOTAL_WORKERS` в `k8s/30-launcher.yaml` (например, до 15) и выполните `kubectl apply -f k8s/30-launcher.yaml` — иначе после перезапуска launcher'а bootstrap снова создаст 30; 2) выполните `POST /api/workers {"count":15}` — bootstrap только создаёт недостающие worker'ы и не удаляет лишние, их удаляет именно этот вызов |
| `deploy.sh` долго ждёт Job `bus-initializer` | `kubectl -n rt-system logs deploy/rt-launcher`, `kubectl -n rt-system get pods`. Обычно redis-bus не стал готов из-за образа или памяти |
| Launcher в `CrashLoopBackOff` | `kubectl -n rt-system logs deploy/rt-launcher --previous`. Проверьте RBAC (`k8s/20-rbac.yaml`) и env-переменные |
| `nc` не отвечает | `kubectl -n rt-system get svc`: должны быть `rt-worker-001..003` с NodePort 10001–10003. Порт мог занять другой Service |
| На дашборде «Шина: down: …» | `kubectl -n rt-system get pods -l app=redis-bus`; worker'ы и launcher переподключаются к шине автоматически |

## Unit-тесты

```bash
python3 -m unittest discover -s tests
```

Тесты используют только stdlib и fake-объекты (`tests/fakes.py`). Пакеты redis, kubernetes
и flask на хосте не нужны: код импортирует их лениво.

## legacy/

`legacy/launcher_sim.py` (прежний хостовый симулятор) и `legacy/redis-test.yaml`
(`redis:7-alpine`) сохранены для истории. Они не используются: worker'ы теперь создаёт
launcher внутри кластера, а Redis запускается из образа `rt-demo:1.0`.
