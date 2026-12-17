"""Тесты bot/guard_service.py: привязка, смены, обходы, SOS, происшествия, итог смены."""
from __future__ import annotations

from tests.guard import _setup as S  # noqa: I001  (должен быть первым: подменяет DB_PATH)

import unittest
from datetime import datetime, timedelta

from bot import guard_service as svc

T0 = datetime(2026, 12, 17, 20, 0, 0)


def at(minutes: float = 0, seconds: float = 0) -> datetime:
    return T0 + timedelta(minutes=minutes, seconds=seconds)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        S.reset_db()
        self.obj = S.make_object()
        self.cp1 = S.make_checkpoint(self.obj, "Ворота", "cpgate", S.LAT, S.LON, sort_order=1)
        self.cp2 = S.make_checkpoint(self.obj, "Склад", "cpstore", S.LAT + 200 * S.M, S.LON, sort_order=2)
        self.cp3 = S.make_checkpoint(self.obj, "Парковка", "cppark", S.LAT, S.LON, sort_order=3)
        self.guard = S.make_guard(tg_user_id=111, object_id=self.obj)

    def start(self, minutes: float = 0, lat: float = S.LAT, lon: float = S.LON) -> int:
        return svc.start_shift(self.guard, self.obj, lat=lat, lon=lon, selfie="selfies/a.jpg",
                               now=at(minutes))["shift"]["id"]

    def scan_ok(self, code: str, minutes: float) -> int:
        """Отметка и сразу геолокация у самой точки (подтверждённая отметка)."""
        res = svc.scan_checkpoint(self.guard, code, now=at(minutes))
        cp = S.row("SELECT lat, lon FROM checkpoints WHERE code = ?", (code,))
        conf = svc.confirm_scan_location(res.scan["id"], cp["lat"], cp["lon"], now=at(minutes))
        self.assertTrue(conf["verified"])
        return res.scan["id"]


class RetiredGuardTests(Base):
    def test_retired_guard_with_open_shift(self) -> None:
        """Дефект 9: отключённого охранника с открытой сменой находим, чтобы дать сдать смену."""
        self.assertIsNone(svc.retired_guard_with_shift(111))
        sid = self.start()
        self.assertIsNone(svc.retired_guard_with_shift(111))            # пока активен
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        self.assertIsNone(svc.guard_by_tg(111))
        self.assertEqual(svc.retired_guard_with_shift(111)["id"], self.guard)
        svc.end_shift(sid, now=at(60))
        self.assertIsNone(svc.retired_guard_with_shift(111))


