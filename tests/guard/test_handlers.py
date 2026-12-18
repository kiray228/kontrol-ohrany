"""Сценарии bot/guard.py через Dispatcher.feed_update с подменённой сессией Bot (без сети)."""
from __future__ import annotations

from tests.guard import _setup as S  # noqa: I001  (должен быть первым: подменяет DB_PATH)

import asyncio
import html
import itertools
import logging
import re
import time
import unittest
from datetime import datetime, timedelta
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Chat, File, Message, MessageId, Update, User

from bot import guard, guard_service as svc, guard_texts as T
from bot.storage import SQLiteStorage

USER = 5001
OTHER = 5002


def visible_len(text: str) -> int:
    """Длина HTML-текста так, как её считает Telegram: без тегов, в единицах UTF-16."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


class FakeSession(BaseSession):
    """Записывает вызовы Bot API и отвечает правдоподобными объектами.

    Как настоящий Telegram, отказывает в слишком длинных текстах и подписях,
    не отдаёт файлы с file_id на «big» (больше 20 МБ) и молчит в чатах из fail_chats.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[Any] = []
        self.fail_chats: set[int] = set()
        self._ids = itertools.count(9000)

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetMe":
            return User(id=bot.id, is_bot=True, first_name="Bot", username="test_guard_bot")
        if name == "GetFile":
            if method.file_id.startswith("big"):
                raise TelegramBadRequest(method=method, message="Bad Request: file is too big")
            return File(file_id=method.file_id, file_unique_id="u", file_path=f"files/{method.file_id}")
        chat_id = getattr(method, "chat_id", None)
        if chat_id is not None and int(chat_id) in self.fail_chats and name.startswith(("Send", "Copy")):
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was kicked from the chat")
        text, caption = getattr(method, "text", None), getattr(method, "caption", None)
        if isinstance(text, str) and visible_len(text) > 4096:
            raise TelegramBadRequest(method=method, message="Bad Request: message is too long")
        if isinstance(caption, str) and visible_len(caption) > 1024:
            raise TelegramBadRequest(method=method, message="Bad Request: message caption is too long")
        if name == "CopyMessage":
            return MessageId(message_id=next(self._ids))
        if name.startswith("Send"):
            chat_id = int(method.chat_id)
            return Message(message_id=next(self._ids), date=datetime.now(),
                           chat=Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup"),
                           text=getattr(method, "text", None))
        return True

    async def stream_content(self, url: str, headers: dict | None = None, timeout: int = 30,
                             chunk_size: int = 65536, raise_for_status: bool = True):
        yield b"fake-media-bytes"

    async def close(self) -> None:
        return None


_session = FakeSession()
_bot = Bot("123456:TEST-TOKEN", session=_session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
# Как в bot/main.py: шаги в SQLite (временная БД тестов) и апдейты одного пользователя по очереди.
_dp = Dispatcher(storage=SQLiteStorage(), events_isolation=SimpleEventIsolation())
_dp.include_router(guard.router)
_upd = itertools.count(1)


def _user(uid: int) -> dict:
    return {"id": uid, "is_bot": False, "first_name": "Иван", "last_name": "Иванов", "username": f"u{uid}"}


def _message(uid: int, chat_id: int | None = None, chat_type: str = "private", **fields: Any) -> dict:
    n = next(_upd)
    return {"message_id": n, "date": int(time.time()),
            "chat": {"id": chat_id or uid, "type": chat_type, **({"title": "Диспетчерская"} if chat_type != "private" else {})},
            "from": _user(uid), **fields}


class HandlerTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # Тесты идут в debug-режиме asyncio: синхронный SQLite не должен засорять вывод.
        asyncio.get_running_loop().slow_callback_duration = 10

    def setUp(self) -> None:
        S.reset_db()
        S.execute("DELETE FROM fsm_state")
        # Блокировки изоляции привязываются к циклу событий; у каждого теста цикл свой.
        _dp.fsm.events_isolation = SimpleEventIsolation()
        _session.calls.clear()
        _session.fail_chats.clear()
        self.obj = S.make_object("Склад №1")
        self.cp1 = S.make_checkpoint(self.obj, "Ворота", "cpgate", S.LAT, S.LON, sort_order=1)
        self.cp2 = S.make_checkpoint(self.obj, "Склад", "cpstore", S.LAT + 500 * S.M, S.LON, sort_order=2)
        self.guard = S.make_guard("Иванов Иван", invite_code="inv777", tg_user_id=USER, object_id=self.obj)

    # ----- отправка апдейтов -----

    async def feed(self, payload: dict) -> Any:
        update = Update.model_validate({"update_id": next(_upd), **payload}, context={"bot": _bot})
        return await _dp.feed_update(_bot, update)

    async def send(self, text: str | None = None, uid: int = USER, **fields: Any) -> Any:
        if text is not None:
            fields["text"] = text
        msg = _message(uid, **fields)
        self.last_msg_id = msg["message_id"]
        return await self.feed({"message": msg})

    async def location(self, lat: float, lon: float, uid: int = USER, **fields: Any) -> Any:
        return await self.send(uid=uid, location={"latitude": lat, "longitude": lon}, **fields)

    async def click(self, data: str, uid: int = USER, chat_id: int | None = None,
                    chat_type: str = "private", text: str = "msg", caption: bool = False) -> Any:
        msg = _message(uid, chat_id=chat_id, chat_type=chat_type)
        msg["from"] = {"id": 123456, "is_bot": True, "first_name": "Bot"}
        if caption:
            msg["photo"] = [{"file_id": "ph", "file_unique_id": "phu", "width": 10, "height": 10}]
            msg["caption"] = text
        else:
            msg["text"] = text
        return await self.feed({"callback_query": {"id": str(next(_upd)), "from": _user(uid),
                                                   "chat_instance": "ci", "data": data, "message": msg}})

    # ----- что ушло в Telegram -----

    def calls(self, name: str | None = None, chat_id: int | None = None) -> list[Any]:
        out = []
        for c in _session.calls:
            if name and type(c).__name__ != name:
                continue
            if chat_id is not None and int(getattr(c, "chat_id", 0) or 0) != chat_id:
                continue
            out.append(c)
        return out

    def last_text(self, chat_id: int = USER) -> str:
        msgs = [c for c in self.calls("SendMessage", chat_id)]
        self.assertTrue(msgs, "боту нечего было ответить")
        return msgs[-1].text

    def last_keyboard(self, chat_id: int = USER) -> list[str]:
        msgs = [c for c in self.calls("SendMessage", chat_id) if c.reply_markup is not None]
        kb = msgs[-1].reply_markup
        if hasattr(kb, "keyboard"):
            return [b.text for r in kb.keyboard for b in r]
        if hasattr(kb, "inline_keyboard"):
            return [b.callback_data for r in kb.inline_keyboard for b in r]
        return []

    def dispatcher_texts(self) -> list[str]:
        out = []
        for c in _session.calls:
            if int(getattr(c, "chat_id", 0) or 0) == S.DISPATCHER:
                out.append(getattr(c, "text", None) or getattr(c, "caption", None) or type(c).__name__)
        return out

    async def state(self, uid: int = USER) -> str | None:
        from aiogram.fsm.storage.base import StorageKey
        return await _dp.fsm.storage.get_state(StorageKey(bot_id=_bot.id, chat_id=uid, user_id=uid))

    async def open_shift_via_bot(self) -> int:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(photo=[{"file_id": "selfie1", "file_unique_id": "s1", "width": 10, "height": 10}])
        await self.location(S.LAT, S.LON)
        shift = svc.open_shift(self.guard)
        self.assertIsNotNone(shift)
        _session.calls.clear()
        return shift["id"]


class RegistrationTests(HandlerTestCase):
    async def test_start_unregistered(self) -> None:
        await self.send("/start", uid=OTHER)
        self.assertIn("не зарегистрированы", self.last_text(OTHER))

    async def test_start_registered_shows_menu(self) -> None:
        await self.send("/start")
        self.assertIn("Иванов Иван", self.last_text())
        self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])

    async def test_invite_binds_and_refuses_second_account(self) -> None:
        g2 = S.make_guard("Петров Пётр", invite_code="invnew")
        await self.send("/start inv_invnew", uid=OTHER)
        self.assertIn("Вы зарегистрированы", self.last_text(OTHER))
        self.assertEqual(S.row("SELECT tg_user_id, tg_username FROM guards WHERE id = ?", (g2,)),
                         {"tg_user_id": OTHER, "tg_username": f"u{OTHER}"})
        await self.send("/start inv_invnew", uid=7777)
        self.assertIn("уже использовано", self.last_text(7777))
        self.assertEqual(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (g2,))["tg_user_id"], OTHER)

    async def test_chatid_in_group(self) -> None:
        await self.send("/chatid", chat_id=-100555, chat_type="supergroup")
        self.assertIn("-100555", self.last_text(-100555))

    async def test_help(self) -> None:
        await self.send("/help")
        self.assertIn("Как пользоваться", self.last_text())

    async def test_group_chatter_is_ignored(self) -> None:
        res = await self.send("привет всем", chat_id=-100555, chat_type="supergroup")
        self.assertIs(res, UNHANDLED)
        self.assertEqual(_session.calls, [])

    async def test_awake_is_not_intercepted(self) -> None:
        self.assertIs(await self.click("awake:ok:1"), UNHANDLED)
        self.assertIs(await self.send("/awake_now"), UNHANDLED)

    async def test_fallback_shows_menu(self) -> None:
        await self.send("что-то непонятное")
        self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])


