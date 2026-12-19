#!/usr/bin/env bash
# Сборка образа rt-demo и быстрая проверка его содержимого.
# Запускается обычным пользователем из группы docker (root не нужен).
set -euo pipefail

IMAGE="${IMAGE:-rt-demo:1.0}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo ">>> Сборка образа $IMAGE из $REPO_ROOT"
docker build -t "$IMAGE" .

echo ">>> Проверка: импорт redis, kubernetes, flask, rt_demo.launcher"
docker run --rm "$IMAGE" python3 -c "import redis, kubernetes, flask, rt_demo.launcher"

echo ">>> Проверка: redis-server --version"
docker run --rm "$IMAGE" redis-server --version

echo ">>> Образ $IMAGE собран и проверен."
echo "    Дальше: sudo scripts/load-image.sh (импорт в containerd на всех узлах)."
