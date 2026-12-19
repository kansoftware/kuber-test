"""rt-demo: демо-приложение Kubernetes «система реального времени».

Пакет копируется в образ rt-demo:1.0 (см. Dockerfile); каждый процесс
запускается как ``python3 -m rt_demo.<модуль>`` в своём pod'е.

Модули и их роли:

* :mod:`rt_demo.config` — настройки из переменных окружения (Config);
* :mod:`rt_demo.common` — общие помощники: имена каналов и ключей
  Redis-шины, протоколы клиента Redis, JSON-события, строки логов общей
  папки, настройка логирования;
* :mod:`rt_demo.manifests` — чистые функции, строящие манифесты
  Kubernetes (Redis-шина, Job bus-initializer, worker'ы);
* :mod:`rt_demo.launcher` — оркестратор внутри кластера (роль
  launcher): bootstrap, масштабирование, teardown, HTTP API и дашборд
  на :8080;
* :mod:`rt_demo.dashboard` — HTML-страница дашборда launcher'а;
* :mod:`rt_demo.bus_init` — Job bus-initializer (роль bus-init):
  очистка шины, флаг готовности, подготовка общей папки;
* :mod:`rt_demo.worker` — процесс worker'а (роль worker): регистрация и
  heartbeat на шине, команды ping/touch, TCP-ответ RT-SYSTEM-OK.

Роль bus — сам Redis (redis-server из того же образа). Пакеты redis,
kubernetes и flask импортируются лениво (Ruling R1), поэтому модули
импортируются и тестируются на хосте без этих пакетов.
"""
