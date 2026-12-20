#!/usr/bin/env bash
# Пошаговая демонстрация rt-demo — обёртка над scripts/rt-ops.py demo
# (пакет scripts/rt_ops, модуль demo.py). Справка: scripts/demo.sh --help
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
    echo "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)" >&2
    exit 1
fi
exec python3 -E "$(dirname "${BASH_SOURCE[0]}")/rt-ops.py" demo "$@"
