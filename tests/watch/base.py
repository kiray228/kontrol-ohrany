"""Общая подготовка тестов watch.

Импортировать ПЕРВЫМ в каждом тестовом модуле: здесь DB_PATH и MEDIA_DIR указывают
на временную папку ещё до импорта shared, поэтому настоящая data/oxrana.db не трогается.
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

DISPATCHER_CHAT_ID = -1000000000777

_TMP = Path(tempfile.mkdtemp(prefix="oxrana_watch_tests_"))
atexit.register(shutil.rmtree, _TMP, True)
os.environ["DB_PATH"] = str(_TMP / "test.db")
os.environ["MEDIA_DIR"] = str(_TMP / "media")
os.environ["DISPATCHER_CHAT_ID"] = str(DISPATCHER_CHAT_ID)

# ruff: noqa: E402 — импорты после настройки окружения намеренно
import dataclasses
import logging
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage

from shared.config import settings
from shared.db import execute, fmt, get_conn, init_db, new_code

TMP_ROOT = Path(tempfile.gettempdir()).resolve()
if TMP_ROOT not in settings.db_path.resolve().parents:
    raise RuntimeError(
        f"shared импортирован раньше тестов, DB_PATH={settings.db_path} не во временной папке. "
        "Запускайте тесты watch отдельно: python -m unittest discover -s tests/watch -t ."
    )

STATE_DIR = settings.db_path.parent

# Тише в выводе тестов: ожидаемые предупреждения бота и «медленные» шаги asyncio в debug-режиме.
logging.getLogger("bot").addHandler(logging.NullHandler())
logging.getLogger("aiogram").addHandler(logging.NullHandler())
logging.getLogger("asyncio").setLevel(logging.ERROR)

TABLES = ("dispatch_outbox", "alerts", "awake_checks", "checkpoint_scans", "incidents", "shifts",
          "checkpoints", "guards", "objects")


def reset_db() -> None:
    init_db()
    with get_conn() as c:
        for table in TABLES:  # от дочерних к родительским, внешние ключи не мешают
            c.execute(f"DELETE FROM {table}")


def at(value: str) -> datetime:
    """'2026-12-16 23:00' или '2026-12-16 23:00:30' -> datetime."""
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S" if value.count(":") == 2 else "%Y-%m-%d %H:%M")


def make_cfg(**overrides):
    """Настройки для тестов: окно 22–06, интервал ровно 60 мин (без случайности), ответ 5 мин.
    Демо-команды выключены, как в бою, что бы ни стояло в .env."""
    base = dict(awake_enabled=True, awake_hours=(22, 6), awake_min_interval_min=60,
                awake_max_interval_min=60, awake_timeout_min=5, round_grace_min=15,
                watch_tick_sec=30, digest_hour=8, dispatcher_chat_id=DISPATCHER_CHAT_ID,
                allow_demo_commands=False)
    base.update(overrides)
    return dataclasses.replace(settings, **base)


# ---------- фикстуры БД ----------

def add_object(name: str = "Склад «Восток»", round_interval_min: int = 120) -> int:
    return execute("INSERT INTO objects (name, address, lat, lon, round_interval_min) VALUES (?, ?, ?, ?, ?)",
                   (name, "ул. Тестовая, 1", 43.238, 76.945, round_interval_min))


def add_checkpoint(object_id: int, name: str, sort_order: int = 0, active: int = 1) -> int:
    return execute("INSERT INTO checkpoints (object_id, name, code, sort_order, active) VALUES (?, ?, ?, ?, ?)",
                   (object_id, name, new_code(), sort_order, active))


def add_guard(full_name: str = "Иванов Иван", tg_user_id: int | None = 111,
              phone: str | None = "+7 701 111 11 11", license_until: str | None = None,
              active: int = 1) -> int:
    return execute("INSERT INTO guards (full_name, phone, tg_user_id, license_until, active) VALUES (?, ?, ?, ?, ?)",
                   (full_name, phone, tg_user_id, license_until, active))


def add_shift(guard_id: int, object_id: int, started_at: datetime, ended_at: datetime | None = None) -> int:
    return execute("INSERT INTO shifts (guard_id, object_id, started_at, ended_at) VALUES (?, ?, ?, ?)",
                   (guard_id, object_id, fmt(started_at), fmt(ended_at) if ended_at else None))


def add_scan(shift_id: int, guard_id: int, checkpoint_id: int, scanned_at: datetime) -> int:
    return execute("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, verified)"
                   " VALUES (?, ?, ?, ?, 1)", (shift_id, guard_id, checkpoint_id, fmt(scanned_at)))


def add_check(shift_id: int, guard_id: int, sent_at: datetime, status: str = "pending",
              timeout_min: int = 5, tg_message_id: int | None = None) -> int:
    return execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status, tg_message_id)"
                   " VALUES (?, ?, ?, ?, ?, ?)",
                   (shift_id, guard_id, fmt(sent_at), fmt(sent_at + timedelta(minutes=timeout_min)),
                    status, tg_message_id))


# ---------- фейковый бот ----------

class FakeBot:
    """Записывает отправленные и изменённые сообщения. Для chat_id из fail_chat_ids
    send_message падает так же, как Telegram при заблокированном боте."""

    def __init__(self, fail_chat_ids=()) -> None:
        self.sent: list[SimpleNamespace] = []
        self.edited: list[SimpleNamespace] = []
        self.fail_chat_ids = set(fail_chat_ids)
        self._next_id = 1000

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        if chat_id in self.fail_chat_ids:
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text=text),
                                         message="Forbidden: bot was blocked by the user")
        self._next_id += 1
        self.sent.append(SimpleNamespace(chat_id=chat_id, text=text, reply_markup=reply_markup,
                                         message_id=self._next_id))
        return SimpleNamespace(message_id=self._next_id, chat=SimpleNamespace(id=chat_id))

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kwargs):
        self.edited.append(SimpleNamespace(text=text, chat_id=chat_id, message_id=message_id))
        return True

    def to(self, chat_id) -> list[SimpleNamespace]:
        return [m for m in self.sent if m.chat_id == chat_id]

    def to_dispatcher(self) -> list[SimpleNamespace]:
        return self.to(DISPATCHER_CHAT_ID)


def callback_data_of(message: SimpleNamespace) -> str:
    return message.reply_markup.inline_keyboard[0][0].callback_data


class WatchTestCase(unittest.IsolatedAsyncioTestCase):
    """Чистая БД на каждый тест; диспетчерский чат всегда задан (даже если .env пустой)."""

    def setUp(self) -> None:
        reset_db()
        for name in ("watch_state.json", "watch_state.json.tmp"):
            (STATE_DIR / name).unlink(missing_ok=True)
        patcher = mock.patch("bot.common.settings", make_cfg())
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def alerts(kind: str | None = None) -> list[dict]:
        from shared.db import rows
        if kind:
            return rows("SELECT * FROM alerts WHERE kind = ? ORDER BY id", (kind,))
        return rows("SELECT * FROM alerts ORDER BY id")

    @staticmethod
    def check(check_id: int) -> dict:
        from shared.db import row
        return row("SELECT * FROM awake_checks WHERE id = ?", (check_id,))
