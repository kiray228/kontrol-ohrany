"""Находки ревью bot/watch*.py: отметки без геолокации, временные ошибки Telegram,
деактивированные охранники, длинная сводка удостоверений, доступ к /awake_now,
одна pending-проверка на смену, пауза после старта бота."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import (WatchTestCase, add_check, add_checkpoint, add_guard, add_object,
                              add_scan, add_shift, at, make_cfg)
from tests.watch.test_watcher import GUARD_TG, NightBase, fake_callback, fake_message

import asyncio
from datetime import timedelta
from unittest import mock

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.methods import SendMessage

from bot import watch
from bot import watch_service as svc
from shared.db import execute, fmt
from shared.db import rows as base_rows

_METHOD = SendMessage(chat_id=GUARD_TG, text="x")


def add_raw_scan(shift_id, guard_id, checkpoint_id, scanned_at, *, lat=None, lon=None,
                 distance_m=None, verified=0) -> int:
    return execute("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at,"
                   " lat, lon, distance_m, verified) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (shift_id, guard_id, checkpoint_id, fmt(scanned_at), lat, lon, distance_m, verified))


# ---------- 1, 3: обход считается только по подтверждённым отметкам, неактивные не проверяются ----------

class RoundsVerifiedOnlyTests(WatchTestCase):
    """Обход раз в 120 мин + 15 мин запаса, смена с 21:30."""

    def setUp(self):
        super().setUp()
        self.obj = add_object(round_interval_min=120)
        self.cp = add_checkpoint(self.obj, "Ворота", 1)
        self.guard = add_guard(tg_user_id=GUARD_TG)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 21:30"))

    def missed_ids(self, now: str) -> list[int]:
        return [r["shift_id"] for r in svc.find_missed_rounds(at(now), 15)]

    def test_scans_without_geolocation_do_not_count(self):
        # из дома по фото QR-кода каждые полчаса, без геолокации
        for t in ("2026-12-16 22:00", "2026-12-16 22:30", "2026-12-16 23:00", "2026-12-16 23:30"):
            add_raw_scan(self.shift, self.guard, self.cp, at(t))
        [item] = svc.find_missed_rounds(at("2026-12-16 23:45:01"), 15)
        self.assertIsNone(item["last_scan_at"])
        alert, disp, guard = svc.round_texts(item, at("2026-12-16 23:45:01"))
        self.assertIn("ни одной подтверждённой отметки", alert)
        self.assertIn("отправьте геолокацию", guard)

    def test_far_scan_does_not_count(self):
        add_raw_scan(self.shift, self.guard, self.cp, at("2026-12-16 23:00"),
                     lat=43.3, lon=77.0, distance_m=8000, verified=0)
        self.assertEqual(self.missed_ids("2026-12-16 23:45:01"), [self.shift])

    def test_verified_scan_counts_and_is_ref(self):
        add_raw_scan(self.shift, self.guard, self.cp, at("2026-12-16 23:30"))         # без геолокации
        ok = add_scan(self.shift, self.guard, self.cp, at("2026-12-16 23:00"))          # verified=1
        self.assertEqual(self.missed_ids("2026-12-16 23:45:01"), [])
        self.assertEqual(self.missed_ids("2026-12-17 01:15:00"), [])
        [item] = svc.find_missed_rounds(at("2026-12-17 01:15:01"), 15)
        self.assertEqual((item["last_scan_at"], item["last_scan_id"]), ("2026-12-16 23:00:00", ok))

    def test_inactive_guard_is_not_checked(self):
        execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        self.assertEqual(self.missed_ids("2026-12-17 03:00"), [])


class RoundsNightTests(NightBase):
    async def test_night_of_unverified_scans_raises_alert(self):
        # сценарий ревью: 10 часов отметок без геолокации раз в 2 часа (раньше — ни одной тревоги)
        cp = base_rows("SELECT id FROM checkpoints ORDER BY id")[0]["id"]
        w = self.watcher(awake_enabled=False)
        now = at("2026-12-16 21:30")
        while now <= at("2026-12-17 07:30"):
            if (now - at("2026-12-16 21:30")) % timedelta(hours=2) == timedelta(0):
                add_raw_scan(self.shift, self.guard, cp, now)
            await w.tick(now)
            now += timedelta(minutes=30)
        [alert] = self.alerts("round_missed")   # одна тревога на весь промежуток без подтверждённых отметок
        self.assertEqual(alert["created_at"], "2026-12-17 00:00:00")
        self.assertIsNone(alert["ref_id"])

    async def test_inactive_guard_gets_no_reminder(self):
        execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        await self.watcher().tick(at("2026-12-17 03:00"))
        self.assertEqual(self.alerts("round_missed"), [])
        self.assertEqual(self.bot.sent, [])


# ---------- 2: временные ошибки Telegram не считаются недоставкой ----------

class SendErrorTests(NightBase):
    def fail_next(self, *errors):
        """Следующие отправки охраннику падают с этими ошибками, потом проходят."""
        queue = list(errors)
        original = self.bot.send_message

        async def send_message(**kwargs):
            if kwargs.get("chat_id") == GUARD_TG and queue:
                raise queue.pop(0)
            return await original(**kwargs)

        self.bot.send_message = send_message

    def test_classification(self):
        self.assertTrue(watch.is_undeliverable(
            TelegramForbiddenError(method=_METHOD, message="Forbidden: bot was blocked by the user")))
        self.assertTrue(watch.is_undeliverable(
            TelegramBadRequest(method=_METHOD, message="Bad Request: chat not found")))
        for exc in (TelegramNetworkError(method=_METHOD, message="Request timeout error"),
                    TelegramRetryAfter(method=_METHOD, message="Too Many Requests", retry_after=5),
                    TelegramServerError(method=_METHOD, message="Bad Gateway"),
                    TelegramBadRequest(method=_METHOD, message="Bad Request: message is too long"),
                    asyncio.TimeoutError(), OSError("connection reset")):
            with self.subTest(exc=type(exc).__name__):
                self.assertFalse(watch.is_undeliverable(exc))

    async def test_transient_errors_retry_next_tick_without_alert(self):
        self.fail_next(TelegramNetworkError(method=_METHOD, message="Request timeout error"),
                       TelegramRetryAfter(method=_METHOD, message="Too Many Requests", retry_after=5),
                       TelegramServerError(method=_METHOD, message="Internal Server Error"))
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        for t in ("2026-12-16 23:00", "2026-12-16 23:00:30", "2026-12-16 23:01"):
            await w.tick(at(t))
            self.assertEqual(base_rows("SELECT id FROM awake_checks"), [])
        self.assertEqual(self.alerts("awake_missed"), [])
        self.assertEqual(self.bot.to_dispatcher(), [])

        await w.tick(at("2026-12-16 23:01:30"))   # Telegram ожил: проверка уходит
        [question] = self.questions()
        [chk] = base_rows("SELECT * FROM awake_checks")
        self.assertEqual((chk["status"], chk["sent_at"], chk["tg_message_id"]),
                         ("pending", "2026-12-16 23:01:30", question.message_id))

    async def test_chat_not_found_is_undelivered(self):
        self.fail_next(TelegramBadRequest(method=_METHOD, message="Bad Request: chat not found"))
        w = self.watcher()
        await w.tick(at("2026-12-16 22:00"))
        await w.tick(at("2026-12-16 23:00"))
        [chk] = base_rows("SELECT * FROM awake_checks")
        self.assertEqual(chk["status"], "missed")
        [alert] = self.alerts("awake_missed")
        self.assertIn("не удалось доставить", alert["text"])

    async def test_awake_now_transient_error_says_try_again(self):
        self.fail_next(TelegramNetworkError(method=_METHOD, message="Request timeout error"))
        message = fake_message(GUARD_TG)
        with mock.patch.object(watch, "settings", make_cfg(allow_demo_commands=True)):
            self.assertIsNone(await watch.handle_awake_now(message, self.bot, at("2026-12-17 14:00")))
        self.assertIn("попробуйте ещё раз", message.answer.await_args.args[0])
        self.assertEqual(base_rows("SELECT id FROM awake_checks"), [])
        self.assertEqual(self.alerts("awake_missed"), [])


# ---------- 4: длинная сводка удостоверений делится на части ----------

class LicenseSummarySplitTests(NightBase):
    def setUp(self):
        super().setUp()
        execute("UPDATE shifts SET ended_at = '2026-12-16 22:00:00' WHERE id = ?", (self.shift,))

    async def test_long_license_summary_is_split(self):
        names = [f"Охранник с очень длинной двойной фамилией Номер-{i:03d}" for i in range(80)]
        for i, name in enumerate(names):
            add_guard(name, tg_user_id=10_000 + i, license_until="2026-12-20")
        await self.watcher().tick(at("2026-12-17 09:00"))
        parts = self.bot.to_dispatcher()
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p.text) <= svc.TG_TEXT_LIMIT for p in parts))
        self.assertTrue(parts[0].text.startswith("🪪 <b>Удостоверения охранников</b>"))
        joined = "\n".join(p.text for p in parts)
        self.assertTrue(all(name in joined for name in names))
        self.assertEqual(len(self.alerts("license_expiring")), 80)


# ---------- 5: /awake_now только в демо-режиме или для старшего ----------

class AwakeNowAccessTests(NightBase):
    async def test_regular_guard_refused_when_demo_off(self):
        message = fake_message(GUARD_TG)
        self.assertIsNone(await watch.handle_awake_now(message, self.bot, at("2026-12-17 14:00")))
        self.assertEqual(message.answer.await_args.args[0], "Команда отключена.")
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(base_rows("SELECT id FROM awake_checks"), [])

    async def test_senior_allowed_when_demo_off(self):
        execute("UPDATE guards SET role = 'senior' WHERE id = ?", (self.guard,))
        message = fake_message(GUARD_TG)
        self.assertIsNotNone(await watch.handle_awake_now(message, self.bot, at("2026-12-17 14:00")))
        self.assertEqual(len(self.questions()), 1)

    async def test_regular_guard_allowed_in_demo_mode(self):
        message = fake_message(GUARD_TG)
        with mock.patch.object(watch, "settings", make_cfg(allow_demo_commands=True)):
            self.assertIsNotNone(await watch.handle_awake_now(message, self.bot, at("2026-12-17 14:00")))
        self.assertEqual(len(self.questions()), 1)


# ---------- 6: не больше одной pending-проверки на смену ----------

class OnePendingTests(NightBase):
    def test_create_check_refuses_second_pending(self):
        first = svc.create_check(self.shift, self.guard, at("2026-12-16 23:00"), 5)
        self.assertIsNotNone(first)
        self.assertIsNone(svc.create_check(self.shift, self.guard, at("2026-12-16 23:00:10"), 5))
        execute("UPDATE awake_checks SET status = 'ok' WHERE id = ?", (first,))
        self.assertIsNotNone(svc.create_check(self.shift, self.guard, at("2026-12-16 23:30"), 5))

    async def test_send_check_with_stale_candidate_sends_nothing(self):
        [stale] = svc.awake_candidates()          # кандидат без pending
        add_check(self.shift, self.guard, at("2026-12-16 23:00"))   # тем временем ушла другая проверка
        self.assertIsNone(await watch.send_check(self.bot, stale, at("2026-12-16 23:00:05"), 5))
        self.assertEqual(self.bot.sent, [])
        self.assertEqual(len(base_rows("SELECT id FROM awake_checks")), 1)


# ---------- 7: первые секунды после старта ----------

class StartupGraceTests(NightBase):
    START = at("2026-12-17 03:20")   # бот лежал с 02:59 до 03:20

    def setUp(self):
        super().setUp()
        # проверка ушла в 02:58, срок 03:03 истёк, пока бот лежал
        self.chk = add_check(self.shift, self.guard, at("2026-12-17 02:58"), tg_message_id=1001)

    async def test_expired_checks_wait_for_update_queue(self):
        w = watch.Watcher(self.bot, make_cfg(), started_at=self.START,
                          state=svc.DailyState(base.STATE_DIR / "watch_state.json"))
        await w.tick(self.START)
        await w.tick(self.START + timedelta(seconds=30))
        self.assertEqual(self.check(self.chk)["status"], "pending")
        self.assertEqual(self.alerts("awake_missed"), [])
        await w.tick(self.START + timedelta(seconds=watch.STARTUP_GRACE_SEC))
        self.assertEqual(self.check(self.chk)["status"], "missed")
        self.assertEqual(len(self.alerts("awake_missed")), 1)

    async def test_queued_press_after_restart_is_accepted(self):
        cb = fake_callback(f"awake:{self.chk}", GUARD_TG)
        with mock.patch.object(watch, "_started_at", self.START):
            result = await watch.handle_awake_callback(cb, self.bot, self.START + timedelta(seconds=2))
        self.assertEqual(result, svc.ANSWER_OK)
        self.assertEqual(self.check(self.chk)["status"], "ok")
        self.assertEqual(self.alerts("awake_missed"), [])

    async def test_press_after_grace_is_late(self):
        cb = fake_callback(f"awake:{self.chk}", GUARD_TG)
        with mock.patch.object(watch, "_started_at", self.START):
            result = await watch.handle_awake_callback(
                cb, self.bot, self.START + timedelta(seconds=watch.STARTUP_GRACE_SEC))
        self.assertEqual(result, svc.ANSWER_LATE)
        self.assertEqual(len(self.alerts("awake_missed")), 1)

    async def test_check_expired_after_start_is_late_even_in_grace(self):
        execute("UPDATE awake_checks SET status = 'ok' WHERE id = ?", (self.chk,))
        fresh = add_check(self.shift, self.guard, self.START - timedelta(minutes=5))  # срок = START
        cb = fake_callback(f"awake:{fresh}", GUARD_TG)
        with mock.patch.object(watch, "_started_at", self.START):
            result = await watch.handle_awake_callback(cb, self.bot, self.START + timedelta(seconds=20))
        self.assertEqual(result, svc.ANSWER_LATE)

    async def test_run_background_first_tick_does_not_mark_missed(self):
        clock = iter([self.START, self.START + timedelta(seconds=30)])
        current = {"now": next(clock)}

        async def fake_sleep(seconds):
            try:
                current["now"] = next(clock)
            except StopIteration:
                raise asyncio.CancelledError from None

        with mock.patch.object(watch, "_started_at", None), \
                mock.patch.object(watch, "_now", lambda: current["now"]), \
                mock.patch.object(watch, "_sleep", fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await watch.run_background(self.bot)
            self.assertEqual(watch._started_at, self.START)
        self.assertEqual(self.check(self.chk)["status"], "pending")
        self.assertEqual(self.alerts("awake_missed"), [])
