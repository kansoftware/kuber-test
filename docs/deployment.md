# Руководство по развертыванию rt-demo

Документ описывает установку, проверку, обновление и удаление демо-приложения
rt-demo в кластере Kubernetes на Astra Linux 1.8. Здесь описано только то, что
реально делают скрипты `scripts/*.sh`, манифесты `k8s/*.yaml` и код
`app/rt_demo/`. Устройство кода описано в [developer.md](developer.md).

## Содержание

1. [Требования](#1-требования)
2. [Сеть и порты](#2-сеть-и-порты)
3. [Подготовка](#3-подготовка)
4. [Развертывание](#4-развертывание)
5. [Проверка после развертывания](#5-проверка-после-развертывания)
6. [Обновление образа и повторный деплой](#6-обновление-образа-и-повторный-деплой)
7. [Изменение параметров](#7-изменение-параметров)
8. [Удаление](#8-удаление)
9. [Диагностика](#9-диагностика)
10. [Безопасность](#10-безопасность)

---

## 1. Требования

### 1.1. Кластер и узлы

| Узел | Адрес | Роль | Что нужно на узле |
|------|-------|------|-------------------|
| `astra-58550` | 192.168.122.60 | control-plane, NFS-сервер, сборка образа | docker, образ `astralinux:1.8`, `kubectl` с доступом к кластеру, sudo |
| `astra-worker1` | 192.168.122.95 | worker | sudo, SSH-доступ с `astra-58550` |
| `astra-worker2` | 192.168.122.238 | worker | sudo, SSH-доступ с `astra-58550` |

Манифесты не задают nodeSelector/affinity: pod'ы размещает планировщик
Kubernetes. Для демонстрации общей папки (`demo.sh`, шаг 8) нужны Running
worker'ы минимум на двух разных узлах.

| Компонент | Версия |
|-----------|--------|
| ОС узлов | Astra Linux 1.8 |
| Kubernetes (kubeadm), API `https://192.168.122.60:6443` | v1.37 |
| Container runtime | containerd (образы в namespace `k8s.io`) |
| Базовый образ | `astralinux:1.8` |
| Python в образе | 3.11 (`python3` из репозитория Astra) |
| Пакеты в образе | `python3-redis` 4.3, `python3-kubernetes` 22.6, `python3-flask` 2.2, `redis-server` 7.0, `redis-tools`, `procps`, `netcat-openbsd` |

Пакеты ставятся только через apt из репозиториев Astra (`repository-main` из
базового образа и `repository-extended`, который подключает `Dockerfile`). pip
не используется. При сборке нужен доступ к `dl.astralinux.ru`.

### 1.2. Права и инструменты

- **root (sudo)** на всех трёх узлах: нужен для `scripts/setup-nfs.sh` и
  `scripts/load-image.sh`.
- **SSH** с `astra-58550` на `astra-worker1` и `astra-worker2` по паролю или по
  ключу. ssh выполняется от имени пользователя, вызвавшего `sudo` (его ключи и
  `known_hosts`).
- Пользователь, запускающий `build-image.sh`, должен входить в группу `docker`.
- Пользователь, запускающий `deploy.sh`, `demo.sh` и `teardown.sh`, должен иметь
  настроенный `kubectl` (`~/.kube/config`). root для этих скриптов не нужен.
- На машине, где запускается `demo.sh`: `curl`, `nc` (netcat), `python3`.
  `deploy.sh` и `teardown.sh` используют `curl`. `deploy.sh` читает
  `TOTAL_WORKERS` из `k8s/30-launcher.yaml` через `python3` с модулем PyYAML
  (`python3-yaml`); без них он предупреждает и ждёт 30 worker'ов.

### 1.3. Ресурсы

| Компонент | requests | limits |
|-----------|----------|--------|
| launcher (1 pod) | cpu 50m, memory 64Mi | memory 256Mi |
| worker (по умолчанию 30 pod'ов) | cpu 10m, memory 32Mi | memory 128Mi |
| redis-bus (1 pod) | не заданы | не заданы |
| bus-initializer (Job) | не заданы | не заданы |

Фактически worker занимает около 30–40 Mi. На 30 worker'ов, Redis и launcher
нужно примерно 1,5 Gi свободной памяти на узлах.

Общая папка: NFS-экспорт `/srv/rt-shared` на `astra-58550`, PV ёмкостью 1Gi.

---

## 2. Сеть и порты

| Порт | Тип | Объект | Назначение |
|------|-----|--------|------------|
| 10080 | NodePort | Service `rt-launcher` (→ 8080) | дашборд и HTTP API launcher'а |
| 10001, 10002, 10003 | NodePort | Service `rt-worker-001..003` | TCP-ответ worker'а `RT-SYSTEM-OK …` |
| 8080 | containerPort | pod launcher'а | Flask |
| 6379 | ClusterIP | Service `redis-bus` | Redis-шина (только внутри кластера; NetworkPolicy — см. 2.2) |
| 2049 | NFS | `astra-58550` | общая папка `/srv/rt-shared` |

Требования к сети:

- **Диапазон NodePort** кластера должен включать порты 10001–10003 и 10080.
  Кластер настроен на диапазон `10000-20000` (параметр kube-apiserver
  `--service-node-port-range=10000-20000`). Со стандартным диапазоном
  30000–32767 создание Service завершится ошибкой.
- Порты 10001–10003 и 10080 не должны быть заняты другими Service.
- NodePort доступен на адресе **любого** узла (192.168.122.60, .95, .238).
- Узлы должны видеть NFS-сервер 192.168.122.60 (другой сервер задаётся
  переменными `NFS_SERVER`/`NFS_PATH` скрипта `deploy.sh`, см. 4.1). Экспорт
  открыт для сети `192.168.122.0/24`.
- Диапазон NodePort кластера launcher знает из переменных `NODE_PORT_MIN` и
  `NODE_PORT_MAX` (по умолчанию 10000 и 20000, совпадают с
  `--service-node-port-range` этого кластера). При старте он проверяет, что
  порты worker'ов `BASE_PORT+1 … BASE_PORT+PORT_WORKERS` лежат в этом диапазоне
  (раздел 7). Если диапазон кластера другой, задайте эти переменные в
  `k8s/30-launcher.yaml`.

### 2.1. Браузер и порт 10080 (`ERR_UNSAFE_PORT`)

Порт 10080 входит в список «небезопасных» портов Chrome, Edge и Firefox. Браузер
откажется открыть `http://192.168.122.60:10080/` с ошибкой `ERR_UNSAFE_PORT`
(«This address is restricted»). `curl`, API, `deploy.sh`, `demo.sh` и
`teardown.sh` работают напрямую. Обходные пути для браузера:

1. Проброс порта (рекомендуется):

   ```bash
   kubectl -n rt-system port-forward --address 0.0.0.0 svc/rt-launcher 8080:8080
   ```

   Затем откройте `http://<адрес машины с kubectl>:8080/` (или
   `http://localhost:8080/` на ней самой). `--address 0.0.0.0` открывает API
   (без авторизации) на всех интерфейсах машины. Чтобы доступ был только с неё
   самой, уберите этот флаг: по умолчанию используется `127.0.0.1`.
2. Chrome, Chromium, Edge: запуск с флагом `--explicitly-allowed-ports=10080`.
3. Firefox: `about:config` → создать строковый параметр
   `network.security.ports.banned.override` со значением `10080`.

### 2.2. NetworkPolicy для Redis-шины

Redis-шина работает без пароля (`--protected-mode no`). `k8s/40-networkpolicy.yaml`
(NetworkPolicy `redis-bus-ingress`, применяется `deploy.sh` вместе с остальными
манифестами) разрешает входящие подключения к pod'ам `rt-demo/role=bus` только
на порт `redis` (6379) и только из pod'ов с меткой
`app.kubernetes.io/part-of=rt-demo` в namespace `rt-system`. Остальной входящий
трафик к шине запрещается; другие pod'ы политика не затрагивает.

**Важно: в этом кластере политика фактически не действует.** CNI кластера —
flannel (namespace `kube-flannel`), а flannel NetworkPolicy не применяет:
объект создаётся, но трафик не фильтруется. Политика оставлена как
декларативная мера (defence-in-depth). Она начнёт действовать, если поставить
CNI с поддержкой NetworkPolicy (Calico, Cilium, Canal и т. п.). Проверить, что
объект создан: `kubectl -n rt-system get networkpolicy`.

---

## 3. Подготовка

Все команды выполняются из корня репозитория на `astra-58550`. Порядок:
сборка образа → NFS → загрузка образа на узлы. Шаги 3.2 и 3.3 независимы.

### 3.1. Сборка образа: `scripts/build-image.sh`

Запускается обычным пользователем из группы docker, root не нужен.

```bash
scripts/build-image.sh
```

Что делает скрипт:

1. `docker build -t rt-demo:1.0 .` в корне репозитория. `Dockerfile`:
   - `FROM astralinux:1.8`;
   - подключает `repository-extended` (файл
     `/etc/apt/sources.list.d/astra-extended.list`);
   - `apt-get install` пакетов `python3`, `python3-redis`,
     `python3-kubernetes`, `python3-flask`, `redis-server`, `redis-tools`,
     `procps`, `netcat-openbsd`;
   - копирует `app/` в `/app`, `PYTHONPATH=/app`;
   - `CMD ["python3", "-m", "rt_demo.launcher"]`. Роль контейнера задаёт
     команда в манифесте.
   - В образ не попадают `tests/`, `k8s/`, `scripts/`, `legacy/`, `README.md`
     (см. `.dockerignore`).
2. Проверка: `docker run --rm rt-demo:1.0 python3 -c "import redis, kubernetes, flask, rt_demo.launcher"`.
3. Проверка: `docker run --rm rt-demo:1.0 redis-server --version`.

Переменная `IMAGE` задаёт имя образа (по умолчанию `rt-demo:1.0`). Если меняете
имя, его нужно поменять и в `k8s/30-launcher.yaml` (поле `image` и env `IMAGE`).

### 3.2. NFS: `sudo scripts/setup-nfs.sh`

```bash
sudo scripts/setup-nfs.sh
```

Скрипт требует root (иначе выходит с ошибкой). Шаги:

1. На локальном узле: `apt-get update`, `apt-get install -y nfs-kernel-server nfs-common`.
2. Создаёт `/srv/rt-shared` с правами `0777`.
3. Проверяет `/etc/exports`:
   - строка `/srv/rt-shared 192.168.122.0/24(rw,sync,no_subtree_check,no_root_squash)`
     уже есть — ничего не меняет;
   - каталог уже экспортируется **с другими параметрами** — выводит текущую и
     ожидаемую строку и завершается с ошибкой. Исправьте `/etc/exports` вручную
     и запустите скрипт снова;
   - строки нет — дописывает её.
4. Выполняет `systemctl enable --now nfs-server` (или `nfs-kernel-server`, если
   службы `nfs-server` нет) и `exportfs -ra`.
5. Для каждого узла из `NODES`, кроме локального, выполняет
   `ssh -t <SSH_USER>@<узел> 'sudo apt-get update && sudo apt-get install -y nfs-common'`.
6. Проверка: `showmount -e localhost`.

**Запросы при выполнении:**

- пароль sudo на `astra-58550` при запуске `sudo`;
- для каждого удалённого узла: **пароль SSH** (если нет ключей; одно
  мастер-соединение ControlMaster на узел, поэтому обычно пароль запрашивается
  один раз) и **пароль sudo на узле**.

Переменные:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `EXPORT_DIR` | `/srv/rt-shared` | экспортируемый каталог |
| `EXPORT_NET` | `192.168.122.0/24` | сеть клиентов NFS |
| `NODES` | `astra-worker1 astra-worker2` | удалённые узлы для `nfs-common` |
| `SSH_USER` | `$SUDO_USER`, иначе `kan` | пользователь ssh |

Пример: `sudo NODES="astra-worker1" SSH_USER=kan scripts/setup-nfs.sh`.
Повторный запуск безопасен.

`EXPORT_DIR` меняет только экспорт. Чтобы PV указывал на тот же каталог,
передайте его в `deploy.sh`: `NFS_PATH=<EXPORT_DIR> scripts/deploy.sh` (если
NFS-сервер не `192.168.122.60`, добавьте и `NFS_SERVER=<IP>`). Файл
`k8s/10-shared-storage.yaml` не редактируйте: `deploy.sh` подставляет
`NFS_SERVER`/`NFS_PATH` при применении, а сам файл не меняет (см.
[4.1](#41-scriptsdeploysh)).

### 3.3. Загрузка образа на узлы: `sudo scripts/load-image.sh`

В манифестах всех контейнеров стоит `imagePullPolicy: Never`: registry не
используется, и образ должен лежать в containerd **каждого** узла.

```bash
sudo scripts/load-image.sh
```

Скрипт требует root и команды `docker`, `ctr`, `ssh`, `scp`. Если образа
`rt-demo:1.0` нет в docker, выходит с подсказкой запустить `build-image.sh`.
Шаги:

Все вызовы `ctr` идут с явным сокетом `--address $CONTAINERD_ADDRESS`
(по умолчанию `/run/containerd/containerd.sock` — его использует kubelet на всех
узлах кластера). Без него `ctr` из пакета k3s (установлен, например, на
astra-worker1) ищет `/run/k3s/containerd/containerd.sock` и падает с ошибкой
`cannot access socket /run/k3s/containerd/containerd.sock`.

1. Локальный узел: проверяет, что сокет существует, затем
   `docker save rt-demo:1.0 | ctr --address … -n k8s.io images import -`
   и проверяет, что образ появился (`ctr … images ls -q | grep rt-demo`).
2. Если есть удалённые узлы, сохраняет образ во временный файл
   (`docker save -o …/rt-demo-image.tar`).
3. Для каждого удалённого узла:
   - `scp` файла в `<узел>:/tmp/rt-demo-image.tar`;
   - один вызов `ssh -t … "sudo sh -c '…'"`: проверка сокета, `ctr --address …
     -n k8s.io images import /tmp/rt-demo-image.tar`, удаление архива (в любом
     случае) и проверка `ctr … images ls | grep rt-demo`.

Образ передаётся файлом, а не через pipe (`docker save | ssh node sudo ctr import -`):
при запросе пароля sudo stdin был бы занят образом.

**Запросы при выполнении** для каждого удалённого узла: пароль SSH (если нет
ключей; ControlMaster держит соединение 120 с) и **пароль sudo на узле** — один
раз на узел.

Переменные:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `IMAGE` | `rt-demo:1.0` | образ docker |
| `NODES` | `astra-worker1 astra-worker2` | удалённые узлы |
| `SSH_USER` | `$SUDO_USER`, иначе `kan` | пользователь ssh/scp |
| `REMOTE_TAR` | `/tmp/rt-demo-image.tar` | временный файл на удалённом узле |
| `CONTAINERD_ADDRESS` | `/run/containerd/containerd.sock` | сокет containerd kubelet'а (на всех узлах одинаковый) |

Повторный запуск безопасен: `ctr import` перезаписывает образ.

---

## 4. Развертывание

### 4.1. `scripts/deploy.sh`

```bash
scripts/deploy.sh
```

Запускается обычным пользователем с `kubectl`. Шаги:

1. **Предварительные проверки.** `kubectl` есть в `PATH`, каталог `k8s/`
   существует, кластер отвечает (`kubectl version --request-timeout=10s`).
   Выводит напоминание про `load-image.sh` и `setup-nfs.sh`: без root скрипт не
   может проверить содержимое containerd.
2. **Namespace в состоянии `Terminating`** (после незавершённого teardown):
   скрипт завершается с подсказкой
   `kubectl wait --for=delete namespace/rt-system --timeout=300s`.
3. **PV в состоянии `Released`** (после `teardown.sh` без `--all`): снимает
   старую привязку командой
   `kubectl patch pv rt-shared-pv --type=merge -p '{"spec":{"claimRef":null}}'`.
4. **Применение манифестов:** `kubectl apply -f k8s/00-namespace.yaml`, затем
   `k8s/10-shared-storage.yaml` с подстановкой `NFS_SERVER`/`NFS_PATH` (через
   `sed` в `kubectl apply -f -`; сам файл не меняется), затем остальные файлы
   `k8s/*.yaml` (`20-rbac`, `30-launcher`, `40-networkpolicy`). Если подставить
   значения не удалось (в файле нет строк `server: 192.168.122.60` и
   `path: /srv/rt-shared`), скрипт завершается с ошибкой.
5. **Ожидание launcher'а:** `kubectl -n rt-system rollout status deploy/rt-launcher --timeout=180s`.
6. **Ожидание появления Job `bus-initializer`** (до `JOB_APPEAR_TIMEOUT` с).
   Если за `BOOTSTRAP_GRACE` с (по умолчанию 20) Job не появился, скрипт один
   раз вызывает `POST http://<LAUNCHER_HOST>:10080/api/bootstrap` с заголовком
   `X-RT-Demo: 1`. Это нужно,
   когда launcher уже работал (rollout ничего не перезапустил), а объекты демо
   были удалены через `POST /api/teardown`. Ответ `409` означает, что bootstrap
   уже идёт, это нормально.
7. **Ожидание завершения Job:** цикл `kubectl wait --for=condition=complete
   job/bus-initializer --timeout=30s` до `JOB_TIMEOUT` с. Цикл переживает
   пересоздание Job launcher'ом. Если у Job условие `Failed=True`, скрипт сразу
   завершается с ошибкой.
8. **Ожидание worker'ов:** раз в 3 с считает
   `kubectl -n rt-system get deploy -l rt-demo/role=worker`, пока их не станет
   `TOTAL_WORKERS` (до `WORKERS_TIMEOUT` с). Скрипт ждёт создания Deployment'ов,
   а не готовности pod'ов.
9. Выводит `kubectl -n rt-system get pods -o wide`, адрес дашборда и обходы
   `ERR_UNSAFE_PORT`.

Переменные `deploy.sh`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `TOTAL_WORKERS` | значение env `TOTAL_WORKERS` контейнера `launcher` из `k8s/30-launcher.yaml` (YAML разбирается `python3` + PyYAML, порядок ключей не важен), иначе 30 | сколько Deployment'ов worker'ов ждать; целое 0..200, иначе ошибка до любых действий |
| `LAUNCHER_HOST` | `192.168.122.60` | узел для вызова API и ссылки на дашборд |
| `NFS_SERVER` | `192.168.122.60` | NFS-сервер PV `rt-shared-pv` (IP или имя узла) |
| `NFS_PATH` | `/srv/rt-shared` | экспортируемый каталог (абсолютный путь из `[A-Za-z0-9._/-]`) |
| `JOB_APPEAR_TIMEOUT` | 180 | ожидание появления Job, с |
| `JOB_TIMEOUT` | 300 | ожидание завершения Job, с |
| `WORKERS_TIMEOUT` | 300 | ожидание создания worker'ов, с |
| `BOOTSTRAP_GRACE` | 20 | через сколько секунд без Job вызвать `POST /api/bootstrap` |

`NFS_SERVER` и `NFS_PATH` нужны, если NFS-экспорт находится не на
`192.168.122.60:/srv/rt-shared` (например, `NFS_SERVER=10.0.0.5
NFS_PATH=/export/rt scripts/deploy.sh`). `spec.nfs` у существующего PV менять
нельзя (Kubernetes отклонит `apply`), поэтому для смены сервера сначала
выполните `scripts/teardown.sh --all`. `scripts/setup-nfs.sh` настраивает
экспорт только на локальном узле (каталог задаётся его переменной `EXPORT_DIR`).

### 4.2. Кто какие объекты создаёт

Вручную, через `kubectl apply` из `deploy.sh`, создаются только объекты из `k8s/`:

| Файл | Объекты |
|------|---------|
| `k8s/00-namespace.yaml` | Namespace `rt-system` |
| `k8s/10-shared-storage.yaml` | PV `rt-shared-pv` (кластерный, NFS `192.168.122.60:/srv/rt-shared` либо `NFS_SERVER:NFS_PATH`, RWX, `Retain`, `mountOptions: hard, nfsvers=4`), PVC `rt-shared` |
| `k8s/20-rbac.yaml` | ServiceAccount, Role и RoleBinding `rt-launcher` (только нужные глаголы, см. [developer.md, раздел 6](developer.md#6-rbac)) |
| `k8s/30-launcher.yaml` | Deployment `rt-launcher` (1 реплика, `strategy: Recreate`, `allowPrivilegeEscalation: false`), Service `rt-launcher` (NodePort 10080) |
| `k8s/40-networkpolicy.yaml` | NetworkPolicy `redis-bus-ingress` (см. 2.2) |

Остальное создаёт **launcher** через Kubernetes API (in-cluster config,
ServiceAccount `rt-launcher`) при старте процесса (bootstrap):

| Шаг bootstrap | Объекты | Ожидание |
|---------------|---------|----------|
| 1. `redis` | Deployment и Service (ClusterIP) `redis-bus` | `readyReplicas >= 1`, до 180 с |
| 2. `bus-init` | удаляет старый Job `bus-initializer` (если есть) и создаёт новый | исчезновение старого Job до 60 с, `succeeded >= 1` до 300 с |
| 3. `workers` | Deployment `rt-worker-001` … `rt-worker-030`, Service NodePort `rt-worker-001..003` | пачки по `BATCH_SIZE` с паузой `BATCH_DELAY_SEC` |

Существующие объекты не дублируются: если объект уже есть (`409 Conflict`),
launcher читает текущий объект и заменяет его (replace) новым манифестом
(read-modify-replace). Из текущего объекта переносятся только поля Service
`spec.clusterIP`, `clusterIPs`, `ipFamilies` и `ipFamilyPolicy`; всё остальное,
в том числе список портов Service, становится точно таким, как в манифесте.
`resourceVersion` не передаётся: замена безусловная, поэтому постоянные
обновления status Deployment'а контроллером (рестарты pod'ов) не дают
`409 Conflict`. Если `409` всё же пришёл, чтение и замена повторяются, всего
до 3 попыток. Bootstrap создаёт недостающих worker'ов 1..`TOTAL_WORKERS` и **не
удаляет** лишних. Ход bootstrap виден в `GET /api/status` → `bootstrap.phase`:
`starting` → `redis` → `bus-init` → `workers` → `done` (или `error` /
`cancelled`). После `POST /api/teardown` фаза — `torn-down`.

Bootstrap запускается автоматически при каждом старте процесса launcher'а (новый
pod) и вручную через `POST /api/bootstrap`.

Каждый bootstrap пересоздаёт Job `bus-initializer`, а тот удаляет все ключи
`rt:*` в Redis. Так задумано и происходит и при **любом перезапуске launcher'а**
(сбой, `rollout restart`, удаление pod'а). Последствия: на время до следующего
heartbeat (не больше 5 с) `rt:workers` пуст и `workers_alive` на дашборде
меньше реального; затем каждый работающий worker заново регистрируется и
публикует лишнее событие `started` (pod'ы worker'ов при этом не
перезапускаются).

---

## 5. Проверка после развертывания

| # | Проверка | Команда | Ожидаемый результат |
|---|----------|---------|---------------------|
| 1 | Unit-тесты на хосте | `python3 -m unittest discover -s tests` | `OK` в конце вывода (тесты не требуют кластера; HTTP-тесты без flask пропускаются — полностью они выполняются в образе, см. [developer.md, раздел 9](developer.md#9-тестирование)) |
| 2 | Pod'ы | `kubectl -n rt-system get pods -o wide` | `redis-bus-…` Running, `bus-initializer-…` Completed, 30 `rt-worker-…` Running минимум на двух узлах, `rt-launcher-…` Running |
| 3 | Bootstrap | `curl -s http://192.168.122.60:10080/api/status \| python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["bootstrap"]["phase"], len(s["worker_deployments"]), len(s["workers_alive"]), s["bus"])'` | `done 30 30 ok` |
| 4 | TCP-ответ worker'а | `echo \| nc 192.168.122.95 10001` (также 10002, 10003) | `RT-SYSTEM-OK: Hello from rt-worker-001 pod=… node=… bus=ok shared_files=N` |
| 5 | Регистрация на шине | `kubectl -n rt-system exec deploy/redis-bus -- redis-cli SCARD rt:workers` | `30` |
| 6 | Общая папка | `kubectl -n rt-system exec <pod-A> -- ls /shared/workers` и то же для pod'а на другом узле | одинаковое содержимое: `rt-worker-NNN.log` (и `.touch` после broadcast touch) |
| 7 | Самовосстановление | `curl -X POST -H 'X-RT-Demo: 1' http://192.168.122.60:10080/api/pods/<pod>/delete` | на дашборде или в `/api/status` → `events`: `stopping`, через несколько секунд новый pod и событие `started` |
| 8 | Масштабирование | `curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":10}' http://192.168.122.60:10080/api/workers`, затем `{"count":30}` | 10 Deployment'ов `rt-worker-*`, затем снова 30 |
| 9 | Перезапуск launcher'а | `kubectl -n rt-system delete pod -l app=rt-launcher` | новый pod launcher'а проходит bootstrap до `done`, ресурсы не дублируются (по-прежнему 1 `redis-bus`, 30 worker'ов) |
| 10 | Удаление | `scripts/teardown.sh` | `kubectl get ns rt-system` → `NotFound`; PV `rt-shared-pv` остаётся (удаляется `--all`), данные в `/srv/rt-shared` сохраняются |

Пункты 2–8 и 10 по шагам выполняет `scripts/demo.sh` (интерактивно) или
`DEMO_AUTO=1 scripts/demo.sh` (без пауз). Масштабирование в `demo.sh` идёт от
фактического числа: 30 → 10 → 20.

### 5.1. `scripts/demo.sh`

**Preflight.** До первого шага скрипт проверяет, что демо готово:

- `bootstrap.phase` = `done`;
- Deployment `redis-bus` Ready, `bus` = `ok`;
- Deployment'ов worker'ов ровно `total_workers`;
- живых по heartbeat (`workers_alive`) не меньше `total_workers`.

Если не выполнено только последнее условие (так бывает сразу после
`deploy.sh`: он завершается, как только созданы Deployment'ы, а pod'ы ещё
стартуют; или pod'ы стартуют медленно), скрипт ждёт heartbeat до
`READY_TIMEOUT` секунд, bootstrap не предлагает и при успехе печатает
`preflight OK`. Если живые так и не появились, скрипт завершается с кодом 1:
«Deployment'ы есть, pod'ы не прислали heartbeat» — причину смотрите в
`kubectl -n rt-system get pods` и `kubectl -n rt-system describe pod <имя>`.
Bootstrap в этом случае не запускается: структурно всё на месте, и он бы не
помог.

Bootstrap предлагается только при структурной причине: фаза не `done`
(например, после `POST /api/teardown` — `torn-down`), `redis-bus` нет или не
Ready, шина недоступна, Deployment'ов worker'ов не `total_workers`. Скрипт
перечисляет невыполненные условия, показывает состояние и спрашивает,
выполнить ли `POST /api/bootstrap` (при `DEMO_AUTO=1` выполняет без вопроса).
Если bootstrap уже идёт, скрипт просто ждёт. Готовности ждёт до
`READY_TIMEOUT` секунд. При отказе или таймауте `demo.sh` завершается с
кодом 1.

**Шаги:**

1. статус: pod'ы, сводка `/api/status`, `SCARD rt:workers`;
2. `nc` на NodePort 10001..10003;
3. удаление pod'а `rt-worker-001` и его пересоздание;
4. масштабирование до 10;
5. масштабирование до 20;
6. broadcast `ping`;
7. broadcast `touch`;
8. `ls /shared/workers` из pod'ов на двух разных узлах;
9. teardown через `scripts/teardown.sh`.

**Проверки.** По каждой проверке печатается `✓` или `✗`:

| Шаг | Проверка |
|-----|----------|
| 3 | от `rt-worker-001` пришли новые события `stopping` и `started`; `started` засчитывается только от pod'а, отличного от удалённого (ожидание до `EVENT_WAIT` секунд) |
| 4–5 | число Deployment'ов worker'ов равно цели |
| 6–7 | перед broadcast живых по heartbeat не меньше цели масштабирования (20; ожидание до `ALIVE_WAIT` секунд) |
| 6 | все worker'ы, живые на момент команды, ответили `pong` (ожидание до `REPLY_WAIT` секунд) |
| 7 | то же для `touched` |
| любой `POST` | успешный HTTP-ответ (например, `503` у broadcast или `409` у `/api/workers` — `✗`) |

Критерий «живых достаточно» везде один: живых по heartbeat не меньше цели
(в preflight — `total_workers`, после масштабирования и перед broadcast —
цель масштабирования).

Ответы на broadcast сравниваются по именам. Непосредственно перед командой
скрипт запоминает имена из `workers_alive` и ждёт, пока среди worker'ов новых
событий `pong`/`touched` окажутся все эти имена. Не ответившие перечисляются
и дают `✗`. Лишние ответившие (например, pod, завершающийся после
уменьшения: его heartbeat-ключ живёт ещё до 15 с) выводятся примечанием и
ошибкой не считаются.

Новыми считаются только события с `seq` больше `events_seq`. Это значение
скрипт берёт из `/api/status` перед командой вместе с `events_epoch`. `seq` —
номер приёма события в launcher'е, он не зависит от часов узлов. Поэтому
события из буфера, оставшиеся от прошлого прогона, не засчитываются. Если
`events_epoch` сменился, launcher перезапущен и считает заново — новыми
считаются все события буфера (одного сравнения `seq` мало: новый launcher
мог уже набрать столько же событий). Если `/api/status` при запоминании
недоступен, события не засчитываются (`✗`), и скрипт их не ждёт.

При `✗` сценарий не прерывается. В конце печатается `Проверок: N, ошибок: M`
и список проваленных проверок. Код выхода — 1, если были `✗`, иначе 0. Время
событий и текущее время выводятся в UTC, как и `ls` внутри pod'ов.

Переменные `demo.sh`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `LAUNCHER_HOST` | `192.168.122.60` | узел с NodePort 10080 launcher'а |
| `NODE_IP` | `192.168.122.95` | узел для `nc` на NodePort 10001..10003 |
| `DEMO_AUTO` | `0` | `1` — без пауз; bootstrap в preflight и teardown без подтверждения |
| `DEMO_TEARDOWN` | `1` | `0` — пропустить teardown на шаге 9 |
| `READY_TIMEOUT` | `300` | ожидание готовности в preflight (heartbeat без bootstrap или после bootstrap), секунд |
| `ALIVE_WAIT` | `60` | ожидание heartbeat от worker'ов после масштабирования и перед broadcast на шагах 6–7, секунд |
| `EVENT_WAIT` | `30` | ожидание `stopping`/`started` на шаге 3, секунд |
| `REPLY_WAIT` | `10` | ожидание `pong`/`touched` на шагах 6–7, секунд |
| `LOG_DIR` | `/tmp` | передаётся в `teardown.sh`: каталог для логов launcher'а |

Без кластера `demo.sh` и `teardown.sh` можно проверить stub-тестом
`tests/scripts/test_demo_stub.sh` (см. [developer.md, раздел 9](developer.md#9-тестирование)).

---

## 6. Обновление образа и повторный деплой

### 6.1. Как ведёт себя launcher при повторном bootstrap

Это важно для обновления образа. Тег образа не меняется (`rt-demo:1.0`), поэтому
повторный bootstrap не перезапускает существующие pod'ы:

- `ensure()` при `409` выполняет **replace** Deployment тем же манифестом. Шаблон
  pod'а не меняется, поэтому Deployment-контроллер **не пересоздаёт** pod'ы
  `redis-bus` и `rt-worker-*`. Они продолжают работать со старым образом.
- Service при `409` тоже заменяется (replace) новым манифестом; `clusterIP`
  сохраняется, а порты становятся точно такими, как в манифесте.
- Job `bus-initializer` всегда удаляется и создаётся заново, поэтому он
  запускается на новом образе. Он очищает ключи `rt:*`. Работающие worker'ы
  заново регистрируются на шине при следующем heartbeat (не позже чем через 5 с)
  и снова публикуют `started`.

### 6.2. Порядок обновления

```bash
scripts/build-image.sh                            # 1. новый образ в docker
sudo scripts/load-image.sh                        # 2. импорт в containerd всех узлов
kubectl -n rt-system rollout restart deploy/rt-launcher        # 3. новый launcher
kubectl -n rt-system rollout status  deploy/rt-launcher
kubectl -n rt-system rollout restart deploy -l rt-demo/role=worker  # 4. worker'ы
kubectl -n rt-system rollout restart deploy/redis-bus           # 5. (при необходимости) Redis
```

- Шаг 3 перезапускает launcher (`strategy: Recreate`). Новый процесс выполняет
  bootstrap, пересоздаёт Job `bus-initializer` и дозаполняет недостающих
  worker'ов. Сами worker'ы и redis он не перезапускает (см. 6.1).
- Шаг 4 нужен, чтобы pod'ы worker'ов пересоздались на новом образе
  (`imagePullPolicy: Never`, тег тот же). Вместо него можно выполнить
  `POST /api/workers {"count":0}`, а затем `{"count":30}`: Deployment'ы будут
  удалены и созданы заново.
- Шаг 5 нужен, только если изменилась часть образа, от которой зависит Redis.
  Redis работает без сохранения на диск, поэтому после перезапуска шина пуста.
  Worker'ы сами перерегистрируются на следующем heartbeat.
- `kubectl rollout restart` добавляет в шаблон pod'а аннотацию
  `kubectl.kubernetes.io/restartedAt`. Launcher при следующем bootstrap
  заменяет Deployment своим манифестом без этой аннотации, и это вызывает ещё
  один rollout worker'ов. Поведение безвредно: worker'ы последовательно
  пересоздаются.

Проверка: `kubectl -n rt-system get pods -o wide` (свежий `AGE` у pod'ов) и
пункты раздела [5](#5-проверка-после-развертывания).

### 6.3. Повторный запуск `deploy.sh`

`scripts/deploy.sh` можно запускать повторно. `kubectl apply` без изменений в
манифестах не перезапускает launcher. Если Job `bus-initializer` уже есть,
скрипт дождётся его `Complete` и пересчитает worker'ов. Если объекты демо были
удалены через API (`POST /api/teardown`), скрипт сам вызовет
`POST /api/bootstrap` (см. шаг 6 в разделе 4.1).

---

## 7. Изменение параметров

Параметры задаются env-переменными контейнера launcher'а в
`k8s/30-launcher.yaml`. Пустое значение или отсутствие переменной означает
значение по умолчанию. Значения проверяются при старте процесса
(`Config.from_env`). Ошибка — это `ValueError` с русским сообщением, в котором
названа переменная: pod launcher'а уходит в `CrashLoopBackOff`, причина видна в
`kubectl -n rt-system logs deploy/rt-launcher`. Проверяется:

- числа: не число или отрицательное — ошибка; `BATCH_SIZE`, `BASE_PORT`,
  `NODE_PORT_MIN`, `NODE_PORT_MAX` — не меньше 1;
- `TOTAL_WORKERS` в 0..200 (предел `rt_demo.config.MAX_WORKERS`; он же
  ограничивает `count` в `POST /api/workers`);
- `PORT_WORKERS` в 0..`TOTAL_WORKERS`;
- `REDIS_PORT`, `NODE_PORT_MIN`, `NODE_PORT_MAX` в 1..65535 и
  `NODE_PORT_MIN` ≤ `NODE_PORT_MAX`;
- если `PORT_WORKERS` > 0: порты worker'ов `BASE_PORT+1 … BASE_PORT+PORT_WORKERS`
  лежат в `NODE_PORT_MIN … NODE_PORT_MAX`.

| Переменная | По умолчанию | В манифесте | Описание | Кто использует |
|------------|--------------|-------------|----------|----------------|
| `NAMESPACE` | `rt-system` | из `metadata.namespace` (downward API) | namespace всех объектов | launcher |
| `IMAGE` | `rt-demo:1.0` | `rt-demo:1.0` | образ redis, Job и worker'ов | launcher → манифесты |
| `TOTAL_WORKERS` | `30` | `30` | число worker'ов при bootstrap (также читается `deploy.sh`) | launcher |
| `BATCH_SIZE` | `5` | `5` | размер пачки при создании worker'ов (≥ 1) | launcher |
| `BATCH_DELAY_SEC` | `0.5` | `0.5` | пауза между пачками, с | launcher |
| `PORT_WORKERS` | `3` | `3` | сколько первых worker'ов слушают TCP и получают NodePort | launcher → манифесты |
| `BASE_PORT` | `10000` | не задан | worker *i* слушает `BASE_PORT + i` (он же nodePort) | launcher → манифесты |
| `REDIS_HOST` | `redis-bus` | `redis-bus` | адрес шины | launcher; передаётся Job и worker'ам |
| `REDIS_PORT` | `6379` | не задан | порт Redis | launcher; передаётся Job и worker'ам |
| `SHARED_DIR` | `/shared` | `/shared` | точка монтирования общей папки | launcher; передаётся Job и worker'ам |
| `PVC_NAME` | `rt-shared` | не задан | PVC общей папки в pod'ах Job и worker'ов | launcher → манифесты |
| `NODE_PORT_MIN` | `10000` | не задан | нижняя граница диапазона NodePort кластера (`--service-node-port-range`); только для проверки `BASE_PORT`/`PORT_WORKERS` | launcher |
| `NODE_PORT_MAX` | `20000` | не задан | верхняя граница диапазона NodePort кластера | launcher |

Job и worker'ы получают через env только `REDIS_HOST`, `REDIS_PORT`,
`SHARED_DIR` и `POD_NAME`/`NODE_NAME` (downward API), а worker'ы ещё
`WORKER_NAME` и `LISTEN_PORT`. Остальные параметры влияют на манифесты, которые
строит launcher.

Порядок изменения:

```bash
$EDITOR k8s/30-launcher.yaml
kubectl apply -f k8s/30-launcher.yaml          # шаблон изменился → launcher пересоздаётся → bootstrap
```

Особенности:

- **Уменьшение `TOTAL_WORKERS`** не удаляет лишних worker'ов: bootstrap только
  создаёт недостающих. Выполните также
  `curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":15}' http://192.168.122.60:10080/api/workers`.
- **Изменение параметров, попадающих в манифест worker'а** (`IMAGE`,
  `REDIS_HOST`, `REDIS_PORT`, `SHARED_DIR`, `PVC_NAME`, `BASE_PORT`,
  `PORT_WORKERS`) приводит к тому, что replace Deployment'ов меняет шаблон
  pod'а, и worker'ы перезапускаются.
- **Уменьшение `PORT_WORKERS`** не удаляет Service уже существующих worker'ов с
  номерами больше нового значения. Удалите их вручную:
  `kubectl -n rt-system delete svc rt-worker-003`.
- Параметры, которых нет в манифесте (`BASE_PORT`, `REDIS_PORT`, `PVC_NAME`,
  `NODE_PORT_MIN`, `NODE_PORT_MAX`), добавляются в `env` контейнера launcher'а.
- Ресурсы worker'а (requests/limits) заданы в коде
  (`app/rt_demo/manifests.py`, `worker_deployment`). Чтобы их изменить, нужно
  пересобрать образ.

---

## 8. Удаление

```bash
scripts/teardown.sh             # всё в rt-system и сам namespace; PV остаётся
scripts/teardown.sh --all       # то же плюс PV rt-shared-pv
```

Шаги `teardown.sh` (если namespace `rt-system` существует):

0. Логи launcher'а (`kubectl logs deploy/rt-launcher --all-containers
   --timestamps`) сохраняются в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log`.
   Если контейнер перезапускался, логи предыдущего (`--previous`) сохраняются
   в `rt-launcher-<время UTC>-previous.log`. Иначе логи пропали бы вместе с
   namespace. Если сохранить не удалось, выводится только предупреждение.
1. `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/teardown`
   (таймаут 90 с). Launcher отменяет идущий bootstrap и **ждёт, пока его поток
   остановится** (до 60 с; bootstrap проверяет отмену между шагами и при каждом
   опросе в ожиданиях, раз в 2 с). Только после этого он удаляет все
   Deployment, Service и Job с меткой `app.kubernetes.io/part-of=rt-demo`,
   кроме объектов с `rt-demo/role=launcher`: так bootstrap не успеет создать
   объект после удаления. Если bootstrap не остановился за 60 с, launcher
   ничего не удаляет и отвечает `409` («bootstrap ещё выполняется»); скрипт
   повторяет запрос через 5 с, всего до `TEARDOWN_RETRIES` попыток. Если
   launcher недоступен, вернул другую ошибку или 409 после всех попыток, скрипт
   выводит предупреждение и переходит к шагу 2.
2. Подстраховка (и основной путь без launcher'а):
   `kubectl -n rt-system delete deploy,svc,job -l 'app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher' --ignore-not-found --wait=false`.
3. `kubectl delete -f k8s/30-launcher.yaml -f k8s/20-rbac.yaml -f k8s/40-networkpolicy.yaml`
   и `kubectl -n rt-system delete pvc rt-shared`.
4. Ожидание исчезновения всех pod'ов в `rt-system` (до `WAIT_TIMEOUT` с, по
   умолчанию 180). По таймауту выводится предупреждение, и скрипт продолжает
   работу.
5. `kubectl delete -f k8s/00-namespace.yaml --timeout=<WAIT_TIMEOUT>s`.
6. С `--all`: `kubectl delete pv rt-shared-pv`. Без `--all` выводится
   подсказка, как удалить PV.

Переменные: `LAUNCHER_HOST` (по умолчанию 192.168.122.60), `WAIT_TIMEOUT` (с,
по умолчанию 180), `TEARDOWN_RETRIES` (попыток `POST /api/teardown` при `409`,
по умолчанию 3), `LOG_DIR` (каталог для логов launcher'а, по умолчанию `/tmp`).

**Данные.** У PV задано `persistentVolumeReclaimPolicy: Retain`, поэтому файлы
в `/srv/rt-shared` на `astra-58550` (`events.log`, `workers/*.log`,
`workers/*.touch`, `demo-note.txt`) сохраняются в любом случае. Удаляются они
только вручную: `sudo rm -rf /srv/rt-shared/*`.

`events.log`, записанный версиями без блокировки записей, может содержать
NUL-байты и обрывки строк: pod'ы с разных узлов писали в него одновременно, а
`O_APPEND` на NFS не атомарен. Сейчас каждая строка пишется под `fcntl.lockf`
(см. [developer.md, 3.2](developer.md#32-commonpy)). Старый файл
`bus-initializer` не чистит, а только дописывает, поэтому при необходимости
очистите его вручную: `sudo truncate -s0 /srv/rt-shared/events.log`.

После `teardown.sh` без `--all` PV остаётся в состоянии `Released`. Следующий
`deploy.sh` сам снимет старую привязку (`claimRef`).

Образ `rt-demo:1.0` в containerd узлов не удаляется. Удалить его можно на
каждом узле командой `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images rm docker.io/library/rt-demo:1.0`
(точное имя см. в `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images ls | grep rt-demo`). NFS-сервер и
строка в `/etc/exports` также остаются.

Удаление только объектов демо без удаления launcher'а: кнопка «Teardown» на
дашборде или `curl -X POST -H 'X-RT-Demo: 1' http://192.168.122.60:10080/api/teardown`. После
этого `bootstrap.phase` = `torn-down`, а `POST /api/workers`, которому
пришлось бы создавать worker'ов, отвечает `409` «шина не развёрнута,
выполните POST /api/bootstrap»: worker'ы без шины не создаются. Уменьшение
(в том числе до 0) без шины разрешено. Повторно создать объекты можно через `POST /api/bootstrap`.

---

## 9. Диагностика

Общие команды:

```bash
kubectl -n rt-system get pods -o wide
kubectl -n rt-system logs deploy/rt-launcher            # bootstrap, ошибки API
kubectl -n rt-system logs job/bus-initializer
kubectl -n rt-system logs deploy/rt-worker-001
kubectl -n rt-system describe pod <pod>
curl -s http://192.168.122.60:10080/api/status | python3 -m json.tool | less
kubectl -n rt-system exec deploy/redis-bus -- redis-cli SMEMBERS rt:workers
kubectl -n rt-system exec deploy/redis-bus -- redis-cli SUBSCRIBE rt:events   # Ctrl+C — выход
```

| Симптом | Причина и решение |
|---------|-------------------|
| Браузер не открывает `http://…:10080/`: `ERR_UNSAFE_PORT`, «This address is restricted» | Порт 10080 заблокирован в браузерах. Обходы описаны в разделе [2.1](#21-браузер-и-порт-10080-err_unsafe_port). `curl` работает без обхода |
| `deploy.sh`: «кластер недоступен через kubectl» | Проверьте `~/.kube/config` и `kubectl get nodes` |
| `deploy.sh`: «namespace rt-system ещё удаляется (Terminating)» | Предыдущий teardown не завершился. Выполните `kubectl wait --for=delete namespace/rt-system --timeout=300s`, затем снова `scripts/deploy.sh` |
| Ошибка создания Service: `provided port is not in the valid range` | Диапазон NodePort кластера не включает 10001–10003/10080. Нужен `--service-node-port-range=10000-20000` у kube-apiserver |
| Ошибка создания Service: `provided port is already allocated` | NodePort занят другим Service. Найдите его: `kubectl get svc -A \| grep -E '1000[1-3]\|10080'` |
| Pod'ы в `ErrImageNeverPull` | Образа `rt-demo:1.0` нет в containerd на узле. Выполните `sudo scripts/load-image.sh`. Проверка на узле: `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images ls \| grep rt-demo` |
| `load-image.sh`: `cannot access socket /run/k3s/containerd/containerd.sock` | На узле `ctr` из пакета k3s ищет чужой сокет. Скрипт передаёт `--address $CONTAINERD_ADDRESS` (по умолчанию `/run/containerd/containerd.sock`); если kubelet использует другой сокет — задайте его: `sudo CONTAINERD_ADDRESS=… scripts/load-image.sh` |
| Pod'ы висят в `ContainerCreating`, в `describe pod` ошибка `mount failed` / `bad option` / `wrong fs type` | На узле нет `nfs-common` или NFS-сервер не работает. Запустите `sudo scripts/setup-nfs.sh` и проверьте с узла `showmount -e 192.168.122.60` |
| PVC `rt-shared` в `Pending` | PV не создан или остался в `Released`. Проверьте `kubectl get pv rt-shared-pv`. `deploy.sh` снимает `claimRef` автоматически, вручную: `kubectl patch pv rt-shared-pv --type=merge -p '{"spec":{"claimRef":null}}'` |
| Pod'ы в `Pending` с `Insufficient memory` или `OOMKilled` | Не хватает памяти. Нужны оба шага: 1) уменьшите `TOTAL_WORKERS` в `k8s/30-launcher.yaml` (например, до 15) и выполните `kubectl apply -f k8s/30-launcher.yaml`, иначе после перезапуска launcher'а bootstrap снова создаст 30; 2) выполните `POST /api/workers {"count":15}`: bootstrap не удаляет лишних worker'ов, их удаляет только этот вызов |
| `deploy.sh` долго ждёт Job `bus-initializer` | Обычно redis-bus не стал готов из-за образа или памяти. Смотрите `kubectl -n rt-system logs deploy/rt-launcher` и `kubectl -n rt-system get pods`. Если объекты удалялись через API, выполните `curl -X POST -H 'X-RT-Demo: 1' http://192.168.122.60:10080/api/bootstrap` |
| Job `bus-initializer` `Failed` | `kubectl -n rt-system logs job/bus-initializer`. Обычно это `redis не ответил на PING за 120 с` (выход 1, Job перезапускает pod до `backoffLimit: 6`) или ошибка записи в `/shared` |
| `/api/status`: `bootstrap.phase = error` | Текст ошибки находится в `bootstrap.error` и на дашборде. Устраните причину и выполните `POST /api/bootstrap` (кнопка «Bootstrap») |
| Launcher в `CrashLoopBackOff` | Смотрите `kubectl -n rt-system logs deploy/rt-launcher --previous`. Проверьте RBAC (`k8s/20-rbac.yaml`) и env-переменные: некорректное значение или нарушение ограничений (раздел 7, например `TOTAL_WORKERS` > 200 или порты worker'ов вне `NODE_PORT_MIN…NODE_PORT_MAX`) даёт `ValueError` с именем переменной при старте |
| В `/api/status` поле `k8s_error` содержит `403 Forbidden` | Не хватает прав у ServiceAccount `rt-launcher`. Выполните `kubectl apply -f k8s/20-rbac.yaml` |
| `nc` не отвечает | `kubectl -n rt-system get svc`: должны быть `rt-worker-001..003` с NodePort 10001–10003. Проверьте, что pod worker'а Running |
| Ответ `nc` содержит `bus=down` | Worker не достучался до Redis. Проверьте `kubectl -n rt-system get pods -l app=redis-bus`. Worker переподключается сам |
| На дашборде «Шина: down: …» | Смотрите `kubectl -n rt-system get pods -l app=redis-bus`. Worker'ы и launcher переподключаются к шине автоматически |
| Шина `down`, живых по heartbeat 0, `bootstrap.phase` = `torn-down` (или `kubectl -n rt-system get deploy redis-bus` → `NotFound`) | Шину удалил teardown (`POST /api/teardown`, кнопка «Teardown»). Выполните `curl -X POST -H 'X-RT-Demo: 1' http://192.168.122.60:10080/api/bootstrap` (кнопка «Bootstrap»). `demo.sh` в preflight предлагает это сам |
| `POST /api/workers` → `409` «шина не развёрнута, выполните POST /api/bootstrap» | Нет Deployment `redis-bus`, а запрос создал бы worker'ов: без шины они не создаются (ничего не создаётся и не удаляется). Уменьшение без шины разрешено. Выполните `POST /api/bootstrap` |
| `POST /api/bus/broadcast` → 503 «шина недоступна: … Если шина не развёрнута, выполните POST /api/bootstrap» | Шина недоступна. Причины те же, что в двух предыдущих строках |
| `demo.sh` завершился с кодом 1 | Были проваленные проверки (`✗`) или preflight не дождался готовности. Список `✗` — в конце вывода после `Проверок: N, ошибок: M` |
| Логи launcher'а нужны после teardown | `teardown.sh` сохранил их в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log` (и `…-previous.log`) |
| В `/srv/rt-shared/events.log` NUL-байты, пропавшие строки | Файл записан версией без блокировки записей. Очистите: `sudo truncate -s0 /srv/rt-shared/events.log` (раздел [8](#8-удаление)) |
| Изменяющий запрос (`curl -X POST …`) → `403` «изменяющий запрос требует заголовок X-RT-Demo: 1» | Добавьте `-H 'X-RT-Demo: 1'` (раздел [10](#10-безопасность)) |
| `POST /api/teardown` → `409` «bootstrap ещё выполняется» | Bootstrap не остановился за 60 с (например, завис вызов Kubernetes API). Повторите teardown; `teardown.sh` повторяет сам |
| На дашборде «Общая папка недоступна: NFS не отвечает…» | Фоновый поток launcher'а не смог прочитать `/shared` больше 10 с (в `/api/status` → `shared.available = false`, причина в `shared.unavailable`); показан последний известный список. Проверьте NFS-сервер (`showmount -e 192.168.122.60`) и `kubectl -n rt-system describe pod -l app=rt-launcher`. Дашборд и API при этом работают |
| API вернул `500 {"error": …}` | Непредвиденная ошибка в launcher'е; трассировка в `kubectl -n rt-system logs deploy/rt-launcher` |
| Число живых worker'ов на дашборде меньше числа pod'ов | Heartbeat (`rt:hb:<name>`, TTL 15 с) не обновляется. Смотрите `kubectl -n rt-system logs deploy/rt-worker-NNN` |
| Узел упал, pod'ы worker'ов долго не переезжают | Worker'ы терпят taint'ы `not-ready`/`unreachable` 10 с, затем вытесняются. Если pod'ы не переехали, проверьте `kubectl get nodes` и свободную память на оставшихся узлах |

---

## 10. Безопасность

Демо рассчитано на изолированную учебную сеть. Что сделано и чего нет:

- **Нет аутентификации и TLS.** HTTP API и дашборд доступны по HTTP любому, кто
  видит NodePort 10080 на любом узле (или проброс `port-forward --address
  0.0.0.0`). Такой пользователь может масштабировать worker'ов, удалять pod'ы и
  выполнять teardown.
- **Заголовок `X-RT-Demo: 1` — только защита от CSRF.** Каждый изменяющий
  запрос (`POST`/`DELETE`: `/api/bootstrap`, `/api/workers`,
  `/api/workers/<name>`, `/api/pods/<pod>/delete`, `/api/bus/broadcast`,
  `/api/teardown`) без этого заголовка получает `403`. Цель — не дать чужой
  веб-странице, открытой в браузере пользователя, вызвать API: браузер не
  добавит такой заголовок к форме, а `fetch` с ним с чужого сайта требует
  CORS-preflight, который launcher не разрешает. Это **не аутентификация**:
  `curl` или любой клиент в сети добавит заголовок сам. Дашборд отправляет его
  автоматически, скрипты `deploy.sh`, `demo.sh`, `teardown.sh` — тоже.
  `GET` (`/`, `/api/status`, `/healthz`) заголовка не требуют.
- **HTTP-сервер — встроенный сервер werkzeug** (`app.run(threaded=True)`,
  Flask development server). Для одного launcher'а в демо его достаточно, для
  production он не предназначен (в логе pod'а при старте есть предупреждение
  werkzeug).
- **Redis без пароля.** Доступ к шине ограничен NetworkPolicy
  `redis-bus-ingress` (раздел [2.2](#22-networkpolicy-для-redis-шины)), но
  flannel этого кластера её не применяет.
- **RBAC.** ServiceAccount `rt-launcher` получает в namespace `rt-system`
  только глаголы, которые вызывает код (см.
  [developer.md, раздел 6](developer.md#6-rbac)); ClusterRole нет.
- **securityContext.** У всех контейнеров (launcher в `k8s/30-launcher.yaml`;
  redis-bus, bus-initializer и worker'ы, которые строит `manifests.py`) задано
  `allowPrivilegeEscalation: false`. Возможное дальнейшее усиление —
  `readOnlyRootFilesystem: true` (запись идёт только в `/shared`, но Redis,
  Python и прочие процессы могут писать во временные каталоги). Оно на
  кластере не проверялось и поэтому не включено; при включении может
  понадобиться `emptyDir` для `/tmp`.
- **Worker TCP (NodePort 10001–10003).** Каждое подключение обслуживается не
  дольше 2 с суммарно и одновременно — не больше 16; лишние подключения
  закрываются сразу без ответа. Медленный клиент не держит поток worker'а.
