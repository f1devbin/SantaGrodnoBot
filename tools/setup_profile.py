#!/usr/bin/env python3
"""Настройка профиля бота: аватарка, описание, команды, отключение Privacy Mode.

Запуск (из корня проекта):
    python3 tools/setup_profile.py

Токен берётся из config.env или переменной окружения BOT_TOKEN (см. santa/config.py).
Скрипт идемпотентен: его можно запускать повторно.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from santa import texts  # noqa: E402
from santa.api import TelegramAPI, TelegramError  # noqa: E402
from santa.config import Settings  # noqa: E402


def main() -> int:
    settings = Settings.load()
    api = TelegramAPI(settings.token)
    ok = True

    # 1. Аватарка. Bot API принимает только .JPG: передаём файл через multipart как attach://profile_photo.
    avatar = settings.base_dir / "assets" / "avatar.jpg"
    if avatar.is_file():
        try:
            api.call(
                "setMyProfilePhoto",
                {"photo": {"type": "static", "photo": "attach://profile_photo"}},
                files={"profile_photo": (avatar.name, avatar.read_bytes(), "image/jpeg")},
            )
            print("✓ Аватарка установлена")
        except TelegramError as exc:
            ok = False
            print("✗ Не удалось установить аватарку:", exc)
    else:
        ok = False
        print("✗ Не найден файл аватарки:", avatar)

    # 2. Описание (показывается в пустом чате с ботом до /start) и краткое описание (в профиле).
    try:
        api.call("setMyDescription", {"description": texts.PROFILE_DESCRIPTION})
        api.call("setMyShortDescription", {"short_description": texts.PROFILE_SHORT_DESCRIPTION})
        print("✓ Описание и краткое описание обновлены")
    except TelegramError as exc:
        ok = False
        print("✗ Не удалось обновить описание:", exc)

    # 3. Список команд в меню.
    try:
        api.call("setMyCommands", {"commands": texts.BOT_COMMANDS})
        print("✓ Команды бота обновлены")
    except TelegramError as exc:
        ok = False
        print("✗ Не удалось обновить команды:", exc)

    # 4. Privacy Mode выключаем, чтобы бот получал в группах команды вида «!santa 3»
    #    (обычные сообщения, не начинающиеся с «/»). Bot API 10.5: setMySettings.
    try:
        api.call("setMySettings", {"can_read_all_group_messages": True})
        print("✓ Privacy Mode отключён: бот получает в группах все сообщения, включая «!santa 3»")
    except TelegramError as exc:
        ok = False
        print(
            "✗ Не удалось отключить Privacy Mode автоматически "
            "(вручную: @BotFather → /setprivacy → выбрать бота → Disable):",
            exc,
        )

    me = api.get_me()
    print(
        "getMe →",
        {key: me.get(key) for key in ("username", "first_name", "can_read_all_group_messages", "can_join_groups")},
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
