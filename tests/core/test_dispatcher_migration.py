"""Группа диспетчеров стала супергруппой: бот переходит в новый чат и просит обновить настройку."""
from __future__ import annotations

import asyncio
import unittest

from aiogram.exceptions import TelegramMigrateToChat
from aiogram.methods import SendMessage

from bot import common
from bot import watch
from shared.config import settings

OLD, NEW = -100, -1001234567890


class FakeBot:
    """send_message/send_location в старую группу падают с TelegramMigrateToChat."""

    def __init__(self):
        self.sent: list[tuple[int, str]] = []

    async def _check(self, chat_id):
        if chat_id == OLD:
            raise TelegramMigrateToChat(method=SendMessage(chat_id=OLD, text="x"),
                                        message="group upgraded", migrate_to_chat_id=NEW)

    async def send_message(self, chat_id=None, text="", **kw):
        await self._check(chat_id)
        self.sent.append((chat_id, text))
        return object()

    async def send_location(self, chat_id=None, **kw):
        await self._check(chat_id)
        self.sent.append((chat_id, "📍"))


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self._saved = settings.dispatcher_chat_id
        object.__setattr__(settings, "dispatcher_chat_id", OLD)
        common._noticed_migrations.clear()

    def tearDown(self):
        object.__setattr__(settings, "dispatcher_chat_id", self._saved)
        common._noticed_migrations.clear()

    def test_to_dispatcher_follows_new_chat_and_warns_once(self):
        bot = FakeBot()
        self.assertIsNotNone(asyncio.run(common.to_dispatcher(bot, "SOS")))
        asyncio.run(common.to_dispatcher(bot, "ещё"))
        asyncio.run(common.location_to_dispatcher(bot, 43.2, 76.9))
        self.assertEqual(settings.dispatcher_chat_id, NEW)
        self.assertTrue(all(chat == NEW for chat, _ in bot.sent))
        texts = [t for _, t in bot.sent]
        self.assertEqual(texts[0], "SOS")
        self.assertEqual(sum("DISPATCHER_CHAT_ID" in t for t in texts), 1, "предупреждение — один раз")
        self.assertIn("ещё", texts)
        self.assertIn("📍", texts)

    def test_background_send_follows_new_chat(self):
        bot = FakeBot()
        asyncio.run(watch._send_dispatcher(bot, OLD, "Пропущен обход"))
        self.assertEqual(bot.sent[0], (NEW, "Пропущен обход"))
        self.assertEqual(settings.dispatcher_chat_id, NEW)


if __name__ == "__main__":
    unittest.main()
