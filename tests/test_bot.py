"""Юнит-тесты логики бота с эмулятором Telegram Bot API (без сети).

Запуск из корня проекта:
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import logging
import random
import sqlite3
import sys
import tempfile
import unittest
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Ожидаемые предупреждения (403 в тестах) не должны засорять вывод тестов.
logging.disable(logging.ERROR)

from santa import texts  # noqa: E402
from santa.api import TelegramError  # noqa: E402
from santa.config import Settings  # noqa: E402
from santa.db import Database  # noqa: E402
from santa.logic import SantaBot, _derangement, noon_deadline  # noqa: E402


class FakeClock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += seconds


class FakeAPI:
    """Эмулятор Telegram Bot API: записывает вызовы, имитирует 403 для личек."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._next_id = 100
        self.admins: dict[int, list[int]] = {}
        self.started_users: set[int] = set()  # кому бот может писать первым
        self.blocked: set[int] = set()        # кто заблокировал бота
        self.avatars: dict[int, str | None] = {}
        self.messages: dict[tuple[int, int], dict] = {}
        self.answers: list[dict] = []
        self.pinned: dict[int, list[int]] = {}
        self.pin_denied: set[int] = set()
        self.unpinned: list[tuple[int, int]] = []
        self.chat_action_errors: dict[int, TelegramError] = {}
        self.member_statuses: dict[tuple[int, int], str] = {}
        self.member_is_member: dict[tuple[int, int], bool] = {}
        self.member_errors: dict[tuple[int, int], TelegramError] = {}

    # ------------------------------------------------------------- служебное
    def _record(self, method: str, **params) -> None:
        self.calls.append({"method": method, "params": params})

    def calls_of(self, method: str) -> list[dict]:
        return [call["params"] for call in self.calls if call["method"] == method]

    def _check_dm(self, method: str, chat_id: int) -> None:
        if chat_id > 0 and chat_id in self.blocked:
            raise TelegramError(method, 403, "Forbidden: bot was blocked by the user")
        if chat_id > 0 and chat_id not in self.started_users:
            raise TelegramError(method, 403, "Forbidden: bot can't initiate conversation with a user")

    def _new_message(self, chat_id: int, **data) -> int:
        self._next_id += 1
        message_id = self._next_id
        self.messages[(chat_id, message_id)] = {"chat_id": chat_id, "message_id": message_id, **data}
        return message_id

    def messages_to(self, chat_id: int) -> list[dict]:
        return [msg for (cid, _), msg in self.messages.items() if cid == chat_id]

    # ---------------------------------------------------------------- методы
    def send_message(self, chat_id, text, *, parse_mode=None, reply_markup=None,
                     disable_web_page_preview=True, reply_to=None):
        self._record("sendMessage", chat_id=chat_id, text=text, parse_mode=parse_mode,
                     reply_markup=reply_markup, reply_to=reply_to)
        self._check_dm("sendMessage", chat_id)
        message_id = self._new_message(chat_id, kind="text", text=text, markup=reply_markup)
        return {"message_id": message_id, "chat": {"id": chat_id}, "text": text}

    def send_photo(self, chat_id, photo, *, caption=None, parse_mode=None, reply_markup=None):
        self._record("sendPhoto", chat_id=chat_id, photo=photo, caption=caption,
                     parse_mode=parse_mode, reply_markup=reply_markup)
        self._check_dm("sendPhoto", chat_id)
        message_id = self._new_message(chat_id, kind="photo", text=caption, markup=reply_markup, photo=photo)
        return {"message_id": message_id, "chat": {"id": chat_id}, "photo": [{"file_id": photo}]}

    def send_photo_upload(self, chat_id, path, *, caption=None, parse_mode=None, reply_markup=None):
        self._record("sendPhotoUpload", chat_id=chat_id, path=str(path), caption=caption,
                     parse_mode=parse_mode, reply_markup=reply_markup)
        self._check_dm("sendPhoto", chat_id)
        message_id = self._new_message(chat_id, kind="photo", text=caption, markup=reply_markup, photo="uploaded_file_id")
        return {"message_id": message_id, "chat": {"id": chat_id}, "photo": [{"file_id": "uploaded_file_id"}]}

    def send_chat_action(self, chat_id, action="typing"):
        self._record("sendChatAction", chat_id=chat_id, action=action)
        error = self.chat_action_errors.get(chat_id)
        if error is not None:
            raise error
        self._check_dm("sendChatAction", chat_id)
        return True

    def edit_message_text(self, chat_id, message_id, text, *, parse_mode=None, reply_markup=None,
                          disable_web_page_preview=True):
        self._record("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup)
        msg = self.messages.get((chat_id, message_id))
        if msg is None:
            raise TelegramError("editMessageText", 400, "Bad Request: message to edit not found")
        msg["text"] = text
        msg["markup"] = reply_markup
        return True

    def edit_message_reply_markup(self, chat_id, message_id, *, reply_markup):
        self._record("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)
        msg = self.messages.get((chat_id, message_id))
        if msg is None:
            raise TelegramError("editMessageReplyMarkup", 400, "Bad Request: message to edit not found")
        msg["markup"] = reply_markup
        return True

    def edit_message_caption(self, chat_id, message_id, caption, *, parse_mode=None, reply_markup=None):
        self._record("editMessageCaption", chat_id=chat_id, message_id=message_id,
                     caption=caption, parse_mode=parse_mode, reply_markup=reply_markup)
        msg = self.messages.get((chat_id, message_id))
        if msg is None:
            raise TelegramError("editMessageCaption", 400, "Bad Request: message to edit not found")
        if msg.get("text") == caption and msg.get("markup") == reply_markup:
            raise TelegramError("editMessageCaption", 400, "Bad Request: message is not modified")
        msg["text"] = caption
        msg["markup"] = reply_markup
        return True

    def answer_callback_query(self, callback_query_id, text=None, *, show_alert=False):
        self._record("answerCallbackQuery", callback_query_id=callback_query_id, text=text, show_alert=show_alert)
        self.answers.append({"callback_id": callback_query_id, "text": text, "show_alert": show_alert})
        return True

    def pin_chat_message(self, chat_id, message_id, *, disable_notification=False):
        self._record("pinChatMessage", chat_id=chat_id, message_id=message_id,
                     disable_notification=disable_notification)
        if chat_id in self.pin_denied:
            raise TelegramError("pinChatMessage", 400, "Bad Request: not enough rights to pin a message")
        self.pinned.setdefault(chat_id, []).append(message_id)
        return True

    def unpin_chat_message(self, chat_id, message_id):
        self._record("unpinChatMessage", chat_id=chat_id, message_id=message_id)
        if message_id in self.pinned.get(chat_id, []):
            self.pinned[chat_id].remove(message_id)
        self.unpinned.append((chat_id, message_id))
        return True

    def get_chat_administrators(self, chat_id):
        self._record("getChatAdministrators", chat_id=chat_id)
        return [{"user": {"id": uid}} for uid in self.admins.get(chat_id, [])]

    def get_chat_member(self, chat_id, user_id):
        self._record("getChatMember", chat_id=chat_id, user_id=user_id)
        error = self.member_errors.get((chat_id, user_id))
        if error is not None:
            raise error
        status = self.member_statuses.get((chat_id, user_id), "member")
        return {
            "status": status,
            "user": {"id": user_id, "is_bot": False},
            "is_member": self.member_is_member.get(
                (chat_id, user_id), status not in ("left", "kicked")
            ),
        }

    def get_user_profile_photos(self, user_id, *, offset=None, limit=1):
        self._record("getUserProfilePhotos", user_id=user_id, limit=limit)
        avatar = self.avatars.get(user_id)
        if not avatar:
            return {"total_count": 0, "photos": []}
        return {
            "total_count": 1,
            "photos": [[
                {"file_id": avatar + "_small", "width": 160, "height": 160},
                {"file_id": avatar + "_big", "width": 640, "height": 640},
            ]],
        }


CHAT_ID = -1001
CHANNEL_ID = -1009001
CHANNEL = {
    "id": CHANNEL_ID,
    "type": "channel",
    "title": "Гродно Канал",
    "username": "grodno_channel",
}
ADMIN = {"id": 1, "first_name": "Админ", "username": "admin"}
ALICE = {"id": 2, "first_name": "Алиса", "username": "alice"}
BOB = {"id": 3, "first_name": "Боб", "username": "bob"}
CAROL = {"id": 4, "first_name": "Кэрол"}
DAVE = {"id": 5, "first_name": "Дэйв", "username": "dave"}

START = 1_800_014_400  # 15 января 2027, 12:00 UTC — фиксированное «сейчас» для тестов


class SantaBotTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        photo = tmp / "santa.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.settings = Settings(
            token="TEST",
            base_dir=tmp,
            data_dir=tmp / "data",
            db_path=tmp / "data" / "santa.db",
            photo_path=photo,
            tz=timezone.utc,
            tz_label="UTC",
            send_pause=0.0,
        )
        self.db = Database(self.settings.db_path)
        self.db.init()
        self.api = FakeAPI()
        self.api.admins[CHAT_ID] = [ADMIN["id"]]
        self.clock = FakeClock(START)
        self.bot = SantaBot(
            self.api, self.db, self.settings, "SantaGrodnoBot",
            clock=self.clock, sleep=lambda _s: None, rng=random.Random(1234),
        )
        self.chat = {"id": CHAT_ID, "type": "supergroup", "title": "Гродно Чат"}
        self._update_id = 0

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------ помощники
    def _next_update_id(self) -> int:
        self._update_id += 1
        return self._update_id

    def group_message(self, user: dict, text: str, message_id: int | None = None) -> dict:
        return {
            "update_id": self._next_update_id(),
            "message": {
                "message_id": message_id or (500 + self._update_id),
                "from": user,
                "chat": self.chat,
                "text": text,
                "date": self.clock.now,
            },
        }

    def private_message(self, user: dict, text: str) -> dict:
        return {
            "update_id": self._next_update_id(),
            "message": {
                "message_id": 700 + self._update_id,
                "from": user,
                "chat": {"id": user["id"], "type": "private", "first_name": user["first_name"]},
                "text": text,
                "date": self.clock.now,
            },
        }

    def channel_post(self, text: str, message_id: int | None = None) -> dict:
        """Пост в канале: без поля from, автор — сам канал (sender_chat)."""
        return {
            "update_id": self._next_update_id(),
            "channel_post": {
                "message_id": message_id or (800 + self._update_id),
                "sender_chat": CHANNEL,
                "chat": CHANNEL,
                "text": text,
                "date": self.clock.now,
            },
        }

    def feed(self, update: dict) -> None:
        self.bot.handle_update(update)

    def start_user(self, user: dict) -> None:
        """Пользователь нажал /start в личке с ботом."""
        self.api.started_users.add(user["id"])
        self.feed(self.private_message(user, "/start"))

    def press(self, user: dict, data: str, callback_id: str | None = None) -> dict:
        callback_id = callback_id or f"cb-{user['id']}-{self._next_update_id()}"
        self.feed({
            "update_id": self._next_update_id(),
            "callback_query": {
                "id": callback_id,
                "from": user,
                "data": data,
                "chat_instance": "test",
                "message": {"message_id": 1, "chat": self.chat},
            },
        })
        return self.api.answers[-1]

    def start_event(self, days: int = 3) -> dict:
        self.feed(self.group_message(ADMIN, f"!santa {days}"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event, "розыгрыш не создан")
        return event

    def join(self, user: dict, event: dict, callback_id: str | None = None) -> dict:
        return self.press(user, f"join:{event['id']}", callback_id)

    def collection_message(self) -> dict:
        # сообщение о сборе — последнее фото-сообщение бота в чате
        return [m for m in self.api.messages_to(CHAT_ID) if m["kind"] == "photo"][-1]

    def button(self, message: dict) -> dict:
        return message["markup"]["inline_keyboard"][0][0]

    def dm_to(self, user: dict) -> dict:
        return self.api.messages_to(user["id"])[-1]

    def chat_texts(self) -> list[str]:
        return [m["text"] for m in self.api.messages_to(CHAT_ID) if m["kind"] == "text"]


class TestCollectionStart(SantaBotTestCase):
    def test_non_admin_cannot_start(self):
        self.feed(self.group_message(ALICE, "!santa 3"))
        self.assertIsNone(self.db.get_active_event(CHAT_ID))
        self.assertEqual(self.chat_texts(), [texts.not_admin()])
        self.assertEqual(self.api.calls_of("sendPhotoUpload"), [])

    def test_admin_starts_collection(self):
        self.feed(self.group_message(ADMIN, "!santa 3"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertEqual(event["status"], "open")
        self.assertEqual(event["days"], 3)
        self.assertEqual(event["deadline_at"], START + 3 * 86400)
        self.assertEqual(event["chat_id"], CHAT_ID)
        self.assertEqual(event["chat_title"], "Гродно Чат")

        uploads = self.api.calls_of("sendPhotoUpload")
        self.assertEqual(len(uploads), 1)
        upload = uploads[0]
        self.assertEqual(upload["chat_id"], CHAT_ID)
        self.assertEqual(str(upload["path"]), str(self.settings.photo_path))
        self.assertEqual(upload["parse_mode"], "HTML")
        self.assertEqual(upload["reply_markup"], {"inline_keyboard": [[{
            "text": "🎁 Участвовать (0)",
            "callback_data": f"join:{event['id']}",
        }]]})
        self.assertIn("Тайный Санта", upload["caption"])
        self.assertIn("«Гродно Чат»", upload["caption"])
        self.assertIn("3 дня", upload["caption"])
        self.assertIn("@SantaGrodnoBot", upload["caption"])
        self.assertIn("Назначение подарков (кому и кто дарит): <b>18 января 2027 в 12:00 (UTC)</b>", upload["caption"])
        self.assertIn("👥 Участники (0): пока никого.", upload["caption"])
        self.assertEqual(event["message_id"], self.collection_message()["message_id"])
        # сообщение о сборе закреплено с уведомлением всех участников чата
        pins = self.api.calls_of("pinChatMessage")
        self.assertEqual(len(pins), 1)
        self.assertEqual(pins[0]["chat_id"], CHAT_ID)
        self.assertEqual(pins[0]["message_id"], event["message_id"])
        self.assertIs(pins[0]["disable_notification"], False)
        self.assertEqual(self.api.pinned[CHAT_ID], [event["message_id"]])
        # file_id картинки закэширован для следующих розыгрышей
        self.assertEqual(self.db.get_meta("photo_file_id"), "uploaded_file_id")

    def test_pin_failure_does_not_prevent_collection(self):
        self.api.pin_denied.add(CHAT_ID)
        self.feed(self.group_message(ADMIN, "!santa 2"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["status"], "open")
        self.assertEqual(self.collection_message()["message_id"], event["message_id"])
        self.assertEqual(self.api.pinned.get(CHAT_ID, []), [])

    def test_slash_command_and_mention_variants(self):
        # /santa 2 работает (команды со слэшем доставляются даже при Privacy Mode)
        self.feed(self.group_message(ADMIN, "/santa 2"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["days"], 2)
        # чужой бот в упоминании — игнорируем
        self.feed(self.group_message(ADMIN, "@OtherBot /santa 5"))
        self.feed(self.group_message(ADMIN, "/santa@OtherBot 5"))
        self.assertEqual(len(self.db.due_open_events(START + 1)), 0)
        # повторный запуск при активном сборе — подсказка, а не второй розыгрыш
        n_before = len(self.chat_texts())
        self.feed(self.group_message(ADMIN, "!santa 5"))
        reply = self.chat_texts()[-1]
        self.assertEqual(len(self.chat_texts()), n_before + 1)
        self.assertIn("уже идёт сбор участников", reply)
        self.assertIn("!santa finish", reply)
        self.assertEqual(len(self.api.calls_of("sendPhotoUpload")), 1)

    def test_default_days_is_three(self):
        # «!santa» без числа — сбор на 3 дня по умолчанию
        self.feed(self.group_message(ADMIN, "!santa"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["days"], 3)
        self.assertEqual(event["deadline_at"], START + 3 * 86400)
        caption = self.api.calls_of("sendPhotoUpload")[0]["caption"]
        self.assertIn("Сбор участников: 3 дня.", caption)
        self.assertIn("Назначение подарков (кому и кто дарит): <b>18 января 2027 в 12:00 (UTC)</b>", caption)

    def test_min_days_is_one(self):
        self.feed(self.group_message(ADMIN, "!santa 1"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["days"], 1)
        self.assertEqual(event["deadline_at"], START + 86400)
        caption = self.api.calls_of("sendPhotoUpload")[0]["caption"]
        self.assertIn("Сбор участников: 1 день.", caption)
        self.assertIn("Назначение подарков (кому и кто дарит): <b>16 января 2027 в 12:00 (UTC)</b>", caption)

    def test_assignment_time_is_always_noon(self):
        # Старт в 15:30 — назначение подарков всё равно в полдень, а не в 15:30.
        self.clock.now = START + 3 * 3600 + 30 * 60
        self.feed(self.group_message(ADMIN, "!santa 1"))
        event = self.db.get_active_event(CHAT_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["deadline_at"], START + 86400)  # 16 января, 12:00 UTC
        caption = self.api.calls_of("sendPhotoUpload")[0]["caption"]
        self.assertIn("Назначение подарков (кому и кто дарит): <b>16 января 2027 в 12:00 (UTC)</b>", caption)
        # И при старте до полудня — тоже 12:00 через N календарных дней.
        self.assertEqual(noon_deadline(START - 3 * 3600, 3, timezone.utc), START + 3 * 86400)

    def test_bad_days(self):
        for text in ("!santa 0", "!santa 31", "!santa abc", "!santa -3", "!santa 2.5"):
            self.feed(self.group_message(ADMIN, text))
            self.assertIsNone(self.db.get_active_event(CHAT_ID), text)
        replies = self.chat_texts()
        self.assertEqual(len(replies), 5)
        for reply in replies:
            self.assertIn("от 1 до 30", reply)
            self.assertIn("3 дня", reply)

    def test_second_event_reuses_cached_file_id(self):
        first = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, first)
        self.clock.advance(86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(first["id"])["status"], "drawn")
        self.feed(self.group_message(ADMIN, "!santa 2"))
        second = self.db.get_active_event(CHAT_ID)
        self.assertNotEqual(first["id"], second["id"])
        # первое сообщение — загрузка файла, второе — по сохранённому file_id
        self.assertEqual(len(self.api.calls_of("sendPhotoUpload")), 1)
        photos = [c for c in self.api.calls_of("sendPhoto") if c["chat_id"] == CHAT_ID]
        self.assertEqual(len(photos), 1)
        self.assertEqual(photos[0]["photo"], "uploaded_file_id")
        # новый сбор начинается с нуля участников, а у старого сообщения кнопка уже убрана
        self.assertEqual(self.db.count_active(first["id"]), 2)
        self.assertEqual(self.db.count_active(second["id"]), 0)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (0)")
        old_collection = [m for m in self.api.messages_to(CHAT_ID) if m["kind"] == "photo"][0]
        self.assertEqual(old_collection["markup"], {"inline_keyboard": []})

    def test_only_one_active_event_per_chat_in_db(self):
        first = self.start_event(1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.create_event(
                CHAT_ID, "Гродно Чат", 3, ADMIN["id"], self.clock.now, self.clock.now + 3 * 86400
            )
        self.assertEqual(self.db.get_active_event(CHAT_ID)["id"], first["id"])

    def test_second_start_refused_while_drawing(self):
        event = self.start_event(1)
        self.assertTrue(self.db.claim_event_for_drawing(event["id"], self.clock.now))
        self.feed(self.group_message(ADMIN, "!santa 5"))
        self.assertEqual(self.db.get_active_event(CHAT_ID)["id"], event["id"])
        self.assertEqual(len(self.api.calls_of("sendPhotoUpload")), 1)
        self.assertIn("уже идёт сбор участников", self.chat_texts()[-1])

    def test_channel_start_join_and_one_active_guard(self):
        self.feed(self.channel_post("!santa 2"))
        event = self.db.get_active_event(CHANNEL_ID)
        self.assertIsNotNone(event)
        self.assertEqual(event["status"], "open")
        self.assertEqual(event["chat_title"], "Гродно Канал")
        upload = self.api.calls_of("sendPhotoUpload")[-1]
        self.assertEqual(upload["chat_id"], CHANNEL_ID)
        self.assertEqual(self.api.pinned[CHANNEL_ID], [event["message_id"]])

        # повторный запуск в канале, пока идёт сбор, запрещён
        self.feed(self.channel_post("!santa 5"))
        self.assertEqual(self.db.get_active_event(CHANNEL_ID)["id"], event["id"])
        channel_texts = [
            m["text"] for m in self.api.messages_to(CHANNEL_ID) if m["kind"] == "text"
        ]
        self.assertIn("уже идёт сбор участников", channel_texts[-1])

        # пользователи могут записываться по кнопке под постом канала
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        self.assertEqual(self.db.count_active(event["id"]), 2)
        self.clock.advance(2 * 86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertIn(
            "Назначение подарков «Тайный Санта» прошло!",
            self.api.messages_to(CHANNEL_ID)[-1]["text"],
        )

    def test_group_noise_is_ignored(self):
        self.feed(self.group_message(ALICE, "привет всем"))
        self.feed(self.group_message(ADMIN, "santa 3"))
        self.assertEqual(self.api.calls, [])
        self.assertIsNone(self.db.get_active_event(CHAT_ID))


class TestJoin(SantaBotTestCase):
    def test_join_without_start_shows_private_alert(self):
        event = self.start_event()
        answer = self.join(BOB, event)
        self.assertTrue(answer["show_alert"])
        self.assertIn("@SantaGrodnoBot", answer["text"])
        self.assertIn("Запустить", answer["text"])
        self.assertEqual(self.db.count_active(event["id"]), 0)
        self.assertEqual(self.api.messages_to(BOB["id"]), [])
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (0)")

    def test_join_when_bot_blocked_shows_alert(self):
        event = self.start_event()
        self.start_user(BOB)
        self.api.blocked.add(BOB["id"])
        answer = self.join(BOB, event)
        self.assertTrue(answer["show_alert"])
        self.assertIn("заблокирован", answer["text"])
        self.assertEqual(self.db.count_active(event["id"]), 0)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (0)")

    def test_join_success_sends_dm_and_updates_button(self):
        event = self.start_event()
        self.start_user(ALICE)
        answer = self.join(ALICE, event, "cb-join-1")
        self.assertFalse(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_joined())

        dm = self.dm_to(ALICE)
        self.assertEqual(dm["kind"], "text")
        self.assertIn("Вы присоединились к розыгрышу «Тайный Санта»", dm["text"])
        self.assertIn("«Гродно Чат»", dm["text"])
        self.assertIn("до начала розыгрыша", dm["text"])
        self.assertIn("Отменить участие", dm["text"])
        self.assertEqual(dm["markup"], {"inline_keyboard": [[{
            "text": "❌ Отменить участие",
            "callback_data": f"cancel:{event['id']}",
        }]]})

        message = self.collection_message()
        button = self.button(message)
        self.assertEqual(button["text"], "🎁 Участвовать (1)")
        self.assertEqual(button["callback_data"], f"join:{event['id']}")
        self.assertIn("👥 Участники (1): @alice.", message["text"])
        self.assertIn("👥 Участники (1): @alice.", self.api.calls_of("editMessageCaption")[-1]["caption"])
        participant = self.db.get_participant(event["id"], ALICE["id"])
        self.assertEqual(participant["status"], "active")
        self.assertEqual(participant["dm_message_id"], dm["message_id"])
        self.assertEqual(participant["cancel_until"], event["deadline_at"])

    def test_join_twice_is_idempotent(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.join(ALICE, event)
        answers_before = len(self.api.answers)
        answer = self.join(ALICE, event)
        self.assertFalse(answer["show_alert"])
        self.assertIn("уже участвуете", answer["text"])
        self.assertEqual(len(self.api.answers), answers_before + 1)
        self.assertEqual(len(self.api.messages_to(ALICE["id"])), 2)  # welcome + подтверждение, без дубля
        self.assertEqual(self.db.count_active(event["id"]), 1)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")

    def test_two_participants_increment_button(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.start_user(BOB)
        self.start_user(CAROL)
        self.join(ALICE, event)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")
        self.assertIn("👥 Участники (1): @alice.", self.collection_message()["text"])
        self.join(BOB, event)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (2)")
        self.assertIn("👥 Участники (2): @alice, @bob.", self.collection_message()["text"])
        self.join(CAROL, event)
        self.assertIn("👥 Участники (3): @alice, @bob, Кэрол.", self.collection_message()["text"])
        self.assertEqual(self.db.count_active(event["id"]), 3)

    def test_join_after_deadline_is_refused(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.clock.advance(3 * 86400 + 1)
        answer = self.join(ALICE, event)
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_event_closed())
        self.assertEqual(self.db.count_active(event["id"]), 0)


class TestCancel(SantaBotTestCase):
    def test_cancel_before_draw_and_rejoin(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]

        self.clock.advance(3600)
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertFalse(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_cancel_ok())
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["status"], "cancelled")
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (0)")
        self.assertIn("👥 Участники (0): пока никого.", self.collection_message()["text"])

        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertIn("отменено", dm["text"])
        self.assertEqual(dm["markup"], {"inline_keyboard": [[{
            "text": "🎁 Участвовать снова",
            "callback_data": f"join:{event['id']}",
        }]]})

        # повторное нажатие на старую кнопку отмены
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertFalse(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_not_participant())

        # возврат в игру кнопкой «Участвовать снова»: то же сообщение редактируется, новое не шлётся
        self.clock.advance(60)
        messages_before = len(self.api.messages_to(ALICE["id"]))
        sends_before = len(self.api.calls_of("sendMessage"))
        answer = self.press(ALICE, f"join:{event['id']}")
        self.assertEqual(answer["text"], texts.answer_joined())
        self.assertEqual(len(self.api.messages_to(ALICE["id"])), messages_before)
        self.assertEqual(len(self.api.calls_of("sendMessage")), sends_before)
        participant = self.db.get_participant(event["id"], ALICE["id"])
        self.assertEqual(participant["status"], "active")
        self.assertEqual(participant["cancel_until"], event["deadline_at"])
        self.assertEqual(participant["dm_message_id"], dm_id)
        rejoined_dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertIn("Вы присоединились", rejoined_dm["text"])
        self.assertEqual(rejoined_dm["markup"], {"inline_keyboard": [[{
            "text": "❌ Отменить участие",
            "callback_data": f"cancel:{event['id']}",
        }]]})
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")
        self.assertIn("👥 Участники (1): @alice.", self.collection_message()["text"])

    def test_rejoin_sends_new_dm_if_old_deleted(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]
        self.press(ALICE, f"cancel:{event['id']}")
        del self.api.messages[(ALICE["id"], dm_id)]  # пользователь удалил старое сообщение
        messages_before = len(self.api.messages_to(ALICE["id"]))
        answer = self.press(ALICE, f"join:{event['id']}")
        self.assertEqual(answer["text"], texts.answer_joined())
        messages = self.api.messages_to(ALICE["id"])
        self.assertEqual(len(messages), messages_before + 1)
        new_dm = messages[-1]
        self.assertNotEqual(new_dm["message_id"], dm_id)
        self.assertIn("Вы присоединились", new_dm["text"])
        self.assertEqual(
            self.db.get_participant(event["id"], ALICE["id"])["dm_message_id"],
            new_dm["message_id"],
        )

    def test_cancel_after_24h_still_allowed_until_draw(self):
        event = self.start_event(3)
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]
        # прошло больше суток, но сбор ещё идёт — отмена разрешена
        self.clock.advance(2 * 86400)
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertFalse(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_cancel_ok())
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["status"], "cancelled")
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (0)")
        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertIn("отменено", dm["text"])
        self.assertEqual(dm["markup"], {"inline_keyboard": [[{
            "text": "🎁 Участвовать снова",
            "callback_data": f"join:{event['id']}",
        }]]})

    def test_cancel_at_deadline_is_refused(self):
        event = self.start_event(1)
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]
        self.clock.advance(86400)
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.alert_cancel_expired())
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["status"], "active")
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")

        # ближайший tick завершает сбор и убирает кнопку с итоговым статусом
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "failed")
        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertIn("назначение подарков не состоялось", dm["text"])
        self.assertEqual(dm["markup"], {"inline_keyboard": []})

    def test_tick_keeps_cancel_button_until_draw(self):
        event = self.start_event(3)
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]
        self.clock.advance(2 * 86400 + 5)
        edits_before = len(self.api.calls_of("editMessageText"))
        self.bot.tick()
        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertIn("Вы присоединились", dm["text"])
        self.assertEqual(dm["markup"], {"inline_keyboard": [[{
            "text": "❌ Отменить участие",
            "callback_data": f"cancel:{event['id']}",
        }]]})
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["status"], "active")
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")
        self.assertEqual(self.db.get_event(event["id"])["status"], "open")
        # планировщик больше не убирает кнопку отмены по времени
        self.assertEqual(len(self.api.calls_of("editMessageText")), edits_before)

    def test_cancel_removes_only_cancelled_from_list(self):
        event = self.start_event()
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        self.assertIn("👥 Участники (2): @alice, @bob.", self.collection_message()["text"])
        self.press(ALICE, f"cancel:{event['id']}")
        self.assertIn("👥 Участники (1): @bob.", self.collection_message()["text"])
        self.assertNotIn("@alice", self.collection_message()["text"])
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (1)")

    def test_non_participant_cancel(self):
        event = self.start_event()
        answer = self.press(BOB, f"cancel:{event['id']}")
        self.assertFalse(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_not_participant())

    def test_admin_cancel_command(self):
        event = self.start_event()
        self.start_user(ALICE)
        self.join(ALICE, event)
        self.feed(self.group_message(ALICE, "!santa cancel"))  # не админ
        self.assertEqual(self.db.get_event(event["id"])["status"], "open")
        dm_id = self.dm_to(ALICE)["message_id"]
        self.feed(self.group_message(ADMIN, "!santa cancel"))
        self.assertEqual(self.db.get_event(event["id"])["status"], "cancelled")
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})
        self.assertIn("отменён администратором", self.chat_texts()[-1])
        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertEqual(dm["markup"], {"inline_keyboard": []})
        self.assertIn("Сбор участников в чате «Гродно Чат» завершён", dm["text"])
        self.assertIn("отменён администратором", dm["text"])
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["dm_removed"], 1)
        # сообщение о сборе откреплено, сообщение об отмене закреплено с уведомлением
        self.assertEqual(self.api.pinned[CHAT_ID], [self.api.messages_to(CHAT_ID)[-1]["message_id"]])
        self.assertIs(self.api.calls_of("pinChatMessage")[-1]["disable_notification"], False)
        # кнопки в старых сообщениях больше не работают
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], "Сбор участников отменён администратором.")
        answer = self.press(ALICE, f"join:{event['id']}")
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_event_closed())

    def test_cancel_command_without_event(self):
        self.feed(self.group_message(ADMIN, "!santa cancel"))
        self.feed(self.group_message(ADMIN, "!santa finish"))
        self.assertEqual(self.chat_texts(), [texts.no_active_event(), texts.no_active_event()])


