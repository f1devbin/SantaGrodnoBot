"""Настройки бота: токен, пути, часовой пояс, лимиты.

Значения читаются из переменных окружения, а если их нет — из файла
``config.env`` в корне проекта (формат ``KEY=VALUE``, по строке на ключ).
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Корень проекта: .../SantaGrodnoBot/santa/config.py -> .../SantaGrodnoBot
BASE_DIR = Path(__file__).resolve().parent.parent


def _load_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def _resolve_tz(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        # В системе нет tzdata — Беларусь круглый год живёт в UTC+3.
        return timezone(timedelta(hours=3), "UTC+3")


@dataclass(frozen=True)
class Settings:
    token: str
    base_dir: Path
    data_dir: Path
    db_path: Path
    photo_path: Path
    tz: tzinfo
    api_base_url: str = "https://api.telegram.org"
    tz_label: str = ""              # подпись часового пояса в датах, напр. «Минск»
    poll_timeout: int = 25          # long polling, секунды
    tick_interval: float = 5.0      # как часто планировщик проверяет дедлайны
    cancel_window_seconds: int = 24 * 3600  # окно отмены участия
    min_days: int = 1
    max_days: int = 30
    default_days: int = 3           # если в команде «!santa» число дней не указано
    send_pause: float = 0.05        # пауза между личными рассылками

    @classmethod
    def load(cls, base_dir: Path | None = None) -> "Settings":
        base = Path(base_dir or os.environ.get("SANTA_BASE_DIR") or BASE_DIR).resolve()
        file_values = _load_env_file(base / "config.env")

        def get(name: str, default: str | None = None) -> str | None:
            return os.environ.get(name) or file_values.get(name) or default

        token = (get("BOT_TOKEN") or "").strip()
        if not token:
            raise RuntimeError(
                "Не задан токен бота: пропишите BOT_TOKEN=... в config.env "
                "(см. config.env.example) или в переменной окружения BOT_TOKEN."
            )

        photo_path = Path(get("PHOTO_PATH") or (base / "assets" / "santa.png"))
        if not photo_path.is_file():
            raise RuntimeError(f"Не найдена картинка для сообщения о сборе участников: {photo_path}")

        data_dir = Path(get("DATA_DIR") or (base / "data"))
        db_path = Path(get("DB_PATH") or (data_dir / "santa.db"))
        tz_name = get("BOT_TZ", "Europe/Minsk") or "Europe/Minsk"
        tz_label = get("TZ_LABEL") or tz_name.rsplit("/", 1)[-1].replace("_", " ")

        return cls(
            token=token,
            base_dir=base,
            data_dir=data_dir,
            db_path=db_path,
            photo_path=photo_path,
            tz=_resolve_tz(tz_name),
            api_base_url=get("API_BASE_URL", "https://api.telegram.org") or "https://api.telegram.org",
            tz_label=tz_label,
        )
