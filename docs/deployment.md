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

Топология фиксированная: 1 control-plane + 2 worker. Имена и адреса узлов задаются
в `cluster.env` (раздел [3.0](#30-конфигурация-стенда-clusterenv)), встроенных
значений в скриптах нет. Таблица — **пример (значения `cluster.env.example`)**:

| Узел (ключ cluster.env) | Адрес (пример) | Роль | Что нужно на узле |
|------|-------|------|-------------------|
| `CONTROL_HOST` = `astra-58550` | `CONTROL_IP` = 192.168.122.60 | control-plane, NFS-сервер, сборка образа | docker, образ `astralinux:1.8`, `kubectl` с доступом к кластеру, sudo |
| `WORKER1_HOST` = `astra-worker1` | `WORKER1_IP` = 192.168.122.95 | worker | sudo, SSH-доступ с control-plane узла |
| `WORKER2_HOST` = `astra-worker2` | `WORKER2_IP` = 192.168.122.238 | worker | sudo, SSH-доступ с control-plane узла |

Манифесты не задают nodeSelector/affinity: поды размещает планировщик
Kubernetes. Для демонстрации общей папки (`demo.sh`, шаг 8) нужны Running
воркеры минимум на двух разных узлах.

| Компонент | Версия |
|-----------|--------|
| ОС узлов | Astra Linux 1.8 |
| Kubernetes (kubeadm), API `https://<CONTROL_IP>:6443` | v1.37 |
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
- **SSH** с control-plane узла на `WORKER1_HOST` и `WORKER2_HOST` под пользователем
  `SSH_USER` по паролю или по ключу. ssh выполняется от имени пользователя,
  вызвавшего `sudo` (его ключи и `known_hosts`).
- Пользователь, запускающий `build-image.sh`, должен входить в группу `docker`.
- Пользователь, запускающий `deploy.sh`, `demo.sh` и `teardown.sh`, должен иметь
  настроенный `kubectl` (`~/.kube/config`). root для этих скриптов не нужен.
- На машине, где запускаются `deploy.sh`, `demo.sh` и `teardown.sh`: `kubectl` и
  `python3` версии 3.11 или новее. Скрипты — тонкие обёртки над
  `python3 -E scripts/rt-ops.py <команда>` (пакет `scripts/rt_ops`, только
  stdlib): HTTP-запросы к лаунчеру выполняет `urllib`, проверку TCP — `socket`,
  поэтому `curl` и `nc` (netcat) не нужны. Модуль PyYAML (`python3-yaml`)
  необязателен: `deploy.sh` читает им `TOTAL_WORKERS` из
  `k8s/30-launcher.yaml`, а без него предупреждает (`… (нет PyYAML, ошибка
  разбора YAML или значения нет в файле) …`) и ждёт 30 воркеров.
- Все три скрипта принимают `-h`/`--help` (справка, код 0, `cluster.env` не
  нужен). Неизвестный аргумент — ошибка с кодом 2 до обращения к кластеру:
  `ОШИБКА: неизвестный аргумент: X (допустимо: -h, --help)` у `deploy.sh` и
  `demo.sh`, `ОШИБКА: неизвестный аргумент: X (допустимо: --all)` у
  `teardown.sh`. Bash-версии `deploy.sh` и `demo.sh` лишние аргументы молча
  игнорировали; `teardown.sh` и раньше завершался с кодом 2.

### 1.3. Ресурсы

| Компонент | requests | limits |
|-----------|----------|--------|
| лаунчер (1 под) | cpu 50m, memory 64Mi | memory 256Mi |
| воркер (по умолчанию 30 подов) | cpu 10m, memory 32Mi | memory 128Mi |
| redis-bus (1 под) | не заданы | не заданы |
| bus-initializer (Job) | не заданы | не заданы |

Фактически воркер занимает около 30–40 Mi. На 30 воркеров, Redis и лаунчер
нужно примерно 1,5 Gi свободной памяти на узлах.

Общая папка: NFS-экспорт `NFS_PATH` на `NFS_SERVER` (по умолчанию `CONTROL_IP`), PV ёмкостью 1Gi.

---

## 2. Сеть и порты

| Порт | Тип | Объект | Назначение |
|------|-----|--------|------------|
| 10080 | NodePort | Service `rt-launcher` (→ 8080) | дашборд и HTTP API лаунчера |
| 10001, 10002, 10003 | NodePort | Service `rt-worker-001..003` | TCP-ответ воркера `RT-SYSTEM-OK …` |
| 8080 | containerPort | под лаунчера | Flask |
| 6379 | ClusterIP | Service `redis-bus` | Redis-шина (только внутри кластера; NetworkPolicy — см. 2.2) |
| 2049 | NFS | `NFS_SERVER` (control-plane) | общая папка `NFS_PATH` |

Требования к сети:

- **Диапазон NodePort** кластера должен включать порты 10001–10003 и 10080.
  Кластер настроен на диапазон `10000-20000` (параметр kube-apiserver
  `--service-node-port-range=10000-20000`). Со стандартным диапазоном
  30000–32767 создание Service завершится ошибкой.
- Порты 10001–10003 и 10080 не должны быть заняты другими Service.
- NodePort доступен на адресе **любого** узла (`CONTROL_IP`, `WORKER1_IP`, `WORKER2_IP`).
- Узлы должны видеть NFS-сервер `NFS_SERVER` (по умолчанию `CONTROL_IP`; задаётся в
  `cluster.env` или переменной окружения, см. 3.0 и 4.1). Экспорт открыт для сети
  `NFS_NET` (на примерном стенде `192.168.122.0/24`).
- Диапазон NodePort кластера лаунчер знает из переменных `NODE_PORT_MIN` и
  `NODE_PORT_MAX` (по умолчанию 10000 и 20000, совпадают с
  `--service-node-port-range` этого кластера). При старте он проверяет, что
  порты воркеров `BASE_PORT+1 … BASE_PORT+PORT_WORKERS` лежат в этом диапазоне
  (раздел 7). Если диапазон кластера другой, задайте эти переменные в
  `k8s/30-launcher.yaml`.

### 2.1. Браузер и порт 10080 (`ERR_UNSAFE_PORT`)

Порт 10080 входит в список «небезопасных» портов Chrome, Edge и Firefox. Браузер
откажется открыть `http://<LAUNCHER_HOST>:10080/` с ошибкой `ERR_UNSAFE_PORT`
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
манифестами) разрешает входящие подключения к подам `rt-demo/role=bus` только
на порт `redis` (6379) и только из подов с меткой
`app.kubernetes.io/part-of=rt-demo` в namespace `rt-system`. Остальной входящий
трафик к шине запрещается; другие поды политика не затрагивает.

**Важно: в этом кластере политика фактически не действует.** CNI кластера —
flannel (namespace `kube-flannel`), а flannel NetworkPolicy не применяет:
объект создаётся, но трафик не фильтруется. Политика оставлена как
декларативная мера (defence-in-depth). Она начнёт действовать, если поставить
CNI с поддержкой NetworkPolicy (Calico, Cilium, Canal и т. п.). Проверить, что
объект создан: `kubectl -n rt-system get networkpolicy`.

---

## 3. Подготовка

Все команды выполняются из корня репозитория на control-plane узле (`CONTROL_HOST`).
Порядок: конфигурация стенда (`cluster.env`) → сборка образа → NFS → загрузка образа
на узлы. Шаги 3.2 и 3.3 независимы.

### 3.0. Конфигурация стенда: `cluster.env`

Первый шаг — создать `cluster.env` в корне репозитория и вписать адреса своего стенда:

```bash
cp cluster.env.example cluster.env
$EDITOR cluster.env
```

`cluster.env` не хранится в git (`.gitignore`). Встроенных значений по
умолчанию для хостов и IP нет. `cluster.env` не исполняется: `scripts/lib/config.sh` (для
`setup-nfs.sh` и `load-image.sh`, они работают от root) и `scripts/rt_ops/clusterenv.py`
(для `deploy.sh`, `demo.sh`, `teardown.sh`) читают его построчно по одним правилам. Формат: пустые строки,
комментарии `#`, строки `KEY=value` (пробелы вокруг `=` допустимы; значение с
пробелами — в `"..."` или `'...'`, содержимое берётся буквально, `$VAR` и `$(...)`
не раскрываются). Принимаются только ключи из таблиц ниже; неизвестный ключ или
другая строка — ошибка с номером строки. Файл, доступный на запись группе или
остальным (`chmod go-w cluster.env`) либо принадлежащий постороннему пользователю
(не текущему, не root и не `$SUDO_USER`), отклоняется.

Ключи (значения — пример из `cluster.env.example`):

| Ключ | Пример | Назначение |
|------|--------|------------|
| `CONTROL_HOST` | `astra-58550` | имя control-plane узла |
| `CONTROL_IP` | `192.168.122.60` | IP control-plane узла |
| `WORKER1_HOST`, `WORKER1_IP` | `astra-worker1`, `192.168.122.95` | первый worker |
| `WORKER2_HOST`, `WORKER2_IP` | `astra-worker2`, `192.168.122.238` | второй worker |
| `SSH_USER` | `kan` | пользователь ssh/scp на worker'ы |
| `NFS_PATH` | `/srv/rt-shared` | экспортируемый каталог NFS |
| `NFS_NET` | `192.168.122.0/24` | сеть клиентов NFS |

Производные (вычисляются, если не заданы явно в файле или окружении):

| Переменная | Выводится из | Кто использует |
|------------|--------------|----------------|
| `NFS_SERVER` | `CONTROL_IP` | `deploy.sh` (PV `rt-shared-pv`) |
| `LAUNCHER_HOST` | `CONTROL_IP` | `deploy.sh`, `demo.sh`, `teardown.sh` |
| `NODE_IP` | `WORKER1_IP` | `demo.sh` (TCP-проверка NodePort 10001..10003) |
| `NODES` | `"WORKER1_HOST WORKER2_HOST"` | `setup-nfs.sh`, `load-image.sh` (удалённые узлы) |

Какие значения обязательны:

| Скрипт | Требует |
|--------|---------|
| `deploy.sh` | `LAUNCHER_HOST`, `NFS_SERVER`, `NFS_PATH` |
| `demo.sh` | `LAUNCHER_HOST`, `NODE_IP` |
| `teardown.sh` | `LAUNCHER_HOST` (`--help` работает без `cluster.env`) |
| `setup-nfs.sh` | `SSH_USER`, `NODES`, `EXPORT_DIR` (иначе `NFS_PATH`), `EXPORT_NET` (иначе `NFS_NET`) |
| `load-image.sh` | `SSH_USER`, `NODES` |

Правила:

- **Приоритет:** непустая переменная окружения > `cluster.env`. Пустая переменная
  окружения файл не переопределяет. Пример: `NODE_IP=<WORKER2_IP> scripts/demo.sh`.
- **Путь к файлу:** `${RT_CONFIG:-<repo>/cluster.env}`; `<repo>` вычисляется от
  расположения скрипта, текущий каталог не важен.
- **Значение не задано** — скрипт завершается с кодом 1 до обращения к кластеру
  или узлам и выводит, например:
  `ОШИБКА: не задано LAUNCHER_HOST (файл …/cluster.env не найден); скопируйте cluster.env.example в cluster.env (cp cluster.env.example cluster.env)`.
- **Формат** непустых значений, которые использует скрипт, проверяется: хосты и IP
  (`CONTROL_*`, `WORKER*`, `NFS_SERVER`, `LAUNCHER_HOST`, `NODE_IP`, каждый узел из
  `NODES`) — `^[A-Za-z0-9.:-]+$`; `NFS_PATH`/`EXPORT_DIR` — абсолютный путь из
  `[A-Za-z0-9._/-]`, не `/` и без компонентов `.` и `..`; `NFS_NET`/`EXPORT_NET` —
  `^[0-9./]+$`; `SSH_USER` — `^[a-z_][a-z0-9_-]*$`. Ошибка формата — `exit 1`.
  Неверный ключ, который скрипт не использует, ему не мешает.
- **sudo:** `setup-nfs.sh` и `load-image.sh` запускаются через `sudo` и читают
  `cluster.env` сами. Обычный `sudo` не передаёт `RT_CONFIG` из окружения
  пользователя, поэтому читается `<repo>/cluster.env`. Другой файл:
  `sudo RT_CONFIG=/путь/cluster.env scripts/setup-nfs.sh` или `sudo -E` при
  экспортированном `RT_CONFIG`. Если `SSH_USER` не задан ни в файле, ни в окружении,
  эти скрипты берут `$SUDO_USER`.
- Узел из `NODES`, совпадающий с текущей машиной (`hostname -s`, `hostname`,
  `CONTROL_HOST` или `CONTROL_IP`), обрабатывается локально, без ssh.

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
2. Создаёт `EXPORT_DIR` с правами `0777`.
3. Проверяет `/etc/exports`:
   - строка `<EXPORT_DIR> <EXPORT_NET>(rw,sync,no_subtree_check,no_root_squash)`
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

- пароль sudo на control-plane узле при запуске `sudo`;
- для каждого удалённого узла: **пароль SSH** (если нет ключей; одно
  мастер-соединение ControlMaster на узел, поэтому обычно пароль запрашивается
  один раз) и **пароль sudo на узле**.

Переменные:

| Переменная | Источник (ключ cluster.env) | Назначение |
|------------|--------------|------------|
| `EXPORT_DIR` | `NFS_PATH` | экспортируемый каталог (абсолютный путь `^/[A-Za-z0-9._/-]*$`) |
| `EXPORT_NET` | `NFS_NET` | сеть клиентов NFS (`^[0-9./]+$`) |
| `NODES` | `NODES`, иначе `"WORKER1_HOST WORKER2_HOST"` | удалённые узлы для `nfs-common` |
| `SSH_USER` | `SSH_USER`, иначе `$SUDO_USER` | пользователь ssh |

Пример: `sudo NODES="<WORKER1_HOST>" scripts/setup-nfs.sh`.
Повторный запуск безопасен.

`EXPORT_DIR` меняет только экспорт. Чтобы PV указывал на тот же каталог, меняйте
`NFS_PATH` в `cluster.env` (его читают и `setup-nfs.sh`, и `deploy.sh`) или передайте
его в `deploy.sh`: `NFS_PATH=<EXPORT_DIR> scripts/deploy.sh`. Файл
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
`astra-worker1` примерного стенда) ищет `/run/k3s/containerd/containerd.sock` и падает с ошибкой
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
| `NODES` | ключ `NODES`, иначе `"WORKER1_HOST WORKER2_HOST"` из `cluster.env` | удалённые узлы |
| `SSH_USER` | ключ `SSH_USER` из `cluster.env`, иначе `$SUDO_USER` | пользователь ssh/scp |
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
   `k8s/10-shared-storage.yaml` с подстановкой `NFS_SERVER`/`NFS_PATH` (текст
   с подстановкой подаётся на stdin `kubectl apply -f -`; сам файл не меняется), затем остальные файлы
   `k8s/*.yaml` (`20-rbac`, `30-launcher`, `40-networkpolicy`). До подстановки
   проверяется шаблон: ровно по одной строке `server: __NFS_SERVER__` и
   `path: __NFS_PATH__` и никаких других плейсхолдеров `__NFS_*` вне комментариев;
   после подстановки — что поля `server`/`path` равны `NFS_SERVER`/`NFS_PATH`.
   Иначе скрипт завершается с ошибкой. Применять `k8s/10-shared-storage.yaml` (и
   `kubectl apply -f k8s/`) вручную нельзя: в файле плейсхолдеры, а не адрес NFS.