class ShiftFlowTests(HandlerTestCase):
    async def test_full_start_flow(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        self.assertEqual(self.last_keyboard(), [f"g:obj:{self.obj}", "g:objlist", "g:cancel"])
        await self.click(f"g:obj:{self.obj}")
        self.assertIn("селфи", self.last_text())
        await self.send("вот я")                                      # не фото
        self.assertIn("Нужно фото", self.last_text())
        await self.send(photo=[{"file_id": "fwd", "file_unique_id": "f", "width": 1, "height": 1}],
                        forward_origin={"type": "hidden_user", "date": int(time.time()),
                                        "sender_user_name": "x"})
        self.assertIn("Пересланное фото", self.last_text())
        await self.send(photo=[{"file_id": "small", "file_unique_id": "a", "width": 1, "height": 1},
                               {"file_id": "selfie_big", "file_unique_id": "b", "width": 9, "height": 9}])
        self.assertIn("геолокацию", self.last_text())
        await self.location(S.LAT, S.LON, forward_origin={"type": "hidden_user", "date": int(time.time()),
                                                          "sender_user_name": "x"})
        self.assertIn("Пересланная геолокация", self.last_text())
        self.assertIsNone(svc.open_shift(self.guard))
        await self.location(S.LAT + 2000 * S.M, S.LON)              # 2 км — далеко
        shift = svc.open_shift(self.guard)
        self.assertIsNotNone(shift)
        self.assertTrue(shift["start_selfie"].startswith("selfies/"))
        self.assertTrue((S.settings.media_dir / shift["start_selfie"]).exists())
        self.assertIn("Смена начата", self.last_text())
        self.assertIn(T.BTN_END_SHIFT, self.last_keyboard())
        photo = self.calls("SendPhoto", S.DISPATCHER)
        self.assertEqual(len(photo), 1)
        self.assertIn("Заступление на смену", photo[0].caption)
        self.assertIn("Далеко от объекта", photo[0].caption)
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)
        self.assertEqual(len(S.alerts("far_from_object")), 1)
        self.assertEqual(len(S.alerts("shift_started")), 1)
        self.assertIsNone(await self.state())

        await self.send(T.BTN_START_SHIFT)
        self.assertIn("уже на смене", self.last_text())

    async def test_choose_other_object(self) -> None:
        other = S.make_object("Магазин")
        await self.send(T.BTN_START_SHIFT)
        await self.click("g:objlist")
        edits = self.calls("EditMessageText")
        datas = [b.callback_data for r in edits[-1].reply_markup.inline_keyboard for b in r]
        self.assertIn(f"g:obj:{other}", datas)
        await self.click(f"g:obj:{other}")
        await self.send(photo=[{"file_id": "s", "file_unique_id": "s", "width": 1, "height": 1}])
        await self.location(S.LAT, S.LON)
        self.assertEqual(svc.open_shift(self.guard)["object_id"], other)

    async def test_cancel_returns_menu(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        await self.send(T.BTN_CANCEL)
        self.assertIsNone(await self.state())
        self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])

    async def test_my_shift_and_end_flow(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_MY_SHIFT)
        self.assertIn("Склад №1", self.last_text())
        self.assertIn("Обход: <b>0 из 2</b>", self.last_text())

        await self.send(T.BTN_END_SHIFT)
        self.assertEqual(self.last_keyboard(), ["g:end:yes", "g:end:no"])
        await self.click("g:end:yes")
        self.assertIn(T.BTN_SKIP, self.last_keyboard())
        await self.send(T.BTN_SKIP)
        self.assertIn("заметку", self.last_text())
        await self.send("Замок на воротах заедает")
        sh = S.row("SELECT * FROM shifts WHERE id = ?", (sid,))
        self.assertIsNotNone(sh["ended_at"])
        self.assertEqual(sh["end_note"], "Замок на воротах заедает")
        self.assertIn("Итог смены", self.last_text())
        self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])
        self.assertTrue(any("Смена сдана" in t for t in self.dispatcher_texts()))
        self.assertEqual(len(S.alerts("shift_ended")), 1)

    async def test_end_shift_with_location(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.location(S.LAT, S.LON)
        await self.send(T.BTN_SKIP)
        sh = S.row("SELECT * FROM shifts WHERE id = ?", (sid,))
        self.assertEqual((sh["end_lat"], sh["end_lon"], sh["end_note"]), (S.LAT, S.LON, None))

    async def test_end_shift_no(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:no")
        self.assertIsNotNone(svc.open_shift(self.guard))
        self.assertIsNone(await self.state())


class ScanFlowTests(HandlerTestCase):
    async def test_scan_without_shift(self) -> None:
        await self.send("/start cp_cpgate")
        self.assertIn("сначала заступите", self.last_text())
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 0)

    async def test_scan_unregistered(self) -> None:
        await self.send("/start cp_cpgate", uid=OTHER)
        self.assertIn("не зарегистрированы", self.last_text(OTHER))

    async def test_scan_verify_and_duplicate(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpgate")
        text = self.last_text()
        self.assertIn("Точка «Ворота» отмечена", text)
        self.assertIn("0 из 2</b> подтверждено", text)          # без геолокации обход не засчитан
        self.assertIn("не подтверждены геолокацией: Ворота", text)
        self.assertIn("Осталось: Склад", text)
        scan = S.row("SELECT * FROM checkpoint_scans")
        self.assertEqual(scan["verified"], 0)
        await self.location(S.LAT + 20 * S.M, S.LON)
        self.assertIn("подтверждена", self.last_text())
        self.assertIn("1 из 2</b> подтверждено", self.last_text())
        self.assertEqual(S.row("SELECT verified FROM checkpoint_scans")["verified"], 1)
        await self.send("/start cp_cpgate")
        self.assertIn("уже отмечена", self.last_text())
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 1)
        self.assertEqual(self.dispatcher_texts(), [])

    async def test_scan_far_notifies_dispatcher(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpstore")           # точка в 500 м
        await self.location(S.LAT, S.LON)
        self.assertIn("не подтверждена", self.last_text())
        self.assertEqual(S.row("SELECT verified FROM checkpoint_scans")["verified"], 0)
        self.assertTrue(any("не на месте" in t for t in self.dispatcher_texts()))
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)
        self.assertEqual(len(S.alerts("checkpoint_far")), 1)

    async def test_scan_location_after_restart(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpgate")
        S.execute("DELETE FROM fsm_state")             # шаг потерян (например, сбой хранилища)
        await self.location(S.LAT, S.LON)
        self.assertEqual(S.row("SELECT verified FROM checkpoint_scans")["verified"], 1)

    async def test_wrong_object_scan(self) -> None:
        other = S.make_object("Магазин")
        S.make_checkpoint(other, "Вход", "cpshop")
        await self.open_shift_via_bot()
        await self.send("/start cp_cpshop")
        self.assertIn("относится к объекту «Магазин»", self.last_text())


class IncidentFlowTests(HandlerTestCase):
    async def test_incident_with_photo_and_dispatcher_buttons(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        self.assertIn("g:inc:theft", self.last_keyboard())
        await self.click("g:inc:theft")
        await self.send(photo=[{"file_id": "incph", "file_unique_id": "i", "width": 5, "height": 5}],
                        caption="Разбито окно <склада>")
        self.assertIn(T.BTN_SKIP, self.last_keyboard())
        await self.send(T.BTN_SKIP)
        inc = S.row("SELECT * FROM incidents")
        self.assertEqual((inc["kind"], inc["media_type"], inc["text"]), ("theft", "photo", "Разбито окно <склада>"))
        self.assertTrue((S.settings.media_dir / inc["media_path"]).exists())
        self.assertIn(f"№{inc['id']}", self.last_text())
        photo = self.calls("SendPhoto", S.DISPATCHER)[-1]
        self.assertIn("Кража", photo.caption)
        self.assertIn("&lt;склада&gt;", photo.caption)          # пользовательский текст экранирован
        datas = [b.callback_data for r in photo.reply_markup.inline_keyboard for b in r]
        self.assertEqual(datas, [f"inc:work:{inc['id']}", f"inc:close:{inc['id']}"])
        self.assertEqual(len(S.alerts("incident")), 1)

        _session.calls.clear()
        await self.click(f"inc:work:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text=photo.caption, caption=True)
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "in_work")
        edit = self.calls("EditMessageCaption")[-1]
        self.assertIn("Взял(а) в работу: Иван Иванов (@u8001)", edit.caption)
        self.assertEqual([b.callback_data for r in edit.reply_markup.inline_keyboard for b in r],
                         [f"inc:close:{inc['id']}"])
        self.assertTrue(any("взял в работу" in c.text for c in self.calls("SendMessage", USER)))

        await self.click(f"inc:close:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text="⚠️ Происшествие", caption=False)
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "closed")
        edit = self.calls("EditMessageText")[-1]
        self.assertIn("Закрыто: Иван Иванов", edit.text)
        self.assertIsNone(edit.reply_markup)

    async def test_incident_buttons_only_in_dispatcher_chat(self) -> None:
        inc = svc.create_incident(self.guard, "other", text="x")
        await self.click(f"inc:work:{inc['id']}", uid=8001, chat_id=-100999, chat_type="supergroup")
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "new")

    async def test_voice_incident_with_location(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:fire")
        await self.send(voice={"file_id": "voice1", "file_unique_id": "v", "duration": 3})
        await self.location(S.LAT, S.LON)
        inc = S.row("SELECT * FROM incidents")
        self.assertEqual((inc["kind"], inc["media_type"], inc["lat"]), ("fire", "voice", S.LAT))
        self.assertTrue(inc["media_path"].endswith(".ogg"))
        self.assertEqual(len(self.calls("SendVoice", S.DISPATCHER)), 1)
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)

    async def test_text_incident(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:intruder")
        await self.send(sticker={"file_id": "st", "file_unique_id": "st", "type": "regular",
                                 "width": 1, "height": 1, "is_animated": False, "is_video": False})
        self.assertIn("Пришлите текст", self.last_text())
        await self.send("Двое у забора")
        await self.send(T.BTN_SKIP)
        inc = S.row("SELECT * FROM incidents")
        self.assertEqual((inc["kind"], inc["text"], inc["media_type"]), ("intruder", "Двое у забора", None))
        self.assertTrue(any("Посторонние" in t for t in self.dispatcher_texts()))


class SosTests(HandlerTestCase):
    async def test_sos_repeat_and_location(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_SOS)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents WHERE kind = 'sos'")["n"], 1)
        texts = self.dispatcher_texts()
        self.assertEqual(len(texts), 1)
        self.assertIn("SOS", texts[0])
        self.assertIn("Иванов Иван", texts[0])
        self.assertIn("+7 700 000 00 00", texts[0])
        self.assertIn("Склад №1", texts[0])
        self.assertIn("SOS отправлен", self.last_text())

        await self.send(T.BTN_SOS)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents WHERE kind = 'sos'")["n"], 1)
        self.assertEqual(len(S.alerts("sos")), 1)
        texts = self.dispatcher_texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("повторно", texts[1])

        await self.location(S.LAT, S.LON)
        inc = S.row("SELECT * FROM incidents WHERE kind = 'sos'")
        self.assertEqual((inc["lat"], inc["lon"]), (S.LAT, S.LON))
        self.assertEqual(len(self.calls("SendLocation", S.DISPATCHER)), 1)

    async def test_sos_interrupts_other_flow(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")
        await self.send(T.BTN_SOS)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents WHERE kind = 'sos'")["n"], 1)
        self.assertEqual(await self.state(), guard.SosFlow.location.state)

    async def test_sos_without_shift(self) -> None:
        await self.send(T.BTN_SOS)
        inc = S.row("SELECT * FROM incidents")
        self.assertEqual((inc["kind"], inc["object_id"], inc["shift_id"]), ("sos", self.obj, None))

    async def test_sos_unregistered(self) -> None:
        await self.send(T.BTN_SOS, uid=OTHER)
        self.assertIn("не зарегистрированы", self.last_text(OTHER))
        self.assertIsNone(S.row("SELECT * FROM incidents"))


# ====================================================================
# Исправления по ревью (по одному классу на дефект)
# ====================================================================

def _photo(file_id: str, size: int | None = None) -> list[dict]:
    item = {"file_id": file_id, "file_unique_id": file_id + "u", "width": 10, "height": 10}
    if size is not None:
        item["file_size"] = size
    return [item]


def _video(file_id: str, size: int | None) -> dict:
    v = {"file_id": file_id, "file_unique_id": file_id + "u", "width": 640, "height": 480, "duration": 60}
    if size is not None:
        v["file_size"] = size
    return v


class ReviewTestCase(HandlerTestCase):
    def setUp(self) -> None:
        super().setUp()
        # Здесь Telegram «отказывает» намеренно: трассировки log.exception не нужны в выводе.
        logging.disable(logging.ERROR)
        self.addCleanup(logging.disable, logging.NOTSET)

    async def incident_until_location(self, kind: str = "theft", text: str = "Разбито окно") -> None:
        await self.send(T.BTN_INCIDENT)
        await self.click(f"g:inc:{kind}")
        await self.send(text)
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)

    def incidents(self) -> list[dict]:
        return S.rows("SELECT * FROM incidents WHERE kind != 'sos' ORDER BY id")

    def guard_texts(self) -> list[str]:
        return [c.text for c in self.calls("SendMessage", USER)]


class LongIncidentTextTests(ReviewTestCase):
    """1. Длинное описание доходит до диспетчера; недоставка — честное предупреждение."""

    async def test_long_text_is_clipped_for_dispatcher(self) -> None:
        await self.open_shift_via_bot()
        long_text = "Подробности " * 340                     # ~4000 символов
        await self.incident_until_location(text=long_text)
        await self.send(T.BTN_SKIP)
        self.assertEqual(self.incidents()[0]["text"], long_text.strip())   # в БД — целиком
        card = self.calls("SendMessage", S.DISPATCHER)[-1]
        self.assertIn("Происшествие №", card.text)
        self.assertTrue(card.text.endswith("…"))
        self.assertLessEqual(visible_len(card.text), 4096)
        self.assertIsNotNone(card.reply_markup)
        self.assertIn("передано диспетчеру", self.last_text())

    async def test_long_caption_keeps_photo_and_buttons_together(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:damage")
        await asyncio.gather(
            self.send(photo=_photo("alb1"), caption="А" * 1000, media_group_id="g1"),
            self.send(photo=_photo("alb2"), caption="Б" * 1000, media_group_id="g1"),
        )
        await self.send(T.BTN_SKIP)
        photo = self.calls("SendPhoto", S.DISPATCHER)[-1]
        self.assertLessEqual(len(photo.caption), T.CAPTION_BUDGET)
        self.assertTrue(photo.caption.rstrip().endswith("следующими сообщениями"))
        self.assertIsNotNone(photo.reply_markup)
        self.assertEqual(self.calls("SendMessage", S.DISPATCHER), [])      # всё в одной подписи

    async def test_incident_not_delivered_warns_guard(self) -> None:
        await self.open_shift_via_bot()
        _session.fail_chats.add(S.DISPATCHER)
        await self.incident_until_location()
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertIn(f"№{inc['id']} сохранено", self.last_text())
        self.assertIn(T.DELIVERY_FAILED, self.last_text())
        self.assertNotIn("передано", self.last_text())

    async def test_sos_not_delivered_warns_guard(self) -> None:
        _session.fail_chats.add(S.DISPATCHER)
        await self.send(T.BTN_SOS)
        self.assertIn(T.DELIVERY_FAILED, self.last_text())
        self.assertNotIn("отправлен диспетчеру", self.last_text())
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents WHERE kind = 'sos'")["n"], 1)
        await self.location(S.LAT, S.LON)
        self.assertIn(T.DELIVERY_FAILED, self.last_text())

    async def test_no_dispatcher_chat_counts_as_not_delivered(self) -> None:
        from unittest import mock
        with mock.patch.object(guard.common, "settings", mock.Mock(dispatcher_chat_id=None)):
            await self.send(T.BTN_SOS)
        self.assertIn(T.DELIVERY_FAILED, self.last_text())


class LongShiftNoteTests(ReviewTestCase):
    """2. Длинная заметка не роняет сдачу смены; длинные поля в итоге обрезаются."""

    async def test_note_over_limit_is_rejected(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        await self.send("Очень длинная заметка. " * 165)          # ~3800 символов
        self.assertIn("слишком длинная", self.last_text())
        self.assertIsNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        self.assertEqual(await self.state(), guard.ShiftEnd.note.state)
        await self.send("Коротко: всё спокойно")
        self.assertIsNotNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        self.assertIn("Итог смены", self.last_text())

    async def test_huge_summary_still_delivered(self) -> None:
        S.execute("UPDATE objects SET name = ? WHERE id = ?", ("Объект " * 60, self.obj))
        for i in range(40):
            S.make_checkpoint(self.obj, f"Точка {i} " + "с очень длинным названием " * 4, f"cpx{i}")
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_MY_SHIFT)                           # 42 точки: перечислены 10 и «и ещё 32»
        self.assertIn("и ещё 32", self.last_text())
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        await self.send("🙂" * T.NOTE_MAX)                       # 1000 эмодзи = 2000 единиц UTF-16
        self.assertIsNotNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        self.assertIn("Итог смены", self.last_text())
        self.assertTrue(any("Смена сдана" in t for t in self.dispatcher_texts()))

    async def test_summary_fallback_when_answer_fails(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        from unittest import mock
        real = T.summary_text

        def broken(sm: dict, title: str = "📋 Моя смена") -> str:  # итог охраннику «не влез»
            return "x" * 5000 if title.startswith("🔴") else real(sm, title)

        with mock.patch.object(T, "summary_text", side_effect=broken):
            await self.send(T.BTN_SKIP)
        self.assertIsNotNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        self.assertEqual(self.last_text(), "🔴 Смена сдана. Спасибо за работу!")
        self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])
        self.assertTrue(any("Смена сдана" in t for t in self.dispatcher_texts()))


class AlbumTests(ReviewTestCase):
    """3. Альбом: подпись и первое фото не теряются, остальные уходят диспетчеру копиями."""

    async def test_album_keeps_caption_and_photos(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")
        await asyncio.gather(
            self.send(photo=_photo("a1"), caption="Взломан замок", media_group_id="m1"),
            self.send(photo=_photo("a2"), media_group_id="m1"),
            self.send(photo=_photo("a3"), media_group_id="m1"),
        )
        prompts = [t for t in self.guard_texts() if "геолокацию места" in t]
        self.assertEqual(len(prompts), 1)                          # без лишних «отправьте геолокацию»
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["text"], inc["media_type"]), ("Взломан замок", "photo"))
        self.assertTrue((S.settings.media_dir / inc["media_path"]).exists())
        self.assertIn("Вложения (2)", self.calls("SendPhoto", S.DISPATCHER)[-1].caption)
        copies = self.calls("CopyMessage", S.DISPATCHER)
        self.assertEqual(len(copies), 2)
        self.assertTrue(all(int(c.from_chat_id) == USER for c in copies))

    async def test_caption_on_second_item_is_kept(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:damage")
        await asyncio.gather(
            self.send(photo=_photo("b1"), media_group_id="m2"),
            self.send(photo=_photo("b2"), caption="Разбита витрина", media_group_id="m2"),
        )
        await self.send(T.BTN_SKIP)
        self.assertEqual(self.incidents()[0]["text"], "Разбита витрина")


class NoStepTests(ReviewTestCase):
    """4. «Пропустить», «Отмена», геолокация и файлы без шага — понятный ответ, а не приветствие."""

    async def test_skip_cancel_location_without_step(self) -> None:
        for action, expected in ((lambda: self.send(T.BTN_SKIP), T.NO_STEP),
                                 (lambda: self.send(T.BTN_CANCEL), T.NOTHING_TO_CANCEL),
                                 (lambda: self.location(S.LAT, S.LON), T.NO_STEP)):
            _session.calls.clear()
            await action()
            self.assertEqual(self.last_text(), expected)
            self.assertEqual(self.last_keyboard(), [T.BTN_START_SHIFT, T.BTN_HELP])
        # фото без шага не отвергается: бот предлагает оформить происшествие (test_field_scenarios)
        await self.send(photo=_photo("p"))
        self.assertIn("Если это происшествие", self.last_text())

    async def test_back_to_menu_is_not_an_error(self) -> None:
        await self.send(T.BTN_MENU)
        self.assertEqual(self.last_text(), "Главное меню.")

    async def test_lost_step_after_incident_content(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        S.execute("DELETE FROM fsm_state")
        await self.send(T.BTN_SKIP)
        self.assertEqual(self.last_text(), T.NO_STEP)

    async def test_flow_survives_restart(self) -> None:
        """Шаги лежат в SQLite: новое хранилище (как после перезапуска) продолжает сценарий."""
        await self.open_shift_via_bot()
        await self.incident_until_location()
        _dp.fsm.storage = SQLiteStorage()
        await self.send(T.BTN_SKIP)
        self.assertEqual(len(self.incidents()), 1)
        self.assertIn("передано диспетчеру", self.last_text())


class ScanDuringFlowTests(ReviewTestCase):
    """5. Отметка точки не стирает молча черновик происшествия или сдачу смены."""

    async def test_scan_saves_incident_with_description(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Дым у котельной", kind="fire")
        await self.send("/start cp_cpgate")
        inc = self.incidents()[0]
        self.assertEqual((inc["kind"], inc["text"], inc["lat"]), ("fire", "Дым у котельной", None))
        self.assertTrue(any(f"№{inc['id']} сохранено без геолокации" in t for t in self.guard_texts()))
        self.assertTrue(any("Пожар" in t for t in self.dispatcher_texts()))
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 1)
        self.assertEqual(await self.state(), guard.ScanFlow.location.state)

    async def test_scan_refused_before_description(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:theft")
        await self.send("/start cp_cpgate")
        self.assertIn("оформляете происшествие", self.last_text())
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 0)
        self.assertEqual(await self.state(), guard.IncidentFlow.content.state)
        await self.send("Двое у забора")                            # сценарий продолжается
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)

    async def test_scan_refused_while_ending_shift(self) -> None:
        sid = await self.open_shift_via_bot()
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.location(S.LAT, S.LON)
        await self.send("/start cp_cpgate")
        self.assertIn("сдаёте смену", self.last_text())
        self.assertEqual(await self.state(), guard.ShiftEnd.note.state)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 0)
        await self.send(T.BTN_SKIP)
        sh = S.row("SELECT * FROM shifts WHERE id = ?", (sid,))
        self.assertEqual((sh["end_lat"], sh["end_lon"]), (S.LAT, S.LON))   # геолокация сдачи не потеряна

    async def test_menu_button_and_sos_save_draft(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Первое")
        await self.send(T.BTN_MY_SHIFT)
        await self.incident_until_location(text="Второе")
        await self.send(T.BTN_SOS)
        self.assertEqual([i["text"] for i in self.incidents()], ["Первое", "Второе"])
        self.assertEqual(await self.state(), guard.SosFlow.location.state)
        # SOS ушёл диспетчеру раньше, чем сохранённый черновик
        texts = self.dispatcher_texts()
        self.assertLess(next(i for i, t in enumerate(texts) if "SOS" in t),
                        next(i for i, t in enumerate(texts) if "Второе" in t))

    async def test_cancel_still_discards(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location()
        await self.send(T.BTN_CANCEL)
        self.assertEqual(self.incidents(), [])
        self.assertEqual(self.last_text(), "Действие отменено.")


class BigVideoTests(ReviewTestCase):
    """6. Видео больше 20 МБ: происшествие без файла, оригинал диспетчеру пересылкой."""

    async def test_video_over_20mb_by_size(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:conflict")
        await self.send(video=_video("vid30", 30 * 1024 * 1024), caption="Драка у входа")
        self.assertEqual(self.calls("GetFile"), [])               # даже не пытались скачать
        self.assertIn("больше 20 МБ", self.last_text())
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)
        msg_id = self.last_msg_id
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["text"], inc["media_path"], inc["media_type"]), ("Драка у входа", None, None))
        card = self.calls("SendMessage", S.DISPATCHER)[-1]
        self.assertIn("Файл не сохранён: файл больше 20 МБ", card.text)
        copy = self.calls("CopyMessage", S.DISPATCHER)
        self.assertEqual(len(copy), 1)
        self.assertEqual((int(copy[0].from_chat_id), copy[0].message_id), (USER, msg_id))
        self.assertIn("передано диспетчеру", self.last_text())

    async def test_getfile_refuses(self) -> None:
        await self.open_shift_via_bot()
        await self.send(T.BTN_INCIDENT)
        await self.click("g:inc:other")
        await self.send(video=_video("big_no_size", None))
        self.assertEqual(len(self.calls("GetFile")), 1)
        self.assertIn("больше 20 МБ", self.last_text())
        self.assertNotIn("ещё раз", self.last_text())
        await self.location(S.LAT, S.LON)
        inc = self.incidents()[0]
        self.assertEqual((inc["media_path"], inc["lat"]), (None, S.LAT))
        self.assertEqual(len(self.calls("CopyMessage", S.DISPATCHER)), 1)


class LateScanLocationTests(ReviewTestCase):
    """8. Геолокация к отметке через 10+ минут не подтверждает её задним числом."""

    async def test_late_location_rejected(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpgate")
        old = svc.as_ts(datetime.now() - timedelta(minutes=svc.PENDING_LOCATION_MIN + 5))
        S.execute("UPDATE checkpoint_scans SET scanned_at = ?", (old,))
        await self.location(S.LAT, S.LON)
        self.assertIn("слишком поздно", self.last_text())
        scan = S.row("SELECT * FROM checkpoint_scans")
        self.assertEqual((scan["verified"], scan["lat"]), (0, None))
        self.assertIsNone(await self.state())
        self.assertEqual(S.alerts("checkpoint_far"), [])


class RetiredGuardTests(ReviewTestCase):
    """9. Отключённый охранник с открытой сменой может только сдать её."""

    async def test_retired_guard_can_only_end_shift_and_sos(self) -> None:
        sid = await self.open_shift_via_bot()
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.send("/start")
        self.assertIn("Вы отключены", self.last_text())
        self.assertEqual(self.last_keyboard(), [T.BTN_END_SHIFT, T.BTN_SOS])
        await self.send(T.BTN_INCIDENT)
        self.assertIn("Вы отключены", self.last_text())
        await self.send("/start cp_cpgate")
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 0)
        # QA-9: он ещё на посту — SOS разрешён, геолокация к нему прикрепляется
        await self.send(T.BTN_SOS)
        self.assertIn("SOS отправлен", self.last_text())
        self.assertTrue(any("SOS" in t for t in self.dispatcher_texts()))
        await self.location(S.LAT, S.LON)
        sos = S.row("SELECT * FROM incidents WHERE kind = 'sos'")
        self.assertEqual((sos["guard_id"], sos["lat"]), (self.guard, S.LAT))
        self.assertIn("Диспетчер получил вашу геолокацию", self.last_text())
        self.assertEqual(self.last_keyboard(), [T.BTN_END_SHIFT, T.BTN_SOS])

        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        await self.send(T.BTN_SKIP)
        self.assertIsNotNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        self.assertIn("Итог смены", self.last_text())
        self.assertTrue(any("Смена сдана" in t for t in self.dispatcher_texts()))
        await self.send("/start")
        self.assertEqual(self.last_text(), T.DISABLED)
        await self.send(T.BTN_SOS)                                 # смены нет — SOS уже нельзя
        self.assertEqual(self.last_text(), T.DISABLED)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents")["n"], 1)


# ====================================================================
# QA-прогон (по одному классу на пункт)
# ====================================================================

def _arabic(n: int) -> str:
    return str(n).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))