class QaServiceTests(Base):
    def test_rebind_refused_while_old_profile_has_open_shift(self) -> None:
        """QA-3: перенос привязки на новый профиль не бросает старую смену открытой навсегда."""
        sid = self.start()
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        new = S.make_guard(name="Новый профиль", invite_code="newinv", object_id=self.obj)
        res = svc.bind_by_invite("newinv", 111, "ivan")
        self.assertEqual(res.status, "old_shift_open")
        self.assertEqual(res.other["id"], self.guard)
        self.assertEqual(res.other["open_shift_object"], "Склад №1")
        self.assertIsNone(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (new,))["tg_user_id"])
        self.assertEqual(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (self.guard,))["tg_user_id"], 111)
        svc.end_shift(sid, now=at(30))
        self.assertEqual(svc.bind_by_invite("newinv", 111, "ivan").status, "ok")
        self.assertIsNone(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (self.guard,))["tg_user_id"])

    def test_pending_location_only_latest_scan(self) -> None:
        """QA-4а: вторая геолокация не прилипает к старой отметке без координат."""
        self.start()
        a7 = svc.scan_checkpoint(self.guard, "cpgate", now=at(1)).scan["id"]       # без геолокации
        a8 = svc.scan_checkpoint(self.guard, "cppark", now=at(2)).scan["id"]
        self.assertEqual(svc.pending_location_target(self.guard, now=at(3)), ("scan", a8))
        svc.confirm_scan_location(a8, S.LAT, S.LON, now=at(3))
        self.assertIsNone(svc.pending_location_target(self.guard, now=at(4)))
        self.assertIsNone(S.row("SELECT lat FROM checkpoint_scans WHERE id = ?", (a7,))["lat"])

    def test_pending_location_ignores_closed_sos(self) -> None:
        """QA-4б: геолокация не прикрепляется к SOS, который диспетчер уже закрыл."""
        inc, _ = svc.sos(self.guard, now=at(1))
        self.assertEqual(svc.pending_location_target(self.guard, now=at(2)), ("sos", inc["id"]))
        svc.set_incident_status(inc["id"], "close", "Диспетчер", now=at(3))
        self.assertIsNone(svc.pending_location_target(self.guard, now=at(4)))

    def test_status_history_is_atomic(self) -> None:
        """QA-8: история нажатий в БД; повторное нажатие не пишет лишнего."""
        inc = svc.create_incident(self.guard, "theft", text="x", now=at())
        self.assertEqual(svc.set_incident_status(inc["id"], "work", "Аня", now=at(1), by_tg_user_id=1)[1], "ok")
        self.assertEqual(svc.set_incident_status(inc["id"], "work", "Боря", now=at(2))[1], "same")
        self.assertEqual(svc.set_incident_status(inc["id"], "close", "Боря", now=at(3))[1], "ok")
        self.assertEqual(svc.set_incident_status(inc["id"], "close", "Аня", now=at(4))[1], "same")
        self.assertEqual(svc.set_incident_status(inc["id"], "work", "Аня", now=at(5))[1], "closed")
        hist = svc.incident_history(inc["id"])
        self.assertEqual([(e["action"], e["by_name"]) for e in hist], [("work", "Аня"), ("close", "Боря")])
        self.assertEqual(hist[0]["created_at"], "2026-12-17 20:01:00")
        self.assertIsNone(svc.set_incident_status(10**9, "work", "x")[0])

    def test_former_guard(self) -> None:
        self.assertIsNone(svc.former_guard_by_tg(111))
        S.execute("UPDATE guards SET active = 0 WHERE id = ?", (self.guard,))
        self.assertEqual(svc.former_guard_by_tg(111)["id"], self.guard)


class BindTests(unittest.TestCase):
    def setUp(self) -> None:
        S.reset_db()
        self.obj = S.make_object()
        self.g = S.make_guard(invite_code="abc123", object_id=self.obj)

    def test_bind_ok_and_username(self) -> None:
        res = svc.bind_by_invite("abc123", 555, "@petrov")
        self.assertEqual(res.status, "ok")
        self.assertEqual(res.guard["id"], self.g)
        self.assertEqual(res.guard["object_name"], "Склад №1")
        g = S.row("SELECT * FROM guards WHERE id = ?", (self.g,))
        self.assertEqual((g["tg_user_id"], g["tg_username"]), (555, "petrov"))
        self.assertEqual(svc.guard_by_tg(555)["id"], self.g)

    def test_same_account_again_is_already(self) -> None:
        svc.bind_by_invite("abc123", 555, "petrov")
        res = svc.bind_by_invite("abc123", 555, "new_name")
        self.assertEqual(res.status, "already")
        self.assertEqual(S.row("SELECT tg_username FROM guards WHERE id = ?", (self.g,))["tg_username"],
                         "new_name")

    def test_code_bound_to_other_account_is_refused(self) -> None:
        svc.bind_by_invite("abc123", 555, None)
        res = svc.bind_by_invite("abc123", 999, None)
        self.assertEqual(res.status, "taken")
        self.assertEqual(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (self.g,))["tg_user_id"], 555)
        self.assertIsNone(svc.guard_by_tg(999))

    def test_unknown_or_inactive_code(self) -> None:
        self.assertEqual(svc.bind_by_invite("nope", 1).status, "not_found")
        self.assertEqual(svc.bind_by_invite("", 1).status, "not_found")
        S.make_guard(name="Уволен", invite_code="old1", active=0)
        self.assertEqual(svc.bind_by_invite("old1", 1).status, "not_found")

    def test_tg_already_bound_to_other_active_guard(self) -> None:
        S.make_guard(name="Петров", invite_code="zzz", tg_user_id=777)
        res = svc.bind_by_invite("abc123", 777)
        self.assertEqual(res.status, "tg_taken")
        self.assertEqual(res.other["full_name"], "Петров")
        self.assertIsNone(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (self.g,))["tg_user_id"])

    def test_tg_moves_from_inactive_guard(self) -> None:
        old = S.make_guard(name="Старый", invite_code="zzz", tg_user_id=777, active=0)
        res = svc.bind_by_invite("abc123", 777)
        self.assertEqual(res.status, "ok")
        self.assertIsNone(S.row("SELECT tg_user_id FROM guards WHERE id = ?", (old,))["tg_user_id"])
        self.assertEqual(svc.guard_by_tg(777)["id"], self.g)


