"""Находки QA-прогона: битый callback awake:, очередь сообщений диспетчеру (dispatch_outbox),
длина напоминания об обходе и прочих текстов (лимит Telegram 4096)."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import DISPATCHER_CHAT_ID, FakeBot, add_checkpoint, add_guard, add_shift, at, make_cfg
from tests.watch.test_watcher import GUARD_TG, NightBase, fake_callback, fake_reports

import sys
from datetime import timedelta
from unittest import mock

from aiogram.exceptions import TelegramBadRequest, TelegramServerError
from aiogram.methods import SendMessage

from bot import watch
from bot import watch_service as svc
from shared.db import execute
from shared.db import rows as base_rows

TG_LIMIT = 4096


class TelegramLikeBot(FakeBot):
    """FakeBot, который ведёт себя как Telegram: длинный текст — «message is too long»,
    чат диспетчеров можно «уронить» (5xx), текст с <bad> — ошибка разметки."""

    def __init__(self):
        super().__init__()
        self.chat_down = False
        self.dispatcher_attempts = 0

    async def send_message(self, chat_id, text, reply_markup=None, **kwargs):
        method = SendMessage(chat_id=chat_id, text="…")
        if len(text) > TG_LIMIT:
            raise TelegramBadRequest(method=method, message="Bad Request: message is too long")
        if chat_id == DISPATCHER_CHAT_ID:
            self.dispatcher_attempts += 1
            if self.chat_down:
                raise TelegramServerError(method=method, message="Internal Server Error")
            if "<bad>" in text:
                raise TelegramBadRequest(method=method, message="Bad Request: can't parse entities")
        return await super().send_message(chat_id, text, reply_markup=reply_markup, **kwargs)


def outbox() -> list[dict]:
    return base_rows("SELECT * FROM dispatch_outbox ORDER BY id")


# ---------- 1: битый callback ----------

class BrokenCallbackTests(NightBase):
    async def test_garbage_ids_answer_outdated_without_exception(self):
        for data in ("awake:" + "9" * 24, "awake:" + "1" * 19, "awake:", "awake:-5", "awake:12a",
                     "awake: 12", "awake:١٢", "awake:1:2"):
            with self.subTest(data=data):
                cb = fake_callback(data, GUARD_TG)
                self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:00")),
                                 svc.ANSWER_NOT_FOUND)
                cb.answer.assert_awaited_once_with("Кнопка устарела.")

    async def test_eighteen_digits_is_just_not_found(self):
        cb = fake_callback("awake:" + "9" * 18, GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:00")),
                         svc.ANSWER_NOT_FOUND)
        cb.answer.assert_awaited_once_with("Проверка не найдена.", show_alert=True)


# ---------- 2: очередь сообщений диспетчеру ----------

class OutboxNightTests(NightBase):
    def setUp(self):
        super().setUp()
        self.bot = TelegramLikeBot()

    async def test_missed_check_delivered_after_chat_recovers(self):
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))           # проверка ушла охраннику
        self.bot.chat_down = True
        await w.tick(at("2026-12-16 23:05:30"))        # истекла, а чат диспетчеров лежит
        self.assertEqual(len(self.alerts("awake_missed")), 1)
        self.assertEqual(self.bot.to_dispatcher(), [])
        [item] = outbox()
        self.assertEqual((item["status"], item["created_at"], item["attempts"]),
                         ("pending", "2026-12-16 23:05:30", 1))
        self.assertIn("Internal Server Error", item["last_error"])

        for t in ("2026-12-16 23:06", "2026-12-16 23:06:30", "2026-12-16 23:07"):
            await w.tick(at(t))
        [item] = outbox()
        self.assertEqual((item["status"], item["attempts"]), ("pending", 4))

        self.bot.chat_down = False
        await w.tick(at("2026-12-16 23:07:30"))
        [disp] = self.bot.to_dispatcher()
        self.assertIn("не ответил на проверку в 23:00", disp.text)
        self.assertTrue(disp.text.endswith("<i>(доставлено с задержкой, событие в 23:05)</i>"))
        [item] = outbox()
        self.assertEqual((item["status"], item["sent_at"], item["attempts"]),
                         ("sent", "2026-12-16 23:07:30", 5))
        for t in ("2026-12-16 23:08", "2026-12-16 23:10"):
            await w.tick(at(t))
        self.assertEqual(len(self.bot.to_dispatcher()), 1)

    async def test_queue_keeps_order_and_new_events_wait_behind_it(self):
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))
        self.bot.chat_down = True
        await w.tick(at("2026-12-16 23:05:30"))        # awake_missed -> очередь
        attempts = self.bot.dispatcher_attempts
        await w.tick(at("2026-12-16 23:45:30"))        # повтор (1 попытка) и round_missed сразу в очередь
        self.assertEqual(self.bot.dispatcher_attempts, attempts + 1)
        self.assertEqual([i["status"] for i in outbox()], ["pending", "pending"])

        self.bot.chat_down = False
        await w.tick(at("2026-12-16 23:50"))
        texts = [m.text for m in self.bot.to_dispatcher()]
        self.assertEqual(len(texts), 2)
        self.assertIn("не ответил на проверку", texts[0])
        self.assertIn("пропустил обход", texts[1])
        self.assertTrue(all("доставлено с задержкой" in t for t in texts))

        await w.tick(at("2026-12-17 00:00"))           # следующая проверка
        await w.tick(at("2026-12-17 00:05:30"))        # снова пропуск — теперь сразу, без пометки
        last = self.bot.to_dispatcher()[-1].text
        self.assertIn("не ответил на проверку в 00:00", last)
        self.assertNotIn("доставлено с задержкой", last)

    async def test_digest_is_queued_too(self):
        execute("UPDATE shifts SET ended_at = '2026-12-16 22:00:00' WHERE id = ?", (self.shift,))
        self.bot.chat_down = True
        with mock.patch.dict(sys.modules, {"reports.build": fake_reports(lambda day: f"Сводка за {day}")}):
            w = self.watcher()
            await w.tick(at("2026-12-17 08:00"))
            self.bot.chat_down = False
            await w.tick(at("2026-12-17 08:00:30"))
        [disp] = self.bot.to_dispatcher()
        self.assertTrue(disp.text.startswith("Сводка за 2026-12-16"))
        self.assertIn("событие в 08:00", disp.text)


class OutboxUnitTests(NightBase):
    def setUp(self):
        super().setUp()
        self.bot = TelegramLikeBot()

    async def test_gives_up_after_a_day(self):
        svc.outbox_add("старое", at("2026-12-16 23:00"), "Internal Server Error")
        svc.outbox_add("свежее", at("2026-12-17 22:00"), "Internal Server Error")
        sent = await watch.flush_outbox(self.bot, at("2026-12-17 23:00:01"))
        self.assertEqual(sent, 1)
        self.assertEqual([(i["text"], i["status"]) for i in outbox()],
                         [("старое", "expired"), ("свежее", "sent")])
        self.assertEqual([m.text.split("\n")[0] for m in self.bot.to_dispatcher()], ["свежее"])

    async def test_rejected_text_is_not_retried_and_does_not_block(self):
        self.assertFalse(await watch.notify_dispatcher(self.bot, "<bad> разметка", at("2026-12-17 01:00")))
        self.assertEqual(outbox()[0]["status"], "failed")
        self.assertTrue(await watch.notify_dispatcher(self.bot, "обычное", at("2026-12-17 01:01")))
        self.assertEqual([m.text for m in self.bot.to_dispatcher()], ["обычное"])

        svc.outbox_add("<bad> ещё одно", at("2026-12-17 02:00"), "Internal Server Error")
        svc.outbox_add("за ним", at("2026-12-17 02:01"), "Internal Server Error")
        self.assertEqual(await watch.flush_outbox(self.bot, at("2026-12-17 02:05")), 1)
        self.assertEqual([i["status"] for i in outbox()], ["failed", "failed", "sent"])
        await watch.flush_outbox(self.bot, at("2026-12-17 02:06"))
        self.assertEqual(len(self.bot.to_dispatcher()), 2)

    async def test_long_text_split_before_queueing(self):
        self.bot.chat_down = True
        text = "\n".join(f"• строка {i}: " + "ж" * 80 for i in range(100))
        await watch.notify_dispatcher(self.bot, text, at("2026-12-17 08:00"))
        parts = outbox()
        self.assertGreater(len(parts), 1)
        self.bot.chat_down = False
        await watch.flush_outbox(self.bot, at("2026-12-17 08:01"))
        self.assertEqual([i["status"] for i in outbox()], ["sent"] * len(parts))
        self.assertTrue(all(len(m.text) <= TG_LIMIT for m in self.bot.to_dispatcher()))

    async def test_no_dispatcher_chat_means_no_queue(self):
        with mock.patch("bot.common.settings", make_cfg(dispatcher_chat_id=None)):
            self.assertFalse(await watch.notify_dispatcher(self.bot, "тревога", at("2026-12-17 01:00")))
            self.assertEqual(await watch.flush_outbox(self.bot, at("2026-12-17 01:01")), 0)
        self.assertEqual(outbox(), [])
        self.assertEqual(self.bot.sent, [])

    def test_delayed_text_mentions_date_for_other_day(self):
        self.assertTrue(svc.delayed_text("x", at("2026-12-16 23:05"), at("2026-12-17 00:10"))
                        .endswith("(доставлено с задержкой, событие в 16.12 23:05)</i>"))


# ---------- 3: длина напоминания об обходе и прочих текстов ----------

class TextLengthTests(NightBase):
    def setUp(self):
        super().setUp()
        self.bot = TelegramLikeBot()

    async def test_reminder_with_40_long_points_fits(self):
        for i in range(3, 41):   # к двум точкам NightBase ещё 38, названия по 120 символов
            add_checkpoint(self.obj, f"Точка {i:02d} " + "ж" * 111, i)
        await self.watcher(awake_enabled=False).tick(at("2026-12-16 23:45:30"))
        [reminder] = self.bot.to(GUARD_TG)
        self.assertLessEqual(len(reminder.text), TG_LIMIT)
        self.assertIn("1. Ворота\n2. Склад №2\n3. Точка 03", reminder.text)
        self.assertIn("10. Точка 10", reminder.text)
        self.assertNotIn("11. ", reminder.text)
        self.assertIn("… и ещё 30", reminder.text)
        self.assertIn("ж…", reminder.text)   # длинное название обрезано

    async def test_huge_names_still_fit_everywhere(self):
        long_guard = add_guard("Я" * 5000, tg_user_id=333, phone="7" * 300, license_until="2026-12-20")
        execute("UPDATE objects SET name = ? WHERE id = ?", ("О" * 5000, self.obj))
        add_shift(long_guard, self.obj, at("2026-12-16 21:30"))
        w = self.watcher()
        for t in ("2026-12-16 22:00", "2026-12-16 23:00", "2026-12-16 23:05:30", "2026-12-16 23:45:30",
                  "2026-12-17 09:00"):
            await w.tick(at(t))
        disp = self.bot.to_dispatcher()
        self.assertTrue(any("не ответил на проверку" in m.text for m in disp))
        self.assertTrue(any("пропустил обход" in m.text for m in disp))
        self.assertTrue(any("Удостоверения охранников" in m.text for m in disp))
        self.assertTrue(all(len(m.text) <= 1000 for m in disp))   # одно событие — короткое сообщение
        self.assertEqual([i for i in outbox() if i["status"] != "sent"], [])
        self.assertGreaterEqual(len(self.bot.to(333)), 2)         # и проверка, и напоминание дошли
