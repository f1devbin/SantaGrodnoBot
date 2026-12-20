#!/usr/bin/env python3
"""Точка входа бота «Тайный Санта» (@SantaGrodnoBot).

Запуск:  python3 bot.py
Long polling в главном потоке + фоновый планировщик (дедлайны сборов и окно отмены).
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

# Чтобы работал запуск `python3 /path/to/bot.py` из любой директории.
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from santa.api import TelegramAPI, TelegramError  # noqa: E402
from santa.config import Settings  # noqa: E402
from santa.db import Database  # noqa: E402
from santa.logic import SantaBot  # noqa: E402

log = logging.getLogger("santagrodno")


def setup_logging() -> None:
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("urllib").setLevel(logging.WARNING)


def wait_for_me(api: TelegramAPI, stop: threading.Event, attempts: int = 12, delay: float = 5.0):
    last_error: TelegramError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return api.get_me()
        except TelegramError as exc:
            last_error = exc
            if exc.error_code in (401, 404):
                log.critical("Telegram отклонил токен бота: %s", exc)
                return None
            log.warning("getMe не удался (попытка %s/%s): %s", attempt, attempts, exc)
            if stop.wait(delay):
                return None
    log.critical("Не удалось связаться с Telegram API: %s", last_error)
    return None


def scheduler_loop(bot: SantaBot, stop: threading.Event, interval: float) -> None:
    while not stop.is_set():
        try:
            bot.tick()
        except Exception:
            log.exception("Ошибка планировщика")
        stop.wait(interval)


def main() -> int:
    setup_logging()
    try:
        settings = Settings.load()
    except RuntimeError as exc:
        log.critical("%s", exc)
        return 2

    stop = threading.Event()

    def handle_signal(signum, _frame) -> None:
        log.info("Получен сигнал %s — останавливаюсь", signum)
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    db = Database(settings.db_path)
    db.init()
    api = TelegramAPI(settings.token, settings.api_base_url)

    me = wait_for_me(api, stop)
    if not me:
        db.close()
        return 1

    bot_username = me["username"]
    log.info("Бот запущен: @%s (id %s)", bot_username, me["id"])
    if not me.get("can_read_all_group_messages"):
        log.warning(
            "Privacy Mode включён: команда «!santa 3» в группах не будет доходить до бота. "
            "Запустите tools/setup_profile.py (или @BotFather -> /setprivacy -> Disable, "
            "либо /santa 3 — команды со слэшем доставляются всегда)."
        )

    bot = SantaBot(api, db, settings, bot_username)
    try:
        bot.tick()  # подхватываем незавершённые розыгрыши после перезапуска
    except Exception:
        log.exception("Ошибка при стартовой проверке задач")

    scheduler = threading.Thread(
        target=scheduler_loop, args=(bot, stop, settings.tick_interval), name="scheduler", daemon=True
    )
    scheduler.start()

    # Пропускаем накопившиеся за время простоя обновления: старые кнопки/команды не актуальны.
    offset: int | None = None
    try:
        pending = api.get_updates(offset=-1, limit=1, timeout=0, max_retries=0)
        if pending:
            offset = int(pending[-1]["update_id"]) + 1
    except TelegramError as exc:
        log.warning("Не удалось получить последний update_id: %s", exc)

    try:
        while not stop.is_set():
            try:
                updates = api.get_updates(
                    offset=offset,
                    timeout=settings.poll_timeout,
                    allowed_updates=["message", "channel_post", "callback_query"],
                    max_retries=0,
                )
            except TelegramError as exc:
                if stop.is_set():
                    break
                log.error("getUpdates: %s", exc)
                stop.wait(3.0)
                continue
            for update in updates or []:
                offset = int(update["update_id"]) + 1
                try:
                    bot.handle_update(update)
                except Exception:
                    log.exception("Ошибка обработки update_id=%s", update.get("update_id"))
    finally:
        stop.set()
        scheduler.join(timeout=settings.poll_timeout + 10)
        db.close()
        log.info("Бот остановлен")
    return 0


if __name__ == "__main__":
    sys.exit(main())