class ShiftTests(Base):
    def test_start_near(self) -> None:
        res = svc.start_shift(self.guard, self.obj, lat=S.LAT + 50 * S.M, lon=S.LON,
                              selfie="selfies/x.jpg", now=at())
        self.assertFalse(res["far"])
        self.assertAlmostEqual(res["distance_m"], 50, delta=2)
        sh = S.row("SELECT * FROM shifts WHERE id = ?", (res["shift"]["id"],))
        self.assertEqual(sh["started_at"], "2026-12-17 20:00:00")
        self.assertIsNone(sh["ended_at"])
        self.assertAlmostEqual(sh["start_distance_m"], 50, delta=2)
        self.assertEqual(sh["start_selfie"], "selfies/x.jpg")
        self.assertEqual(len(S.alerts("shift_started")), 1)
        self.assertEqual(S.alerts("far_from_object"), [])
        self.assertEqual(svc.open_shift(self.guard)["id"], sh["id"])

    def test_start_far_raises_alert(self) -> None:
        res = svc.start_shift(self.guard, self.obj, lat=S.LAT + 1000 * S.M, lon=S.LON, now=at())
        self.assertTrue(res["far"])
        far = S.alerts("far_from_object")
        self.assertEqual(len(far), 1)
        self.assertEqual(far[0]["severity"], "warning")
        self.assertEqual(far[0]["shift_id"], res["shift"]["id"])
        self.assertEqual(len(S.alerts("shift_started")), 1)

    def test_radius_boundary_uses_object_radius(self) -> None:
        S.execute("UPDATE objects SET radius_m = 1500 WHERE id = ?", (self.obj,))
        res = svc.start_shift(self.guard, self.obj, lat=S.LAT + 1000 * S.M, lon=S.LON, now=at())
        self.assertFalse(res["far"])

    def test_no_second_open_shift(self) -> None:
        self.start()
        with self.assertRaises(svc.GuardError):
            svc.start_shift(self.guard, self.obj, lat=S.LAT, lon=S.LON, now=at(5))
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM shifts")["n"], 1)

    def test_inactive_object_refused(self) -> None:
        other = S.make_object("Закрыт", active=0)
        with self.assertRaises(svc.GuardError):
            svc.start_shift(self.guard, other, lat=S.LAT, lon=S.LON, now=at())

    def test_object_without_coords(self) -> None:
        nocoord = S.make_object("Без координат", lat=None, lon=None)
        res = svc.start_shift(self.guard, nocoord, lat=S.LAT, lon=S.LON, now=at())
        self.assertIsNone(res["distance_m"])
        self.assertFalse(res["far"])

    def test_end_shift_and_summary(self) -> None:
        sid = self.start()
        svc.scan_checkpoint(self.guard, "cpgate", now=at(10))
        s2 = svc.scan_checkpoint(self.guard, "cpstore", now=at(12)).scan["id"]
        svc.confirm_scan_location(s2, S.LAT, S.LON, now=at(13))   # 200 м от точки -> не на месте
        s1 = S.row("SELECT id FROM checkpoint_scans WHERE checkpoint_id = ?", (self.cp1,))["id"]
        svc.confirm_scan_location(s1, S.LAT, S.LON, now=at(13))   # на месте
        svc.scan_checkpoint(self.guard, "cpgate", now=at(60))
        inc = svc.create_incident(self.guard, "theft", text="Сломан замок", now=at(30))
        S.execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status)"
                  " VALUES (?, ?, ?, ?, 'ok'), (?, ?, ?, ?, 'missed'), (?, ?, ?, ?, 'ok')",
                  (sid, self.guard, "2026-12-17 23:00:00", "2026-12-17 23:05:00") * 3)

        open_sm = svc.shift_summary(sid, now=at(70))
        self.assertTrue(open_sm["is_open"])
        # засчитана только подтверждённая «Ворота»; «Склад» отмечен далеко, «Парковка» не отмечена
        self.assertEqual(open_sm["progress"]["k"], 1)
        self.assertEqual(open_sm["progress"]["n"], 3)
        self.assertEqual([c["name"] for c in open_sm["progress"]["unconfirmed"]], ["Склад"])
        self.assertEqual([c["name"] for c in open_sm["progress"]["left"]], ["Парковка"])

        sm = svc.end_shift(sid, lat=S.LAT, lon=S.LON + 0.001, note="  Всё спокойно ", now=at(8 * 60 + 5))
        self.assertFalse(sm["is_open"])
        self.assertEqual(sm["duration"], timedelta(hours=8, minutes=5))
        self.assertEqual(svc.fmt_duration(sm["duration"]), "8 ч 5 мин")
        self.assertEqual(sm["scans_total"], 3)
        self.assertEqual(sm["scans_unique"], 2)
        self.assertEqual(sm["scans_verified"], 1)
        self.assertEqual(sm["scans_far"], 1)
        self.assertEqual(sm["last_scan"]["checkpoint_name"], "Ворота")
        self.assertEqual([i["id"] for i in sm["incidents"]], [inc["id"]])
        self.assertEqual(sm["awake"], {"ok": 2, "missed": 1, "pending": 0})
        self.assertIsNone(sm["progress"])
        self.assertAlmostEqual(sm["end_distance_m"], 81, delta=3)
        sh = S.row("SELECT * FROM shifts WHERE id = ?", (sid,))
        self.assertEqual(sh["ended_at"], "2026-12-18 04:05:00")
        self.assertEqual(sh["end_note"], "Всё спокойно")
        self.assertEqual(len(S.alerts("shift_ended")), 1)
        self.assertIsNone(svc.open_shift(self.guard))
        with self.assertRaises(svc.GuardError):
            svc.end_shift(sid, now=at(500))
        # после сдачи можно заступить снова
        self.start(minutes=600)
        self.assertIsNotNone(svc.open_shift(self.guard))


