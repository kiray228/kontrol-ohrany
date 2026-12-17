"""Гонка «проверка ↔ сдача смены»: проверка не создаётся для закрытой смены, а проверка,
которая всё же осталась pending после сдачи, отменяется без тревоги."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import WatchTestCase, add_check, add_guard, add_object, add_shift, at, make_cfg
from tests.watch.test_watcher import GUARD_TG, NightBase, fake_message

from unittest import mock

from bot import guard_service, watch
from bot import watch_service as svc
from shared.db import execute, fmt
from shared.db import rows as base_rows

OTHER_TG = 222


def close_shift(shift_id: int, ended_at) -> None:
    """Закрытие смены «в обход» guard_service.end_shift: pending-проверки не трогаются."""
    execute("UPDATE shifts SET ended_at = ? WHERE id = ?", (fmt(ended_at), shift_id))


class ServiceTests(WatchTestCase):
    def setUp(self):
        super().setUp()
        self.obj = add_object()
        self.guard = add_guard(tg_user_id=GUARD_TG)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 21:30"))

    def test_create_check_refuses_closed_shift(self):
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertIsNone(svc.create_check(self.shift, self.guard, at("2026-12-16 23:00:05"), 5))
        self.assertEqual(base_rows("SELECT id FROM awake_checks"), [])

    def test_create_check_after_other_insert_returns_none_not_old_id(self):
        first = svc.create_check(self.shift, self.guard, at("2026-12-16 22:30"), 5)
        self.assertIsNotNone(first)
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertIsNone(svc.create_check(self.shift, self.guard, at("2026-12-16 23:00:05"), 5))

    def test_expired_skips_check_whose_deadline_is_after_shift_end(self):
        # воспроизведение из ревью: смена сдана в 23:00:00, проверка ушла в 23:00:05
        late = add_check(self.shift, self.guard, at("2026-12-16 23:00:05"))
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertEqual(svc.expired_checks(at("2026-12-16 23:10")), [])
        self.assertEqual(svc.cancel_after_shift_end(), 1)
        self.assertEqual(self.check(late)["status"], "cancelled")
        self.assertEqual(svc.cancel_after_shift_end(), 0)

    def test_check_expired_during_shift_is_still_a_miss(self):
        # дедлайн 22:55 истёк, пока смена ещё шла (бот лежал), смену сдали в 23:00
        real_miss = add_check(self.shift, self.guard, at("2026-12-16 22:50"))
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertEqual(svc.cancel_after_shift_end(), 0)
        self.assertEqual([c["id"] for c in svc.expired_checks(at("2026-12-16 23:01"))], [real_miss])

    def test_deadline_equal_to_shift_end_is_a_miss(self):
        # охранник не ответил до последней секунды смены: это пропуск, а не отмена
        edge = add_check(self.shift, self.guard, at("2026-12-16 22:55"))   # дедлайн 23:00:00
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertEqual(svc.cancel_after_shift_end(), 0)
        self.assertEqual([c["id"] for c in svc.expired_checks(at("2026-12-16 23:01"))], [edge])

    def test_cancel_touches_only_pending_checks_of_closed_shifts(self):
        other_guard = add_guard("Петров Пётр", tg_user_id=OTHER_TG)
        open_shift = add_shift(other_guard, self.obj, at("2026-12-16 21:30"))
        open_pending = add_check(open_shift, other_guard, at("2026-12-16 23:00:05"))
        answered = add_check(self.shift, self.guard, at("2026-12-16 22:58"), status="ok")
        stale = add_check(self.shift, self.guard, at("2026-12-16 22:59"))
        close_shift(self.shift, at("2026-12-16 23:00"))
        self.assertEqual(svc.cancel_after_shift_end(), 1)
        self.assertEqual([self.check(i)["status"] for i in (open_pending, answered, stale)],
                         ["pending", "ok", "cancelled"])


class RaceTests(NightBase):
    """Два охранника, проверки обоим в 23:00. Пока уходит сообщение первому, второй сдаёт смену."""

    def setUp(self):
        super().setUp()
        self.other = add_guard("Петров Пётр", tg_user_id=OTHER_TG, phone="+7 701 222 22 22")
        self.other_shift = add_shift(self.other, self.obj, at("2026-12-16 21:30"))

    def end_during_send(self, chat_id: int, end) -> None:
        """Пока бот отправляет сообщение в chat_id, вызвать end() (сдача смены)."""
        original = self.bot.send_message

        async def send_message(**kwargs):
            if kwargs.get("chat_id") == chat_id:
                end()
            return await original(**kwargs)

        self.bot.send_message = send_message

    async def run_night(self, w):
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))
        await w.tick(at("2026-12-16 23:06"))   # дедлайн 23:05 прошёл
        await w.tick(at("2026-12-16 23:30"))

    async def test_shift_closed_between_candidates_and_send_gets_no_check(self):
        # первым по порядку идёт self.shift; пока ему уходит проверка, второй закрывает смену
        self.end_during_send(GUARD_TG, lambda: close_shift(self.other_shift, at("2026-12-16 23:00")))
        await self.run_night(self.watcher())
        self.assertEqual(self.bot.to(OTHER_TG), [])
        self.assertEqual([c["shift_id"] for c in base_rows("SELECT shift_id FROM awake_checks")],
                         [self.shift])
        self.assertEqual([a["guard_id"] for a in self.alerts("awake_missed")], [self.guard])
        self.assertNotIn("Петров", "\n".join(m.text for m in self.bot.to_dispatcher()))

    async def test_shift_ended_while_own_check_is_sent(self):
        # проверка создана, но охранник сдаёт смену, пока сообщение ещё в пути
        self.end_during_send(GUARD_TG, lambda: guard_service.end_shift(self.shift, now=at("2026-12-16 23:00")))
        await self.run_night(self.watcher())
        [question] = self.questions()
        [chk] = base_rows("SELECT * FROM awake_checks WHERE shift_id = ?", (self.shift,))
        self.assertEqual((chk["status"], chk["tg_message_id"]), ("cancelled", question.message_id))
        self.assertIn((svc.AWAKE_CANCELLED_TEXT, GUARD_TG, question.message_id),
                      [(e.text, e.chat_id, e.message_id) for e in self.bot.edited])
        self.assertNotIn(self.guard, [a["guard_id"] for a in self.alerts("awake_missed")])

    async def test_leftover_pending_after_shift_end_is_cancelled_without_alert(self):
        # проверка, созданная до исправления: смена сдана в 23:00:00, проверка ушла в 23:00:05
        leftover = add_check(self.other_shift, self.other, at("2026-12-16 23:00:05"), tg_message_id=5)
        close_shift(self.other_shift, at("2026-12-16 23:00"))
        w = self.watcher(awake_enabled=False)
        await w.tick(at("2026-12-16 23:06"))
        self.assertEqual(self.check(leftover)["status"], "cancelled")
        self.assertEqual(self.alerts("awake_missed"), [])
        self.assertEqual(self.bot.sent, [])

    async def test_check_missed_before_shift_end_still_alerts(self):
        missed = add_check(self.other_shift, self.other, at("2026-12-16 22:50"))   # дедлайн 22:55
        close_shift(self.other_shift, at("2026-12-16 23:00"))
        await self.watcher(awake_enabled=False).tick(at("2026-12-16 23:01"))
        self.assertEqual(self.check(missed)["status"], "missed")
        [alert] = self.alerts("awake_missed")
        self.assertEqual((alert["guard_id"], alert["ref_id"]), (self.other, missed))

    async def test_cancel_failure_does_not_block_expired(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-16 23:00"))
        with mock.patch.object(svc, "cancel_after_shift_end", side_effect=RuntimeError("БД занята")), \
                self.assertLogs("bot.watch", level="ERROR"):
            await self.watcher(awake_enabled=False).tick(at("2026-12-16 23:06"))
        self.assertEqual(self.check(check_id)["status"], "missed")

    async def test_awake_now_on_stale_candidate(self):
        stale = svc.awake_candidates(guard_id=self.guard)
        close_shift(self.shift, at("2026-12-16 23:00"))
        message = fake_message(GUARD_TG)
        with mock.patch.object(svc, "awake_candidates", side_effect=[stale, []]), \
                mock.patch.object(watch, "settings", make_cfg(allow_demo_commands=True)):
            result = await watch.handle_awake_now(message, self.bot, at("2026-12-16 23:00:05"))
        self.assertIsNone(result)
        self.assertEqual(self.bot.sent, [])
        self.assertIn("нет открытой смены", message.answer.call_args.args[0])