class QaDraftTests(ReviewTestCase):
    """QA-1: /start, /start inv_ и старая «✅ Да, сдать смену» не теряют черновик происшествия."""

    async def assert_rescued(self, text: str) -> None:
        inc = self.incidents()[0]
        self.assertEqual((inc["text"], inc["lat"]), (text, None))
        self.assertTrue(any(f"№{inc['id']} сохранено без геолокации" in t for t in self.guard_texts()))
        self.assertTrue(any(text in t for t in self.dispatcher_texts()))

    async def test_plain_start(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Кража кабеля")
        await self.send("/start")
        await self.assert_rescued("Кража кабеля")
        self.assertIsNone(await self.state())
        self.assertIn("Здравствуйте", self.last_text())

    async def test_invite_start(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Открыта калитка")
        await self.send("/start inv_inv777")
        await self.assert_rescued("Открыта калитка")
        self.assertIn("уже зарегистрированы", self.last_text())

    async def test_old_end_shift_button(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Разбита лампа")
        await self.click("g:end:yes")
        await self.assert_rescued("Разбита лампа")
        self.assertEqual(await self.state(), guard.ShiftEnd.location.state)

    async def test_old_category_button_changes_kind(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(kind="theft", text="Дым")
        await self.click("g:inc:fire")
        self.assertEqual(await self.state(), guard.IncidentFlow.location.state)
        self.assertIn("Категория изменена", self.last_text())
        await self.send(T.BTN_SKIP)
        self.assertEqual([(i["kind"], i["text"]) for i in self.incidents()], [("fire", "Дым")])


class QaRoundTests(ReviewTestCase):
    """QA-2: охранник видит обход по правилу watch (только подтверждённые отметки)."""

    async def test_unconfirmed_points_are_separated(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpgate")
        await self.location(S.LAT, S.LON)                           # Ворота — на месте
        self.assertIn("1 из 2</b> подтверждено", self.last_text())
        await self.send("/start cp_cpstore")
        await self.location(S.LAT, S.LON)                           # Склад — в 500 м
        await self.send(T.BTN_MY_SHIFT)
        text = self.last_text()
        self.assertIn("1 из 2</b> подтверждено", text)
        self.assertNotIn("все точки пройдены", text)
        self.assertIn("не подтверждены геолокацией: Склад", text)
        self.assertIn("в обход не засчитываются", text)


class QaRebindTests(ReviewTestCase):
    """QA-3: нельзя перенести Telegram на новый профиль, пока у старого открыта смена."""

    async def test_rebind_refused_then_allowed(self) -> None:
        sid = await self.open_shift_via_bot()
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        new = S.make_guard("Иванов (новый)", invite_code="invnew2", object_id=self.obj)
        await self.send("/start inv_invnew2")
        self.assertIn("Сначала сдайте", self.last_text())
        self.assertEqual(self.last_keyboard(), [T.BTN_END_SHIFT, T.BTN_SOS])
        self.assertIsNone(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (new,))["tg_user_id"])
        await self.send(T.BTN_END_SHIFT)
        await self.click("g:end:yes")
        await self.send(T.BTN_SKIP)
        await self.send(T.BTN_SKIP)
        self.assertIsNotNone(S.row("SELECT ended_at FROM shifts WHERE id = ?", (sid,))["ended_at"])
        await self.send("/start inv_invnew2")
        self.assertIn("Вы зарегистрированы", self.last_text())
        self.assertEqual(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (new,))["tg_user_id"], USER)


class QaPendingLocationTests(ReviewTestCase):
    """QA-4: геолокация без шага — только к последней отметке и к незакрытому SOS."""

    async def test_second_location_does_not_stick_to_old_scan(self) -> None:
        await self.open_shift_via_bot()
        await self.send("/start cp_cpgate")                         # «A7»: без геолокации
        await self.send(T.BTN_MENU)
        await self.send("/start cp_cpstore")                        # «A8»
        await self.location(S.LAT + 500 * S.M, S.LON)               # к A8, на месте
        await self.location(S.LAT + 500 * S.M, S.LON)               # лишняя
        self.assertEqual(self.last_text(), T.already_done("✅ Геолокация к точке «Склад» уже получена."))
        gate = S.row("SELECT * FROM checkpoint_scans WHERE checkpoint_id = ?", (self.cp1,))
        self.assertEqual((gate["lat"], gate["verified"]), (None, 0))
        self.assertEqual(S.alerts("checkpoint_far"), [])

    async def test_location_after_closed_sos(self) -> None:
        await self.send(T.BTN_SOS)
        inc = S.row("SELECT * FROM incidents WHERE kind = 'sos'")
        await self.send(T.BTN_MENU)
        await self.click(f"inc:close:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text="🆘 SOS")
        _session.calls.clear()
        await self.location(S.LAT, S.LON)
        self.assertEqual(self.last_text(), T.NO_STEP)
        self.assertFalse(any("Геолокация SOS" in t for t in self.dispatcher_texts()))
        self.assertIsNone(S.row("SELECT lat FROM incidents WHERE id = ?", (inc["id"],))["lat"])


class QaForgedCallbackTests(ReviewTestCase):
    """QA-5: поддельный callback_data не роняет обработчики; любая кнопка получает ответ."""

    def answered(self) -> list[str | None]:
        return [c.text for c in self.calls("AnswerCallbackQuery")]

    async def test_forged_incident_ids(self) -> None:
        inc = svc.create_incident(self.guard, "other", text="x")
        for data in ("inc:work:²", "inc:close:" + "9" * 20, f"inc:close:{_arabic(inc['id'])}",
                     "inc:close:-1", "inc:close: 1", "inc:drop:1", "inc:work"):
            _session.calls.clear()
            await self.click(data, uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup")
            self.assertEqual(self.answered(), ["Неизвестная кнопка"], data)
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "new")

    async def test_forged_object_ids(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        for data in ("g:obj:²", "g:obj:" + "9" * 30, f"g:obj:{_arabic(self.obj)}"):
            _session.calls.clear()
            await self.click(data)
            self.assertEqual(self.answered(), ["Объект недоступен, выберите другой."], data)
        self.assertEqual(await self.state(), guard.ShiftStart.object.state)

    async def test_unknown_callbacks_are_answered(self) -> None:
        for kwargs in ({}, {"chat_id": S.DISPATCHER, "chat_type": "supergroup"},
                       {"chat_id": -100555, "chat_type": "supergroup"}):
            _session.calls.clear()
            await self.click("что-то:старое", **kwargs)
            self.assertEqual(self.answered(), ["Кнопка устарела."])
        self.assertIs(await self.click("awake:ok:1"), UNHANDLED)      # это роутер watch


class QaDispatcherRoleTests(ReviewTestCase):
    """QA-6: охранник с обычной ролью в группе диспетчеров не может нажать кнопки."""

    async def test_guard_cannot_press_dispatcher_buttons(self) -> None:
        inc = svc.create_incident(self.guard, "theft", text="x")
        await self.click(f"inc:work:{inc['id']}", uid=USER, chat_id=S.DISPATCHER, chat_type="supergroup")
        self.assertEqual(self.calls("AnswerCallbackQuery")[-1].text, T.DISPATCHER_ONLY)
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "new")
        S.execute("UPDATE guards SET role = 'senior' WHERE id = ?", (self.guard,))
        await self.click(f"inc:work:{inc['id']}", uid=USER, chat_id=S.DISPATCHER, chat_type="supergroup")
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "in_work")
        await self.click(f"inc:close:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup")
        self.assertEqual(S.row("SELECT status FROM incidents")["status"], "closed")


class QaDisabledMidFlowTests(ReviewTestCase):
    """QA-7: охранника отключили посреди шага — объяснение, сброс шага, черновик сохранён."""

    async def test_skip_after_disable_saves_draft(self) -> None:
        await self.open_shift_via_bot()
        await self.incident_until_location(text="Посторонний у склада", kind="intruder")
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.send(T.BTN_SKIP)
        inc = self.incidents()[0]
        self.assertEqual((inc["text"], inc["guard_id"]), ("Посторонний у склада", self.guard))
        self.assertTrue(any("Посторонние" in t for t in self.dispatcher_texts()))
        self.assertIn("Вы отключены", self.last_text())                # смена открыта: можно сдать
        self.assertIsNone(await self.state())

    async def test_location_after_disable_keeps_coordinates(self) -> None:
        await self.incident_until_location(text="Пожар", kind="fire")    # без смены
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.location(S.LAT, S.LON)
        self.assertEqual(self.incidents()[0]["lat"], S.LAT)
        self.assertEqual(self.last_text(), T.DISABLED)
        self.assertIsNone(await self.state())

    async def test_other_step_is_reset_with_message(self) -> None:
        await self.send(T.BTN_START_SHIFT)
        await self.click(f"g:obj:{self.obj}")
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.send(photo=_photo("selfie"))
        self.assertEqual(self.last_text(), T.DISABLED)
        self.assertIsNone(await self.state())
        self.assertIsNone(S.row("SELECT * FROM shifts"))

    async def test_unbound_account_mid_flow(self) -> None:
        await self.send(T.BTN_INCIDENT)
        S.execute("UPDATE guards SET tg_user_id = NULL WHERE id = ?", (self.guard,))
        await self.send("текст")
        self.assertIn("не зарегистрированы", self.last_text())
        self.assertIsNone(await self.state())


class QaHistoryTests(ReviewTestCase):
    """QA-8: карточка строится из БД — одновременные «Взять» и «Закрыть» не затирают друг друга."""

    async def test_stale_snapshots_keep_both_lines(self) -> None:
        inc = svc.create_incident(self.guard, "theft", text="x")
        card = f"⚠️ Происшествие №{inc['id']}: Кража"
        await self.click(f"inc:work:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text=card)
        # второй диспетчер нажимает «Закрыть» на старом снимке карточки, без строки первого
        await self.click(f"inc:close:{inc['id']}", uid=8002, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text=card)
        last = self.calls("EditMessageText")[-1]
        self.assertIn("Взял(а) в работу: Иван Иванов (@u8001)", last.text)
        self.assertIn("Закрыто: Иван Иванов (@u8002)", last.text)
        self.assertEqual(last.text.count("Взял(а)"), 1)
        self.assertIsNone(last.reply_markup)
        # повторное нажатие на ещё более старом снимке тоже показывает полную историю
        await self.click(f"inc:work:{inc['id']}", uid=8003, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text=card)
        self.assertEqual(self.calls("AnswerCallbackQuery")[-1].text, "Происшествие уже закрыто.")
        self.assertIn("Закрыто: Иван Иванов (@u8002)", self.calls("EditMessageText")[-1].text)

    async def test_caption_card_gets_history(self) -> None:
        inc = svc.create_incident(self.guard, "damage", text="x")
        await self.click(f"inc:work:{inc['id']}", uid=8001, chat_id=S.DISPATCHER, chat_type="supergroup",
                         text="⚠️ Происшествие", caption=True)
        edit = self.calls("EditMessageCaption")[-1]
        self.assertTrue(edit.caption.endswith(T.incident_status_line(
            "work", "Иван Иванов (@u8001)", svc.incident_history(inc["id"])[0]["created_at"])))


if __name__ == "__main__":
    unittest.main()
