"""Чистые функции bot/watch_service.py: окно, план проверок, дедлайны, обходы, удостоверения."""
from tests.watch import base  # noqa: F401 — первым: временная БД
from tests.watch.base import (WatchTestCase, add_check, add_checkpoint, add_guard, add_object,
                              add_scan, add_shift, at)

import random
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from bot import watch_service as svc
from shared.db import execute as execute_sql


class FixedRng:
    """uniform(a, b) всегда возвращает точку a + frac*(b - a) и считает вызовы."""

    def __init__(self, frac: float = 0.5) -> None:
        self.frac = frac
        self.calls = 0

    def uniform(self, a, b):
        self.calls += 1
        return a + self.frac * (b - a)


def cand(shift_id=1, started_at="2026-12-16 21:30:00", last_check_at=None, has_pending=0):
    return {"shift_id": shift_id, "started_at": started_at, "last_check_at": last_check_at,
            "has_pending": has_pending, "guard_id": 1, "tg_user_id": 111}


NIGHT = (22, 6)


class WindowTests(unittest.TestCase):
    def test_overnight_window(self):
        inside = ["2026-12-16 22:00", "2026-12-16 23:59", "2026-12-17 00:00", "2026-12-17 03:12",
                  "2026-12-17 05:59"]
        outside = ["2026-12-17 06:00", "2026-12-17 12:00", "2026-12-16 21:59"]
        for t in inside:
            self.assertTrue(svc.in_window(at(t), NIGHT), t)
        for t in outside:
            self.assertFalse(svc.in_window(at(t), NIGHT), t)

    def test_day_window(self):
        self.assertTrue(svc.in_window(at("2026-12-16 09:00"), (9, 18)))
        self.assertTrue(svc.in_window(at("2026-12-16 17:59"), (9, 18)))
        self.assertFalse(svc.in_window(at("2026-12-16 18:00"), (9, 18)))
        self.assertFalse(svc.in_window(at("2026-12-16 08:59"), (9, 18)))

    def test_all_day_window(self):
        for window in ((0, 24), (0, 0), (22, 22)):
            for hour in range(24):
                self.assertTrue(svc.in_window(at(f"2026-12-16 {hour:02d}:30"), window), (window, hour))
            self.assertIsNone(svc.window_start(at("2026-12-16 10:00"), window))

    def test_window_start_across_midnight(self):
        self.assertEqual(svc.window_start(at("2026-12-17 02:30"), NIGHT), at("2026-12-16 22:00"))
        self.assertEqual(svc.window_start(at("2026-12-16 23:10"), NIGHT), at("2026-12-16 22:00"))
        self.assertEqual(svc.window_start(at("2026-12-16 10:00"), (9, 18)), at("2026-12-16 09:00"))

    def test_hm(self):
        now = at("2026-12-17 01:00")
        self.assertEqual(svc.hm(at("2026-12-17 00:40"), now), "00:40")
        self.assertEqual(svc.hm(at("2026-12-16 23:40"), now), "16.12 23:40")


