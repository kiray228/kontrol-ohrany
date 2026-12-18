"""Настройки проекта. Читаются из файла .env в корне проекта (см. .env.example)."""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
# Автотесты (scripts/run_tests.py) ставят OXRANA_NO_DOTENV=1: настройки рабочей установки
# (путь к базе, токен, WEB_HTTPS) не должны попадать в тесты.
if os.environ.get("OXRANA_NO_DOTENV") != "1":
    load_dotenv(ROOT / ".env")

# Часовой пояс. Время в базе хранится как местное время сервера, поэтому на сервере
# с другим поясом (обычно UTC) задайте в .env TZ=Asia/Almaty. На Windows пояс берётся из
# настроек системы: библиотека C в Windows не понимает имена вида «Asia/Almaty» и с такой
# переменной считает местным временем UTC (время сдвинулось бы на 5 часов назад). Поэтому
# на Windows такое значение TZ убираем — например, если .env скопирован с сервера.
if sys.platform == "win32" and "/" in os.environ.get("TZ", ""):
    del os.environ["TZ"]
if os.environ.get("TZ") and hasattr(time, "tzset"):
    time.tzset()


def _str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _bad(name: str, value: str, expected: str) -> SystemExit:
    """Понятная ошибка вместо трассировки: какая строка .env неверна и как её исправить."""
    return SystemExit(f"Ошибка в файле .env: {name}={value!r} — {expected}.")


def _int(name: str, default: int) -> int:
    value = _str(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise _bad(name, value, f"нужно целое число без единиц, например {default}") from None


def _float(name: str, default: float) -> float:
    value = _str(name)
    if not value:
        return default
    try:
        return float(value.replace(",", "."))
    except ValueError:
        raise _bad(name, value, f"нужно число, например {default}") from None


def _path(name: str, default: str) -> Path:
    p = Path(_str(name, default) or default)
    return p if p.is_absolute() else ROOT / p


def _hours(name: str, default: str) -> tuple[int, int]:
    """'22-06' -> (22, 6). Окно может переходить через полночь."""
    raw = _str(name, default) or default
    try:
        start, end = (int(x) for x in raw.split("-", 1))
    except ValueError:
        raise _bad(name, raw, f"нужны часы начала и конца через дефис, например {default}") from None
    if not (0 <= start <= 23 and 0 <= end <= 23):
        raise _bad(name, raw, "часы должны быть от 0 до 23")
    return start, end


def _opt_int(name: str) -> int | None:
    value = _str(name)
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        hint = (" (id группы диспетчеров: добавьте бота в группу и напишите там /chatid)"
                if name == "DISPATCHER_CHAT_ID" else "")
        raise _bad(name, value, "нужно число, например -1001234567890" + hint) from None


@dataclass(frozen=True)
class Settings:
    agency_name: str
    bot_token: str
    bot_username: str
    dispatcher_chat_id: int | None
    db_path: Path
    media_dir: Path
    web_host: str
    web_port: int
    admin_password: str
    secret_key: str
    checkpoint_radius_m: int
    awake_enabled: bool
    awake_hours: tuple[int, int]
    awake_min_interval_min: int
    awake_max_interval_min: int
    awake_timeout_min: int
    round_grace_min: int
    watch_tick_sec: int
    digest_hour: int
    allow_demo_commands: bool
    chrome_path: str
    demo_center: tuple[float, float]
    # Где работает бот этой установки, если не здесь (например, «на сервере https://…»).
    # Задано — python -m bot здесь не запускается: два бота с одним токеном мешают друг другу.
    bot_elsewhere: str = ""


settings = Settings(
    agency_name=_str("AGENCY_NAME", "ЧОП «Охрана»") or "ЧОП «Охрана»",
    bot_token=_str("BOT_TOKEN"),
    bot_username=_str("BOT_USERNAME").lstrip("@"),
    dispatcher_chat_id=_opt_int("DISPATCHER_CHAT_ID"),
    db_path=_path("DB_PATH", "data/oxrana.db"),
    media_dir=_path("MEDIA_DIR", "data/media"),
    web_host=_str("WEB_HOST", "127.0.0.1") or "127.0.0.1",
    web_port=_int("WEB_PORT", 8000),
    admin_password=_str("ADMIN_PASSWORD", "admin") or "admin",
    secret_key=_str("SECRET_KEY", "dev-secret-change-me") or "dev-secret-change-me",
    checkpoint_radius_m=_int("CHECKPOINT_RADIUS_M", 100),
    awake_enabled=_str("AWAKE_ENABLED", "1").lower() not in ("0", "false", "no", "off", ""),
    awake_hours=_hours("AWAKE_HOURS", "22-06"),
    awake_min_interval_min=_int("AWAKE_MIN_INTERVAL_MIN", 60),
    awake_max_interval_min=_int("AWAKE_MAX_INTERVAL_MIN", 120),
    awake_timeout_min=_int("AWAKE_TIMEOUT_MIN", 5),
    round_grace_min=_int("ROUND_GRACE_MIN", 15),
    watch_tick_sec=_int("WATCH_TICK_SEC", 30),
    digest_hour=_int("DIGEST_HOUR", 8),
    allow_demo_commands=_str("ALLOW_DEMO_COMMANDS", "0").lower() in ("1", "true", "yes", "on"),
    chrome_path=_str("CHROME_PATH", "C:/Program Files/Google/Chrome/Application/chrome.exe"),
    demo_center=(_float("DEMO_CENTER_LAT", 43.2380), _float("DEMO_CENTER_LON", 76.9450)),
    bot_elsewhere=_str("BOT_ELSEWHERE"),
)


def deep_link(payload: str) -> str:
    """Ссылка, открывающая бота с параметром /start <payload>.

    payload: 'cp_<code>' для точки обхода, 'inv_<code>' для приглашения охранника.
    """
    username = settings.bot_username or "YOUR_BOT"
    return f"https://t.me/{username}?start={payload}"
