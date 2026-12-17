"""Хранилище состояний диалогов (FSM aiogram) в SQLite.

Шаги сценариев (заступление, происшествие, сдача смены…) переживают перезапуск бота:
охранник, отправивший фото происшествия до перезапуска, после него нажмёт «Пропустить»
и происшествие будет создано, а не потеряно. ВЛАДЕЛЕЦ: основная сессия.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StateType, StorageKey

from shared.db import execute, now, row

_DDL = """
CREATE TABLE IF NOT EXISTS fsm_state (
    key        TEXT PRIMARY KEY,
    state      TEXT,
    data       TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
)
"""


class SQLiteStorage(BaseStorage):
    def __init__(self) -> None:
        self.key_builder = DefaultKeyBuilder(with_destiny=True)
        execute(_DDL)

    def _key(self, key: StorageKey) -> str:
        return self.key_builder.build(key)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        execute(
            "INSERT INTO fsm_state (key, state, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at",
            (self._key(key), value, now()),
        )

    async def get_state(self, key: StorageKey) -> str | None:
        r = row("SELECT state FROM fsm_state WHERE key = ?", (self._key(key),))
        return r["state"] if r else None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        execute(
            "INSERT INTO fsm_state (key, data, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
            (self._key(key), json.dumps(dict(data), ensure_ascii=False), now()),
        )

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        r = row("SELECT data FROM fsm_state WHERE key = ?", (self._key(key),))
        return json.loads(r["data"]) if r and r["data"] else {}

    async def close(self) -> None:
        return None