class ScanTests(Base):
    def test_scan_requires_shift(self) -> None:
        res = svc.scan_checkpoint(self.guard, "cpgate", now=at())
        self.assertEqual(res.status, "no_shift")
        self.assertFalse(res.ok)
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 0)

    def test_unknown_and_inactive_checkpoint(self) -> None:
        self.start()
        self.assertEqual(svc.scan_checkpoint(self.guard, "nope", now=at(1)).status, "not_found")
        S.execute("UPDATE checkpoints SET active = 0 WHERE id = ?", (self.cp3,))
        self.assertEqual(svc.scan_checkpoint(self.guard, "cppark", now=at(1)).status, "not_found")

    def test_wrong_object(self) -> None:
        self.start()
        other = S.make_object("Магазин")
        S.make_checkpoint(other, "Вход", "cpshop")
        res = svc.scan_checkpoint(self.guard, "cpshop", now=at(1))
        self.assertEqual(res.status, "wrong_object")
        self.assertEqual(res.checkpoint["object_name"], "Магазин")

    def test_scan_then_location_verified(self) -> None:
        sid = self.start()
        res = svc.scan_checkpoint(self.guard, "cpgate", now=at(5))
        self.assertEqual(res.status, "ok")
        self.assertTrue(res.needs_location)
        scan = S.row("SELECT * FROM checkpoint_scans WHERE id = ?", (res.scan["id"],))
        self.assertEqual((scan["verified"], scan["shift_id"], scan["scanned_at"]),
                         (0, sid, "2026-12-17 20:05:00"))
        self.assertIsNone(scan["lat"])
        conf = svc.confirm_scan_location(res.scan["id"], S.LAT + 30 * S.M, S.LON, guard_id=self.guard,
                                         now=at(6))
        self.assertTrue(conf["verified"])
        self.assertFalse(conf["far"])
        scan = S.row("SELECT * FROM checkpoint_scans WHERE id = ?", (res.scan["id"],))
        self.assertEqual(scan["verified"], 1)
        self.assertAlmostEqual(scan["distance_m"], 30, delta=2)
        self.assertEqual(S.alerts("checkpoint_far"), [])

    def test_location_far_from_checkpoint(self) -> None:
        self.start()
        res = svc.scan_checkpoint(self.guard, "cpstore", now=at(5))   # точка в 200 м к северу
        conf = svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, now=at(6))
        self.assertFalse(conf["verified"])
        self.assertTrue(conf["far"])
        self.assertEqual(conf["ref"], "checkpoint")
        far = S.alerts("checkpoint_far")
        self.assertEqual(len(far), 1)
        self.assertEqual(far[0]["ref_id"], res.scan["id"])
        self.assertEqual(S.row("SELECT verified FROM checkpoint_scans WHERE id = ?",
                               (res.scan["id"],))["verified"], 0)

    def test_checkpoint_without_coords_falls_back_to_object(self) -> None:
        self.start()
        S.make_checkpoint(self.obj, "Крыша", "cproof", None, None)
        res = svc.scan_checkpoint(self.guard, "cproof", now=at(5))
        conf = svc.confirm_scan_location(res.scan["id"], S.LAT + 250 * S.M, S.LON, now=at(6))
        self.assertEqual(conf["ref"], "object")
        self.assertTrue(conf["verified"])      # 250 м < radius_m объекта (300)

    def test_no_coords_at_all(self) -> None:
        obj = S.make_object("Пусто", lat=None, lon=None)
        S.make_checkpoint(obj, "Точка", "cpnone", None, None)
        svc.start_shift(self.guard, obj, lat=S.LAT, lon=S.LON, now=at())
        res = svc.scan_checkpoint(self.guard, "cpnone", now=at(1))
        conf = svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, now=at(2))
        self.assertFalse(conf["verified"])
        self.assertFalse(conf["far"])
        self.assertIsNone(conf["distance_m"])

    def test_foreign_scan_rejected(self) -> None:
        self.start()
        res = svc.scan_checkpoint(self.guard, "cpgate", now=at(1))
        with self.assertRaises(svc.GuardError):
            svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, guard_id=self.guard + 100, now=at(2))

    def test_late_location_is_not_verified(self) -> None:
        """Дефект 8: геолокация через 10+ минут после отметки не подтверждает её задним числом."""
        self.start()
        res = svc.scan_checkpoint(self.guard, "cpgate", now=at(5))
        with self.assertRaises(svc.GuardError) as err:
            svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, guard_id=self.guard, now=at(15, 1))
        self.assertIn("слишком поздно", str(err.exception))
        scan = S.row("SELECT * FROM checkpoint_scans WHERE id = ?", (res.scan["id"],))
        self.assertEqual((scan["verified"], scan["lat"], scan["distance_m"]), (0, None, None))
        # ровно через 10 минут ещё можно
        ok = svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, guard_id=self.guard, now=at(15))
        self.assertTrue(ok["verified"])

    def test_location_cannot_be_replaced(self) -> None:
        self.start()
        res = svc.scan_checkpoint(self.guard, "cpstore", now=at(5))
        self.assertTrue(svc.confirm_scan_location(res.scan["id"], S.LAT, S.LON, now=at(6))["far"])
        with self.assertRaises(svc.GuardError):
            svc.confirm_scan_location(res.scan["id"], S.LAT + 200 * S.M, S.LON, now=at(7))
        self.assertEqual(S.row("SELECT verified FROM checkpoint_scans")["verified"], 0)

    def test_duplicate_within_two_minutes(self) -> None:
        self.start()
        first = svc.scan_checkpoint(self.guard, "cpgate", now=at(10))
        dup = svc.scan_checkpoint(self.guard, "cpgate", now=at(11, 59))
        self.assertEqual(dup.status, "duplicate")
        self.assertTrue(dup.ok)
        self.assertEqual(dup.scan["id"], first.scan["id"])
        self.assertTrue(dup.needs_location)
        svc.confirm_scan_location(first.scan["id"], S.LAT, S.LON, now=at(11))
        dup2 = svc.scan_checkpoint(self.guard, "cpgate", now=at(11, 30))
        self.assertFalse(dup2.needs_location)        # геолокация уже есть
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 1)
        later = svc.scan_checkpoint(self.guard, "cpgate", now=at(12, 1))
        self.assertEqual(later.status, "ok")
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM checkpoint_scans")["n"], 2)

    def test_round_progress(self) -> None:
        S.execute("UPDATE objects SET round_interval_min = 60 WHERE id = ?", (self.obj,))
        sid = self.start()
        self.scan_ok("cpgate", 5)
        self.scan_ok("cppark", 50)
        self.scan_ok("cpgate", 52)
        p = svc.round_progress(sid, now=at(55))
        self.assertEqual((p["k"], p["n"], p["interval_min"]), (2, 3, 60))
        self.assertEqual([c["name"] for c in p["left"]], ["Склад"])
        # через 70 минут после первой отметки она выпадает из окна, но повтор в 52 мин остаётся
        p = svc.round_progress(sid, now=at(75))
        self.assertEqual(p["k"], 2)
        p = svc.round_progress(sid, now=at(115))
        self.assertEqual((p["k"], [c["name"] for c in p["left"]]), (0, ["Ворота", "Склад", "Парковка"]))
        self.scan_ok("cpgate", 116)
        self.scan_ok("cpstore", 117)
        self.scan_ok("cppark", 118)
        p = svc.round_progress(sid, now=at(119))
        self.assertEqual((p["k"], p["n"], p["left"], p["unconfirmed"]), (3, 3, [], []))

    def test_round_counts_only_verified(self) -> None:
        """QA-2: обход считается по тому же правилу, что у watch: только verified = 1."""
        sid = self.start()
        svc.scan_checkpoint(self.guard, "cpgate", now=at(5))              # без геолокации
        far = svc.scan_checkpoint(self.guard, "cpstore", now=at(6)).scan["id"]
        svc.confirm_scan_location(far, S.LAT, S.LON, now=at(6))           # в 200 м — не на месте
        self.scan_ok("cppark", 7)
        p = svc.round_progress(sid, now=at(8))
        self.assertEqual((p["k"], p["n"]), (1, 3))
        self.assertEqual([c["name"] for c in p["done"]], ["Парковка"])
        self.assertEqual([c["name"] for c in p["unconfirmed"]], ["Ворота", "Склад"])
        self.assertEqual(p["left"], [])
        # повторная отметка той же точки с геолокацией засчитывает её
        self.scan_ok("cpgate", 9)
        self.assertEqual(svc.round_progress(sid, now=at(10))["k"], 2)

    def test_round_progress_ignores_other_shifts(self) -> None:
        sid = self.start()
        other_guard = S.make_guard(name="Петров", invite_code="p1", tg_user_id=222)
        svc.start_shift(other_guard, self.obj, lat=S.LAT, lon=S.LON, now=at())
        svc.scan_checkpoint(other_guard, "cpgate", now=at(3))
        self.assertEqual(svc.round_progress(sid, now=at(5))["k"], 0)


