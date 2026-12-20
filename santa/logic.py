"""Бизнес-логика бота: команды администраторов, кнопки, жеребьёвка, рассылка.

Все публичные методы (handle_update, tick) выполняются под одним RLock:
long polling приходит из главного потока, дедлайны проверяет поток-планировщик.
"""
from __future__ import annotations

import logging
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, time as dt_time, timedelta, tzinfo
from typing import Any, Callable

from . import texts
from .api import TelegramAPI, TelegramError
from .config import Settings
from .db import Database

log = logging.getLogger(__name__)

_CMD_RE = re.compile(r"^[!/]santa(?:@([A-Za-z0-9_]+))?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

_FINISH_WORDS = {"finish", "итог", "завершить", "розыгрыш", "досрочно"}
_CANCEL_WORDS = {"cancel", "отмена", "отменить"}

_EMPTY_KEYBOARD: dict[str, Any] = {"inline_keyboard": []}

# Назначение подарков всегда происходит в полдень по часовому поясу бота (BOT_TZ).
ASSIGNMENT_HOUR = 12


def noon_deadline(now: int, days: int, tz: tzinfo, hour: int = ASSIGNMENT_HOUR) -> int:
    """Полдень через `days` календарных дней после даты старта сбора (в поясе tz)."""
    local_now = datetime.fromtimestamp(int(now), tz=tz)
    target_date = local_now.date() + timedelta(days=int(days))
    deadline = datetime.combine(target_date, dt_time(hour, 0), tzinfo=tz)
    return int(deadline.timestamp())


def _derangement(ids: list[int], rng: random.Random) -> list[int]:
    """Случайная перестановка без неподвижных точек: никто не дарит сам себе."""
    n = len(ids)
    if n == 2:
        return [ids[1], ids[0]]
    for _ in range(1000):
        perm = ids[:]
        rng.shuffle(perm)
        if all(a != b for a, b in zip(ids, perm)):
            return perm
    return ids[1:] + ids[:1]  # запасной детерминированный вариант


class SantaBot:
    def __init__(
        self,
        api: TelegramAPI,
        db: Database,
        settings: Settings,
        bot_username: str,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.api = api
        self.db = db
        self.settings = settings
        self.bot_username = bot_username
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._lock = threading.RLock()
        self._avatar_cache: dict[int, str | None] = {}

    def _now(self) -> int:
        return int(self._clock())

    # ================================================================ updates
    def handle_update(self, update: dict[str, Any]) -> None:
        with self._lock:
            if "message" in update:
                self._handle_message(update["message"])
            elif "channel_post" in update:
                self._handle_message(update["channel_post"])
            elif "callback_query" in update:
                self._handle_callback_query(update["callback_query"])

    def tick(self) -> None:
        """Периодическая задача планировщика: дедлайны, окно отмены, зависшие розыгрыши."""
        with self._lock:
            for event in self.db.due_open_events(self._now()):
                self._safe_finish_event(event)
            # Если бот упал посреди жеребьёвки/рассылки — доводим дело до конца.
            for event in self.db.events_in_drawing():
                self._safe_finish_event(event)
            for participant in self.db.participants_to_expire_cancel(self._now()):
                self._expire_cancel_button(participant)

    # =============================================================== messages
    def _handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        user = message.get("from") or {}
        text = (message.get("text") or "").strip()
        if not chat:
            return
        chat_type = chat.get("type")
        if chat_type == "private":
            if not user or user.get("is_bot"):
                return
            self._handle_private(user, text)
            return
        if chat_type not in ("group", "supergroup", "channel"):
            return
        if user.get("is_bot"):
            return
        if chat_type == "channel":
            # В канале у поста нет обычного автора: команду может опубликовать
            # только администратор канала, поэтому действуем от имени канала.
            actor = {
                "id": int(chat["id"]),
                "first_name": chat.get("title") or "канал",
                "username": chat.get("username"),
                "is_channel": True,
            }
        else:
            if not user:
                return
            actor = user
        match = _CMD_RE.match(text)
        if not match:
            return
        mentioned = match.group(1)
        if mentioned and mentioned.lower() != self.bot_username.lower():
            return
        self._handle_santa_command(message, chat, actor, (match.group(2) or "").strip())

    def _handle_private(self, user: dict[str, Any], text: str) -> None:
        user_id = int(user["id"])
        first = (text.split(maxsplit=1)[0] if text else "").split("@")[0].lower()
        now = self._now()
        if first in ("/start", "/help", "/santa"):
            self.db.touch_user(user, now, started=True)
            self._send_private(
                user_id,
                texts.welcome(
                    self.bot_username,
                    self.settings.default_days,
                    self.settings.min_days,
                    self.settings.max_days,
                ),
            )
            # Если пользователю ранее не удалось доставить данные подопечного — отправляем сейчас.
            self._deliver_pending(user)
            return
        self.db.touch_user(user, now)
        self._send_private(user_id, texts.private_hint(self.bot_username))

    def _send_private(self, user_id: int, text: str, **kwargs: Any) -> None:
        try:
            self.api.send_message(
                user_id, text, parse_mode="HTML", disable_web_page_preview=True, **kwargs
            )
        except TelegramError as exc:
            log.warning("Не удалось отправить сообщение в личку %s: %s", user_id, exc)

    # ================================================ команда !santa в чате
    def _handle_santa_command(
        self, message: dict[str, Any], chat: dict[str, Any], user: dict[str, Any], arg: str
    ) -> None:
        chat_id = int(chat["id"])
        chat_title = chat.get("title") or "чат"
        message_id = message.get("message_id")

        if not self._is_chat_admin(chat, user, message.get("sender_chat")):
            self._reply(chat_id, message_id, texts.not_admin())
            return

        now = self._now()
        word = arg.lower()
        if word in _FINISH_WORDS:
            event = self.db.get_open_event(chat_id)
            if not event:
                self._reply(chat_id, message_id, texts.no_active_event())
                return
            log.info("Чат %s: администратор %s завершает сбор досрочно (event %s)", chat_id, user["id"], event["id"])
            self._safe_finish_event(event)
            return
        if word in _CANCEL_WORDS:
            event = self.db.get_open_event(chat_id)
            if not event:
                self._reply(chat_id, message_id, texts.no_active_event())
                return
            self._cancel_event(event, now, by_user=user["id"])
            return
        # «!santa» без числа — сбор на 3 дня по умолчанию (default_days).
        days = self._parse_days(arg) if arg else self.settings.default_days
        if days is None:
            self._reply(
                chat_id,
                message_id,
                texts.bad_days(self.settings.min_days, self.settings.max_days, self.settings.default_days),
            )
            return

        active = self.db.get_active_event(chat_id)
        if active:
            self._reply(
                chat_id,
                message_id,
                texts.already_active(active["deadline_at"], self.settings.tz, self.settings.tz_label),
            )
            return

        deadline_at = noon_deadline(now, days, self.settings.tz)
        if not user.get("is_channel"):
            self.db.touch_user(user, now)
        try:
            event = self.db.create_event(chat_id, chat_title, days, int(user["id"]), now, deadline_at)
        except sqlite3.IntegrityError:
            # Защита от гонки: в БД есть уникальный индекс «один активный сбор на чат».
            active = self.db.get_active_event(chat_id)
            if active:
                self._reply(
                    chat_id,
                    message_id,
                    texts.already_active(active["deadline_at"], self.settings.tz, self.settings.tz_label),
                )
                return
            raise
        try:
            sent = self._send_collection_message(event)
        except (TelegramError, OSError) as exc:
            log.exception("Не удалось опубликовать сообщение о сборе (event %s)", event["id"])
            self.db.finish_event(event["id"], "cancelled", now)
            self._reply(chat_id, message_id, texts.start_failed())
            return
        self.db.set_event_message(event["id"], int(sent["message_id"]))
        self._pin_message(chat_id, int(sent["message_id"]), "сообщение о сборе")
        log.info(
            "Чат %s (%s): старт сбора участников, event_id=%s, дней=%s, до %s",
            chat_id, chat_title, event["id"], days, event["deadline_at"],
        )

    def _parse_days(self, arg: str) -> int | None:
        token = arg.split()[0]
        if not token.isdigit():
            return None
        days = int(token)
        if days < self.settings.min_days or days > self.settings.max_days:
            return None
        return days

    def _is_chat_admin(
        self, chat: dict[str, Any], user: dict[str, Any], sender_chat: dict[str, Any] | None
    ) -> bool:
        # Пост в канале может опубликовать только администратор канала.
        if chat.get("type") == "channel" and user.get("is_channel"):
            return True
        # Сообщение от имени самого чата — анонимный администратор.
        if sender_chat and sender_chat.get("id") == chat.get("id"):
            return True
        try:
            admins = self.api.get_chat_administrators(int(chat["id"])) or []
        except TelegramError as exc:
            log.warning("getChatAdministrators(%s): %s", chat.get("id"), exc)
            return False
        for admin in admins:
            if int((admin.get("user") or {}).get("id", 0)) == int(user["id"]):
                return True
        return False

    def _reply(self, chat_id: int, message_id: int | None, text: str) -> None:
        try:
            self.api.send_message(
                chat_id, text, parse_mode="HTML",
                disable_web_page_preview=True, reply_to=message_id,
            )
        except TelegramError as exc:
            log.warning("Не удалось ответить в чат %s: %s", chat_id, exc)

    # ============================================== сообщение о сборе и кнопка
    def _send_collection_message(self, event: dict[str, Any]) -> dict[str, Any]:
        markup = {
            "inline_keyboard": [[{
                "text": texts.join_button(0),
                "callback_data": f"join:{event['id']}",
            }]]
        }
        caption = texts.collection_caption(
            event["chat_title"], event["days"], event["deadline_at"],
            self.settings.tz, self.bot_username, self.settings.tz_label,
            participants=[],
        )
        file_id = self.db.get_meta("photo_file_id")
        if file_id:
            try:
                return self.api.send_photo(
                    event["chat_id"], file_id, caption=caption, parse_mode="HTML", reply_markup=markup
                )
            except TelegramError as exc:
                if exc.error_code != 400:
                    raise
                log.warning("Сохранённый file_id картинки не подошёл (%s) — загружаю заново", exc)
        sent = self.api.send_photo_upload(
            event["chat_id"], self.settings.photo_path, caption=caption, parse_mode="HTML", reply_markup=markup
        )
        sizes = sent.get("photo") or []
        if sizes:
            self.db.set_meta("photo_file_id", sizes[-1]["file_id"])
        return sent

    def _update_collection_message(self, event_id: int) -> None:
        """Обновляет подпись сообщения о сборе (список участников) и счётчик на кнопке."""
        event = self.db.get_event(event_id)
        if not event or not event.get("message_id"):
            return
        participants = self.db.list_active_participants(event_id)
        caption = texts.collection_caption(
            event["chat_title"], event["days"], event["deadline_at"],
            self.settings.tz, self.bot_username, self.settings.tz_label,
            participants=participants,
        )
        markup = {
            "inline_keyboard": [[{
                "text": texts.join_button(len(participants)),
                "callback_data": f"join:{event_id}",
            }]]
        }
        try:
            self.api.edit_message_caption(
                event["chat_id"], event["message_id"], caption,
                parse_mode="HTML", reply_markup=markup,
            )
        except TelegramError as exc:
            if exc.is_not_modified or exc.is_message_missing:
                log.debug("Сообщение о сборе не обновлено (event %s): %s", event_id, exc)
            else:
                log.warning("Не удалось обновить сообщение о сборе (event %s): %s", event_id, exc)

    def _remove_join_button(self, event: dict[str, Any]) -> None:
        """Убирает кнопку участия из сообщения о сборе (розыгрыш завершён/отменён)."""
        if not event or not event.get("message_id"):
            return
        try:
            self.api.edit_message_reply_markup(
                event["chat_id"], event["message_id"], reply_markup=_EMPTY_KEYBOARD
            )
        except TelegramError as exc:
            if exc.is_not_modified or exc.is_message_missing:
                log.debug("Кнопка участия уже убрана (event %s): %s", event["id"], exc)
            else:
                log.warning("Не удалось убрать кнопку участия (event %s): %s", event["id"], exc)

    def _pin_message(self, chat_id: int, message_id: int, what: str = "сообщение") -> None:
        """Закрепляет сообщение в чате с уведомлением всех участников."""
        try:
            self.api.pin_chat_message(chat_id, message_id, disable_notification=False)
        except TelegramError as exc:
            log.warning(
                "Не удалось закрепить %s в чате %s "
                "(боту нужно быть администратором с правом «Закреплять сообщения»): %s",
                what, chat_id, exc,
            )

    def _unpin_collection_message(self, event: dict[str, Any]) -> None:
        """Снимает закрепление сообщения о сборе после завершения/отмены сбора."""
        if not event or not event.get("message_id"):
            return
        try:
            self.api.unpin_chat_message(event["chat_id"], event["message_id"])
        except TelegramError as exc:
            if exc.is_message_missing:
                log.debug("Закреплённое сообщение уже удалено (event %s): %s", event["id"], exc)
            else:
                log.debug("Не удалось открепить сообщение о сборе (event %s): %s", event["id"], exc)

    def _notify_chat(self, chat_id: int, text: str, *, pin: bool = False) -> None:
        try:
            sent = self.api.send_message(
                chat_id, text, parse_mode="HTML", disable_web_page_preview=True
            )
        except TelegramError as exc:
            log.warning("Не удалось отправить сообщение в чат %s: %s", chat_id, exc)
            return
        message_id = (sent or {}).get("message_id")
        if pin and message_id:
            self._pin_message(chat_id, int(message_id), "сообщение о завершении сбора")

    # ====================================================== нажатия на кнопки
    def _handle_callback_query(self, callback: dict[str, Any]) -> None:
        callback_id = callback.get("id")
        user = callback.get("from") or {}
        data = callback.get("data") or ""
        answered = False
        try:
            action, _, raw_id = data.partition(":")
            if action == "join" and raw_id.isdigit():
                answered = True
                self._on_join(callback_id, user, int(raw_id))
            elif action == "cancel" and raw_id.isdigit():
                answered = True
                self._on_cancel(callback_id, user, int(raw_id))
            else:
                answered = True
                self._answer(callback_id, None, False)
        except Exception:
            log.exception("Ошибка обработки callback_query data=%r", data)
            if not answered:
                self._answer(callback_id, texts.callback_error(), True)

    def _answer(self, callback_id: str | None, text: str | None, show_alert: bool) -> None:
        if not callback_id:
            return
        try:
            self.api.answer_callback_query(callback_id, text=text, show_alert=show_alert)
        except TelegramError as exc:
            log.debug("answerCallbackQuery: %s", exc)

    def _on_join(self, callback_id: str | None, user: dict[str, Any], event_id: int) -> None:
        now = self._now()
        user_id = int(user["id"])
        event = self.db.get_event(event_id)
        if not event:
            self._answer(callback_id, texts.event_not_found(), True)
            return
        if event["status"] != "open" or event["deadline_at"] <= now:
            self._answer(callback_id, texts.answer_event_closed(), True)
            return

        existing = self.db.get_participant(event_id, user_id)
        if existing and existing["status"] == "active":
            self.db.touch_user(user, now)
            self._answer(callback_id, texts.answer_already_joined(), False)
            return

        self.db.touch_user(user, now)
        # Проверка, что пользователь запускал бота: без /start Telegram не даст написать ему первым.
        if not self.db.is_bot_started(user_id):
            self._answer(callback_id, texts.alert_must_start_bot(self.bot_username), True)
            return

        cancel_until = now + self.settings.cancel_window_seconds
        existing_dm_id = existing.get("dm_message_id") if existing else None
        self.db.add_or_reactivate_participant(event_id, user, now, cancel_until)
        dm_text = texts.dm_joined(
            event["chat_title"], event["deadline_at"], cancel_until, self.settings.tz, self.settings.tz_label
        )
        cancel_markup = {
            "inline_keyboard": [[{
                "text": texts.cancel_button(),
                "callback_data": f"cancel:{event_id}",
            }]]
        }
        # При повторном вступлении редактируем то же сообщение-подтверждение в ЛС,
        # а не присылаем новое (одно уведомление о статусе на чат/сбор).
        edited = False
        if existing_dm_id:
            try:
                self.api.edit_message_text(
                    user_id, existing_dm_id, dm_text,
                    parse_mode="HTML", reply_markup=cancel_markup,
                )
                edited = True
            except TelegramError as exc:
                if exc.is_not_modified:
                    edited = True
                elif exc.is_forbidden:
                    self.db.remove_participant(event_id, user_id)
                    log.info("ЛС пользователю %s недоступны (403): %s", user_id, exc.description)
                    self._answer(callback_id, texts.alert_dm_blocked(self.bot_username), True)
                    return
                elif exc.is_message_missing:
                    log.info(
                        "Сообщение-подтверждение в ЛС %s не найдено — отправляю новое", user_id
                    )
                else:
                    self.db.remove_participant(event_id, user_id)
                    log.warning("Не удалось обновить подтверждение участия %s: %s", user_id, exc)
                    self._answer(callback_id, texts.answer_join_failed(), True)
                    return
        dm_message_id = existing_dm_id
        if not edited:
            try:
                dm = self.api.send_message(
                    user_id, dm_text, parse_mode="HTML",
                    reply_markup=cancel_markup, disable_web_page_preview=True,
                )
            except TelegramError as exc:
                self.db.remove_participant(event_id, user_id)
                if exc.is_forbidden:
                    log.info("ЛС пользователю %s недоступны (403): %s", user_id, exc.description)
                    self._answer(callback_id, texts.alert_dm_blocked(self.bot_username), True)
                else:
                    log.warning("Не удалось отправить подтверждение участия %s: %s", user_id, exc)
                    self._answer(callback_id, texts.answer_join_failed(), True)
                return
            dm_message_id = (dm or {}).get("message_id")
            self.db.set_dm_message(event_id, user_id, dm_message_id)
        else:
            self.db.set_dm_message(event_id, user_id, existing_dm_id)
        self._update_collection_message(event_id)
        self._answer(callback_id, texts.answer_joined(), False)
        log.info(
            "Чат %s (event %s): + участник %s (@%s), всего %s",
            event["chat_id"], event_id, user_id, user.get("username") or "-", self.db.count_active(event_id),
        )

    def _on_cancel(self, callback_id: str | None, user: dict[str, Any], event_id: int) -> None:
        now = self._now()
        user_id = int(user["id"])
        event = self.db.get_event(event_id)
        if not event:
            self._answer(callback_id, texts.event_not_found(), True)
            return
        participant = self.db.get_participant(event_id, user_id)
        if not participant or participant["status"] != "active":
            self._answer(callback_id, texts.answer_not_participant(), False)
            return
        if event["status"] != "open":
            self._answer(callback_id, texts.alert_cancel_after_finish(event["status"]), True)
            return
        if now > participant["cancel_until"]:
            self._expire_cancel_button({**participant, "chat_title": event["chat_title"]})
            self._answer(callback_id, texts.alert_cancel_expired(), True)
            return

        self.db.cancel_participant(event_id, user_id, now)
        if participant.get("dm_message_id"):
            rejoin_markup = {
                "inline_keyboard": [[{
                    "text": texts.rejoin_button(),
                    "callback_data": f"join:{event_id}",
                }]]
            }
            try:
                self.api.edit_message_text(
                    user_id, participant["dm_message_id"], texts.dm_cancelled(event["chat_title"]),
                    parse_mode="HTML", reply_markup=rejoin_markup,
                )
            except TelegramError as exc:
                if not (exc.is_not_modified or exc.is_message_missing):
                    log.warning("Не удалось обновить ЛС после отмены участия (%s): %s", user_id, exc)
        self._update_collection_message(event_id)
        self._answer(callback_id, texts.answer_cancel_ok(), False)
        log.info(
            "Чат %s (event %s): - участник %s отменил участие, осталось %s",
            event["chat_id"], event_id, user_id, self.db.count_active(event_id),
        )

    def _close_cancel_dm(self, participant: dict[str, Any], text: str) -> None:
        """Убирает кнопку отмены из ЛС участника и заменяет текст статуса."""
        if not participant.get("dm_message_id") or participant.get("dm_removed"):
            return
        user_id = int(participant["user_id"])
        event_id = int(participant["event_id"])
        try:
            self.api.edit_message_text(
                user_id, participant["dm_message_id"], text,
                parse_mode="HTML", reply_markup=_EMPTY_KEYBOARD,
            )
        except TelegramError as exc:
            if not (exc.is_not_modified or exc.is_message_missing):
                log.warning("Не удалось убрать кнопку отмены у %s (event %s): %s", user_id, event_id, exc)
        self.db.mark_dm_removed(event_id, user_id)

    def _close_cancel_dms(self, event_id: int, text: str) -> None:
        """Убирает кнопки отмены у всех активных участников завершённого сбора."""
        for participant in self.db.list_active_participants(int(event_id)):
            self._close_cancel_dm(participant, text)

    def _expire_cancel_button(self, participant: dict[str, Any]) -> None:
        """Убирает кнопку отмены из ЛС, когда 24-часовое окно истекло."""
        self._close_cancel_dm(participant, texts.dm_cancel_expired())

    # ================================================ отмена и завершение сбора
    def _cancel_event(self, event: dict[str, Any], now: int, by_user: int) -> None:
        if not self.db.cancel_event(event["id"], now):
            return
        self._remove_join_button(event)
        self._unpin_collection_message(event)
        self._close_cancel_dms(
            event["id"],
            texts.dm_collection_closed(event["chat_title"], "Сбор участников отменён администратором чата."),
        )
        self._notify_chat(event["chat_id"], texts.event_cancelled(), pin=True)
        log.info("Чат %s (event %s): сбор отменён администратором %s", event["chat_id"], event["id"], by_user)

    def _safe_finish_event(self, event: dict[str, Any]) -> None:
        try:
            self._finish_event(event)
        except Exception:
            log.exception("Не удалось завершить розыгрыш (event %s)", event.get("id"))

    def _finish_event(self, event: dict[str, Any]) -> None:
        event_id = int(event["id"])
        now = self._now()
        if event["status"] == "open":
            if not self.db.claim_event_for_drawing(event_id, now):
                return  # уже обработан другим вызовом
        elif event["status"] != "drawing":
            return

        event = self.db.get_event(event_id)
        if not event:
            return

        # 1. Убираем кнопку участия из сообщения о сборе и снимаем закрепление.
        self._remove_join_button(event)
        self._unpin_collection_message(event)

        participants = self.db.list_active_participants(event_id)
        log.info("Чат %s (event %s): завершаю сбор, участников: %s", event["chat_id"], event_id, len(participants))

        # Перед самой жеребьёвкой проверяем, что все участники всё ещё состоят
        # в чате/канале (getChatMember: вышли, удалены или не найдены) и что им
        # можно написать в ЛС (sendChatAction не отправляет сообщение, но Telegram
        # вернёт 403/400, если пользователь заблокировал бота). Исключаем только
        # явно выбывших/недоступных; временные ошибки (429/5xx/сеть) и нехватка
        # прав на проверку участника не выбрасывают.
        excluded_count = 0
        left_count = 0
        already_assigned = any(p.get("partner_id") is not None for p in participants)
        if not already_assigned and len(participants) >= 2:
            excluded = self._exclude_unreachable_participants(
                event_id, int(event["chat_id"]), participants
            )
            excluded_count = len(excluded)
            left_count = sum(1 for _participant, reason in excluded if reason == "left")
            if excluded:
                participants = self.db.list_active_participants(event_id)
                log.info(
                    "event %s: перед жеребьёвкой исключены участники: %s, осталось: %s",
                    event_id,
                    ", ".join(
                        f"{texts.user_display(p)} ({'вышел из чата' if reason == 'left' else 'ЛС недоступны'})"
                        for p, reason in excluded
                    ),
                    len(participants),
                )

        if len(participants) < 2:
            self.db.finish_event(event_id, "failed", now)
            self._close_cancel_dms(
                event_id,
                texts.dm_collection_closed(
                    event["chat_title"],
                    "Сбор участников завершён, но назначение подарков не состоялось: "
                    "участников меньше двух.",
                ),
            )
            self._notify_chat(
                event["chat_id"],
                texts.draw_failed_not_enough(
                    len(participants), self.bot_username, self.settings.default_days,
                    excluded_count=excluded_count, left_count=left_count,
                ),
                pin=True,
            )
            log.info("event %s: участников недостаточно (%s) — розыгрыш не проведён", event_id, len(participants))
            return

        # 2. Жеребьёвка (идемпотентно: если уже назначено — не пересчитываем).
        if any(p.get("partner_id") is None for p in participants):
            self._assign_partners(event_id, participants)
            participants = self.db.list_active_participants(event_id)

        # 3. Рассылка данных подопечных в личку.
        for participant in participants:
            if participant.get("delivery") == "sent":
                continue
            self._deliver_assignment(event, participant)
            self._sleep(self.settings.send_pause)

        # 4. Фиксируем результат и публикуем сообщение в чат.
        self.db.finish_event(event_id, "drawn", now)
        # После назначения подарков отмена участия невозможна — убираем кнопку из ЛС.
        self._close_cancel_dms(event_id, texts.dm_assignment_done(event["chat_title"]))
        fresh = self.db.list_active_participants(event_id)
        failed = [p for p in fresh if p.get("delivery") != "sent"]
        failed_names = [texts.user_display(p) for p in failed]
        self._notify_chat(
            event["chat_id"],
            texts.draw_result(
                len(fresh), failed_names, self.bot_username,
                excluded_count=excluded_count, left_count=left_count,
            ),
            pin=True,
        )
        log.info(
            "event %s: розыгрыш проведён, доставлено %s из %s%s%s",
            event_id, len(fresh) - len(failed), len(fresh),
            f", исключено до жеребьёвки: {excluded_count}" if excluded_count else "",
            f", не доставлено: {failed_names}" if failed_names else "",
        )

    @staticmethod
    def _is_chat_member_active(member: dict[str, Any]) -> bool:
        """True, если пользователь всё ещё состоит в чате/канале."""
        status = str(member.get("status") or "member")
        if status == "restricted":
            return bool(member.get("is_member"))
        return status not in ("left", "kicked")

    def _exclude_unreachable_participants(
        self, event_id: int, chat_id: int, participants: list[dict[str, Any]]
    ) -> list[tuple[dict[str, Any], str]]:
        """Проверяет, что участник ещё в чате и ему можно написать, и исключает выбывших.

        Членство проверяется через getChatMember (left / kicked / restricted без
        is_member), доступность ЛС — через sendChatAction (сообщение не отправляется,
        но при блокировке/деактивации Telegram отвечает 403/400). Временные ошибки
        и нехватка прав на проверку участника не исключают.
        """
        excluded: list[tuple[dict[str, Any], str]] = []
        now = self._now()
        for participant in participants:
            user_id = int(participant["user_id"])
            reason: str | None = None
            detail = ""
            try:
                member = self.api.get_chat_member(chat_id, user_id) or {}
                member_status = str(member.get("status") or "member")
                if not self._is_chat_member_active(member):
                    reason = "left"
                    detail = f"getChatMember: {member_status}"
            except TelegramError as exc:
                if exc.is_chat_member_missing:
                    reason = "left"
                    detail = f"getChatMember: {exc.description}"
                else:
                    log.warning(
                        "event %s: не удалось проверить членство %s в чате %s, участник остаётся: %s",
                        event_id, user_id, chat_id, exc,
                    )
            if reason is None:
                try:
                    self.api.send_chat_action(user_id, "typing")
                except TelegramError as exc:
                    if exc.is_user_unreachable:
                        reason = "blocked"
                        detail = f"sendChatAction: {exc.description}"
                    else:
                        log.warning(
                            "event %s: не удалось проверить доступность ЛС %s, участник остаётся: %s",
                            event_id, user_id, exc,
                        )
            if reason is not None and self.db.exclude_participant(
                event_id, user_id, now, status=reason
            ):
                excluded.append((participant, reason))
                log.info(
                    "event %s: участник %s исключён — %s (%s)",
                    event_id, texts.user_display(participant),
                    "вышел из чата" if reason == "left" else "ЛС недоступны",
                    detail,
                )
            self._sleep(self.settings.send_pause)
        return excluded

    def _assign_partners(self, event_id: int, participants: list[dict[str, Any]]) -> None:
        ids = [int(p["user_id"]) for p in participants]
        order = _derangement(ids, self._rng)
        by_id = {int(p["user_id"]): p for p in participants}
        for santa_id, partner_id in zip(ids, order):
            self.db.set_partner(event_id, santa_id, by_id[partner_id])

    # ==================================================== доставка данных Санты
    def _deliver_pending(self, user: dict[str, Any]) -> None:
        """Досылает данные подопечного, если ранее не смогли написать пользователю."""
        for row in self.db.pending_deliveries(int(user["id"])):
            event = self.db.get_event(int(row["event_id"]))
            if not event or event["status"] != "drawn":
                continue
            if self._deliver_assignment(event, row):
                log.info("Данные подопечного доставлены пользователю %s (event %s) после /start", user["id"], event["id"])

    def _deliver_assignment(self, event: dict[str, Any], participant: dict[str, Any]) -> bool:
        user_id = int(participant["user_id"])
        partner_id = participant.get("partner_id")
        if partner_id is None:
            log.error("event %s: у участника %s не назначен подопечный", event["id"], user_id)
            return False
        text = texts.gift_caption(
            event["chat_title"],
            participant.get("partner_first_name") or "Участник",
            participant.get("partner_username"),
            int(partner_id),
        )
        avatar = self._avatar_file_id(int(partner_id))
        try:
            if avatar:
                try:
                    self.api.send_photo(user_id, avatar, caption=text, parse_mode="HTML")
                except TelegramError as exc:
                    if exc.is_forbidden:
                        raise
                    log.warning("Аватарка %s не отправилась как фото (%s) — отправляю текст", partner_id, exc)
                    self.api.send_message(user_id, text, parse_mode="HTML", disable_web_page_preview=True)
            else:
                self.api.send_message(user_id, text, parse_mode="HTML", disable_web_page_preview=True)
        except TelegramError as exc:
            self.db.set_delivery(int(event["id"]), user_id, "failed")
            log.warning("event %s: не удалось доставить данные участнику %s: %s", event["id"], user_id, exc)
            return False
        self.db.set_delivery(int(event["id"]), user_id, "sent")
        return True

    def _avatar_file_id(self, user_id: int) -> str | None:
        """file_id аватарки пользователя (самый большой размер) или None, если фото нет."""
        if user_id in self._avatar_cache:
            return self._avatar_cache[user_id]
        try:
            result = self.api.get_user_profile_photos(user_id, limit=1) or {}
        except TelegramError as exc:
            log.warning("Не удалось получить аватарку %s: %s", user_id, exc)
            return None  # ошибку не кэшируем — попробуем в следующий раз
        file_id: str | None = None
        photos = result.get("photos") or []
        if photos and photos[0]:
            best = max(
                photos[0],
                key=lambda s: (int(s.get("width") or 0) * int(s.get("height") or 0), int(s.get("file_size") or 0)),
            )
            file_id = best.get("file_id")
        self._avatar_cache[user_id] = file_id
        return file_id
