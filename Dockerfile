FROM astralinux:1.8

# Один образ для всех ролей rt-demo; роль задаётся командой контейнера:
#   python3 -m rt_demo.launcher | rt_demo.worker | rt_demo.bus_init, redis-server ...
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

# Только пакеты из репозиториев Astra (pip не используется).
# В базовом образе подключён лишь repository-main; python3-redis, python3-kubernetes,
# python3-flask и redis-server лежат в repository-extended — подключаем его
# (тем же зеркалом и протоколом, что и main в базовом образе).
RUN echo "deb http://dl.astralinux.ru/astra/stable/1.8_x86-64/repository-extended 1.8_x86-64 main contrib non-free" \
        > /etc/apt/sources.list.d/astra-extended.list \
    && apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-redis \
    python3-kubernetes \
    python3-flask \
    redis-server \
    redis-tools \
    procps \
    netcat-openbsd \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

COPY app/ /app/
WORKDIR /app

EXPOSE 8080

# Контейнер работает от root: общая папка NFS экспортируется с no_root_squash.
CMD ["python3", "-m", "rt_demo.launcher"]