5. **Ожидание лаунчера:** `kubectl -n rt-system rollout status deploy/rt-launcher --timeout=180s`.
6. **Ожидание появления Job `bus-initializer`** (до `JOB_APPEAR_TIMEOUT` с).
   Если за `BOOTSTRAP_GRACE` с (по умолчанию 20) Job не появился, скрипт один
   раз вызывает `POST http://<LAUNCHER_HOST>:10080/api/bootstrap` с заголовком
   `X-RT-Demo: 1`. Это нужно,
   когда лаунчер уже работал (rollout ничего не перезапустил), а объекты демо
   были удалены через `POST /api/teardown`. Ответ `409` означает, что bootstrap
   уже идёт, это нормально.
7. **Ожидание завершения Job:** цикл `kubectl wait --for=condition=complete
   job/bus-initializer --timeout=30s` до `JOB_TIMEOUT` с. Цикл переживает
   пересоздание Job лаунчером. Если у Job условие `Failed=True`, скрипт сразу
   завершается с ошибкой.
8. **Ожидание воркеров:** раз в 3 с считает
   `kubectl -n rt-system get deploy -l rt-demo/role=worker`, пока их не станет
   `TOTAL_WORKERS` (до `WORKERS_TIMEOUT` с). Скрипт ждёт создания Deployment'ов,
   а не готовности подов.
