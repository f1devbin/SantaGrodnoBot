#!/usr/bin/env bash
# Установка/обновление systemd-сервиса бота на сервере.
# Запускать от root из каталога проекта:  sudo bash deploy/install.sh
set -euo pipefail

APP_DIR="/var/www/SantaGrodnoBot"
APP_USER="anonymous"
SERVICE_NAME="santagrodno"

cd "$APP_DIR"

if [ ! -f "$APP_DIR/config.env" ]; then
    echo "ОШИБКА: нет $APP_DIR/config.env (скопируйте config.env.example и впишите BOT_TOKEN)" >&2
    exit 1
fi

mkdir -p "$APP_DIR/data"
chown -R "${APP_USER}:${APP_USER}" "$APP_DIR"
chmod 600 "$APP_DIR/config.env"
chmod 700 "$APP_DIR/data"
chmod 755 "$APP_DIR/bot.py" "$APP_DIR/tools/setup_profile.py"

install -m 644 "$APP_DIR/deploy/santagrodno.service" "/etc/systemd/system/${SERVICE_NAME}.service"
systemctl daemon-reload
systemctl enable "${SERVICE_NAME}.service" >/dev/null
systemctl restart "${SERVICE_NAME}.service"
sleep 3
systemctl --no-pager --full status "${SERVICE_NAME}.service" | sed -n '1,15p' || true