class TestDraw(SantaBotTestCase):
    def _prepare_three(self) -> dict:
        event = self.start_event(3)
        for user in (ALICE, BOB, CAROL):
            self.start_user(user)
            self.join(user, event)
        self.api.avatars = {ALICE["id"]: "av_alice", BOB["id"]: "av_bob", CAROL["id"]: None}
        return event

    def test_nothing_happens_before_deadline(self):
        event = self._prepare_three()
        before = {u["id"]: len(self.api.messages_to(u["id"])) for u in (ALICE, BOB, CAROL)}
        self.clock.advance(3 * 86400 - 1)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "open")
        self.assertEqual({u["id"]: len(self.api.messages_to(u["id"])) for u in (ALICE, BOB, CAROL)}, before)
        self.assertEqual(self.button(self.collection_message())["text"], "🎁 Участвовать (3)")
        # ровно в дедлайн — розыгрыш проводится
        self.clock.advance(1)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")

    def test_draw_flow_full(self):
        event = self._prepare_three()
        before_counts = {u["id"]: len(self.api.messages_to(u["id"])) for u in (ALICE, BOB, CAROL)}
        self.clock.advance(3 * 86400)
        self.bot.tick()

        stored = self.db.get_event(event["id"])
        self.assertEqual(stored["status"], "drawn")
        self.assertEqual(stored["finished_at"], self.clock.now)

        # 1) кнопка участия убрана из сообщения о сборе
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})

        # 2) каждый получил ровно одно сообщение с данными подопечного
        participants = self.db.list_active_participants(event["id"])
        self.assertEqual(len(participants), 3)
        by_id = {u["id"]: u for u in (ALICE, BOB, CAROL)}
        partners = {}
        for p in participants:
            self.assertEqual(p["delivery"], "sent")
            self.assertNotEqual(p["partner_id"], p["user_id"])
            partners[p["user_id"]] = p["partner_id"]
            # старое сообщение-подтверждение отредактировано: кнопки отмены больше нет
            self.assertEqual(p["dm_removed"], 1)
            status_dm = self.api.messages[(p["user_id"], p["dm_message_id"])]
            self.assertEqual(status_dm["markup"], {"inline_keyboard": []})
            self.assertIn("Назначение подарков в чате «Гродно Чат» прошло!", status_dm["text"])
            self.assertIn("Отменить участие уже нельзя", status_dm["text"])
            new_messages = self.api.messages_to(p["user_id"])[before_counts[p["user_id"]]:]
            self.assertEqual(len(new_messages), 1)
            gift = new_messages[0]
            partner = by_id[p["partner_id"]]
            caption = gift["text"]
            self.assertIn("Вы готовите подарок для:", caption)
            self.assertIn(partner["first_name"], caption)
            self.assertIn(f'href="tg://user?id={partner["id"]}"', caption)
            if partner.get("username"):
                self.assertIn(f">@{partner['username']}</a>", caption)
            else:
                self.assertIn(f">{partner['first_name']}</a>", caption)
            self.assertIn("Дату и место обмена подарками объявят администраторы чата.", caption)
            self.assertNotIn("Свяжитесь с ним", caption)
            self.assertNotIn("раскрывайте", caption)
            if self.api.avatars.get(partner["id"]):
                self.assertEqual(gift["kind"], "photo")
                self.assertEqual(gift["photo"], self.api.avatars[partner["id"]] + "_big")
                self.assertEqual(gift["markup"], None)
            else:
                self.assertEqual(gift["kind"], "text")
        # перестановка без неподвижных точек и все подопечные различны
        self.assertEqual(sorted(partners.values()), sorted(partners.keys()))

        # 3) итоговое сообщение в чат
        result = self.chat_texts()[-1]
        self.assertIn("Назначение подарков «Тайный Санта» прошло!", result)
        self.assertIn("Мы отправили каждому участнику в личные сообщения данные того, кому он готовит подарок", result)
        self.assertIn("Дату и место обмена подарками объявят администраторы чата.", result)
        self.assertIn("Участников: 3.", result)
        self.assertNotIn("Не удалось отправить", result)
        # итоговое сообщение — последнее в чате, кнопок в нём нет
        self.assertIsNone(self.api.messages_to(CHAT_ID)[-1]["markup"])
        # сообщение о сборе откреплено, итоговое сообщение закреплено с уведомлением
        unpins = self.api.calls_of("unpinChatMessage")
        self.assertEqual(len(unpins), 1)
        self.assertEqual(unpins[0]["chat_id"], CHAT_ID)
        self.assertEqual(unpins[0]["message_id"], event["message_id"])
        final_message_id = self.api.messages_to(CHAT_ID)[-1]["message_id"]
        pins = self.api.calls_of("pinChatMessage")
        self.assertEqual(len(pins), 2)
        self.assertEqual(pins[-1]["chat_id"], CHAT_ID)
        self.assertEqual(pins[-1]["message_id"], final_message_id)
        self.assertIs(pins[-1]["disable_notification"], False)
        self.assertEqual(self.api.pinned[CHAT_ID], [final_message_id])

    def test_old_join_button_after_draw_shows_alert(self):
        event = self.start_event(1)
        self.start_user(ALICE)
        self.start_user(BOB)
        self.join(ALICE, event)
        self.join(BOB, event)
        self.clock.advance(86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.start_user(CAROL)
        answer = self.join(CAROL, event)
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_event_closed())
        self.assertEqual(self.db.count_active(event["id"]), 2)
        alice_dm = self.api.messages[(ALICE["id"], self.db.get_participant(event["id"], ALICE["id"])["dm_message_id"])]
        self.assertEqual(alice_dm["markup"], {"inline_keyboard": []})
        self.assertIn("Отменить участие уже нельзя", alice_dm["text"])
        # отмена после розыгрыша невозможна
        answer = self.press(ALICE, f"cancel:{event['id']}")
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.alert_cancel_after_finish("drawn"))
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["status"], "active")

    def test_not_enough_participants(self):
        event = self.start_event(1)
        self.start_user(ALICE)
        self.join(ALICE, event)
        dm_id = self.dm_to(ALICE)["message_id"]
        self.clock.advance(86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "failed")
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})
        dm = self.api.messages[(ALICE["id"], dm_id)]
        self.assertEqual(dm["markup"], {"inline_keyboard": []})
        self.assertIn("назначение подарков не состоялось", dm["text"])
        result = self.chat_texts()[-1]
        self.assertEqual(self.api.pinned[CHAT_ID], [self.api.messages_to(CHAT_ID)[-1]["message_id"]])
        self.assertIs(self.api.calls_of("pinChatMessage")[-1]["disable_notification"], False)
        self.assertIn("назначение подарков не проведено", result)
        self.assertIn("минимум 2 участника", result)
        self.assertIn("записалось 1", result)
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["delivery"], None)
        answer = self.join(ALICE, event)
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.answer_event_closed())

    def test_zero_participants(self):
        event = self.start_event(1)
        self.clock.advance(86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "failed")
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})
        self.assertIn("записалось 0", self.chat_texts()[-1])

    def test_admin_finish_command_draws_immediately(self):
        event = self.start_event(5)
        self.start_user(ALICE)
        self.start_user(BOB)
        self.join(ALICE, event)
        self.join(BOB, event)
        self.clock.advance(60)
        self.feed(self.group_message(ALICE, "!santa finish"))  # не админ — игнор
        self.assertEqual(self.db.get_event(event["id"])["status"], "open")
        self.feed(self.group_message(ADMIN, "!santa finish"))
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})
        self.assertIn("Назначение подарков «Тайный Санта» прошло!", self.chat_texts()[-1])
        alice_gift = self.api.messages_to(ALICE["id"])[-1]
        bob_gift = self.api.messages_to(BOB["id"])[-1]
        self.assertIn("@bob", alice_gift["text"])
        self.assertIn("@alice", bob_gift["text"])
        self.assertIn(f'tg://user?id={BOB["id"]}', alice_gift["text"])
        self.assertIn(f'tg://user?id={ALICE["id"]}', bob_gift["text"])

    def test_two_participants_swap(self):
        event = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        self.clock.advance(86400)
        self.bot.tick()
        alice_gift = self.api.messages_to(ALICE["id"])[-1]
        bob_gift = self.api.messages_to(BOB["id"])[-1]
        self.assertIn("Боб", alice_gift["text"])
        self.assertIn(f"tg://user?id={BOB['id']}", alice_gift["text"])
        self.assertIn("Алиса", bob_gift["text"])
        self.assertIn(f"tg://user?id={ALICE['id']}", bob_gift["text"])

    def test_blocked_before_draw_is_excluded_from_game(self):
        event = self._prepare_three()
        before_carol = len(self.api.messages_to(CAROL["id"]))
        self.api.blocked.add(CAROL["id"])
        self.clock.advance(3 * 86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.db.count_active(event["id"]), 2)
        carol_row = self.db.get_participant(event["id"], CAROL["id"])
        self.assertEqual(carol_row["status"], "blocked")
        self.assertIsNone(carol_row["partner_id"])
        # проверка доступности ЛС через sendChatAction без отправки сообщений
        actions = self.api.calls_of("sendChatAction")
        self.assertEqual({c["chat_id"] for c in actions}, {ALICE["id"], BOB["id"], CAROL["id"]})
        self.assertTrue(all(c["action"] == "typing" for c in actions))
        # Carol исключена из жеребьёвки: новые ЛС ей не отправляются
        self.assertEqual(len(self.api.messages_to(CAROL["id"])), before_carol)
        participants = self.db.list_active_participants(event["id"])
        self.assertEqual(len(participants), 2)
        self.assertEqual(
            {p["user_id"]: p["partner_id"] for p in participants},
            {ALICE["id"]: BOB["id"], BOB["id"]: ALICE["id"]},
        )
        for p in participants:
            self.assertEqual(p["delivery"], "sent")
        result = self.chat_texts()[-1]
        self.assertIn("Участников: 2.", result)
        self.assertIn("Перед жеребьёвкой исключены 1 участник", result)
        self.assertNotIn("Не удалось отправить", result)

    def test_blocked_before_draw_leaving_one_fails(self):
        event = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        dm_alice = self.dm_to(ALICE)["message_id"]
        self.api.blocked.add(BOB["id"])
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "failed")
        self.assertEqual(self.db.count_active(event["id"]), 1)
        self.assertEqual(self.db.get_participant(event["id"], BOB["id"])["status"], "blocked")
        result = self.chat_texts()[-1]
        self.assertIn("назначение подарков не проведено", result)
        self.assertIn("записалось 1", result)
        self.assertIn("Перед жеребьёвкой исключены 1 участник", result)
        dm = self.api.messages[(ALICE["id"], dm_alice)]
        self.assertEqual(dm["markup"], {"inline_keyboard": []})
        self.assertIn("назначение подарков не состоялось", dm["text"])

    def test_precheck_temporary_error_keeps_participant(self):
        event = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        # временная ошибка проверки не должна исключать участника
        self.api.chat_action_errors[BOB["id"]] = TelegramError(
            "sendChatAction", 500, "Internal Server Error"
        )
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        participants = self.db.list_active_participants(event["id"])
        self.assertEqual({p["user_id"] for p in participants}, {ALICE["id"], BOB["id"]})
        for p in participants:
            self.assertEqual(p["delivery"], "sent")
        self.assertNotIn("исключены", self.chat_texts()[-1])

    def test_left_member_excluded_before_draw(self):
        event = self._prepare_three()
        before_carol = len(self.api.messages_to(CAROL["id"]))
        self.api.member_statuses[(CHAT_ID, CAROL["id"])] = "left"
        self.clock.advance(3 * 86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.db.count_active(event["id"]), 2)
        carol_row = self.db.get_participant(event["id"], CAROL["id"])
        self.assertEqual(carol_row["status"], "left")
        self.assertIsNone(carol_row["partner_id"])
        # членство проверяется для всех участников именно в этом чате
        member_calls = self.api.calls_of("getChatMember")
        self.assertEqual({c["chat_id"] for c in member_calls}, {CHAT_ID})
        self.assertEqual({c["user_id"] for c in member_calls}, {ALICE["id"], BOB["id"], CAROL["id"]})
        # вышедшему из чата даже не проверяем и не шлём ЛС
        action_users = {c["chat_id"] for c in self.api.calls_of("sendChatAction")}
        self.assertEqual(action_users, {ALICE["id"], BOB["id"]})
        self.assertEqual(len(self.api.messages_to(CAROL["id"])), before_carol)
        participants = self.db.list_active_participants(event["id"])
        self.assertEqual(
            {p["user_id"]: p["partner_id"] for p in participants},
            {ALICE["id"]: BOB["id"], BOB["id"]: ALICE["id"]},
        )
        result = self.chat_texts()[-1]
        self.assertIn("Участников: 2.", result)
        self.assertIn("Перед жеребьёвкой исключены 1 участник", result)
        self.assertIn("вышел из чата", result)

    def test_kicked_and_restricted_nonmember_excluded_before_draw(self):
        event = self.start_event(1)
        for user in (ALICE, BOB, CAROL):
            self.start_user(user)
            self.join(user, event)
        dm_alice = self.dm_to(ALICE)["message_id"]
        self.api.member_statuses[(CHAT_ID, BOB["id"])] = "kicked"
        self.api.member_statuses[(CHAT_ID, CAROL["id"])] = "restricted"
        self.api.member_is_member[(CHAT_ID, CAROL["id"])] = False
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "failed")
        self.assertEqual(self.db.count_active(event["id"]), 1)
        self.assertEqual(self.db.get_participant(event["id"], BOB["id"])["status"], "left")
        self.assertEqual(self.db.get_participant(event["id"], CAROL["id"])["status"], "left")
        result = self.chat_texts()[-1]
        self.assertIn("Перед жеребьёвкой исключены 2 участника", result)
        self.assertIn("2 вышли из чата", result)
        dm = self.api.messages[(ALICE["id"], dm_alice)]
        self.assertIn("назначение подарков не состоялось", dm["text"])

    def test_restricted_member_stays_in_game(self):
        event = self.start_event(1)
        for user in (ALICE, BOB, CAROL):
            self.start_user(user)
            self.join(user, event)
        self.api.member_statuses[(CHAT_ID, CAROL["id"])] = "restricted"
        self.api.member_is_member[(CHAT_ID, CAROL["id"])] = True
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.db.count_active(event["id"]), 3)
        self.assertNotIn("исключены", self.chat_texts()[-1])

    def test_member_check_error_keeps_participant(self):
        event = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)
        # нехватка прав/временная ошибка getChatMember не исключает участника
        self.api.member_errors[(CHAT_ID, BOB["id"])] = TelegramError(
            "getChatMember", 403, "Forbidden: not enough rights"
        )
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        participants = self.db.list_active_participants(event["id"])
        self.assertEqual({p["user_id"] for p in participants}, {ALICE["id"], BOB["id"]})
        for p in participants:
            self.assertEqual(p["delivery"], "sent")
        self.assertNotIn("исключены", self.chat_texts()[-1])

    def test_member_not_found_error_excludes_participant(self):
        event = self.start_event(1)
        for user in (ALICE, BOB, CAROL):
            self.start_user(user)
            self.join(user, event)
        self.api.member_errors[(CHAT_ID, CAROL["id"])] = TelegramError(
            "getChatMember", 400, "Bad Request: user not found"
        )
        self.clock.advance(86400)
        self.bot.tick()

        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.db.get_participant(event["id"], CAROL["id"])["status"], "left")
        self.assertEqual(self.db.count_active(event["id"]), 2)
        result = self.chat_texts()[-1]
        self.assertIn("Перед жеребьёвкой исключены 1 участник", result)
        self.assertIn("1 вышел из чата", result)

    def test_delivery_failure_after_precheck_reported_and_retried_on_start(self):
        event = self.start_event(1)
        self.start_user(ALICE)
        self.start_user(BOB)
        self.join(ALICE, event)
        self.join(BOB, event)
        # Боб блокирует бота уже после успешной проверки, прямо перед доставкой ему подарка
        original_send_message = self.api.send_message
        blocked_once = False

        def blocking_send_message(chat_id, *args, **kwargs):
            nonlocal blocked_once
            if chat_id == BOB["id"] and not blocked_once:
                blocked_once = True
                self.api.blocked.add(BOB["id"])
            return original_send_message(chat_id, *args, **kwargs)

        self.api.send_message = blocking_send_message  # type: ignore[method-assign]
        self.clock.advance(86400)
        self.bot.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["delivery"], "sent")
        self.assertEqual(self.db.get_participant(event["id"], BOB["id"])["delivery"], "failed")
        result = self.chat_texts()[-1]
        self.assertIn("Не удалось отправить сообщение в личку: @bob.", result)
        self.assertIn("/start", result)

        # Боб разблокировал бота и нажал /start — данные приходят автоматически
        self.api.blocked.discard(BOB["id"])
        welcome_before = len(self.api.messages_to(BOB["id"]))
        self.feed(self.private_message(BOB, "/start"))
        new_messages = self.api.messages_to(BOB["id"])[welcome_before:]
        self.assertEqual(len(new_messages), 2)
        self.assertIn("Привет! Я бот «Тайный Санта»", new_messages[0]["text"])
        self.assertIn("Вы готовите подарок для:", new_messages[1]["text"])
        self.assertIn("@alice", new_messages[1]["text"])
        self.assertEqual(self.db.get_participant(event["id"], BOB["id"])["delivery"], "sent")
        self.assertEqual(self.db.pending_deliveries(BOB["id"]), [])

        # повторный /start не дублирует данные подопечного
        count_before = len(self.api.messages_to(BOB["id"]))
        self.feed(self.private_message(BOB, "/start"))
        self.assertEqual(len(self.api.messages_to(BOB["id"])), count_before + 1)

    def test_avatar_failure_falls_back_to_text(self):
        event = self.start_event(1)
        for user in (ALICE, BOB):
            self.start_user(user)
            self.join(user, event)

        original_send_photo = self.api.send_photo

        def flaky_send_photo(chat_id, photo, **kwargs):
            if chat_id == ALICE["id"]:
                raise TelegramError("sendPhoto", 400, "Bad Request: wrong file identifier")
            return original_send_photo(chat_id, photo, **kwargs)

        self.api.avatars = {ALICE["id"]: "av_alice", BOB["id"]: "av_bob"}
        self.api.send_photo = flaky_send_photo  # type: ignore[method-assign]
        self.clock.advance(86400)
        self.bot.tick()
        gift = self.api.messages_to(ALICE["id"])[-1]
        self.assertEqual(gift["kind"], "text")
        self.assertIn("tg://user?id=", gift["text"])
        self.assertEqual(self.db.get_participant(event["id"], ALICE["id"])["delivery"], "sent")
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")

    def test_resume_interrupted_drawing_keeps_partners(self):
        event = self.start_event(1)
        for user in (ALICE, BOB, CAROL):
            self.start_user(user)
            self.join(user, event)
        # имитируем падение бота посреди рассылки: статус drawing, партнёры уже назначены
        self.assertTrue(self.db.claim_event_for_drawing(event["id"], self.clock.now))
        rows = {p["user_id"]: p for p in self.db.list_active_participants(event["id"])}
        self.db.set_partner(event["id"], ALICE["id"], rows[BOB["id"]])
        self.db.set_partner(event["id"], BOB["id"], rows[CAROL["id"]])
        self.db.set_partner(event["id"], CAROL["id"], rows[ALICE["id"]])
        self.db.set_delivery(event["id"], ALICE["id"], "sent")
        # новый экземпляр бота (как после перезапуска) подхватывает задачу в tick()
        bot2 = SantaBot(self.api, self.db, self.settings, "SantaGrodnoBot",
                        clock=self.clock, sleep=lambda _s: None, rng=random.Random(99))
        before = {u["id"]: len(self.api.messages_to(u["id"])) for u in (ALICE, BOB, CAROL)}
        bot2.tick()
        self.assertEqual(self.db.get_event(event["id"])["status"], "drawn")
        self.assertEqual(len(self.api.messages_to(ALICE["id"])), before[ALICE["id"]])  # уже было доставлено
        bob_gift = self.api.messages_to(BOB["id"])[-1]
        carol_gift = self.api.messages_to(CAROL["id"])[-1]
        self.assertIn("Кэрол", bob_gift["text"])
        self.assertIn(f"tg://user?id={CAROL['id']}", bob_gift["text"])
        self.assertIn("@alice", carol_gift["text"])
        self.assertIn(f"tg://user?id={ALICE['id']}", carol_gift["text"])
        self.assertEqual(self.collection_message()["markup"], {"inline_keyboard": []})
        self.assertIn("Назначение подарков «Тайный Санта» прошло!", self.chat_texts()[-1])


