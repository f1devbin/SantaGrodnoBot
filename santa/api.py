"""Минимальный клиент Telegram Bot API на стандартной библиотеке (urllib).

Токен нигде не логируется: в журнал попадают только имена методов и текст ошибок.
"""
from __future__ import annotations

import json
import logging
import secrets
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_MAX_CALLBACK_TEXT = 200  # ограничение Telegram на text в answerCallbackQuery


class TelegramError(Exception):
    """Ошибка вызова метода Bot API."""

    def __init__(
        self,
        method: str,
        error_code: int,
        description: str,
        retry_after: int | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{method}: [{error_code}] {description}")
        self.method = method
        self.error_code = error_code
        self.description = description
        self.retry_after = retry_after
        self.parameters = parameters or {}

    @property
    def is_forbidden(self) -> bool:
        """403: бот не может написать пользователю (не запускал бота / заблокировал)."""
        return self.error_code == 403

    @property
    def is_user_unreachable(self) -> bool:
        """Пользователь недоступен для ЛС: заблокировал бота, деактивирован или чат не найден."""
        if self.error_code == 403:
            return True
        if self.error_code != 400:
            return False
        text = self.description.lower()
        return (
            "chat not found" in text
            or "user not found" in text
            or "user is deactivated" in text
            or "peer_id_invalid" in text
        )

    @property
    def is_chat_member_missing(self) -> bool:
        """getChatMember: пользователь не найден среди участников чата/канала."""
        if self.error_code != 400:
            return False
        text = self.description.lower()
        return (
            "user not found" in text
            or "participant not found" in text
            or "member not found" in text
            or "user not participant" in text
        )

    @property
    def is_not_modified(self) -> bool:
        return self.error_code == 400 and "message is not modified" in self.description

    @property
    def is_message_missing(self) -> bool:
        """Сообщение удалено или недоступно для редактирования."""
        text = self.description
        return self.error_code == 400 and (
            "message to edit not found" in text
            or "message can't be edited" in text
            or "message to delete not found" in text
        )


def _parse_json(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _error_from_result(method: str, result: dict[str, Any], http_code: int) -> TelegramError:
    parameters = result.get("parameters") if isinstance(result.get("parameters"), dict) else {}
    error_code = int(result.get("error_code") or http_code or 0)
    description = str(result.get("description") or f"HTTP {http_code}")
    return TelegramError(method, error_code, description, parameters.get("retry_after"), parameters)


def _encode_multipart(
    fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]
) -> tuple[bytes, str]:
    boundary = "----SantaGrodnoBot" + secrets.token_hex(12)
    parts: list[bytes] = []
    for name, value in fields.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for name, (filename, content, content_type) in files.items():
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        parts.append(content)
        parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _guess_mime(path: Path) -> str:
    return {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(path.suffix.lower(), "application/octet-stream")


class TelegramAPI:
    """Тонкая обёртка над HTTPS-методами Bot API."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://api.telegram.org",
        timeout: float = 25.0,
        max_retries: int = 2,
    ) -> None:
        self._base_url = f"{base_url.rstrip('/')}/bot{token}"
        self._timeout = timeout
        self._max_retries = max_retries

    # ------------------------------------------------------------------ ядро
    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> Any:
        params = {key: value for key, value in (params or {}).items() if value is not None}
        if files:
            fields = {
                key: (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
                for key, value in params.items()
            }
            body, content_type = _encode_multipart(fields, files)
        else:
            body = json.dumps(params, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        retries = self._max_retries if max_retries is None else max_retries
        request_timeout = self._timeout if timeout is None else timeout
        attempt = 0

        while True:
            request = urllib.request.Request(
                f"{self._base_url}/{method}",
                data=body,
                method="POST",
                headers={"Content-Type": content_type, "Connection": "close"},
            )
            try:
                with urllib.request.urlopen(request, timeout=request_timeout) as response:
                    raw = response.read()
            except urllib.error.HTTPError as exc:
                raw = exc.read()
                parsed = _parse_json(raw)
                if parsed is None:
                    error = TelegramError(
                        method, exc.code, raw[:300].decode("utf-8", "replace") or str(exc)
                    )
                else:
                    error = _error_from_result(method, parsed, exc.code)
                if self._should_retry(error, attempt, retries):
                    attempt += 1
                    time.sleep(self._retry_delay(error, attempt))
                    continue
                raise error
            except (urllib.error.URLError, OSError) as exc:
                if attempt < retries:
                    attempt += 1
                    time.sleep(min(2.0 * attempt, 10.0))
                    continue
                raise TelegramError(method, 0, f"сетевая ошибка: {exc}") from exc

            parsed = _parse_json(raw)
            if parsed is None:
                raise TelegramError(method, 0, "некорректный JSON в ответе Bot API")
            if not parsed.get("ok"):
                error = _error_from_result(method, parsed, 0)
                if self._should_retry(error, attempt, retries):
                    attempt += 1
                    time.sleep(self._retry_delay(error, attempt))
                    continue
                raise error
            return parsed.get("result")

    @staticmethod
    def _should_retry(error: TelegramError, attempt: int, retries: int) -> bool:
        if attempt >= retries:
            return False
        return error.error_code == 429 or error.error_code >= 500

    @staticmethod
    def _retry_delay(error: TelegramError, attempt: int) -> float:
        if error.error_code == 429 and error.retry_after:
            return float(min(int(error.retry_after), 30))
        return float(min(2.0 * attempt, 10.0))

    # --------------------------------------------------------------- методы
    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")

    def get_updates(
        self,
        *,
        offset: int | None = None,
        limit: int = 100,
        timeout: int = 25,
        allowed_updates: list[str] | None = None,
        max_retries: int | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"offset": offset, "limit": limit, "timeout": timeout}
        if allowed_updates is not None:
            params["allowed_updates"] = allowed_updates
        return self.call(
            "getUpdates", params, timeout=timeout + 15, max_retries=max_retries
        )

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
        reply_to: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        }
        if disable_web_page_preview:
            params["link_preview_options"] = {"is_disabled": True}
        if reply_to is not None:
            params["reply_parameters"] = {
                "message_id": reply_to,
                "allow_sending_without_reply": True,
            }
        return self.call("sendMessage", params)

    def send_chat_action(self, chat_id: int, action: str = "typing") -> Any:
        """Имитирует действие бота («печатает…», «отправляет фото…») без сообщения.

        Используется как безопасная проверка доступности лички: если пользователь
        заблокировал бота или недоступен, Telegram вернёт 403/400.
        """
        return self.call("sendChatAction", {"chat_id": chat_id, "action": action})

    def send_photo(
        self,
        chat_id: int,
        photo: str,
        *,
        caption: str | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self.call(
            "sendPhoto",
            {
                "chat_id": chat_id,
                "photo": photo,
                "caption": caption,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            },
        )

    def send_photo_upload(
        self,
        chat_id: int,
        path: str | Path,
        *,
        caption: str | None = None,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        path = Path(path)
        files = {"photo": (path.name, path.read_bytes(), _guess_mime(path))}
        return self.call(
            "sendPhoto",
            {
                "chat_id": str(chat_id),
                "caption": caption,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            },
            files=files,
        )

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        disable_web_page_preview: bool = True,
    ) -> Any:
        params: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": parse_mode,
            "reply_markup": reply_markup,
        }
        if disable_web_page_preview:
            params["link_preview_options"] = {"is_disabled": True}
        return self.call("editMessageText", params)

    def edit_message_reply_markup(
        self, chat_id: int, message_id: int, *, reply_markup: dict[str, Any]
    ) -> Any:
        return self.call(
            "editMessageReplyMarkup",
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup},
        )

    def edit_message_caption(
        self,
        chat_id: int,
        message_id: int,
        caption: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> Any:
        return self.call(
            "editMessageCaption",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "caption": caption,
                "parse_mode": parse_mode,
                "reply_markup": reply_markup,
            },
        )

    def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> Any:
        if text is not None and len(text) > _MAX_CALLBACK_TEXT:
            text = text[: _MAX_CALLBACK_TEXT - 1] + "…"
        return self.call(
            "answerCallbackQuery",
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": True if show_alert else None,
            },
        )

    def pin_chat_message(
        self, chat_id: int, message_id: int, *, disable_notification: bool = False
    ) -> Any:
        """Закрепляет сообщение в чате. disable_notification=False — уведомить участников."""
        return self.call(
            "pinChatMessage",
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "disable_notification": bool(disable_notification),
            },
        )

    def unpin_chat_message(self, chat_id: int, message_id: int) -> Any:
        return self.call(
            "unpinChatMessage",
            {"chat_id": chat_id, "message_id": message_id},
        )

    def get_chat_administrators(self, chat_id: int) -> list[dict[str, Any]]:
        return self.call("getChatAdministrators", {"chat_id": chat_id})

    def get_chat_member(self, chat_id: int, user_id: int) -> dict[str, Any]:
        """Статус пользователя в чате/канале: creator, administrator, member, restricted, left, kicked."""
        return self.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})

    def get_user_profile_photos(
        self, user_id: int, *, offset: int | None = None, limit: int = 1
    ) -> dict[str, Any]:
        return self.call(
            "getUserProfilePhotos",
            {"user_id": user_id, "offset": offset, "limit": limit},
        )