class IncidentTests(Base):
    def test_create_incident_with_shift(self) -> None:
        sid = self.start()
        inc = svc.create_incident(self.guard, "fire", text=" Дым у склада ", media_path="incidents/a.jpg",
                                  media_type="photo", lat=S.LAT, lon=S.LON, now=at(30))
        self.assertEqual((inc["shift_id"], inc["object_id"], inc["kind"], inc["status"]),
                         (sid, self.obj, "fire", "new"))
        self.assertEqual(inc["text"], "Дым у склада")
        self.assertEqual(inc["guard_tg_user_id"], 111)
        a = S.alerts("incident")
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["ref_id"], inc["id"])
        self.assertIn("Пожар/дым", a[0]["text"])

    def test_bad_kind(self) -> None:
        with self.assertRaises(ValueError):
            svc.create_incident(self.guard, "alien")

    def test_status_transitions(self) -> None:
        inc = svc.create_incident(self.guard, "other", text="x", now=at())
        _, r = svc.set_incident_status(inc["id"], "work", "Диспетчер", now=at(1))
        self.assertEqual(r, "ok")
        self.assertEqual(svc.get_incident(inc["id"])["status"], "in_work")
        self.assertEqual(svc.set_incident_status(inc["id"], "work", "Диспетчер")[1], "same")
        got, r = svc.set_incident_status(inc["id"], "close", "Диспетчер Анна", now=at(5))
        self.assertEqual(r, "ok")
        self.assertEqual((got["status"], got["resolved_at"]), ("closed", "2026-12-17 20:05:00"))
        self.assertIn("Диспетчер Анна", got["resolution"])
        self.assertEqual(svc.set_incident_status(inc["id"], "close", "x")[1], "same")
        self.assertEqual(svc.set_incident_status(inc["id"], "work", "x")[1], "closed")
        self.assertEqual(svc.set_incident_status(99999, "work", "x"), (None, "not_found"))

    def test_close_keeps_existing_resolution(self) -> None:
        inc = svc.create_incident(self.guard, "other", now=at())
        S.execute("UPDATE incidents SET resolution = 'Решено на месте' WHERE id = ?", (inc["id"],))
        got, _ = svc.set_incident_status(inc["id"], "close", "x")
        self.assertEqual(got["resolution"], "Решено на месте")