class PlannerTests(unittest.TestCase):
    def test_first_check_counts_from_window_start(self):
        planner = svc.AwakePlanner(FixedRng(0.5))
        c = cand(started_at="2026-12-16 21:30:00")  # смена началась до окна
        self.assertEqual(planner.due([c], at("2026-12-16 22:30"), NIGHT, 60, 120), [])
        self.assertEqual(planner.plan[1].base, at("2026-12-16 22:00"))
        self.assertEqual(planner.plan[1].due, at("2026-12-16 23:30"))  # 22:00 + 90 мин
        self.assertEqual(planner.due([c], at("2026-12-16 23:29:59"), NIGHT, 60, 120), [])
        self.assertEqual(planner.due([c], at("2026-12-16 23:30"), NIGHT, 60, 120), [c])

    def test_shift_started_inside_window(self):
        planner = svc.AwakePlanner(FixedRng(0.5))
        planner.due([cand(started_at="2026-12-16 23:10:00")], at("2026-12-16 23:15"), NIGHT, 60, 120)
        self.assertEqual(planner.plan[1].due, at("2026-12-17 00:40"))

    def test_next_check_counts_from_last_check(self):
        planner = svc.AwakePlanner(FixedRng(0.0))
        c = cand(last_check_at="2026-12-17 01:00:00")
        self.assertEqual(planner.due([c], at("2026-12-17 01:30"), NIGHT, 60, 120), [])
        self.assertEqual(planner.plan[1].due, at("2026-12-17 02:00"))

    def test_last_check_yesterday_uses_new_window(self):
        planner = svc.AwakePlanner(FixedRng(0.0))
        c = cand(started_at="2026-12-15 20:00:00", last_check_at="2026-12-16 05:10:00")
        planner.due([c], at("2026-12-16 22:05"), NIGHT, 60, 120)
        self.assertEqual(planner.plan[1].base, at("2026-12-16 22:00"))

    def test_random_moment_within_interval(self):
        planner = svc.AwakePlanner(random.Random(42))
        cands = [cand(shift_id=i) for i in range(1, 200)]
        planner.due(cands, at("2026-12-16 22:00"), NIGHT, 60, 120)
        delays = {p.due - p.base for p in planner.plan.values()}
        self.assertTrue(all(timedelta(minutes=60) <= d <= timedelta(minutes=120) for d in delays))
        self.assertGreater(len(delays), 50)  # действительно случайно, а не одно значение

    def test_plan_is_stable_between_ticks(self):
        rng = FixedRng(0.3)
        planner = svc.AwakePlanner(rng)
        for minute in range(0, 50, 5):
            planner.due([cand()], at(f"2026-12-16 22:{minute:02d}"), NIGHT, 60, 120)
        self.assertEqual(rng.calls, 1)

    def test_replans_after_new_check(self):
        rng = FixedRng(0.0)
        planner = svc.AwakePlanner(rng)
        self.assertEqual(len(planner.due([cand()], at("2026-12-16 23:00"), NIGHT, 60, 60)), 1)
        # проверка отправлена: pending -> план сброшен, новых проверок нет
        pending = cand(last_check_at="2026-12-16 23:00:00", has_pending=1)
        self.assertEqual(planner.due([pending], at("2026-12-16 23:02"), NIGHT, 60, 60), [])
        self.assertNotIn(1, planner.plan)
        # ответил: следующая через час после прошлой
        answered = cand(last_check_at="2026-12-16 23:00:00")
        self.assertEqual(planner.due([answered], at("2026-12-16 23:03"), NIGHT, 60, 60), [])
        self.assertEqual(planner.plan[1].due, at("2026-12-17 00:00"))

    def test_restart_recomputes_same_base(self):
        c = cand(last_check_at="2026-12-17 01:00:00")
        first, second = svc.AwakePlanner(FixedRng(0.5)), svc.AwakePlanner(FixedRng(0.5))
        first.due([c], at("2026-12-17 01:10"), NIGHT, 60, 120)
        second.due([c], at("2026-12-17 01:40"), NIGHT, 60, 120)  # «после перезапуска»
        self.assertEqual(first.plan[1], second.plan[1])

    def test_closed_shift_dropped_from_plan(self):
        planner = svc.AwakePlanner(FixedRng())
        planner.due([cand(shift_id=1), cand(shift_id=2)], at("2026-12-16 22:10"), NIGHT, 60, 120)
        planner.due([cand(shift_id=2)], at("2026-12-16 22:20"), NIGHT, 60, 120)
        self.assertEqual(set(planner.plan), {2})


