FROM astralinux:1.8

# Отключение интерактивных диалогов при установке пакетов
ENV DEBIAN_FRONTEND=noninteractive

# Обновление пакетов и установка базовых утилит
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

CMD ["/bin/bash"]