9. Выводит `kubectl -n rt-system get pods -o wide`, адрес дашборда и обходы
   `ERR_UNSAFE_PORT`.

Переменные `deploy.sh`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `TOTAL_WORKERS` | значение env `TOTAL_WORKERS` контейнера `launcher` из `k8s/30-launcher.yaml` (YAML разбирается PyYAML, порядок ключей не важен), иначе 30 (нет PyYAML — предупреждение) | сколько Deployment'ов воркеров ждать; целое 0..200, иначе ошибка до любых действий |
| `LAUNCHER_HOST` | ключ `LAUNCHER_HOST`, иначе `CONTROL_IP` из `cluster.env` | узел для вызова API и ссылки на дашборд |
| `NFS_SERVER` | ключ `NFS_SERVER`, иначе `CONTROL_IP` из `cluster.env` | NFS-сервер PV `rt-shared-pv` (IP или имя узла) |
| `NFS_PATH` | ключ `NFS_PATH` из `cluster.env` | экспортируемый каталог (абсолютный путь из `[A-Za-z0-9._/-]`) |
| `JOB_APPEAR_TIMEOUT` | 180 | ожидание появления Job, с |
| `JOB_TIMEOUT` | 300 | ожидание завершения Job, с |
| `WORKERS_TIMEOUT` | 300 | ожидание создания воркеров, с |
| `BOOTSTRAP_GRACE` | 20 | через сколько секунд без Job вызвать `POST /api/bootstrap` |

Таймауты (`JOB_APPEAR_TIMEOUT`, `JOB_TIMEOUT`, `WORKERS_TIMEOUT`,
`BOOTSTRAP_GRACE`) — целые неотрицательные числа секунд; пустое значение — значение
по умолчанию. Они проверяются до обращения к кластеру: иное значение — ошибка
`ОШИБКА: JOB_TIMEOUT должно быть целым числом секунд, получено '2*60'` и код 1.
Bash-арифметика вида `2*60`, которую принимала bash-версия скрипта, больше не
работает. То же относится к таймаутам `demo.sh` (5.1) и `teardown.sh` (8).

Обычно `NFS_SERVER` и `NFS_PATH` берутся из `cluster.env`; переменной окружения их
можно переопределить на один запуск (например, `NFS_SERVER=10.0.0.5
NFS_PATH=/export/rt scripts/deploy.sh`). `spec.nfs` у существующего PV менять
нельзя (Kubernetes отклонит `apply`), поэтому для смены сервера сначала
выполните `scripts/teardown.sh --all`. `scripts/setup-nfs.sh` настраивает
экспорт только на локальном узле (каталог задаётся его переменной `EXPORT_DIR`).

### 4.2. Кто какие объекты создаёт

Вручную, через `kubectl apply` из `deploy.sh`, создаются только объекты из `k8s/`:

