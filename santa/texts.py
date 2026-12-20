"""Тексты сообщений и форматирование дат (HTML parse mode)."""
from __future__ import annotations

from datetime import datetime, tzinfo
from typing import Any

_MONTHS_GEN = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def esc(value: Any) -> str:
    """Экранирование пользовательских строк для parse_mode=HTML."""
    text = str(value if value is not None else "")
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    n1 = n % 10
    if 10 < n < 20:
        return many
    if n1 == 1:
        return one
    if 1 < n1 < 5:
        return few
    return many


def days_word(n: int) -> str:
    return plural(n, "день", "дня", "дней")


def format_dt(ts: int, tz: tzinfo, tz_label: str = "") -> str:
    dt = datetime.fromtimestamp(int(ts), tz=tz)
    label = f" ({tz_label})" if tz_label else ""
    return f"{dt.day} {_MONTHS_GEN[dt.month - 1]} {dt.year} в {dt:%H:%M}{label}"


# ------------------------------------------------------------------ кнопки
def join_button(count: int) -> str:
    return f"🎁 Участвовать ({count})"


def cancel_button() -> str:
    return "❌ Отменить участие"


def rejoin_button() -> str:
    return "🎁 Участвовать снова"


# ------------------------------------------------------- сообщение о сборе
MAX_CAPTION_LENGTH = 1024  # ограничение Telegram на длину подписи к фото


def collection_caption(
    chat_title: str,
    days: int,
    deadline_at: int,
    tz: tzinfo,
    bot_username: str,
    tz_label: str = "",
    participants: list[dict[str, Any]] | None = None,
    max_length: int = MAX_CAPTION_LENGTH,
) -> str:
    base = (
        "🎄 <b>Тайный Санта в Telegram!</b>\n\n"
        f"Розыгрыш в чате «{esc(chat_title)}».\n\n"
        "Нажмите кнопку «Участвовать» под этим сообщением — бот запишет вас в список участников.\n\n"
        f"⚠️ Сначала запустите бота в личных сообщениях: @{bot_username} → «Запустить» (/start). "
        "Без этого бот не сможет прислать вам данные вашего подопечного.\n\n"
        f"⏳ Сбор участников: {days} {days_word(days)}.\n"
        f"🎁 Назначение подарков (кому и кто дарит): <b>{format_dt(deadline_at, tz, tz_label)}</b>."
    )
    if participants is None:
        return base

    names = [esc(user_display(p)) for p in participants]
    if not names:
        return f"{base}\n\n👥 Участники (0): пока никого."

    prefix = f"{base}\n\n👥 Участники ({len(names)}): "
    full = prefix + ", ".join(names) + "."
    if len(full) <= max_length:
        return full

    # Не влезаем в лимит подписи Telegram — показываем столько имён, сколько влезет.
    shown: list[str] = []
    for name in names:
        candidate = shown + [name]
        remaining = len(names) - len(candidate)
        suffix = f" … и ещё {remaining}." if remaining else "."
        if len(prefix + ", ".join(candidate) + suffix) <= max_length:
            shown = candidate
        else:
            break
    remaining = len(names) - len(shown)
    if not shown:
        return f"{base}\n\n👥 Участники ({len(names)})."
    suffix = f" … и ещё {remaining}." if remaining else "."
    return prefix + ", ".join(shown) + suffix


# --------------------------------------------------- личные сообщения (ЛС)
def dm_joined(chat_title: str, deadline_at: int, cancel_until: int, tz: tzinfo, tz_label: str = "") -> str:
    return (
        "🎅 <b>Вы присоединились к розыгрышу «Тайный Санта»!</b>\n\n"
        f"Чат: «{esc(chat_title)}»\n"
        f"Сбор участников до: <b>{format_dt(deadline_at, tz, tz_label)}</b>\n\n"
        "Когда сбор закончится, бот пришлёт сюда данные участника, которому вы готовите подарок.\n\n"
        "❌ Передумали? Отменить участие можно кнопкой ниже в течение 24 часов — "
        f"до <b>{format_dt(cancel_until, tz, tz_label)}</b>."
    )


def dm_cancelled(chat_title: str) -> str:
    return (
        "❌ <b>Участие в розыгрыше «Тайный Санта» отменено.</b>\n\n"
        f"Чат: «{esc(chat_title)}»\n\n"
        "Если передумаете — нажмите кнопку ниже, пока идёт сбор участников."
    )


def dm_assignment_done(chat_title: str) -> str:
    return (
        "🎁 <b>Назначение подарков в чате «{title}» прошло!</b>\n\n"
        "Данные вашего подопечного отправлены отдельным сообщением.\n\n"
        "❌ Отменить участие уже нельзя — подарки назначены."
    ).format(title=esc(chat_title))


def dm_collection_closed(chat_title: str, reason: str) -> str:
    return (
        "🎄 <b>Сбор участников в чате «{title}» завершён.</b>\n\n"
        "{reason}\n\n"
        "❌ Отменить участие уже нельзя."
    ).format(title=esc(chat_title), reason=reason)


