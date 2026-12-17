"""Маршрутизация через настоящий aiogram Dispatcher: watch подключён первым и забирает
только callback'и `awake:*` и /awake_now, всё остальное уходит в следующий роутер (guard)."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import WatchTestCase, add_check, add_guard, add_object, add_shift, at, make_cfg

import unittest
from datetime import datetime
from unittest import mock

from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import Chat, Message, Update

from bot import watch
from shared.db import execute

GUARD_TG = 111
NOW = at("2026-12-17 03:14")


class RecordingSession(BaseSession):
    """Сессия без сети: запоминает вызовы Bot API и возвращает правдоподобные ответы."""

    def __init__(self) -> None:
        super().__init__()
        self.calls: list = []
        self._next_id = 500

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, SendMessage):
            self._next_id += 1
            return Message(message_id=self._next_id, date=datetime.now(),
                           chat=Chat(id=method.chat_id, type="private"), text=method.text)
        return True

    async def stream_content(self, url, headers=None, timeout=30, chunk_size=65536, raise_for_status=True):
        if False:  # pragma: no cover — генератор без данных
            yield b""

    async def close(self) -> None:
        pass

    def of(self, kind) -> list:
        return [c for c in self.calls if isinstance(c, kind)]


# Роутер можно прикрепить только к одному родителю, поэтому Dispatcher один на модуль.
passed: list[str] = []
other = Router(name="guard-stub")


@other.message()
async def _any_message(message: Message) -> None:
    passed.append(f"message:{message.text}")


@other.callback_query()
async def _any_callback(cb) -> None:
    passed.append(f"callback:{cb.data}")


dp = Dispatcher()
dp.include_router(watch.router)
dp.include_router(other)

_update_id = 0


def _user(user_id: int) -> dict:
    return {"id": user_id, "is_bot": False, "first_name": "Тест"}


def message_update(user_id: int, text: str) -> dict:
    global _update_id
    _update_id += 1
    msg = {"message_id": _update_id, "date": 1765930000, "chat": {"id": user_id, "type": "private"},
           "from": _user(user_id), "text": text}
    if text.startswith("/"):
        msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return {"update_id": _update_id, "message": msg}


def callback_update(user_id: int, data: str, message_id: int = 1001, chat_id: int = GUARD_TG) -> dict:
    global _update_id
    _update_id += 1
    return {"update_id": _update_id, "callback_query": {
        "id": f"cb{_update_id}", "from": _user(user_id), "chat_instance": "ci", "data": data,
        "message": {"message_id": message_id, "date": 1765930000, "chat": {"id": chat_id, "type": "private"},
                    "from": {"id": 42, "is_bot": True, "first_name": "Бот"},
                    "text": "🔔 Проверка: подтвердите, что вы на посту"}}}


class RouterTests(WatchTestCase):
    def setUp(self):
        super().setUp()
        passed.clear()
        self.session = RecordingSession()
        self.bot = Bot("42:TEST_TOKEN", session=self.session)
        for name, value in (("_now", lambda: NOW), ("settings", make_cfg())):
            patcher = mock.patch.object(watch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.obj = add_object("Склад «Восток»")
        self.guard = add_guard("Иванов Иван", tg_user_id=GUARD_TG)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 21:30"))

    async def feed(self, raw: dict):
        return await dp.feed_update(self.bot, Update.model_validate(raw, context={"bot": self.bot}))

    async def test_awake_button_handled_by_watch(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"), tg_message_id=1001)
        await self.feed(callback_update(GUARD_TG, f"awake:{check_id}"))
        self.assertEqual(passed, [])
        self.assertEqual(self.check(check_id)["status"], "ok")
        [edit] = self.session.of(EditMessageText)
        self.assertEqual((edit.text, edit.chat_id, edit.message_id), ("✅ Принято в 03:14", GUARD_TG, 1001))
        [answer] = self.session.of(AnswerCallbackQuery)
        self.assertEqual(answer.text, "Спасибо, принято!")

    async def test_stranger_cannot_answer(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"), tg_message_id=1001)
        await self.feed(callback_update(999, f"awake:{check_id}"))
        self.assertEqual(self.check(check_id)["status"], "pending")
        [answer] = self.session.of(AnswerCallbackQuery)
        self.assertTrue(answer.show_alert)
        self.assertEqual(self.session.of(EditMessageText), [])

    async def test_awake_now_command(self):
        execute("UPDATE guards SET role = 'senior' WHERE id = ?", (self.guard,))  # демо-команды выключены
        await self.feed(message_update(GUARD_TG, "/awake_now"))
        self.assertEqual(passed, [])
        [sent] = self.session.of(SendMessage)
        self.assertEqual(sent.chat_id, GUARD_TG)
        self.assertTrue(sent.reply_markup.inline_keyboard[0][0].callback_data.startswith("awake:"))

    async def test_everything_else_passes_to_guard(self):
        await self.feed(message_update(GUARD_TG, "Привет"))
        await self.feed(message_update(GUARD_TG, "/start cp_ab12cd34"))
        await self.feed(callback_update(GUARD_TG, "g:shift_end"))
        await self.feed(callback_update(GUARD_TG, "inc:work:5"))
        self.assertEqual(passed, ["message:Привет", "message:/start cp_ab12cd34",
                                  "callback:g:shift_end", "callback:inc:work:5"])
        self.assertEqual(self.session.calls, [])


if __name__ == "__main__":
    unittest.main()
