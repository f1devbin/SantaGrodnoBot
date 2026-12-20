"""Хранилище на SQLite (стандартная библиотека).

Одно соединение + RLock: обработка обновлений и планировщик сериализуются
в логике, поэтому отдельные транзакции не требуются (autocommit).
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

# Статусы розыгрыша (events.status):
#   open      — идёт сбор участников
#   drawing   — розыгрыш уже начат (жеребьёвка/рассылка), защита от повторного запуска
#   drawn     — розыгрыш проведён, данные отправлены
#   failed    — сбор завершён, но участников меньше двух
#   cancelled — сбор отменён администратором
#
# Статусы участника (participants.status): active | cancelled | blocked | left
#   blocked — пользователь заблокировал бота (личка недоступна) и исключён перед жеребьёвкой
#   left    — пользователь вышел из чата/канала, был удалён (kicked) или не найден в чате
# Доставка данных подопечного (participants.delivery): NULL | sent | failed

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    first_name  TEXT,
    started_bot INTEGER NOT NULL DEFAULT 0,
    started_at  INTEGER,
    updated_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    chat_title  TEXT NOT NULL DEFAULT '',
    message_id  INTEGER,
    days        INTEGER NOT NULL,
    created_by  INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'open',
    created_at  INTEGER NOT NULL,
    deadline_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_chat_status ON events(chat_id, status);
CREATE INDEX IF NOT EXISTS idx_events_status_deadline ON events(status, deadline_at);
-- В одном чате/канале не может быть двух одновременных сборов:
-- новый розыгрыш разрешён только после назначения подарков предыдущего (drawn),
-- его отмены (cancelled) или неудачи (failed).
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_one_active_per_chat
    ON events(chat_id) WHERE status IN ('open', 'drawing');

CREATE TABLE IF NOT EXISTS participants (
    event_id           INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    user_id            INTEGER NOT NULL,
    username           TEXT,
    first_name         TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'active',
    joined_at          INTEGER NOT NULL,
    cancel_until       INTEGER NOT NULL,
    cancelled_at       INTEGER,
    dm_message_id      INTEGER,
    dm_removed         INTEGER NOT NULL DEFAULT 0,
    partner_id         INTEGER,
    partner_username   TEXT,
    partner_first_name TEXT,
    delivery           TEXT,
    PRIMARY KEY (event_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_participants_user ON participants(user_id);
"""


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, isolation_level=None, timeout=10.0
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def init(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -------------------------------------------------------------- служебное
    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---------------------------------------------------------------- users
    def touch_user(self, user: dict[str, Any], now: int, started: bool = False) -> None:
        user_id = int(user["id"])
        with self._lock:
            row = self._conn.execute(
                "SELECT started_bot FROM users WHERE user_id=?", (user_id,)
            ).fetchone()
            started_bot = 1 if (started or (row and row["started_bot"])) else 0
            self._conn.execute(
                """
                INSERT INTO users (user_id, username, first_name, started_bot, started_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    username    = excluded.username,
                    first_name  = excluded.first_name,
                    started_bot = excluded.started_bot,
                    started_at  = CASE
                        WHEN excluded.started_bot = 1 AND users.started_at IS NULL
                        THEN excluded.started_at ELSE users.started_at END,
                    updated_at  = excluded.updated_at
                """,
                (
                    user_id,
                    user.get("username"),
                    user.get("first_name") or "",
                    started_bot,
                    now if started else None,
                    now,
                ),
            )

    def is_bot_started(self, user_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT started_bot FROM users WHERE user_id=?", (int(user_id),)
            ).fetchone()
        return bool(row and row["started_bot"])

    # --------------------------------------------------------------- events
    def create_event(
        self, chat_id: int, chat_title: str, days: int, created_by: int, now: int, deadline_at: int
    ) -> dict[str, Any]:
        with self._lock:
            cursor = self._conn.execute(
                """
                INSERT INTO events (chat_id, chat_title, days, created_by, status, created_at, deadline_at)
                VALUES (?, ?, ?, ?, 'open', ?, ?)
                """,
                (chat_id, chat_title or "", days, created_by, now, int(deadline_at)),
            )
            return self.get_event(int(cursor.lastrowid))

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM events WHERE id=?", (int(event_id),)).fetchone()
        return dict(row) if row else None

    def get_active_event(self, chat_id: int) -> dict[str, Any] | None:
        """Активный розыгрыш чата: идёт сбор или уже началась жеребьёвка/рассылка."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE chat_id=? AND status IN ('open', 'drawing') "
                "ORDER BY id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return dict(row) if row else None

    def get_open_event(self, chat_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM events WHERE chat_id=? AND status='open' ORDER BY id DESC LIMIT 1",
                (chat_id,),
            ).fetchone()
        return dict(row) if row else None

    def set_event_message(self, event_id: int, message_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE events SET message_id=? WHERE id=?", (message_id, int(event_id))
            )

    def claim_event_for_drawing(self, event_id: int, now: int) -> bool:
        """Переводит open -> drawing. False, если событие уже не open."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE events SET status='drawing', finished_at=? WHERE id=? AND status='open'",
                (now, int(event_id)),
            )
            return cursor.rowcount == 1

    def finish_event(self, event_id: int, status: str, now: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE events SET status=?, finished_at=? WHERE id=?",
                (status, now, int(event_id)),
            )

    def cancel_event(self, event_id: int, now: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE events SET status='cancelled', finished_at=? WHERE id=? AND status='open'",
                (now, int(event_id)),
            )
            return cursor.rowcount == 1

    def due_open_events(self, now: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status='open' AND deadline_at <= ? ORDER BY id",
                (now,),
            ).fetchall()
        return [dict(row) for row in rows]

    def events_in_drawing(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE status='drawing' ORDER BY id"
            ).fetchall()
        return [dict(row) for row in rows]

    # --------------------------------------------------------- participants
    def get_participant(self, event_id: int, user_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM participants WHERE event_id=? AND user_id=?",
                (int(event_id), int(user_id)),
            ).fetchone()
        return dict(row) if row else None

    def add_or_reactivate_participant(
        self, event_id: int, user: dict[str, Any], now: int, cancel_until: int
    ) -> dict[str, Any]:
        user_id = int(user["id"])
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO participants (
                    event_id, user_id, username, first_name, status, joined_at, cancel_until
                ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(event_id, user_id) DO UPDATE SET
                    username           = excluded.username,
                    first_name         = excluded.first_name,
                    status             = 'active',
                    joined_at          = excluded.joined_at,
                    cancel_until       = excluded.cancel_until,
                    cancelled_at       = NULL,
                    dm_removed         = 0,
                    partner_id         = NULL,
                    partner_username   = NULL,
                    partner_first_name = NULL,
                    delivery           = NULL
                """,
                (
                    int(event_id),
                    user_id,
                    user.get("username"),
                    user.get("first_name") or "",
                    now,
                    cancel_until,
                ),
            )
            return self.get_participant(event_id, user_id)

    def remove_participant(self, event_id: int, user_id: int) -> None:
        """Полное удаление (откат, если не удалось отправить подтверждение в ЛС)."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM participants WHERE event_id=? AND user_id=?",
                (int(event_id), int(user_id)),
            )

    def cancel_participant(self, event_id: int, user_id: int, now: int) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE participants SET status='cancelled', cancelled_at=? "
                "WHERE event_id=? AND user_id=? AND status='active'",
                (now, int(event_id), int(user_id)),
            )
            return cursor.rowcount == 1

    def exclude_participant(
        self, event_id: int, user_id: int, now: int, status: str = "blocked"
    ) -> bool:
        """Исключает участника перед жеребьёвкой (blocked — ЛС недоступны, left — вышел из чата)."""
        if status not in ("blocked", "left"):
            raise ValueError(f"Недопустимый статус исключения: {status}")
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE participants SET status=?, cancelled_at=? "
                "WHERE event_id=? AND user_id=? AND status='active'",
                (status, now, int(event_id), int(user_id)),
            )
            return cursor.rowcount == 1

    def set_dm_message(self, event_id: int, user_id: int, message_id: int | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE participants SET dm_message_id=? WHERE event_id=? AND user_id=?",
                (message_id, int(event_id), int(user_id)),
            )

    def mark_dm_removed(self, event_id: int, user_id: int) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE participants SET dm_removed=1 WHERE event_id=? AND user_id=?",
                (int(event_id), int(user_id)),
            )

    def count_active(self, event_id: int) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM participants WHERE event_id=? AND status='active'",
                (int(event_id),),
            ).fetchone()
        return int(row["n"])

    def list_active_participants(self, event_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM participants WHERE event_id=? AND status='active' "
                "ORDER BY joined_at, user_id",
                (int(event_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def set_partner(self, event_id: int, user_id: int, partner: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE participants SET partner_id=?, partner_username=?, partner_first_name=? "
                "WHERE event_id=? AND user_id=?",
                (
                    int(partner["user_id"]),
                    partner.get("username"),
                    partner.get("first_name") or "",
                    int(event_id),
                    int(user_id),
                ),
            )

    def set_delivery(self, event_id: int, user_id: int, delivery: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE participants SET delivery=? WHERE event_id=? AND user_id=?",
                (delivery, int(event_id), int(user_id)),
            )

    def participants_to_expire_cancel(self, now: int) -> list[dict[str, Any]]:
        """Активные участники идущих сборов, у которых истекло 24-часовое окно отмены."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.*, e.chat_title AS chat_title
                FROM participants p JOIN events e ON e.id = p.event_id
                WHERE e.status = 'open'
                  AND e.deadline_at > ?
                  AND p.status = 'active'
                  AND p.dm_removed = 0
                  AND p.dm_message_id IS NOT NULL
                  AND p.cancel_until <= ?
                ORDER BY p.event_id, p.user_id
                """,
                (now, now),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_deliveries(self, user_id: int) -> list[dict[str, Any]]:
        """Проведённые розыгрыши, по которым пользователю не доставлены данные подопечного."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT p.*, e.chat_title AS chat_title, e.chat_id AS chat_id
                FROM participants p JOIN events e ON e.id = p.event_id
                WHERE p.user_id = ?
                  AND e.status = 'drawn'
                  AND p.status = 'active'
                  AND (p.delivery IS NULL OR p.delivery = 'failed')
                ORDER BY p.joined_at
                """,
                (int(user_id),),
            ).fetchall()
        return [dict(row) for row in rows]