def dm_cancel_expired() -> str:
    return (
        "⌛️ <b>Время на отмену участия истекло.</b>\n\n"
        "С момента вступления прошло больше 24 часов, поэтому отменить участие уже нельзя — "
        "вы остаётесь участником розыгрыша «Тайный Санта»."
    )


def gift_caption(chat_title: str, partner_name: str, partner_username: str | None, partner_id: int) -> str:
    name = esc(partner_name) or "Участник"
    nick = f"@{esc(partner_username)}" if partner_username else name
    link = f'<a href="tg://user?id={int(partner_id)}">{nick}</a>'
    return (
        f"🎅 <b>Тайный Санта</b> — чат «{esc(chat_title)}»\n\n"
        "🎁 Вы готовите подарок для:\n"
        f"<b>{name}</b>\n"
        f"💬 Написать в личку: {link}\n\n"
        "📅 Дату и место обмена подарками объявят администраторы чата."
    )


# ------------------------------------------------- итоги и служебные ответы
def _excluded_note(count: int, left_count: int = 0) -> str:
    blocked = max(0, count - left_count)
    details: list[str] = []
    if blocked:
        details.append(
            f"{blocked} {plural(blocked, 'заблокировал', 'заблокировали', 'заблокировали')} бота"
        )
    if left_count:
        details.append(
            f"{left_count} {plural(left_count, 'вышел', 'вышли', 'вышли')} из чата"
        )
    suffix = f" ({'; '.join(details)})" if details else ""
    return (
        f"⚠️ Перед жеребьёвкой исключены {count} "
        f"{plural(count, 'участник', 'участника', 'участников')}{suffix}: "
        "бот не сможет передать им подарок."
    )


def draw_result(
    participants_count: int,
    failed_names: list[str],
    bot_username: str,
    excluded_count: int = 0,
    left_count: int = 0,
) -> str:
    lines = [
        "🎉 <b>Назначение подарков «Тайный Санта» прошло!</b>",
        "",
        "Мы отправили каждому участнику в личные сообщения данные того, кому он готовит подарок. 🤫",
        f"Проверьте личные сообщения от бота @{bot_username}.",
        "",
        "📅 Дату и место обмена подарками объявят администраторы чата.",
        "",
        f"👥 Участников: {participants_count}.",
    ]
    if excluded_count:
        lines += ["", _excluded_note(excluded_count, left_count)]
    if failed_names:
        names = ", ".join(esc(name) for name in failed_names)
        lines += [
            "",
            f"⚠️ Не удалось отправить сообщение в личку: {names}.",
            f"Если это вы — откройте @{bot_username} и нажмите «Запустить» (/start), "
            "бот сразу пришлёт данные вашего подопечного.",
        ]
    return "\n".join(lines)


def draw_failed_not_enough(
    count: int,
    bot_username: str,
    default_days: int = 3,
    excluded_count: int = 0,
    left_count: int = 0,
) -> str:
    lines = [
        "😔 <b>Сбор участников завершён, но назначение подарков не проведено.</b>",
        "",
        f"Для игры нужно минимум 2 участника, а записалось {count}.",
    ]
    if excluded_count:
        lines += ["", _excluded_note(excluded_count, left_count)]
    lines += [
        f"Администраторы могут запустить новый сбор командой <code>!santa {default_days}</code> "
        "(число — сколько дней идёт сбор; без числа — 3 дня по умолчанию).",
    ]
    return "\n".join(lines)


def event_cancelled() -> str:
    return "❌ <b>Сбор участников «Тайный Санта» отменён администратором чата.</b>"


def not_admin() -> str:
    return "⛔ Эта команда доступна только администраторам чата."


def no_active_event() -> str:
    return "Сейчас в этом чате нет активного сбора участников."


def bad_days(min_days: int, max_days: int, default_days: int = 3) -> str:
    return (
        f"⚠️ Укажите количество дней числом от {min_days} до {max_days}. "
        f"Без числа сбор идёт {default_days} {days_word(default_days)} по умолчанию. "
        "Например: <code>!santa 3</code> или просто <code>!santa</code>."
    )


def already_active(deadline_at: int, tz: tzinfo, tz_label: str = "") -> str:
    return (
        f"В этом чате уже идёт сбор участников (назначение подарков — {format_dt(deadline_at, tz, tz_label)}).\n"
        "Провести назначение подарков досрочно: <code>!santa finish</code>\n"
        "Отменить сбор: <code>!santa cancel</code>"
    )


def start_failed() -> str:
    return "⚠️ Не удалось опубликовать сообщение о сборе участников. Попробуйте ещё раз."


def event_not_found() -> str:
    return "Розыгрыш не найден."


# ----------------------------------------------- всплывающие ответы на кнопки
def answer_event_closed() -> str:
    return "Сбор участников уже завершён."


def answer_already_joined() -> str:
    return "Вы уже участвуете ✅ Отменить участие можно в личке с ботом в течение 24 часов."


def answer_joined() -> str:
    return "Готово! Проверьте личные сообщения от бота 🎁"