class TestPrivateAndMisc(SantaBotTestCase):
    def test_private_start_welcome(self):
        self.api.started_users.add(DAVE["id"])
        self.feed(self.private_message(DAVE, "/start"))
        self.assertTrue(self.db.is_bot_started(DAVE["id"]))
        self.assertEqual(len(self.api.messages_to(DAVE["id"])), 1)
        text = self.api.messages_to(DAVE["id"])[0]["text"]
        self.assertIn("Привет! Я бот «Тайный Санта»", text)
        self.assertIn("!santa 3", text)
        self.assertIn("!santa finish", text)
        self.assertIn("@SantaGrodnoBot", text)

    def test_private_help_and_unknown_text(self):
        self.api.started_users.add(DAVE["id"])
        self.feed(self.private_message(DAVE, "/help"))
        self.feed(self.private_message(DAVE, "привет"))
        messages = self.api.messages_to(DAVE["id"])
        self.assertEqual(len(messages), 2)
        self.assertIn("Привет! Я бот «Тайный Санта»", messages[0]["text"])
        self.assertIn("Тайный Санта", messages[1]["text"])
        self.assertTrue(self.db.is_bot_started(DAVE["id"]))

    def test_callback_with_garbage_data_is_answered(self):
        answer = self.press(DAVE, "unknown:data")
        self.assertEqual(answer["text"], None)
        self.assertFalse(answer["show_alert"])
        answer = self.press(DAVE, f"join:{99999}")
        self.assertTrue(answer["show_alert"])
        self.assertEqual(answer["text"], texts.event_not_found())

    def test_derangement_properties(self):
        rng = random.Random(7)
        for n in range(2, 9):
            ids = list(range(1, n + 1))
            for _ in range(200):
                perm = _derangement(ids, rng)
                self.assertEqual(sorted(perm), ids)
                for original, partner in zip(ids, perm):
                    self.assertNotEqual(original, partner)

    def test_user_display(self):
        self.assertEqual(texts.user_display({"username": "alice", "first_name": "Алиса"}), "@alice")
        self.assertEqual(texts.user_display({"username": None, "first_name": "Кэрол"}), "Кэрол")
        self.assertEqual(texts.user_display({"username": None, "first_name": "", "user_id": 42}), "id42")

    def test_collection_caption_participants_truncation(self):
        participants = [
            {"user_id": i, "username": f"very_long_username_{i:03d}", "first_name": f"Имя{i}"}
            for i in range(1, 200)
        ]
        caption = texts.collection_caption(
            "Гродно Чат", 3, START + 3 * 86400, timezone.utc, "SantaGrodnoBot", "UTC",
            participants=participants,
        )
        self.assertLessEqual(len(caption), texts.MAX_CAPTION_LENGTH)
        self.assertIn("👥 Участники (199): ", caption)
        self.assertIn("… и ещё ", caption)
        self.assertTrue(caption.endswith("."))

    def test_html_escaping_in_messages(self):
        self.chat = {"id": CHAT_ID, "type": "supergroup", "title": "Чат <b>&</b>"}
        event = self.start_event(1)
        self.assertIn("«Чат &lt;b&gt;&amp;&lt;/b&gt;»", self.api.calls_of("sendPhotoUpload")[0]["caption"])
        self.start_user(ALICE)
        self.join(ALICE, event)
        self.assertIn("«Чат &lt;b&gt;&amp;&lt;/b&gt;»", self.dm_to(ALICE)["text"])


if __name__ == "__main__":
    unittest.main()