| Файл | Объекты |
|------|---------|
| `k8s/00-namespace.yaml` | Namespace `rt-system` |
| `k8s/10-shared-storage.yaml` | PV `rt-shared-pv` (кластерный, NFS `NFS_SERVER:NFS_PATH` — в файле плейсхолдеры `__NFS_SERVER__`/`__NFS_PATH__`, применяется только через `deploy.sh`, RWX, `Retain`, `mountOptions: hard, nfsvers=4`), PVC `rt-shared` |
| `k8s/20-rbac.yaml` | ServiceAccount, Role и RoleBinding `rt-launcher` (только нужные глаголы, см. [developer.md, раздел 6](developer.md#6-rbac)) |
| `k8s/30-launcher.yaml` | Deployment `rt-launcher` (1 реплика, `strategy: Recreate`, `allowPrivilegeEscalation: false`), Service `rt-launcher` (NodePort 10080) |
| `k8s/40-networkpolicy.yaml` | NetworkPolicy `redis-bus-ingress` (см. 2.2) |

Остальное создаёт **лаунчер** через Kubernetes API (in-cluster config,
ServiceAccount `rt-launcher`) при старте процесса (bootstrap):

| Шаг bootstrap | Объекты | Ожидание |
|---------------|---------|----------|
| 1. `redis` | Deployment и Service (ClusterIP) `redis-bus` | `readyReplicas >= 1`, до 180 с |
| 2. `bus-init` | удаляет старый Job `bus-initializer` (если есть) и создаёт новый | исчезновение старого Job до 60 с, `succeeded >= 1` до 300 с |
| 3. `workers` | Deployment `rt-worker-001` … `rt-worker-030`, Service NodePort `rt-worker-001..003` | пачки по `BATCH_SIZE` с паузой `BATCH_DELAY_SEC` |

Существующие объекты не дублируются: если объект уже есть (`409 Conflict`),
лаунчер читает текущий объект и заменяет его (replace) новым манифестом
(read-modify-replace). Из текущего объекта переносятся только поля Service
`spec.clusterIP`, `clusterIPs`, `ipFamilies` и `ipFamilyPolicy`; всё остальное,
в том числе список портов Service, становится точно таким, как в манифесте.
`resourceVersion` не передаётся: замена безусловная, поэтому постоянные
обновления status Deployment'а контроллером (рестарты подов) не дают
`409 Conflict`. Если `409` всё же пришёл, чтение и замена повторяются, всего
до 3 попыток. Bootstrap создаёт недостающих воркеров 1..`TOTAL_WORKERS` и **не
удаляет** лишних. Ход bootstrap виден в `GET /api/status` → `bootstrap.phase`:
`starting` → `redis` → `bus-init` → `workers` → `done` (или `error` /
`cancelled`). После `POST /api/teardown` фаза — `torn-down`.

Bootstrap запускается автоматически при каждом старте процесса лаунчера (новый
под) и вручную через `POST /api/bootstrap`.

Каждый bootstrap пересоздаёт Job `bus-initializer`, а тот удаляет все ключи
`rt:*` в Redis. Так задумано и происходит и при **любом перезапуске лаунчера**
(сбой, `rollout restart`, удаление пода). Последствия: на время до следующего
heartbeat (не больше 5 с) `rt:workers` пуст и `workers_alive` на дашборде
меньше реального; затем каждый работающий воркер заново регистрируется и
публикует лишнее событие `started` (поды воркеров при этом не
перезапускаются).

---

## 5. Проверка после развертывания

| # | Проверка | Команда | Ожидаемый результат |
|---|----------|---------|---------------------|
| 1 | Unit-тесты на хосте | `python3 -m unittest discover -s tests` | `OK` в конце вывода (тесты не требуют кластера; HTTP-тесты без flask пропускаются — полностью они выполняются в образе, см. [developer.md, раздел 9](developer.md#9-тестирование)) |
| 2 | Поды | `kubectl -n rt-system get pods -o wide` | `redis-bus-…` Running, `bus-initializer-…` Completed, 30 `rt-worker-…` Running минимум на двух узлах, `rt-launcher-…` Running |
| 3 | Bootstrap | `curl -s http://<LAUNCHER_HOST>:10080/api/status \| python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["bootstrap"]["phase"], len(s["worker_deployments"]), len(s["workers_alive"]), s["bus"])'` | `done 30 30 ok` |
| 4 | TCP-ответ воркера | `echo \| nc <NODE_IP> 10001` (также 10002, 10003) | `RT-SYSTEM-OK: Hello from rt-worker-001 pod=… node=… bus=ok shared_files=N` |
| 5 | Регистрация на шине | `kubectl -n rt-system exec deploy/redis-bus -- redis-cli SCARD rt:workers` | `30` |
| 6 | Общая папка | `kubectl -n rt-system exec <pod-A> -- ls /shared/workers` и то же для пода на другом узле | одинаковое содержимое: `rt-worker-NNN.log` (и `.touch` после broadcast touch) |
| 7 | Самовосстановление | `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/pods/<pod>/delete` | на дашборде или в `/api/status` → `events`: `stopping`, через несколько секунд новый под и событие `started` |
| 8 | Масштабирование | `curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":10}' http://<LAUNCHER_HOST>:10080/api/workers`, затем `{"count":30}` | 10 Deployment'ов `rt-worker-*`, затем снова 30 |
| 9 | Перезапуск лаунчера | `kubectl -n rt-system delete pod -l app=rt-launcher` | новый под лаунчера проходит bootstrap до `done`, ресурсы не дублируются (по-прежнему 1 `redis-bus`, 30 воркеров) |
| 10 | Удаление | `scripts/teardown.sh` | `kubectl get ns rt-system` → `NotFound`; PV `rt-shared-pv` остаётся (удаляется `--all`), данные в `NFS_PATH` на NFS-сервере сохраняются |

Пункты 2–8 и 10 по шагам выполняет `scripts/demo.sh` (интерактивно) или
`DEMO_AUTO=1 scripts/demo.sh` (без пауз). Масштабирование в `demo.sh` идёт от
фактического числа: 30 → 10 → 20.

### 5.1. `scripts/demo.sh`

**Preflight.** До первого шага скрипт проверяет, что демо готово:

- `bootstrap.phase` = `done`;
- Deployment `redis-bus` Ready, `bus` = `ok`;
- Deployment'ов воркеров ровно `total_workers`;
- живых по heartbeat (`workers_alive`) не меньше `total_workers`.

Если не выполнено только последнее условие (так бывает сразу после
`deploy.sh`: он завершается, как только созданы Deployment'ы, а поды ещё
стартуют; или поды стартуют медленно), скрипт ждёт heartbeat до
`READY_TIMEOUT` секунд, bootstrap не предлагает и при успехе печатает
`preflight OK`. Если живые так и не появились, скрипт завершается с кодом 1:
«Deployment'ы есть, поды не прислали heartbeat» — причину смотрите в
`kubectl -n rt-system get pods` и `kubectl -n rt-system describe pod <имя>`.
Bootstrap в этом случае не запускается: структурно всё на месте, и он бы не
помог.

Bootstrap предлагается только при структурной причине: фаза не `done`
(например, после `POST /api/teardown` — `torn-down`), `redis-bus` нет или не
Ready, шина недоступна, Deployment'ов воркеров не `total_workers`. Скрипт
перечисляет невыполненные условия, показывает состояние и спрашивает,
выполнить ли `POST /api/bootstrap` (при `DEMO_AUTO=1` выполняет без вопроса).
Если bootstrap уже идёт, скрипт просто ждёт. Готовности ждёт до
`READY_TIMEOUT` секунд. При отказе или таймауте `demo.sh` завершается с
кодом 1.

**Шаги:**

1. статус: поды, сводка `/api/status`, `SCARD rt:workers`;
2. TCP-подключение к NodePort 10001..10003 (строка `RT-SYSTEM-OK …`);
3. удаление пода `rt-worker-001` и его пересоздание;
4. масштабирование до 10;
5. масштабирование до 20;
6. broadcast `ping`;
7. broadcast `touch`;
8. `ls /shared/workers` из подов на двух разных узлах;
9. teardown: та же процедура, что у `scripts/teardown.sh`, в том же процессе
   (код выхода — как у `teardown.sh`).

**Проверки.** По каждой проверке печатается `✓` или `✗`:

| Шаг | Проверка |
|-----|----------|
| 3 | от `rt-worker-001` пришли новые события `stopping` и `started`; `started` засчитывается только от пода, отличного от удалённого (ожидание до `EVENT_WAIT` секунд) |
| 4–5 | число Deployment'ов воркеров равно цели |
| 6–7 | перед broadcast живых по heartbeat не меньше цели масштабирования (20; ожидание до `ALIVE_WAIT` секунд) |
| 6 | все воркеры, живые на момент команды, ответили `pong` (ожидание до `REPLY_WAIT` секунд) |
| 7 | то же для `touched` |
| любой `POST` | успешный HTTP-ответ (например, `503` у broadcast или `409` у `/api/workers` — `✗`) |

Критерий «живых достаточно» везде один: живых по heartbeat не меньше цели
(в preflight — `total_workers`, после масштабирования и перед broadcast —
цель масштабирования).

Ответы на broadcast сравниваются по именам. Непосредственно перед командой
скрипт запоминает имена из `workers_alive` и ждёт, пока среди воркеров новых
событий `pong`/`touched` окажутся все эти имена. Не ответившие перечисляются
и дают `✗`. Лишние ответившие (например, под, завершающийся после
уменьшения: его heartbeat-ключ живёт ещё до 15 с) выводятся примечанием и
ошибкой не считаются.

Новыми считаются только события с `seq` больше `events_seq`. Это значение
скрипт берёт из `/api/status` перед командой вместе с `events_epoch`. `seq` —
номер приёма события в лаунчере, он не зависит от часов узлов. Поэтому
события из буфера, оставшиеся от прошлого прогона, не засчитываются. Если
`events_epoch` сменился, лаунчер перезапущен и считает заново — новыми
считаются все события буфера (одного сравнения `seq` мало: новый лаунчер
мог уже набрать столько же событий). Если `/api/status` при запоминании
недоступен, события не засчитываются (`✗`), и скрипт их не ждёт.

При `✗` сценарий не прерывается. В конце печатается `Проверок: N, ошибок: M`
и список проваленных проверок. Код выхода — 1, если были `✗`, иначе 0. Время
событий и текущее время выводятся в UTC, как и `ls` внутри подов.

Переменные `demo.sh`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `LAUNCHER_HOST` | ключ `LAUNCHER_HOST`, иначе `CONTROL_IP` из `cluster.env` | узел с NodePort 10080 лаунчера |
| `NODE_IP` | ключ `NODE_IP`, иначе `WORKER1_IP` из `cluster.env` | узел для TCP-проверки NodePort 10001..10003 |
| `DEMO_AUTO` | `0` | `1` — без пауз; bootstrap в preflight и teardown без подтверждения |
| `DEMO_TEARDOWN` | `1` | `0` — пропустить teardown на шаге 9 |
| `READY_TIMEOUT` | `300` | ожидание готовности в preflight (heartbeat без bootstrap или после bootstrap), секунд |
| `ALIVE_WAIT` | `60` | ожидание heartbeat от воркеров после масштабирования и перед broadcast на шагах 6–7, секунд |
| `EVENT_WAIT` | `30` | ожидание `stopping`/`started` на шаге 3, секунд |
| `REPLY_WAIT` | `10` | ожидание `pong`/`touched` на шагах 6–7, секунд |
| `LOG_DIR` | `/tmp` | для teardown на шаге 9: каталог для логов лаунчера |

Таймауты (`READY_TIMEOUT`, `ALIVE_WAIT`, `EVENT_WAIT`, `REPLY_WAIT`) — целые
неотрицательные числа секунд (как у `deploy.sh`, см. 4.1); иное значение —
ошибка до обращения к кластеру.

Строки `$ …` показывают выполняемые команды. Для `kubectl` и `redis-cli` это
настоящие команды; HTTP-запросы и TCP-проверку скрипт выполняет сам (без `curl`
и `nc`), поэтому для них печатаются описания:

| Строка | Что делается | Ручной аналог |
|--------|--------------|---------------|
| `$ GET /api/status (сводка)` | сводка `/api/status` | `curl -s http://<LAUNCHER_HOST>:10080/api/status` |
| `$ события шины после seq N: <типы> <воркер>` | новые события из `/api/status` → `events` с `seq` больше N (`-`, если база не получена) | то же, поле `events` |
| `$ tcp IP:P (аналог: echo \| nc -w 3 IP P)` | TCP-подключение, отправка перевода строки, чтение ответа (таймаут 3 с) | `echo \| nc -w 3 IP P` |
| `$ post /api/… {…}` | `POST` с заголовком `X-RT-Demo: 1` | `curl -X POST -H 'X-RT-Demo: 1' …` |

Без кластера `deploy.sh`, `demo.sh` и `teardown.sh` проверяются unit-тестами
`tests/test_ops_*.py` (`python3 -m unittest discover -s tests`, см.
[developer.md, раздел 9](developer.md#9-тестирование)).

---

## 6. Обновление образа и повторный деплой

### 6.1. Как ведёт себя лаунчер при повторном bootstrap

Это важно для обновления образа. Тег образа не меняется (`rt-demo:1.0`), поэтому
повторный bootstrap не перезапускает существующие поды:

- `ensure()` при `409` выполняет **replace** Deployment тем же манифестом. Шаблон
  пода не меняется, поэтому Deployment-контроллер **не пересоздаёт** поды
  `redis-bus` и `rt-worker-*`. Они продолжают работать со старым образом.
- Service при `409` тоже заменяется (replace) новым манифестом; `clusterIP`
  сохраняется, а порты становятся точно такими, как в манифесте.
- Job `bus-initializer` всегда удаляется и создаётся заново, поэтому он
  запускается на новом образе. Он очищает ключи `rt:*`. Работающие воркеры
  заново регистрируются на шине при следующем heartbeat (не позже чем через 5 с)
  и снова публикуют `started`.

### 6.2. Порядок обновления

```bash
scripts/build-image.sh                            # 1. новый образ в docker
sudo scripts/load-image.sh                        # 2. импорт в containerd всех узлов
kubectl -n rt-system rollout restart deploy/rt-launcher        # 3. новый лаунчер
kubectl -n rt-system rollout status  deploy/rt-launcher
kubectl -n rt-system rollout restart deploy -l rt-demo/role=worker  # 4. воркеры
kubectl -n rt-system rollout restart deploy/redis-bus           # 5. (при необходимости) Redis
```

- Шаг 3 перезапускает лаунчер (`strategy: Recreate`). Новый процесс выполняет
  bootstrap, пересоздаёт Job `bus-initializer` и дозаполняет недостающих
  воркеров. Сами воркеры и redis он не перезапускает (см. 6.1).
- Шаг 4 нужен, чтобы поды воркеров пересоздались на новом образе
  (`imagePullPolicy: Never`, тег тот же). Вместо него можно выполнить
  `POST /api/workers {"count":0}`, а затем `{"count":30}`: Deployment'ы будут
  удалены и созданы заново.
- Шаг 5 нужен, только если изменилась часть образа, от которой зависит Redis.
  Redis работает без сохранения на диск, поэтому после перезапуска шина пуста.
  Воркеры сами перерегистрируются на следующем heartbeat.
- `kubectl rollout restart` добавляет в шаблон пода аннотацию
  `kubectl.kubernetes.io/restartedAt`. Лаунчер при следующем bootstrap
  заменяет Deployment своим манифестом без этой аннотации, и это вызывает ещё
  один rollout воркеров. Поведение безвредно: воркеры последовательно
  пересоздаются.

Проверка: `kubectl -n rt-system get pods -o wide` (свежий `AGE` у подов) и
пункты раздела [5](#5-проверка-после-развертывания).

### 6.3. Повторный запуск `deploy.sh`

`scripts/deploy.sh` можно запускать повторно. `kubectl apply` без изменений в
манифестах не перезапускает лаунчер. Если Job `bus-initializer` уже есть,
скрипт дождётся его `Complete` и пересчитает воркеров. Если объекты демо были
удалены через API (`POST /api/teardown`), скрипт сам вызовет
`POST /api/bootstrap` (см. шаг 6 в разделе 4.1).

---

## 7. Изменение параметров

Параметры задаются env-переменными контейнера лаунчера в
`k8s/30-launcher.yaml`. Пустое значение или отсутствие переменной означает
значение по умолчанию. Значения проверяются при старте процесса
(`Config.from_env`). Ошибка — это `ValueError` с русским сообщением, в котором
названа переменная: под лаунчера уходит в `CrashLoopBackOff`, причина видна в
`kubectl -n rt-system logs deploy/rt-launcher`. Проверяется:

- числа: не число или отрицательное — ошибка; `BATCH_SIZE`, `BASE_PORT`,
  `NODE_PORT_MIN`, `NODE_PORT_MAX` — не меньше 1;
- `TOTAL_WORKERS` в 0..200 (предел `rt_demo.config.MAX_WORKERS`; он же
  ограничивает `count` в `POST /api/workers`);
- `PORT_WORKERS` в 0..`TOTAL_WORKERS`;
- `REDIS_PORT`, `NODE_PORT_MIN`, `NODE_PORT_MAX` в 1..65535 и
  `NODE_PORT_MIN` ≤ `NODE_PORT_MAX`;
- если `PORT_WORKERS` > 0: порты воркеров `BASE_PORT+1 … BASE_PORT+PORT_WORKERS`
  лежат в `NODE_PORT_MIN … NODE_PORT_MAX`.

| Переменная | По умолчанию | В манифесте | Описание | Кто использует |
|------------|--------------|-------------|----------|----------------|
| `NAMESPACE` | `rt-system` | из `metadata.namespace` (downward API) | namespace всех объектов | лаунчер |
| `IMAGE` | `rt-demo:1.0` | `rt-demo:1.0` | образ redis, Job и воркеров | лаунчер → манифесты |
| `TOTAL_WORKERS` | `30` | `30` | число воркеров при bootstrap (также читается `deploy.sh`) | лаунчер |
| `BATCH_SIZE` | `5` | `5` | размер пачки при создании воркеров (≥ 1) | лаунчер |
| `BATCH_DELAY_SEC` | `0.5` | `0.5` | пауза между пачками, с | лаунчер |
| `PORT_WORKERS` | `3` | `3` | сколько первых воркеров слушают TCP и получают NodePort | лаунчер → манифесты |
| `BASE_PORT` | `10000` | не задан | воркер *i* слушает `BASE_PORT + i` (он же nodePort) | лаунчер → манифесты |
| `REDIS_HOST` | `redis-bus` | `redis-bus` | адрес шины | лаунчер; передаётся Job и воркерам |
| `REDIS_PORT` | `6379` | не задан | порт Redis | лаунчер; передаётся Job и воркерам |
| `SHARED_DIR` | `/shared` | `/shared` | точка монтирования общей папки | лаунчер; передаётся Job и воркерам |
| `PVC_NAME` | `rt-shared` | не задан | PVC общей папки в подах Job и воркеров | лаунчер → манифесты |
| `NODE_PORT_MIN` | `10000` | не задан | нижняя граница диапазона NodePort кластера (`--service-node-port-range`); только для проверки `BASE_PORT`/`PORT_WORKERS` | лаунчер |
| `NODE_PORT_MAX` | `20000` | не задан | верхняя граница диапазона NodePort кластера | лаунчер |

Job и воркеры получают через env только `REDIS_HOST`, `REDIS_PORT`,
`SHARED_DIR` и `POD_NAME`/`NODE_NAME` (downward API), а воркеры ещё
`WORKER_NAME` и `LISTEN_PORT`. Остальные параметры влияют на манифесты, которые
строит лаунчер.

Порядок изменения:

```bash
$EDITOR k8s/30-launcher.yaml
kubectl apply -f k8s/30-launcher.yaml          # шаблон изменился → лаунчер пересоздаётся → bootstrap
```

Особенности:

- **Уменьшение `TOTAL_WORKERS`** не удаляет лишних воркеров: bootstrap только
  создаёт недостающих. Выполните также
  `curl -X POST -H 'X-RT-Demo: 1' -H 'Content-Type: application/json' -d '{"count":15}' http://<LAUNCHER_HOST>:10080/api/workers`.
- **Изменение параметров, попадающих в манифест воркера** (`IMAGE`,
  `REDIS_HOST`, `REDIS_PORT`, `SHARED_DIR`, `PVC_NAME`, `BASE_PORT`,
  `PORT_WORKERS`) приводит к тому, что replace Deployment'ов меняет шаблон
  пода, и воркеры перезапускаются.
- **Уменьшение `PORT_WORKERS`** не удаляет Service уже существующих воркеров с
  номерами больше нового значения. Удалите их вручную:
  `kubectl -n rt-system delete svc rt-worker-003`.
- Параметры, которых нет в манифесте (`BASE_PORT`, `REDIS_PORT`, `PVC_NAME`,
  `NODE_PORT_MIN`, `NODE_PORT_MAX`), добавляются в `env` контейнера лаунчера.
- Ресурсы воркера (requests/limits) заданы в коде
  (`app/rt_demo/manifests.py`, `worker_deployment`). Чтобы их изменить, нужно
  пересобрать образ.

---

## 8. Удаление

```bash
scripts/teardown.sh             # всё в rt-system и сам namespace; PV остаётся
scripts/teardown.sh --all       # то же плюс PV rt-shared-pv
```

Шаги `teardown.sh` (если namespace `rt-system` существует):

0. Логи лаунчера (`kubectl logs deploy/rt-launcher --all-containers
   --timestamps`) сохраняются в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log`.
   Если контейнер перезапускался, логи предыдущего (`--previous`) сохраняются
   в `rt-launcher-<время UTC>-previous.log`. Иначе логи пропали бы вместе с
   namespace. Если сохранить не удалось, выводится только предупреждение.
1. `POST http://<LAUNCHER_HOST>:10080/api/teardown` с заголовком `X-RT-Demo: 1`
   (таймаут 90 с; вручную — `curl -X POST -H 'X-RT-Demo: 1' …`). Лаунчер отменяет идущий bootstrap и **ждёт, пока его поток
   остановится** (до 60 с; bootstrap проверяет отмену между шагами и при каждом
   опросе в ожиданиях, раз в 2 с). Только после этого он удаляет все
   Deployment, Service и Job с меткой `app.kubernetes.io/part-of=rt-demo`,
   кроме объектов с `rt-demo/role=launcher`: так bootstrap не успеет создать
   объект после удаления. Если bootstrap не остановился за 60 с, лаунчер
   ничего не удаляет и отвечает `409` («bootstrap ещё выполняется»); скрипт
   повторяет запрос через 5 с, всего до `TEARDOWN_RETRIES` попыток. Если
   лаунчер недоступен, вернул другую ошибку или 409 после всех попыток, скрипт
   выводит предупреждение и переходит к шагу 2.
2. Подстраховка (и основной путь без лаунчера):
   `kubectl -n rt-system delete deploy,svc,job -l 'app.kubernetes.io/part-of=rt-demo,rt-demo/role!=launcher' --ignore-not-found --wait=false`.
3. `kubectl delete -f k8s/30-launcher.yaml -f k8s/20-rbac.yaml -f k8s/40-networkpolicy.yaml`
   и `kubectl -n rt-system delete pvc rt-shared`.
4. Ожидание исчезновения всех подов в `rt-system` (до `WAIT_TIMEOUT` с, по
   умолчанию 180). По таймауту выводится предупреждение, и скрипт продолжает
   работу.
5. `kubectl delete -f k8s/00-namespace.yaml --timeout=<WAIT_TIMEOUT>s`.
6. С `--all`: `kubectl delete pv rt-shared-pv`. Без `--all` выводится
   подсказка, как удалить PV.

Переменные: `LAUNCHER_HOST` (ключ `LAUNCHER_HOST`, иначе `CONTROL_IP` из `cluster.env`), `WAIT_TIMEOUT` (с,
по умолчанию 180), `TEARDOWN_RETRIES` (попыток `POST /api/teardown` при `409`,
по умолчанию 3), `LOG_DIR` (каталог для логов лаунчера, по умолчанию `/tmp`).
`WAIT_TIMEOUT` и `TEARDOWN_RETRIES` — целые неотрицательные числа, иначе ошибка
до обращения к кластеру (см. 4.1). Допустимый аргумент только `--all`
(и `-h`/`--help`); другой — ошибка
`ОШИБКА: неизвестный аргумент: X (допустимо: --all)` и код 2.

**Данные.** У PV задано `persistentVolumeReclaimPolicy: Retain`, поэтому файлы
в `NFS_PATH` на NFS-сервере (`events.log`, `workers/*.log`,
`workers/*.touch`, `demo-note.txt`) сохраняются в любом случае. Удаляются они
только вручную: `sudo rm -rf <NFS_PATH>/*`.

`events.log`, записанный версиями без блокировки записей, может содержать
NUL-байты и обрывки строк: поды с разных узлов писали в него одновременно, а
`O_APPEND` на NFS не атомарен. Сейчас каждая строка пишется под `fcntl.lockf`
(см. [developer.md, 3.2](developer.md#32-commonpy)). Старый файл
`bus-initializer` не чистит, а только дописывает, поэтому при необходимости
очистите его вручную: `sudo truncate -s0 <NFS_PATH>/events.log`.

После `teardown.sh` без `--all` PV остаётся в состоянии `Released`. Следующий
`deploy.sh` сам снимет старую привязку (`claimRef`).

Образ `rt-demo:1.0` в containerd узлов не удаляется. Удалить его можно на
каждом узле командой `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images rm docker.io/library/rt-demo:1.0`
(точное имя см. в `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images ls | grep rt-demo`). NFS-сервер и
строка в `/etc/exports` также остаются.

Удаление только объектов демо без удаления лаунчера: кнопка «Удалить всё» на
дашборде или `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/teardown`. После
этого `bootstrap.phase` = `torn-down`, а `POST /api/workers`, которому
пришлось бы создавать воркеров, отвечает `409` «шина не развёрнута,
выполните POST /api/bootstrap»: воркеры без шины не создаются. Уменьшение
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
curl -s http://<LAUNCHER_HOST>:10080/api/status | python3 -m json.tool | less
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
| Поды в `ErrImageNeverPull` | Образа `rt-demo:1.0` нет в containerd на узле. Выполните `sudo scripts/load-image.sh`. Проверка на узле: `sudo ctr --address /run/containerd/containerd.sock -n k8s.io images ls \| grep rt-demo` |
| `load-image.sh`: `cannot access socket /run/k3s/containerd/containerd.sock` | На узле `ctr` из пакета k3s ищет чужой сокет. Скрипт передаёт `--address $CONTAINERD_ADDRESS` (по умолчанию `/run/containerd/containerd.sock`); если kubelet использует другой сокет — задайте его: `sudo CONTAINERD_ADDRESS=… scripts/load-image.sh` |
| Поды висят в `ContainerCreating`, в `describe pod` ошибка `mount failed` / `bad option` / `wrong fs type` | На узле нет `nfs-common` или NFS-сервер не работает. Запустите `sudo scripts/setup-nfs.sh` и проверьте с узла `showmount -e <NFS_SERVER>` |
| PVC `rt-shared` в `Pending` | PV не создан или остался в `Released`. Проверьте `kubectl get pv rt-shared-pv`. `deploy.sh` снимает `claimRef` автоматически, вручную: `kubectl patch pv rt-shared-pv --type=merge -p '{"spec":{"claimRef":null}}'` |
| Поды в `Pending` с `Insufficient memory` или `OOMKilled` | Не хватает памяти. Нужны оба шага: 1) уменьшите `TOTAL_WORKERS` в `k8s/30-launcher.yaml` (например, до 15) и выполните `kubectl apply -f k8s/30-launcher.yaml`, иначе после перезапуска лаунчера bootstrap снова создаст 30; 2) выполните `POST /api/workers {"count":15}`: bootstrap не удаляет лишних воркеров, их удаляет только этот вызов |
| `deploy.sh` долго ждёт Job `bus-initializer` | Обычно redis-bus не стал готов из-за образа или памяти. Смотрите `kubectl -n rt-system logs deploy/rt-launcher` и `kubectl -n rt-system get pods`. Если объекты удалялись через API, выполните `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/bootstrap` |
| Job `bus-initializer` `Failed` | `kubectl -n rt-system logs job/bus-initializer`. Обычно это `redis не ответил на PING за 120 с` (выход 1, Job перезапускает под до `backoffLimit: 6`) или ошибка записи в `/shared` |
| `/api/status`: `bootstrap.phase = error` | Текст ошибки находится в `bootstrap.error` и на дашборде. Устраните причину и выполните `POST /api/bootstrap` (кнопка «Развернуть») |
| Лаунчер в `CrashLoopBackOff` | Смотрите `kubectl -n rt-system logs deploy/rt-launcher --previous`. Проверьте RBAC (`k8s/20-rbac.yaml`) и env-переменные: некорректное значение или нарушение ограничений (раздел 7, например `TOTAL_WORKERS` > 200 или порты воркеров вне `NODE_PORT_MIN…NODE_PORT_MAX`) даёт `ValueError` с именем переменной при старте |
| В `/api/status` поле `k8s_error` содержит `403 Forbidden` | Не хватает прав у ServiceAccount `rt-launcher`. Выполните `kubectl apply -f k8s/20-rbac.yaml` |
| `nc` (или шаг 2 `demo.sh`) не отвечает | `kubectl -n rt-system get svc`: должны быть `rt-worker-001..003` с NodePort 10001–10003. Проверьте, что под воркера Running |
| Ответ `nc` содержит `bus=down` | Воркер не достучался до Redis. Проверьте `kubectl -n rt-system get pods -l app=redis-bus`. Воркер переподключается сам |
| На дашборде «Шина: недоступна: …» | Смотрите `kubectl -n rt-system get pods -l app=redis-bus`. Воркеры и лаунчер переподключаются к шине автоматически |
| Шина `down` (на дашборде «недоступна»), живых по heartbeat 0, `bootstrap.phase` = `torn-down` (или `kubectl -n rt-system get deploy redis-bus` → `NotFound`) | Шину удалил teardown (`POST /api/teardown`, кнопка «Удалить всё»). Выполните `curl -X POST -H 'X-RT-Demo: 1' http://<LAUNCHER_HOST>:10080/api/bootstrap` (кнопка «Развернуть»). `demo.sh` в preflight предлагает это сам |
| `POST /api/workers` → `409` «шина не развёрнута, выполните POST /api/bootstrap» | Нет Deployment `redis-bus`, а запрос создал бы воркеров: без шины они не создаются (ничего не создаётся и не удаляется). Уменьшение без шины разрешено. Выполните `POST /api/bootstrap` |
| `POST /api/bus/broadcast` → 503 «шина недоступна: … Если шина не развёрнута, выполните POST /api/bootstrap» | Шина недоступна. Причины те же, что в двух предыдущих строках |
| `demo.sh` завершился с кодом 1 | Были проваленные проверки (`✗`) или preflight не дождался готовности. Список `✗` — в конце вывода после `Проверок: N, ошибок: M` |
| `ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)` | `deploy.sh`, `demo.sh` и `teardown.sh` выполняются через `python3` (3.11 или новее). Установите `python3` из репозитория Astra (см. 1.2) |
| `ОШИБКА: <ПЕРЕМЕННАЯ> должно быть целым числом секунд, получено '…'` (у `TEARDOWN_RETRIES` — `… должно быть целым числом, получено '…'`) | Таймауты и `TEARDOWN_RETRIES` — целые неотрицательные числа без арифметики: `JOB_TIMEOUT=120`, а не `2*60` (см. 4.1) |
| `ОШИБКА: неизвестный аргумент: …` (код 2) | Лишний аргумент скрипта. `deploy.sh` и `demo.sh` аргументов не принимают, `teardown.sh` — только `--all`; справка — `-h`/`--help` |
| Логи лаунчера нужны после teardown | `teardown.sh` сохранил их в `${LOG_DIR:-/tmp}/rt-launcher-<время UTC>.log` (и `…-previous.log`) |
| В `<NFS_PATH>/events.log` NUL-байты, пропавшие строки | Файл записан версией без блокировки записей. Очистите: `sudo truncate -s0 <NFS_PATH>/events.log` (раздел [8](#8-удаление)) |
| Изменяющий запрос (`curl -X POST …`) → `403` «изменяющий запрос требует заголовок X-RT-Demo: 1» | Добавьте `-H 'X-RT-Demo: 1'` (раздел [10](#10-безопасность)) |
| `POST /api/teardown` → `409` «bootstrap ещё выполняется» | Bootstrap не остановился за 60 с (например, завис вызов Kubernetes API). Повторите teardown; `teardown.sh` повторяет сам |
| На дашборде «Общая папка недоступна: NFS не отвечает…» | Фоновый поток лаунчера не смог прочитать `/shared` больше 10 с (в `/api/status` → `shared.available = false`, причина в `shared.unavailable`); показан последний известный список. Проверьте NFS-сервер (`showmount -e <NFS_SERVER>`) и `kubectl -n rt-system describe pod -l app=rt-launcher`. Дашборд и API при этом работают |
| API вернул `500 {"error": …}` | Непредвиденная ошибка в лаунчере; трассировка в `kubectl -n rt-system logs deploy/rt-launcher` |
| Число живых воркеров на дашборде меньше числа подов | Heartbeat (`rt:hb:<name>`, TTL 15 с) не обновляется. Смотрите `kubectl -n rt-system logs deploy/rt-worker-NNN` |
| Узел упал, поды воркеров долго не переезжают | Воркеры терпят taint'ы `not-ready`/`unreachable` 10 с, затем вытесняются. Если поды не переехали, проверьте `kubectl get nodes` и свободную память на оставшихся узлах |

---

## 10. Безопасность

Демо рассчитано на изолированную учебную сеть. Что сделано и чего нет:

- **Нет аутентификации и TLS.** HTTP API и дашборд доступны по HTTP любому, кто
  видит NodePort 10080 на любом узле (или проброс `port-forward --address
  0.0.0.0`). Такой пользователь может масштабировать воркеров, удалять поды и
  выполнять teardown.
- **Заголовок `X-RT-Demo: 1` — только защита от CSRF.** Каждый изменяющий
  запрос (`POST`/`DELETE`: `/api/bootstrap`, `/api/workers`,
  `/api/workers/<name>`, `/api/pods/<pod>/delete`, `/api/bus/broadcast`,
  `/api/teardown`) без этого заголовка получает `403`. Цель — не дать чужой
  веб-странице, открытой в браузере пользователя, вызвать API: браузер не
  добавит такой заголовок к форме, а `fetch` с ним с чужого сайта требует
  CORS-preflight, который лаунчер не разрешает. Это **не аутентификация**:
  `curl` или любой клиент в сети добавит заголовок сам. Дашборд отправляет его
  автоматически, скрипты `deploy.sh`, `demo.sh`, `teardown.sh` — тоже.
  `GET` (`/`, `/api/status`, `/healthz`) заголовка не требуют.
- **HTTP-сервер — встроенный сервер werkzeug** (`app.run(threaded=True)`,
  Flask development server). Для одного лаунчера в демо его достаточно, для
  production он не предназначен (в логе пода при старте есть предупреждение
  werkzeug).
- **Redis без пароля.** Доступ к шине ограничен NetworkPolicy
  `redis-bus-ingress` (раздел [2.2](#22-networkpolicy-для-redis-шины)), но
  flannel этого кластера её не применяет.
- **RBAC.** ServiceAccount `rt-launcher` получает в namespace `rt-system`
  только глаголы, которые вызывает код (см.
  [developer.md, раздел 6](developer.md#6-rbac)); ClusterRole нет.
- **securityContext.** У всех контейнеров (лаунчер в `k8s/30-launcher.yaml`;
  redis-bus, bus-initializer и воркеры, которые строит `manifests.py`) задано
  `allowPrivilegeEscalation: false`. Возможное дальнейшее усиление —
  `readOnlyRootFilesystem: true` (запись идёт только в `/shared`, но Redis,
  Python и прочие процессы могут писать во временные каталоги). Оно на
  кластере не проверялось и поэтому не включено; при включении может
  понадобиться `emptyDir` для `/tmp`.
- **Воркер TCP (NodePort 10001–10003).** Каждое подключение обслуживается не
  дольше 2 с суммарно и одновременно — не больше 16; лишние подключения
  закрываются сразу без ответа. Медленный клиент не держит поток воркера.
