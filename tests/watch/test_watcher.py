"""Фоновый цикл bot/watch.py с замоканным ботом и подменённым временем, обработчики кнопки и /awake_now."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import (DISPATCHER_CHAT_ID, STATE_DIR, FakeBot, WatchTestCase, add_check,
                              add_checkpoint, add_guard, add_object, add_shift, at, callback_data_of,
                              make_cfg)

import asyncio
import sys
import types
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from bot import watch
from bot import watch_service as svc
from shared import health
from shared.db import execute
from shared.db import rows as base_rows

GUARD_TG = 111


def fake_reports(func) -> types.ModuleType:
    module = types.ModuleType("reports.build")
    module.daily_digest_text = func
    return module


def not_ready(day):
    raise NotImplementedError


class NightBase(WatchTestCase):
    """Объект с двумя точками (обход раз в 120 мин), охранник в Telegram, смена с 21:30."""

    def setUp(self):
        super().setUp()
        # модуль отчётов по умолчанию «не готов», чтобы сводка не мешала подсчёту сообщений
        patcher = mock.patch.dict(sys.modules, {"reports.build": fake_reports(not_ready)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.obj = add_object("Склад «Восток»", round_interval_min=120)
        add_checkpoint(self.obj, "Ворота", 1)
        add_checkpoint(self.obj, "Склад №2", 2)
        self.guard = add_guard("Иванов Иван", tg_user_id=GUARD_TG)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 21:30"))
        self.bot = FakeBot()
        patcher = mock.patch.object(watch, "settings", make_cfg())  # не зависим от значений в .env
        patcher.start()
        self.addCleanup(patcher.stop)

    def watcher(self, **cfg) -> watch.Watcher:
        return watch.Watcher(self.bot, make_cfg(**cfg), state=svc.DailyState(STATE_DIR / "watch_state.json"))

    def questions(self) -> list:
        """Сообщения охраннику с кнопкой «Я на посту» (без напоминаний об обходе)."""
        return [m for m in self.bot.to(GUARD_TG) if m.reply_markup is not None]

    def awake_dispatches(self) -> list:
        return [m for m in self.bot.to_dispatcher() if "проверку" in m.text]


class WatcherNightTests(NightBase):
    async def test_full_night(self):
        w = self.watcher()
        await w.tick(at("2026-12-16 21:45"))   # до окна
        await w.tick(at("2026-12-16 22:00"))   # окно открылось, проверка запланирована на 23:00
        await w.tick(at("2026-12-16 22:59:30"))
        self.assertEqual(self.bot.sent, [])

        await w.tick(at("2026-12-16 23:00"))
        [question] = self.bot.to(GUARD_TG)
        self.assertTrue(question.text.startswith("🔔 Проверка: подтвердите, что вы на посту"))
        button = question.reply_markup.inline_keyboard[0][0]
        self.assertEqual(button.text, "✅ Я на посту")
        check_id = int(callback_data_of(question).split(":")[1])
        chk = self.check(check_id)
        self.assertEqual((chk["status"], chk["sent_at"], chk["deadline_at"], chk["tg_message_id"]),
                         ("pending", "2026-12-16 23:00:00", "2026-12-16 23:05:00", question.message_id))

        await w.tick(at("2026-12-16 23:04"))
        self.assertEqual(len(self.bot.sent), 1)  # пока ждём ответа, новых проверок нет

        await w.tick(at("2026-12-16 23:05:30"))  # дедлайн прошёл
        self.assertEqual(self.check(check_id)["status"], "missed")
        [alert] = self.alerts("awake_missed")
        self.assertEqual((alert["guard_id"], alert["shift_id"], alert["object_id"], alert["ref_id"],
                          alert["severity"], alert["created_at"]),
                         (self.guard, self.shift, self.obj, check_id, "critical", "2026-12-16 23:05:30"))
        [disp] = self.bot.to_dispatcher()
        self.assertIn("🚨 <b>Иванов Иван</b> (Склад «Восток») не ответил на проверку в 23:00", disp.text)
        self.assertIn("📞 +7 701 111 11 11", disp.text)
        [edit] = self.bot.edited
        self.assertEqual((edit.text, edit.chat_id, edit.message_id),
                         ("⌛ Время вышло, диспетчер уведомлён", GUARD_TG, question.message_id))

        await w.tick(at("2026-12-16 23:10"))
        self.assertEqual(len(self.alerts("awake_missed")), 1)  # повторно не поднимается

        # обход: смена с 21:30, норма 120 мин + 15 мин запаса -> тревога после 23:45
        await w.tick(at("2026-12-16 23:45"))
        self.assertEqual(self.alerts("round_missed"), [])
        await w.tick(at("2026-12-16 23:45:30"))
        self.assertEqual(len(self.alerts("round_missed")), 1)
        self.assertIn("пропустил обход", self.bot.to_dispatcher()[-1].text)
        reminder = self.bot.to(GUARD_TG)[-1]
        self.assertTrue(reminder.text.startswith("📍 Пора сделать обход"))
        self.assertIn("1. Ворота\n2. Склад №2", reminder.text)
        await w.tick(at("2026-12-16 23:46"))
        self.assertEqual(len(self.alerts("round_missed")), 1)

        # следующая проверка — через час после прошлой (23:00 -> 00:00), уже после полуночи
        await w.tick(at("2026-12-16 23:59:30"))
        self.assertEqual(len(self.questions()), 1)
        await w.tick(at("2026-12-17 00:00"))
        self.assertEqual(len(self.questions()), 2)
        await w.tick(at("2026-12-17 00:30"))
        self.assertEqual(len(self.alerts("round_missed")), 1)  # после тревоги новых отметок не было
        self.assertEqual(len(self.alerts("awake_missed")), 2)  # вторую проверку тоже пропустил

    async def test_answered_check_then_next_one(self):
        w = self.watcher()
        await w.tick(at("2026-12-16 23:00"))
        question = self.bot.to(GUARD_TG)[0]
        cb = fake_callback(callback_data_of(question), GUARD_TG, question.message_id)
        result = await watch.handle_awake_callback(cb, self.bot, at("2026-12-16 23:02"))
        self.assertEqual(result, svc.ANSWER_OK)
        await w.tick(at("2026-12-16 23:30"))
        await w.tick(at("2026-12-16 23:59"))
        self.assertEqual(len(self.questions()), 1)
        await w.tick(at("2026-12-17 00:00"))  # 23:00 + 60 мин
        self.assertEqual(len(self.questions()), 2)
        self.assertEqual(self.alerts("awake_missed"), [])

    async def test_no_checks_outside_window_or_when_disabled(self):
        w = self.watcher()
        await w.tick(at("2026-12-17 06:00"))
        await w.tick(at("2026-12-17 12:00"))
        w_off = self.watcher(awake_enabled=False)
        await w_off.tick(at("2026-12-16 23:30"))
        await w_off.tick(at("2026-12-17 03:00"))
        self.assertEqual([m for m in self.bot.sent if m.reply_markup], [])

    async def test_expired_checks_processed_even_when_disabled(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 14:00"))
        await self.watcher(awake_enabled=False).tick(at("2026-12-17 14:06"))
        self.assertEqual(self.check(check_id)["status"], "missed")

    async def test_guard_without_telegram_gets_no_checks(self):
        other = add_guard("Без Телеграма", tg_user_id=None)
        add_shift(other, self.obj, at("2026-12-16 21:00"))
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))
        checks = base_rows("SELECT guard_id FROM awake_checks")
        self.assertEqual([c["guard_id"] for c in checks], [self.guard])

    async def test_blocked_bot_means_missed_immediately(self):
        self.bot.fail_chat_ids.add(GUARD_TG)
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))
        [chk] = base_rows("SELECT * FROM awake_checks")
        self.assertEqual((chk["status"], chk["tg_message_id"]), ("missed", None))
        [alert] = self.alerts("awake_missed")
        self.assertIn("не удалось доставить", alert["text"])
        self.assertIn("заблокировал бота", self.bot.to_dispatcher()[0].text)
        self.assertEqual(self.bot.edited, [])

    async def test_failing_step_does_not_stop_others(self):
        w = self.watcher()
        with mock.patch.object(svc, "awake_candidates", side_effect=RuntimeError("БД недоступна")), \
                self.assertLogs("bot.watch", level="ERROR") as logs:
            await w.tick(at("2026-12-16 23:50"))
        self.assertIn("проверка бодрствования", "\n".join(logs.output))
        self.assertEqual(len(self.alerts("round_missed")), 1)  # следующий шаг всё равно отработал


class DailyTests(NightBase):
    def setUp(self):
        super().setUp()
        # смена закрыта, чтобы тревоги об обходе не смешивались с сообщениями диспетчеру
        execute("UPDATE shifts SET ended_at = '2026-12-16 22:00:00' WHERE id = ?", (self.shift,))

    async def test_licenses_once_a_day(self):
        add_guard("Алексеев", tg_user_id=1, license_until="2026-12-26")
        add_guard("Борисов", tg_user_id=2, license_until="2026-12-01")
        add_guard("Васильев", tg_user_id=3, license_until="2027-06-01")
        w = self.watcher()
        await w.tick(at("2026-12-16 08:59"))
        self.assertEqual(self.alerts("license_expiring"), [])

        await w.tick(at("2026-12-16 09:00"))
        self.assertEqual(len(self.alerts("license_expiring")), 2)
        summaries = [m for m in self.bot.to_dispatcher() if "Удостоверения охранников" in m.text]
        self.assertEqual(len(summaries), 1)
        self.assertIn("Алексеев", summaries[0].text)
        self.assertIn("Борисов", summaries[0].text)
        self.assertNotIn("Васильев", summaries[0].text)

        await w.tick(at("2026-12-16 09:00:30"))
        await self.watcher().tick(at("2026-12-16 10:00"))   # перезапуск бота в тот же день
        await w.tick(at("2026-12-17 09:00"))                # следующий день, неделя не прошла
        self.assertEqual(len(self.alerts("license_expiring")), 2)
        self.assertEqual(len([m for m in self.bot.to_dispatcher() if "Удостоверения" in m.text]), 1)

        await w.tick(at("2026-12-23 09:01"))                # прошла неделя — напоминаем снова
        self.assertEqual(len(self.alerts("license_expiring")), 4)

    async def test_morning_digest(self):
        calls = []

        def digest(day):
            calls.append(day)
            return f"📊 <b>Сводка за {day}</b>"

        with mock.patch.dict(sys.modules, {"reports.build": fake_reports(digest)}):
            w = self.watcher(digest_hour=8)
            await w.tick(at("2026-12-17 07:59"))
            self.assertEqual(calls, [])
            await w.tick(at("2026-12-17 08:00"))
            await w.tick(at("2026-12-17 08:00:30"))
            await self.watcher(digest_hour=8).tick(at("2026-12-17 08:20"))  # перезапуск — не дублируем
            self.assertEqual(calls, ["2026-12-16"])
            self.assertEqual([m.text for m in self.bot.to_dispatcher() if "Сводка" in m.text],
                             ["📊 <b>Сводка за 2026-12-16</b>"])
            await w.tick(at("2026-12-18 08:05"))
            self.assertEqual(calls, ["2026-12-16", "2026-12-17"])

    async def test_long_digest_is_split(self):
        text = "\n".join(f"• строка {i}: " + "ж" * 80 for i in range(100))
        with mock.patch.dict(sys.modules, {"reports.build": fake_reports(lambda day: text)}):
            await self.watcher().tick(at("2026-12-17 08:00"))  # смена закрыта: только сводка
        parts = self.bot.to_dispatcher()
        self.assertGreater(len(parts), 1)
        self.assertEqual("\n".join(p.text for p in parts), text)

    async def test_digest_skipped_when_reports_not_ready(self):
        for module in (fake_reports(not_ready), None):  # NotImplementedError и ImportError
            with self.subTest(module=module), mock.patch.dict(sys.modules, {"reports.build": module}):
                w = self.watcher()
                with self.assertLogs("bot.watch", level="INFO") as logs:
                    await w.tick(at("2026-12-17 08:00"))
                self.assertIn("Утренняя сводка пропущена", "\n".join(logs.output))
                self.assertEqual(self.bot.to_dispatcher(), [])
                self.assertIsNone(svc.DailyState(STATE_DIR / "watch_state.json").get("digest_sent"))

        ready = fake_reports(lambda day: f"Сводка за {day}")
        with mock.patch.dict(sys.modules, {"reports.build": ready}):  # отчёты появились, бот перезапущен
            await self.watcher().tick(at("2026-12-17 08:30"))
        self.assertEqual([m.text for m in self.bot.to_dispatcher()], ["Сводка за 2026-12-16"])


class RunBackgroundTests(NightBase):
    """Сам бесконечный цикл: время и sleep подменены, после списка тиков цикл отменяется."""

    async def run_loop(self, times: list[str]) -> list[float]:
        clock = iter([at(t) for t in times])
        current = {"now": next(clock)}
        sleeps: list[float] = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            try:
                current["now"] = next(clock)
            except StopIteration:
                raise asyncio.CancelledError from None

        with mock.patch.object(watch, "settings", make_cfg(watch_tick_sec=30)), \
                mock.patch.object(watch, "_started_at", None), \
                mock.patch.object(watch, "_now", lambda: current["now"]), \
                mock.patch.object(watch, "_sleep", fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await watch.run_background(self.bot)
        return sleeps

    async def test_loop_ticks_with_fake_time(self):
        sleeps = await self.run_loop(["2026-12-16 22:00", "2026-12-16 23:00", "2026-12-16 23:03",
                                      "2026-12-16 23:06", "2026-12-16 23:50"])
        self.assertEqual(sleeps, [30] * 5)
        self.assertEqual(len([m for m in self.bot.to(GUARD_TG) if m.reply_markup]), 1)
        self.assertEqual(len(self.alerts("awake_missed")), 1)
        self.assertEqual(len(self.alerts("round_missed")), 1)
        self.assertEqual(len(self.bot.to_dispatcher()), 2)

    async def test_loop_writes_heartbeat_even_after_errors(self):
        """Сигнал жизни для /health пишется после каждого прохода, даже неудачного."""
        health.heartbeat_path().unlink(missing_ok=True)
        self.assertFalse(health.bot_alive())
        tick = mock.AsyncMock(side_effect=RuntimeError("сбой"))
        with mock.patch.object(watch.Watcher, "tick", tick), self.assertLogs("bot.watch", level="ERROR"):
            await self.run_loop(["2026-12-16 22:00"])
        self.assertTrue(health.bot_alive())

    async def test_loop_survives_errors(self):
        tick = mock.AsyncMock(side_effect=[RuntimeError("сбой"), None, RuntimeError("ещё сбой"), None])
        with mock.patch.object(watch.Watcher, "tick", tick), self.assertLogs("bot.watch", level="ERROR"):
            sleeps = await self.run_loop(["2026-12-16 22:00", "2026-12-16 22:01", "2026-12-16 22:02",
                                          "2026-12-16 22:03"])
        self.assertEqual(tick.await_count, 4)
        self.assertEqual(len(sleeps), 4)


# ---------- обработчики ----------

def fake_callback(data: str, user_id: int, message_id: int = 1001, chat_id: int | None = None):
    return SimpleNamespace(
        data=data, from_user=SimpleNamespace(id=user_id),
        message=SimpleNamespace(chat=SimpleNamespace(id=chat_id or user_id), message_id=message_id),
        answer=mock.AsyncMock(),
    )


def fake_message(user_id: int | None, text: str = "/awake_now"):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=user_id) if user_id else None,
                           chat=SimpleNamespace(id=user_id), answer=mock.AsyncMock())


class CallbackTests(NightBase):
    def setUp(self):
        super().setUp()
        self.check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"), tg_message_id=1001)
        self.data = f"awake:{self.check_id}"

    async def test_own_answer_in_time(self):
        cb = fake_callback(self.data, GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:14")), svc.ANSWER_OK)
        self.assertEqual(self.check(self.check_id)["status"], "ok")
        self.assertEqual(self.check(self.check_id)["answered_at"], "2026-12-17 03:14:00")
        [edit] = self.bot.edited
        self.assertEqual((edit.text, edit.chat_id, edit.message_id), ("✅ Принято в 03:14", GUARD_TG, 1001))
        cb.answer.assert_awaited_once_with("Спасибо, принято!")

        cb2 = fake_callback(self.data, GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb2, self.bot, at("2026-12-17 03:15")),
                         svc.ANSWER_ALREADY_OK)
        cb2.answer.assert_awaited_once_with("Уже подтверждено.")
        self.assertEqual(self.alerts(), [])

    async def test_strangers_answer_rejected(self):
        cb = fake_callback(self.data, 999, chat_id=GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:14")),
                         svc.ANSWER_NOT_OWNER)
        cb.answer.assert_awaited_once_with("Эта проверка адресована другому охраннику.", show_alert=True)
        self.assertEqual(self.check(self.check_id)["status"], "pending")
        self.assertEqual(self.bot.edited, [])

    async def test_late_answer_raises_alert_once(self):
        cb = fake_callback(self.data, GUARD_TG)
        result = await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:18"))
        self.assertEqual(result, svc.ANSWER_LATE)
        cb.answer.assert_awaited_once_with("Время вышло, диспетчер уже уведомлён.", show_alert=True)
        self.assertEqual(self.check(self.check_id)["status"], "missed")
        self.assertEqual(len(self.alerts("awake_missed")), 1)
        self.assertEqual(len(self.awake_dispatches()), 1)
        self.assertEqual(self.bot.edited[-1].text, "⌛ Время вышло, диспетчер уведомлён")

        await self.watcher().tick(at("2026-12-17 03:18:30"))  # фоновый цикл не дублирует тревогу
        self.assertEqual(len(self.alerts("awake_missed")), 1)
        self.assertEqual(len(self.awake_dispatches()), 1)

    async def test_answer_after_missed(self):
        await self.watcher().tick(at("2026-12-17 03:20"))  # цикл отметил пропуск
        cb = fake_callback(self.data, GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:21")),
                         svc.ANSWER_MISSED)
        cb.answer.assert_awaited_once_with("Время вышло, диспетчер уже уведомлён.", show_alert=True)
        self.assertEqual(len(self.alerts("awake_missed")), 1)
        self.assertEqual(self.check(self.check_id)["status"], "missed")

    async def test_broken_or_unknown_button(self):
        for data in ("awake:abc", "awake:"):
            cb = fake_callback(data, GUARD_TG)
            self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:14")),
                             svc.ANSWER_NOT_FOUND)
            cb.answer.assert_awaited_once()
        self.assertEqual(self.check(self.check_id)["status"], "pending")
        # кнопка удалённой проверки при текущей проверке без ответа засчитывает текущую
        # (подробно — test_field_fixes.OldButtonTests); без текущей — «не найдена»
        cb = fake_callback("awake:987654", GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:14")), svc.ANSWER_OK)
        self.assertEqual(self.check(self.check_id)["status"], "ok")
        cb = fake_callback("awake:987654", GUARD_TG)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:15")),
                         svc.ANSWER_NOT_FOUND)
        cb.answer.assert_awaited_once_with("Проверка не найдена.", show_alert=True)


class AwakeNowTests(NightBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(watch, "settings", make_cfg(allow_demo_commands=True))
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_sends_check_outside_window(self):
        msg = fake_message(GUARD_TG)
        check_id = await watch.handle_awake_now(msg, self.bot, at("2026-12-17 14:00"))
        self.assertIsNotNone(check_id)
        msg.answer.assert_not_awaited()
        [question] = self.bot.to(GUARD_TG)
        self.assertEqual(callback_data_of(question), f"awake:{check_id}")
        self.assertEqual(self.check(check_id)["deadline_at"], "2026-12-17 14:05:00")

        again = fake_message(GUARD_TG)
        self.assertIsNone(await watch.handle_awake_now(again, self.bot, at("2026-12-17 14:01")))
        self.assertIn("уже есть проверка без ответа", again.answer.await_args.args[0])
        self.assertEqual(len(self.bot.to(GUARD_TG)), 1)

    async def test_not_a_guard_or_no_shift(self):
        stranger = fake_message(999)
        self.assertIsNone(await watch.handle_awake_now(stranger, self.bot, at("2026-12-17 14:00")))
        self.assertIn("только охранникам", stranger.answer.await_args.args[0])

        add_guard("Петров Пётр", tg_user_id=222)
        off_duty = fake_message(222)
        self.assertIsNone(await watch.handle_awake_now(off_duty, self.bot, at("2026-12-17 14:00")))
        self.assertIn("нет открытой смены", off_duty.answer.await_args.args[0])
        self.assertEqual(self.bot.sent, [])


if __name__ == "__main__":
    unittest.main()