def answer_cancel_ok() -> str:
    return "Участие отменено."


def answer_not_participant() -> str:
    return "Вы не участвуете в этом розыгрыше."


def answer_join_failed() -> str:
    return "Не удалось отправить вам личное сообщение. Попробуйте ещё раз чуть позже."


def callback_error() -> str:
    return "Что-то пошло не так. Попробуйте ещё раз."


def alert_must_start_bot(bot_username: str) -> str:
    return (
        f"❗️ Сначала запустите бота: откройте @{bot_username} и нажмите «Запустить» (/start).\n\n"
        "После этого вернитесь в чат и нажмите «Участвовать» ещё раз."
    )


def alert_dm_blocked(bot_username: str) -> str:
    return (
        f"❗️ Не удалось написать вам в личку: похоже, бот @{bot_username} заблокирован.\n\n"
        f"Откройте @{bot_username}, нажмите «Запустить» (/start) и попробуйте снова."
    )


def alert_cancel_expired() -> str:
    return "Отменить участие уже нельзя: прошло больше 24 часов с момента вступления."


def alert_cancel_after_finish(status: str) -> str:
    if status in ("drawn", "drawing"):
        return "Розыгрыш уже проведён — отменить участие нельзя."
    if status == "cancelled":
        return "Сбор участников отменён администратором."
    return "Сбор участников уже завершён — отменить участие нельзя."


def user_display(participant: dict[str, Any]) -> str:
    if participant.get("username"):
        return "@" + str(participant["username"])
    return str(participant.get("first_name") or f"id{participant.get('user_id')}")


# ------------------------------------------------------- личные /start, /help
def welcome(bot_username: str, default_days: int = 3, min_days: int = 1, max_days: int = 30) -> str:
    default_word = days_word(default_days)
    return (
        "🎅 <b>Привет! Я бот «Тайный Санта».</b>\n\n"
        "Я помогаю провести розыгрыш «Тайный Санта» в групповом чате:\n\n"
        f"1. Администратор чата пишет <code>!santa {default_days}</code> — начинается сбор участников "
        f"(число дней — от {min_days} до {max_days} {days_word(max_days)}; если число не указать — "
        f"{default_days} {default_word} по умолчанию).\n"
        "2. В чате появляется картинка с кнопкой «🎁 Участвовать» и датой назначения подарков "
        "(назначение всегда в 12:00 — в полдень по времени бота).\n"
        "3. Нажимаете кнопку — я присылаю сюда подтверждение. Отменить участие можно в течение 24 часов.\n"
        "4. В назначенное время каждый участник получает здесь данные того, кому он готовит подарок, "
        "ссылку на его профиль и аватарку. 🎁\n\n"
        "<b>Команды администратора в чате:</b>\n"
        f"<code>!santa</code> — начать сбор участников на {default_days} {default_word} (по умолчанию)\n"
        "<code>!santa 7</code> — начать сбор участников на 7 дней\n"
        "<code>!santa finish</code> — завершить сбор и назначить подарки досрочно\n"
        "<code>!santa cancel</code> — отменить сбор\n\n"
        f"💡 Если команда <code>!santa</code> не срабатывает в чате, используйте <code>/santa</code> "
        f"или попросите администратора выдать боту @{bot_username} права администратора чата "
        "с разрешением «Закреплять сообщения» — тогда бот закрепит сообщение о сборе и итоговое сообщение."
    )


def private_hint(bot_username: str) -> str:
    return (
        "Я бот для игры «Тайный Санта» в групповых чатах. 🎄\n\n"
        f"Добавьте меня в чат и попросите администратора написать <code>!santa 3</code> "
        f"(или <code>/santa 3</code>).\n\nПодробнее — /help."
    )


# ------------------------------------------------- профиль бота (@BotFather)
# Заполняется скриптом tools/setup_profile.py (setMyDescription / setMyShortDescription / setMyCommands).
# Telegram не понимает HTML в описании профиля, поэтому здесь обычный текст.
PROFILE_DESCRIPTION = (
    "🎄 Тайный Санта в Telegram!\n"
    "Проведу розыгрыш «Тайный Санта» в вашем чате: администратор пишет !santa 3 "
    "(число дней на сбор участников), все желающие нажимают кнопку «Участвовать», "
    "а когда сбор закончится, каждый получит в личку данные того, кому готовит подарок — "
    "с аватаркой и ссылкой на профиль. 🎁\n\n"
    "Добавьте меня в группу и нажмите «Запустить», чтобы получать личные сообщения."
)

PROFILE_SHORT_DESCRIPTION = (
    "🎄 Розыгрыш «Тайный Санта» в чате: !santa 3 → кнопка «Участвовать» → данные подопечного в личку 🎁"
)

BOT_COMMANDS = [
    {"command": "start", "description": "Запустить бота и посмотреть инструкцию"},
    {"command": "help", "description": "Как провести «Тайного Санту»"},
    {"command": "santa", "description": "Запустить сбор участников (в чате: /santa 3)"},
]
