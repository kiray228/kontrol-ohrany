"""Хранилище состояний диалогов в SQLite: шаг сценария переживает перезапуск бота."""
import os
import tempfile
import unittest

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="oxrana_core_"), "t.db")
os.environ["MEDIA_DIR"] = os.path.join(os.path.dirname(os.environ["DB_PATH"]), "media")

from aiogram.fsm.state import State, StatesGroup  # noqa: E402
from aiogram.fsm.storage.base import StorageKey  # noqa: E402

from bot.storage import SQLiteStorage  # noqa: E402
from shared.db import init_db  # noqa: E402


class Flow(StatesGroup):
    step = State()


class SQLiteStorageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        init_db()
        self.key = StorageKey(bot_id=1, chat_id=5, user_id=5)

    async def test_state_and_data_survive_restart(self) -> None:
        st = SQLiteStorage()
        await st.set_state(self.key, Flow.step)
        await st.set_data(self.key, {"kind": "fire", "text": "Дым", "lat": 43.2})
        restarted = SQLiteStorage()
        self.assertEqual(await restarted.get_state(self.key), "Flow:step")
        self.assertEqual(await restarted.get_data(self.key), {"kind": "fire", "text": "Дым", "lat": 43.2})

    async def test_clear(self) -> None:
        st = SQLiteStorage()
        await st.set_state(self.key, Flow.step)
        await st.set_state(self.key, None)
        await st.set_data(self.key, {})
        self.assertIsNone(await st.get_state(self.key))
        self.assertEqual(await st.get_data(self.key), {})

    async def test_users_are_separate(self) -> None:
        st = SQLiteStorage()
        other = StorageKey(bot_id=1, chat_id=6, user_id=6)
        await st.set_data(self.key, {"a": 1})
        self.assertEqual(await st.get_data(other), {})


if __name__ == "__main__":
    unittest.main()
