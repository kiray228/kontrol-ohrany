"""Общая подготовка тестов бота охранника.

Импортировать ПЕРВЫМ в каждом тестовом модуле: до импорта shared выставляет DB_PATH
и MEDIA_DIR на временную папку, чтобы тесты не трогали data/oxrana.db.
"""
from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

if "shared.config" in sys.modules:
    _tmp = os.environ.get("GUARD_TESTS_TMP")
    if not _tmp:
        raise RuntimeError("shared.config импортирован раньше tests/guard/_setup.py: "
                           "тесты охранника не смогут подменить DB_PATH")
else:
    _tmp = tempfile.mkdtemp(prefix="guard_tests_")
    os.environ["GUARD_TESTS_TMP"] = _tmp
    os.environ["DB_PATH"] = str(Path(_tmp) / "test.db")
    os.environ["MEDIA_DIR"] = str(Path(_tmp) / "media")
    os.environ["DISPATCHER_CHAT_ID"] = "-100777"
    os.environ["CHECKPOINT_RADIUS_M"] = "100"
    os.environ["BOT_USERNAME"] = "test_guard_bot"
    atexit.register(shutil.rmtree, _tmp, True)

TMP = Path(_tmp)

from shared.config import settings  # noqa: E402
from shared.db import execute, init_db, row, rows  # noqa: E402

if TMP not in settings.db_path.parents:
    raise RuntimeError(f"Тестовая БД не во временной папке: {settings.db_path}")

DISPATCHER = settings.dispatcher_chat_id
LAT, LON = 43.2380, 76.9450          # центр объекта
M = 1 / 111_000                      # ~1 метр по широте в градусах

_TABLES = ("dispatch_outbox", "alerts", "awake_checks", "incidents", "checkpoint_scans", "shifts",
           "checkpoints", "guards", "objects")


def reset_db() -> None:
    init_db()
    for t in _TABLES:
        execute(f"DELETE FROM {t}")


def make_object(name: str = "Склад №1", lat: float | None = LAT, lon: float | None = LON,
                radius_m: int = 300, round_interval_min: int = 120, active: int = 1) -> int:
    return execute(
        "INSERT INTO objects (name, address, lat, lon, radius_m, round_interval_min, active)"
        " VALUES (?, 'ул. Тестовая, 1', ?, ?, ?, ?, ?)",
        (name, lat, lon, radius_m, round_interval_min, active),
    )


def make_checkpoint(object_id: int, name: str, code: str, lat: float | None = LAT,
                    lon: float | None = LON, sort_order: int = 0, active: int = 1) -> int:
    return execute(
        "INSERT INTO checkpoints (object_id, name, code, lat, lon, sort_order, active)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (object_id, name, code, lat, lon, sort_order, active),
    )


def make_guard(name: str = "Иванов Иван", invite_code: str | None = "inv12345",
               tg_user_id: int | None = None, object_id: int | None = None,
               phone: str = "+7 700 000 00 00", active: int = 1) -> int:
    return execute(
        "INSERT INTO guards (full_name, phone, object_id, invite_code, tg_user_id, active)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (name, phone, object_id, invite_code, tg_user_id, active),
    )


def alerts(kind: str | None = None) -> list[dict]:
    if kind:
        return rows("SELECT * FROM alerts WHERE kind = ? ORDER BY id", (kind,))
    return rows("SELECT * FROM alerts ORDER BY id")


__all__ = ["TMP", "DISPATCHER", "LAT", "LON", "M", "reset_db", "make_object", "make_checkpoint",
           "make_guard", "alerts", "row", "rows", "execute", "settings"]
