#!/usr/bin/env bash
# Удаление демо rt-demo — обёртка над scripts/rt-ops.py teardown
# (пакет scripts/rt_ops, модуль teardown.py). Справка: scripts/teardown.sh --help
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
    echo "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)" >&2
    exit 1
fi
exec python3 -E "$(dirname "${BASH_SOURCE[0]}")/rt-ops.py" teardown "$@"
