"""Сигнал жизни бота для внешней проверки доступности.

Фоновый цикл бота после каждого прохода записывает время в файл рядом с базой (bot.heartbeat),
а веб-панель по этому файлу отвечает на /health: так снаружи видно, что работают и панель, и бот.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

from .config import settings

FILE_NAME = "bot.heartbeat"


def heartbeat_path() -> Path:
    return settings.db_path.parent / FILE_NAME


def beat(now: float | None = None) -> None:
    """Отметить, что бот жив. Ошибка записи не должна мешать работе бота."""
    path = heartbeat_path()
    tmp = path.with_name(FILE_NAME + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(f"{time.time() if now is None else now:.0f}", encoding="ascii")
        os.replace(tmp, path)
    except OSError:
        pass


def bot_age_sec(now: float | None = None) -> float | None:
    """Сколько секунд назад бот подавал сигнал; None — сигнала не было."""
    try:
        ts = float(heartbeat_path().read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return max(0.0, (time.time() if now is None else now) - ts)


def stale_after_sec() -> int:
    """Сколько секунд без сигнала бот ещё считается работающим (несколько шагов фонового цикла)."""
    return max(180, 6 * settings.watch_tick_sec)


def bot_alive(now: float | None = None) -> bool:
    age = bot_age_sec(now)
    return age is not None and age <= stale_after_sec()
