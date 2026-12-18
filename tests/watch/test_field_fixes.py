"""Полевые сценарии фонового контроля: старая кнопка «Я на посту», устаревшее нажатие,
повтор напоминаний охраннику при сбоях сети, шаг «незавершённые шаги охранников»."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import add_check, at
from tests.watch.test_watcher import GUARD_TG, NightBase, fake_callback

from datetime import timedelta
from unittest import mock

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, SendMessage

from bot import watch
from bot import watch_service as svc
from shared.db import execute

_METHOD = SendMessage(chat_id=GUARD_TG, text="x")


class OldButtonTests(NightBase):
    """Старая кнопка при текущей проверке без ответа засчитывает текущую, а не даёт ложную тревогу.

    Воспроизведение до исправления: правка старого сообщения не прошла (кнопка осталась),
    пришла новая проверка, охранник нажал старую кнопку → «Уже подтверждено», новая проверка
    через 5 минут — тревога awake_missed диспетчеру, хотя охранник не спал.
    """

    def setUp(self):
        super().setUp()
        self.old = add_check(self.shift, self.guard, at("2026-12-17 01:00"), status="ok", tg_message_id=501)
        execute("UPDATE awake_checks SET answered_at = '2026-12-17 01:01:00' WHERE id = ?", (self.old,))
        self.new = add_check(self.shift, self.guard, at("2026-12-17 02:00"), tg_message_id=502)

    async def test_already_ok_button_answers_current_check(self):
        cb = fake_callback(f"awake:{self.old}", GUARD_TG, message_id=501)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 02:02")), svc.ANSWER_OK)
        self.assertEqual(self.check(self.new)["status"], "ok")
        self.assertEqual(self.check(self.new)["answered_at"], "2026-12-17 02:02:00")
        cb.answer.assert_awaited_once_with("Спасибо, принято!")
        edited = {e.message_id: e.text for e in self.bot.edited}
        self.assertEqual(edited[502], "✅ Принято в 02:02")      # у новой проверки кнопка убрана
        self.assertEqual(edited[501], "✅ Принято в 01:01")      # старое сообщение — как было
        await self.watcher().tick(at("2026-12-17 02:06"))
        self.assertEqual(self.alerts("awake_missed"), [])

    async def test_missed_button_answers_current_check(self):
        from shared.db import execute
        execute("UPDATE awake_checks SET status = 'missed' WHERE id = ?", (self.old,))
        cb = fake_callback(f"awake:{self.old}", GUARD_TG, message_id=501)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 02:03")), svc.ANSWER_OK)
        self.assertEqual(self.check(self.new)["status"], "ok")
        self.assertEqual(self.check(self.old)["status"], "missed")   # прошлый пропуск остаётся пропуском

    async def test_current_check_expired_is_not_answered_by_old_button(self):
        cb = fake_callback(f"awake:{self.old}", GUARD_TG, message_id=501)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 02:06")),
                         svc.ANSWER_ALREADY_OK)
        self.assertEqual(self.check(self.new)["status"], "pending")   # её обработает фоновый цикл

    async def test_stranger_cannot_answer(self):
        cb = fake_callback(f"awake:{self.old}", 999, message_id=501)
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 02:02")),
                         svc.ANSWER_NOT_OWNER)
        self.assertEqual(self.check(self.new)["status"], "pending")


class StaleQueryTests(NightBase):
    """Нажатие, пролежавшее в очереди (бот перезапускался): Telegram отвергает ответ на него.
    Раньше исключение уходило в журнал как ошибка обработчика; теперь ответ проверки записан
    и обработчик доходит до конца."""

    async def test_query_too_old_does_not_break_handler(self):
        chk = add_check(self.shift, self.guard, at("2026-12-17 03:12"), tg_message_id=1001)
        cb = fake_callback(f"awake:{chk}", GUARD_TG)
        cb.answer.side_effect = TelegramBadRequest(
            method=AnswerCallbackQuery(callback_query_id="1"),
            message="Bad Request: query is too old and response timeout expired or query ID is invalid")
        self.assertEqual(await watch.handle_awake_callback(cb, self.bot, at("2026-12-17 03:14")), svc.ANSWER_OK)
        self.assertEqual(self.check(chk)["status"], "ok")
        self.assertEqual(self.bot.edited[-1].text, "✅ Принято в 03:14")


class GuardReminderRetryTests(NightBase):
    """Напоминание «Пора сделать обход», не ушедшее из-за сбоя сети, повторяется на следующих тиках.
    Раньше оно терялось: тревога одна на весь пропуск, второго напоминания не было."""

    def fail_guard(self, *errors):
        queue = list(errors)
        original = self.bot.send_message

        async def send_message(**kwargs):
            if kwargs.get("chat_id") == GUARD_TG and queue:
                raise queue.pop(0)
            return await original(**kwargs)

        self.bot.send_message = send_message

    def reminders(self):
        return [m for m in self.bot.to(GUARD_TG) if m.text.startswith("📍 Пора сделать обход")]

    async def test_reminder_retried_after_network_error(self):
        self.fail_guard(TelegramNetworkError(method=_METHOD, message="Request timeout error"))
        w = self.watcher(awake_enabled=False)
        await w.tick(at("2026-12-16 23:45:30"))          # обход просрочен, напоминание не ушло
        self.assertEqual(len(self.alerts("round_missed")), 1)
        self.assertEqual(self.reminders(), [])
        await w.tick(at("2026-12-16 23:46"))
        self.assertEqual(len(self.reminders()), 1)
        await w.tick(at("2026-12-16 23:46:30"))
        self.assertEqual(len(self.reminders()), 1)        # без дублей
        self.assertEqual(len(self.alerts("round_missed")), 1)

    async def test_blocked_bot_is_not_retried(self):
        self.fail_guard(TelegramForbiddenError(method=_METHOD, message="Forbidden: bot was blocked by the user"))
        w = self.watcher(awake_enabled=False)
        await w.tick(at("2026-12-16 23:45:30"))
        self.assertEqual(w.guard_retry, [])

    async def test_retry_gives_up_after_15_minutes(self):
        err = TelegramNetworkError(method=_METHOD, message="Request timeout error")
        self.fail_guard(*[err] * 100)
        w = self.watcher(awake_enabled=False)
        now = at("2026-12-16 23:45:30")
        await w.tick(now)
        self.assertEqual(len(w.guard_retry), 1)
        await w.tick(now + timedelta(minutes=16))
        self.assertEqual(w.guard_retry, [])


class DraftsStepTests(NightBase):
    """Фоновый цикл на каждом тике смотрит незавершённые шаги охранников (bot/guard_drafts.py)."""

    async def test_tick_runs_drafts_step(self):
        with mock.patch("bot.guard_drafts.process_stale_steps", new=mock.AsyncMock(return_value=0)) as step:
            await self.watcher(awake_enabled=False).tick(at("2026-12-16 22:00"))
        step.assert_awaited_once_with(self.bot, at("2026-12-16 22:00"))

    async def test_drafts_step_error_does_not_stop_other_steps(self):
        with mock.patch("bot.guard_drafts.process_stale_steps", new=mock.AsyncMock(side_effect=RuntimeError)):
            await self.watcher(awake_enabled=False).tick(at("2026-12-16 23:45:30"))
        self.assertEqual(len(self.alerts("round_missed")), 1)