class SosTests(Base):
    def test_sos_dedup_within_minute(self) -> None:
        sid = self.start()
        inc, created = svc.sos(self.guard, now=at(10))
        self.assertTrue(created)
        self.assertEqual((inc["kind"], inc["shift_id"], inc["object_id"]), ("sos", sid, self.obj))
        self.assertEqual(S.alerts("sos")[0]["severity"], "critical")
        again, created2 = svc.sos(self.guard, now=at(10, 59))
        self.assertFalse(created2)
        self.assertEqual(again["id"], inc["id"])
        self.assertEqual(S.row("SELECT COUNT(*) AS n FROM incidents WHERE kind = 'sos'")["n"], 1)
        self.assertEqual(len(S.alerts("sos")), 1)
        third, created3 = svc.sos(self.guard, now=at(11, 1))
        self.assertTrue(created3)
        self.assertNotEqual(third["id"], inc["id"])
        self.assertEqual(len(S.alerts("sos")), 2)

    def test_sos_after_closed_creates_new(self) -> None:
        """Дефект 7: закрытый диспетчером SOS не глушит новый в течение минуты."""
        self.start()
        inc, _ = svc.sos(self.guard, now=at(10))
        svc.set_incident_status(inc["id"], "close", "Диспетчер", now=at(10, 20))
        again, created = svc.sos(self.guard, now=at(10, 30))
        self.assertTrue(created)
        self.assertNotEqual(again["id"], inc["id"])
        self.assertEqual(len(S.alerts("sos")), 2)
        # незакрытый (в работе) SOS по-прежнему не дублируется
        svc.set_incident_status(again["id"], "work", "Диспетчер", now=at(10, 35))
        third, created3 = svc.sos(self.guard, now=at(10, 40))
        self.assertFalse(created3)
        self.assertEqual(third["id"], again["id"])

    def test_sos_without_shift_uses_main_object(self) -> None:
        inc, created = svc.sos(self.guard, now=at())
        self.assertTrue(created)
        self.assertIsNone(inc["shift_id"])
        self.assertEqual(inc["object_id"], self.obj)

    def test_sos_location(self) -> None:
        inc, _ = svc.sos(self.guard, now=at())
        got = svc.set_incident_location(inc["id"], 43.1, 76.9, guard_id=self.guard)
        self.assertEqual((got["lat"], got["lon"]), (43.1, 76.9))
        with self.assertRaises(svc.GuardError):
            svc.set_incident_location(inc["id"], 1, 1, guard_id=self.guard + 1)

    def test_pending_location_target(self) -> None:
        self.start()
        self.assertIsNone(svc.pending_location_target(self.guard, now=at(1)))
        scan = svc.scan_checkpoint(self.guard, "cpgate", now=at(2)).scan
        self.assertEqual(svc.pending_location_target(self.guard, now=at(3)), ("scan", scan["id"]))
        inc, _ = svc.sos(self.guard, now=at(4))
        self.assertEqual(svc.pending_location_target(self.guard, now=at(5)), ("sos", inc["id"]))
        svc.set_incident_location(inc["id"], S.LAT, S.LON)
        self.assertEqual(svc.pending_location_target(self.guard, now=at(5)), ("scan", scan["id"]))
        self.assertIsNone(svc.pending_location_target(self.guard, now=at(30)))


class FormatTests(unittest.TestCase):
    def test_distance(self) -> None:
        self.assertEqual(svc.fmt_distance(None), "нет данных")
        self.assertEqual(svc.fmt_distance(45.4), "45 м")
        self.assertEqual(svc.fmt_distance(1234), "1,2 км")

    def test_duration(self) -> None:
        self.assertEqual(svc.fmt_duration(timedelta(minutes=5)), "5 мин")
        self.assertEqual(svc.fmt_duration(timedelta(hours=2)), "2 ч")
        self.assertEqual(svc.fmt_duration(timedelta(hours=2, minutes=1, seconds=59)), "2 ч 1 мин")


if __name__ == "__main__":
    unittest.main()