class AwakeChecksDbTests(WatchTestCase):
    def setUp(self):
        super().setUp()
        self.obj = add_object("Склад «Восток»")
        self.guard = add_guard("Иванов Иван", tg_user_id=111)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-16 21:30"))

    def test_candidates(self):
        unlinked = add_guard("Без Телеграма", tg_user_id=None)
        add_shift(unlinked, self.obj, at("2026-12-16 21:00"))
        closed = add_guard("Сдал Смену", tg_user_id=222)
        add_shift(closed, self.obj, at("2026-12-16 08:00"), ended_at=at("2026-12-16 20:00"))
        inactive = add_guard("Уволен", tg_user_id=333, active=0)
        add_shift(inactive, self.obj, at("2026-12-16 21:00"))

        cands = svc.awake_candidates()
        self.assertEqual([c["shift_id"] for c in cands], [self.shift])
        self.assertIsNone(cands[0]["last_check_at"])
        self.assertFalse(cands[0]["has_pending"])
        self.assertEqual(cands[0]["object_name"], "Склад «Восток»")

        add_check(self.shift, self.guard, at("2026-12-16 23:00"), status="ok")
        add_check(self.shift, self.guard, at("2026-12-17 00:10"), status="pending")
        c = svc.awake_candidates(guard_id=self.guard)[0]
        self.assertEqual(c["last_check_at"], "2026-12-17 00:10:00")
        self.assertTrue(c["has_pending"])

    def test_create_check_sets_deadline(self):
        check_id = svc.create_check(self.shift, self.guard, at("2026-12-17 03:12:40"), 5)
        svc.set_message_id(check_id, 555)
        chk = self.check(check_id)
        self.assertEqual((chk["sent_at"], chk["deadline_at"], chk["status"], chk["tg_message_id"]),
                         ("2026-12-17 03:12:40", "2026-12-17 03:17:40", "pending", 555))

    def test_deadline_expiry(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:00"), timeout_min=5)
        self.assertEqual(svc.expired_checks(at("2026-12-17 03:05:00")), [])  # ровно дедлайн — ещё можно
        expired = svc.expired_checks(at("2026-12-17 03:05:01"))
        self.assertEqual([c["id"] for c in expired], [check_id])
        self.assertEqual(expired[0]["full_name"], "Иванов Иван")
        self.assertEqual(expired[0]["object_id"], self.obj)
        self.assertTrue(svc.mark_missed(check_id))
        self.assertFalse(svc.mark_missed(check_id))  # второй раз — уже обработана
        self.assertEqual(svc.expired_checks(at("2026-12-17 04:00")), [])
        self.assertEqual(self.check(check_id)["status"], "missed")

    def test_answer_own_in_time(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"))
        result, chk = svc.answer_check(check_id, 111, at("2026-12-17 03:14"))
        self.assertEqual(result, svc.ANSWER_OK)
        stored = self.check(check_id)
        self.assertEqual((stored["status"], stored["answered_at"]), ("ok", "2026-12-17 03:14:00"))
        self.assertEqual(svc.answer_check(check_id, 111, at("2026-12-17 03:15"))[0], svc.ANSWER_ALREADY_OK)

    def test_answer_exactly_at_deadline(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"))
        self.assertEqual(svc.answer_check(check_id, 111, at("2026-12-17 03:17"))[0], svc.ANSWER_OK)

    def test_answer_by_stranger(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"))
        self.assertEqual(svc.answer_check(check_id, 999, at("2026-12-17 03:13"))[0], svc.ANSWER_NOT_OWNER)
        self.assertEqual(self.check(check_id)["status"], "pending")

    def test_answer_late(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"))
        result, chk = svc.answer_check(check_id, 111, at("2026-12-17 03:17:01"))
        self.assertEqual(result, svc.ANSWER_LATE)
        self.assertEqual(chk["id"], check_id)
        self.assertEqual(self.check(check_id)["status"], "pending")  # тревогу поднимет вызывающий

    def test_answer_after_missed_and_unknown(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"), status="missed")
        self.assertEqual(svc.answer_check(check_id, 111, at("2026-12-17 03:20"))[0], svc.ANSWER_MISSED)
        self.assertEqual(svc.answer_check(424242, 111, at("2026-12-17 03:20"))[0], svc.ANSWER_NOT_FOUND)

    def test_missed_texts(self):
        check_id = add_check(self.shift, self.guard, at("2026-12-17 03:12"))
        chk = svc.check_details(check_id)
        alert, disp = svc.awake_missed_texts(chk, at("2026-12-17 03:18"))
        self.assertEqual(alert, "Иванов Иван (Склад «Восток») не ответил на проверку в 03:12")
        self.assertIn("🚨 <b>Иванов Иван</b> (Склад «Восток») не ответил на проверку в 03:12", disp)
        self.assertIn("📞 +7 701 111 11 11", disp)


class RoundTests(WatchTestCase):
    GRACE = 15

    def setUp(self):
        super().setUp()
        self.obj = add_object("Склад «Восток»", round_interval_min=60)
        self.cp1 = add_checkpoint(self.obj, "Ворота", 1)
        self.cp2 = add_checkpoint(self.obj, "Склад №2", 2)
        add_checkpoint(self.obj, "Старая точка", 3, active=0)
        self.guard = add_guard("Иванов Иван", tg_user_id=111)
        self.shift = add_shift(self.guard, self.obj, at("2026-12-17 00:00"))

    def missed(self, t: str) -> list[dict]:
        return svc.find_missed_rounds(at(t), self.GRACE)

    def test_missed_round_detected_once_per_gap(self):
        self.assertEqual(self.missed("2026-12-17 01:15"), [])  # ровно 60+15 мин — ещё не тревога
        items = self.missed("2026-12-17 01:15:01")
        self.assertEqual([i["shift_id"] for i in items], [self.shift])
        item = items[0]
        self.assertIsNone(item["last_scan_at"])
        self.assertEqual(item["last_at"], at("2026-12-17 00:00"))
        self.assertEqual(item["checkpoints"], ["Ворота", "Склад №2"])

        svc.record_round_missed(item, at("2026-12-17 01:15:01"))
        self.assertEqual(self.missed("2026-12-17 01:30"), [])  # повторной тревоги нет
        self.assertEqual(self.missed("2026-12-17 05:00"), [])

        scan = add_scan(self.shift, self.guard, self.cp1, at("2026-12-17 05:10"))
        self.assertEqual(self.missed("2026-12-17 06:25"), [])
        items = self.missed("2026-12-17 06:25:01")  # новый пропуск после новой отметки
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["last_scan_id"], scan)
        svc.record_round_missed(items[0], at("2026-12-17 06:25:01"))
        self.assertEqual(self.missed("2026-12-17 07:00"), [])

        alerts = self.alerts("round_missed")
        self.assertEqual(len(alerts), 2)
        self.assertEqual((alerts[0]["shift_id"], alerts[0]["guard_id"], alerts[0]["object_id"]),
                         (self.shift, self.guard, self.obj))
        self.assertEqual((alerts[0]["ref_id"], alerts[1]["ref_id"]), (None, scan))
        self.assertEqual(alerts[0]["severity"], "warning")

    def test_regular_scans_no_alert(self):
        add_scan(self.shift, self.guard, self.cp1, at("2026-12-17 00:50"))
        add_scan(self.shift, self.guard, self.cp2, at("2026-12-17 01:45"))
        self.assertEqual(self.missed("2026-12-17 02:30"), [])

    def test_scans_of_other_shift_ignored(self):
        other_guard = add_guard("Петров Пётр", tg_user_id=222)
        other_shift = add_shift(other_guard, self.obj, at("2026-12-17 00:30"))
        add_scan(other_shift, other_guard, self.cp1, at("2026-12-17 01:10"))
        self.assertEqual([i["shift_id"] for i in self.missed("2026-12-17 01:20")], [self.shift])

    def test_closed_shift_and_object_without_points(self):
        execute_sql("UPDATE shifts SET ended_at = '2026-12-17 01:00:00' WHERE id = ?", (self.shift,))
        self.assertEqual(self.missed("2026-12-17 03:00"), [])
        empty_obj = add_object("Пустой объект", round_interval_min=60)
        add_shift(add_guard("Сидоров", tg_user_id=333), empty_obj, at("2026-12-17 00:00"))
        self.assertEqual(self.missed("2026-12-17 03:00"), [])

    def test_texts(self):
        item = self.missed("2026-12-17 01:20")[0]
        alert, disp, guard = svc.round_texts(item, at("2026-12-17 01:20"))
        self.assertIn("с начала смены в 00:00 ни одной подтверждённой отметки", alert)
        self.assertIn("⚠️ <b>Иванов Иван</b> (Склад «Восток») пропустил обход", disp)
        self.assertIn("📞 +7 701 111 11 11", disp)
        self.assertTrue(guard.startswith("📍 Пора сделать обход"))
        self.assertIn("1. Ворота\n2. Склад №2", guard)
        self.assertNotIn("Старая точка", guard)


class LicenseTests(WatchTestCase):
    NOW = "2026-12-16 09:00"

    def setUp(self):
        super().setUp()
        self.soon = add_guard("Алексеев", tg_user_id=1, license_until="2026-12-26")
        self.expired = add_guard("Борисов", tg_user_id=2, license_until="2026-12-11")
        add_guard("Васильев", tg_user_id=3, license_until="2027-01-25")       # через 40 дней
        add_guard("Григорьев", tg_user_id=4, license_until=None)
        add_guard("Дмитриев", tg_user_id=5, license_until="2026-12-20", active=0)
        self.today = add_guard("Егоров", tg_user_id=6, license_until="2026-12-16")
        self.edge = add_guard("Жуков", tg_user_id=7, license_until="15.01.2027")  # ровно 30 дней, формат ДД.ММ.ГГГГ

    def test_find_and_repeat_after_week(self):
        now = at(self.NOW)
        items = svc.find_expiring_licenses(now)
        self.assertEqual([i["guard_id"] for i in items], [self.expired, self.today, self.soon, self.edge])
        self.assertEqual([i["days_left"] for i in items], [-5, 0, 10, 30])

        for item in items:
            svc.record_license_alert(item, now)
        self.assertEqual(len(self.alerts("license_expiring")), 4)
        self.assertEqual(svc.find_expiring_licenses(now + timedelta(days=1)), [])
        self.assertEqual(svc.find_expiring_licenses(now + timedelta(days=7)), [])  # ровно неделя — рано
        again = svc.find_expiring_licenses(now + timedelta(days=7, minutes=1))
        self.assertEqual([i["guard_id"] for i in again], [self.expired, self.today, self.soon, self.edge])

    def test_texts(self):
        items = {i["guard_id"]: i for i in svc.find_expiring_licenses(at(self.NOW))}
        self.assertEqual(svc.license_status(items[self.soon]), "истекает 26.12.2026 (через 10 дн.)")
        self.assertEqual(svc.license_status(items[self.expired]), "срок истёк 11.12.2026")
        self.assertEqual(svc.license_status(items[self.today]), "истекает сегодня (16.12.2026)")
        summary = svc.license_summary_text(list(items.values()))
        self.assertTrue(summary.startswith("🪪 <b>Удостоверения охранников</b>"))
        self.assertIn("• <b>Алексеев</b> — истекает 26.12.2026", summary)


class MiscTests(unittest.TestCase):
    def test_split_message(self):
        self.assertEqual(svc.split_message("коротко"), ["коротко"])
        text = "\n".join(f"строка {i:03d} " + "х" * 50 for i in range(200))
        parts = svc.split_message(text, limit=1000)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual("\n".join(parts), text)
        self.assertEqual(svc.split_message("я" * 2500, limit=1000), ["я" * 1000, "я" * 1000, "я" * 500])

    def test_daily_state_persists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "state.json"
            svc.DailyState(path).set("digest_sent", "2026-12-17")
            self.assertEqual(svc.DailyState(path).get("digest_sent"), "2026-12-17")
            path.write_text("{битый json", encoding="utf-8")
            self.assertIsNone(svc.DailyState(path).get("digest_sent"))


if __name__ == "__main__":
    unittest.main()
