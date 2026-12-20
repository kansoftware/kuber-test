#!/usr/bin/env bash
# Развёртывание демо rt-demo — обёртка над scripts/rt-ops.py deploy
# (пакет scripts/rt_ops, модуль deploy.py). Справка: scripts/deploy.sh --help
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
    echo "ОШИБКА: python3 не найден в PATH (нужен Python >= 3.11)" >&2
    exit 1
fi
exec python3 -E "$(dirname "${BASH_SOURCE[0]}")/rt-ops.py" deploy "$@"
