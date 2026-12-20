#!/usr/bin/env bash
# Деплой проекта на сервер с локальной машины.
# Использование:  bash deploy/deploy.sh user@host
# Или задайте цель через переменную окружения SANTA_REMOTE=user@host.
# Потребуется доступ по SSH (и sudo на сервере). Данные (data/) и config.env на сервере не затрагиваются.
set -euo pipefail

REMOTE="${1:-${SANTA_REMOTE:-}}"
if [ -z "${REMOTE}" ]; then
    echo "Использование: bash deploy/deploy.sh user@host (или задайте SANTA_REMOTE)" >&2
    exit 1
fi

REMOTE_USER="${REMOTE%%@*}"
REMOTE_HOST="${REMOTE#*@}"
REMOTE_DIR="${REMOTE_DIR:-/var/www/SantaGrodnoBot}"
LOCAL_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Готовлю каталог ${REMOTE_DIR} на ${REMOTE_HOST}"
ssh -o ConnectTimeout=10 "$REMOTE" "sudo mkdir -p '${REMOTE_DIR}' && sudo chown '${REMOTE_USER}:${REMOTE_USER}' '${REMOTE_DIR}'"

echo "==> Копирую файлы проекта"
rsync -az --delete \
    --exclude '.git' \
    --exclude '.github' \
    --exclude '__pycache__' \
    --exclude '*.pyc' \
    --exclude 'data/' \
    --exclude 'logs/' \
    --exclude 'config.env' \
    -e "ssh -o ConnectTimeout=10" \
    "${LOCAL_DIR}/" "${REMOTE}:${REMOTE_DIR}/"

echo "==> Устанавливаю и перезапускаю сервис"
ssh -o ConnectTimeout=10 "$REMOTE" "sudo bash '${REMOTE_DIR}/deploy/install.sh'"
