"""Тесты модуля отчётов на временной БД с заранее посчитанными итогами.

Запуск из корня проекта:
    .\\.venv\\Scripts\\python.exe -m unittest discover -s tests/reports -v
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402  (выставляет DB_PATH до импорта shared)

from reports import build, common  # noqa: E402
from reports import pdf as pdfmod  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, 0)
D1, D2 = "2026-11-01", "2026-11-02"


def setUpModule():
    fixtures.use_test_db()


def tearDownModule():
    fixtures.cleanup()


class Base(unittest.TestCase):
    ids: dict

    @classmethod
    def setUpClass(cls):
        fixtures.use_test_db()
        cls.ids = fixtures.seed_known()
        cls._now = mock.patch.object(common, "now_dt", return_value=NOW)
        cls._now.start()

    @classmethod
    def tearDownClass(cls):
        cls._now.stop()


class ObjectStatsTest(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.st = build.object_stats(cls.ids["a"], D1, D2)

    def test_shifts_and_coverage(self):
        sh = self.st["shifts"]
        self.assertEqual(sh["count"], 4)              # s0 (частично), s1, s2, s3
        self.assertEqual(sh["started_in_period"], 3)
        self.assertEqual(sh["guards"], 3)
        self.assertEqual(sh["covered_hours"], 31.0)   # 00–02 и 08:00 01.11 – 13:00 02.11
        self.assertEqual(sh["guard_hours"], 31.0)
        self.assertEqual(sh["coverage_pct"], 64.6)    # 31 / 48
        self.assertEqual(self.st["period"]["days"], 2)
        self.assertTrue(self.st["period"]["complete"])

    def test_rounds(self):
        rd = self.st["rounds"]
        self.assertEqual(rd["checkpoints_active"], 5)
        self.assertEqual(rd["required_per_window"], 4)
        self.assertEqual(rd["windows_total"], 15)     # 1 + 6 + 6 + 2
        self.assertEqual(rd["windows_done"], 12)      # 1 + 3 + 6 + 2
        self.assertEqual(rd["pct"], 80.0)
        self.assertEqual(len(rd["missed_windows"]), 3)
        self.assertEqual({w["start"][11:16] for w in rd["missed_windows"]}, {"12:00", "14:00", "18:00"})

    def test_scans(self):
        sc = self.st["scans"]
        self.assertEqual(sc["total"], 58)
        self.assertEqual(sc["checkable"], 58)
        self.assertEqual(sc["no_coords"], 0)
        self.assertEqual(sc["verified"], 51)
        self.assertEqual(sc["verified_pct"], 87.9)

    def test_awake(self):
        aw = self.st["awake"]
        self.assertEqual((aw["ok"], aw["missed"], aw["pending"]), (3, 2, 0))  # просроченная pending = пропуск
        self.assertEqual(aw["cancelled"], 2)   # срок ответа после сдачи смены — не учитываются
        self.assertEqual(aw["ok_pct"], 60.0)

    def test_incidents(self):
        inc = self.st["incidents"]
        self.assertEqual(inc["total"], 3)
        self.assertEqual(inc["open"], 1)
        self.assertEqual(inc["closed"], 2)
        self.assertEqual(inc["by_kind"], {"sos": 1, "theft": 1, "damage": 1})
        self.assertEqual(inc["by_status"], {"in_work": 1, "closed": 2})
        self.assertEqual(inc["items"][0]["kind_label"], "Кража")
        self.assertEqual(inc["items"][1]["status_label"], "В работе")

    def test_far_starts(self):
        far = self.st["far_starts"]
        self.assertEqual(far["count"], 1)
        self.assertEqual(far["no_geo"], 1)
        self.assertEqual(far["items"][0]["distance_m"], 500)

    def test_quality(self):
        # 40×0,8 + 25×max(0, 1 − 2×2/4) + 20×(2/3) + 15×max(0, 2×51/58 − 1)
        # = 32 + 0 + 13,33 + 11,38 = 56,71
        self.assertEqual(self.st["quality"]["score"], 56.7)
        self.assertEqual(self.st["quality"]["level"], "требует внимания")
        self.assertEqual(self.st["quality"]["points"],
                         {"rounds": 32.0, "awake": 0.0, "starts": 13.3, "geo": 11.4})

    def test_by_guard(self):
        bg = {g["guard_id"]: g for g in self.st["by_guard"]}
        g1 = bg[self.ids["g1"]]
        self.assertEqual((g1["shifts"], g1["hours"]), (2, 17.0))
        self.assertEqual((g1["windows_done"], g1["windows_total"], g1["rounds_pct"]), (5, 8, 62.5))
        self.assertEqual((g1["scans"], g1["scans_verified"]), (30, 29))
        self.assertEqual((g1["awake_ok"], g1["awake_missed"]), (0, 1))
        g2 = bg[self.ids["g2"]]
        self.assertEqual((g2["far_starts"], g2["rounds_pct"], g2["verified_pct"]), (1, 100.0, 75.0))
        self.assertEqual(g2["incidents"], 2)
        self.assertEqual(bg[self.ids["g3"]]["hours"], 2.0)

    def test_daily(self):
        d1, d2 = self.st["daily"]
        self.assertEqual((d1["date"], d1["windows_total"], d1["windows_done"], d1["rounds_pct"]),
                         (D1, 9, 6, 66.7))
        self.assertEqual((d2["windows_total"], d2["windows_done"], d2["rounds_pct"]), (6, 6, 100.0))
        self.assertEqual((d1["hours"], d2["hours"]), (18.0, 13.0))
        self.assertEqual((d1["incidents"], d2["incidents"]), (1, 2))
        self.assertEqual((d1["awake_missed"], d2["awake_missed"]), (1, 1))
        self.assertEqual(d1["far_starts"] + d2["far_starts"], 1)

    def test_by_checkpoint(self):
        cps = {c["name"]: c for c in self.st["by_checkpoint"]}
        self.assertIn("Старая точка", cps)           # отключённая, но с отметками
        self.assertFalse(cps["Старая точка"]["active"])
        self.assertEqual(sum(c["scans"] for c in cps.values()), 58)

    def test_concurrent_shifts_not_double_counted(self):
        st = build.object_stats(self.ids["b"], D1, D2)
        self.assertEqual(st["shifts"]["covered_hours"], 14.0)
        self.assertEqual(st["shifts"]["guard_hours"], 22.0)
        self.assertEqual(st["shifts"]["coverage_pct"], 29.2)
        self.assertIsNone(st["rounds"]["pct"])        # нет точек — обходы не контролируются
        self.assertEqual(st["rounds"]["windows_total"], 0)

    def test_empty_object(self):
        st = build.object_stats(self.ids["c"], D1, D2)
        self.assertEqual(st["shifts"]["count"], 0)
        self.assertEqual(st["shifts"]["coverage_pct"], 0.0)
        self.assertIsNone(st["scans"]["verified_pct"])
        # смен не было — индекс не рассчитывается (а не «100 · высокий»)
        self.assertIsNone(st["quality"]["score"])
        self.assertEqual(st["quality"]["level"], "нет данных")
        self.assertIsNone(st["quality"]["points"])
        html = build.build_report_html(self.ids["c"], D1, D2)
        self.assertIn("Индекс не рассчитан — смен не было", html)
        self.assertNotIn("Индекс качества охраны:", html)

    def test_string_id_and_date_objects(self):
        from datetime import date
        st = build.object_stats(str(self.ids["a"]), date(2026, 11, 1), date(2026, 11, 2))
        self.assertEqual(st["rounds"]["pct"], 80.0)
        self.assertEqual(st["object"]["checkpoints_active"], 5)

    def test_errors(self):
        with self.assertRaises(LookupError):
            build.object_stats(9999, D1, D2)
        with self.assertRaises(ValueError):
            build.object_stats(self.ids["a"], D2, D1)
        with self.assertRaises(ValueError):
            build.object_stats(self.ids["a"], "01.11.2026", D2)


class OpenShiftTest(unittest.TestCase):
    """Открытая смена: часы и окна считаются до текущего момента, будущее не учитывается."""

    def setUp(self):
        fixtures.reset()
        self.o = fixtures.obj("Объект с открытой сменой")
        cps = [fixtures.cp(self.o, f"Т{i}") for i in range(3)]   # нужно 3 из 3 (ceil 2,4)
        g = fixtures.guard("Дежурный Денис")
        s = fixtures.shift(g, self.o, "2026-11-02 20:00:00", None)
        for k in range(3):
            fixtures.scan(s, g, cps[k], f"2026-11-02 20:1{k}:00")
        p = mock.patch.object(common, "now_dt", return_value=datetime(2026, 11, 2, 23, 30))
        p.start()
        self.addCleanup(p.stop)

    def test_open_shift(self):
        st = build.object_stats(self.o, D2, D2)
        self.assertEqual(st["shifts"]["covered_hours"], 3.5)
        self.assertEqual(st["shifts"]["open_now"], 1)
        self.assertEqual(st["shifts"]["coverage_pct"], 14.9)   # 3,5 / 23,5
        self.assertEqual(st["rounds"]["required_per_window"], 3)
        self.assertEqual((st["rounds"]["windows_done"], st["rounds"]["windows_total"]), (1, 1))
        self.assertFalse(st["period"]["complete"])


class GuardRatingTest(Base):
    def test_rating(self):
        r = build.guard_rating(D1, D2)
        names = [x["full_name"] for x in r]
        self.assertNotIn("Без смен Борис", names)
        self.assertNotIn("Вне периода Василий", names)
        self.assertEqual(len(r), 5)
        by = {x["guard_id"]: x for x in r}
        g1, g2 = by[self.ids["g1"]], by[self.ids["g2"]]
        # G1: 40×5/8 + 25×max(0, 1 − 2×1/2) + 20×1 + 15×(2×29/30 − 1) = 25 + 0 + 20 + 14
        self.assertEqual(g1["score"], 59.0)
        self.assertEqual(g1["points"], {"rounds": 25.0, "awake": 0.0, "starts": 20.0, "geo": 14.0})
        self.assertEqual((g1["awake_missed"], g1["far_starts"], g1["scans_unverified"]), (1, 0, 1))
        self.assertEqual((g1["shifts"], g1["hours"], g1["rounds_pct"], g1["verified_pct"]), (2, 17.0, 62.5, 96.7))
        self.assertEqual(g1["details"]["windows_total"], 8)
        self.assertEqual(g1["level"], "неудовлетворительно")
        # G2: 40×1 + 25×max(0, 1 − 2×1/1) + 20×0 + 15×(2×18/24 − 1) = 40 + 0 + 0 + 7,5
        self.assertEqual(g2["score"], 47.5)
        self.assertEqual((g2["far_starts"], g2["details"]["starts"], g2["scans_unverified"]), (1, 1, 6))
        self.assertEqual((g2["details"]["awake_ok"], g2["awake_missed"], g2["details"]["awake_ok_pct"]),
                         (3, 1, 75.0))
        self.assertEqual(g2["details"]["incidents"], 2)
        # G3: в периоде только 2 ч смены — оценки нет, а не «100 · отлично»
        g3 = by[self.ids["g3"]]
        self.assertEqual((g3["hours"], g3["score"], g3["level"], g3["points"]),
                         (2.0, None, "мало данных", None))
        # порядок: по убыванию баллов, при равенстве — больше смен/часов выше; без оценки — в конце
        self.assertEqual([x["guard_id"] for x in r],
                         [self.ids["g4"], self.ids["g5"], self.ids["g1"], self.ids["g2"], self.ids["g3"]])
        self.assertEqual(by[self.ids["g4"]]["objects"], ["Офис «Бета»"])
        for x in r:
            self.assertTrue(x["score"] is None or 0 <= x["score"] <= 100)
            for key in ("guard_id", "full_name", "score", "shifts", "rounds_pct", "awake_missed",
                        "far_starts", "scans_unverified"):
                self.assertIn(key, x)

    def test_awake_per_shift(self):
        from reports.stats import quality_score
        base = dict(windows_done=0, windows_total=0, starts=0, far_starts=0, scans=0, scans_verified=0)
        # 1 пропуск за 31 смену почти не снижает оценку, 12 за 30 — почти обнуляют составляющую
        self.assertEqual(quality_score(shifts=31, awake_missed=1, **base)[1]["awake"], 23.4)
        self.assertEqual(quality_score(shifts=30, awake_missed=12, **base)[1]["awake"], 5.0)
        self.assertEqual(quality_score(shifts=10, awake_missed=0, **base)[1]["awake"], 25.0)
        self.assertEqual(quality_score(shifts=4, awake_missed=9, **base)[1]["awake"], 0.0)

    def test_geo_component(self):
        from reports.stats import quality_score, score_level
        base = dict(windows_done=1, windows_total=1, shifts=3, awake_missed=0, starts=1, far_starts=0)
        geo = lambda v: quality_score(scans=100, scans_verified=v, **base)  # noqa: E731
        self.assertEqual([geo(v)[1]["geo"] for v in (100, 90, 75, 50, 30)], [15.0, 12.0, 7.5, 0.0, 0.0])
        # половина отметок не подтверждена — при прочих идеальных не выше 85, не «отлично»
        self.assertEqual(geo(50)[0], 85.0)
        self.assertEqual(score_level(geo(50)[0]), "хорошо")

    def test_empty_period(self):
        self.assertEqual(build.guard_rating("2020-01-01", "2020-01-31"), [])


class ReportHtmlTest(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.html = build.build_report_html(cls.ids["a"], D1, D2)

    def test_self_contained(self):
        h = self.html
        self.assertTrue(h.startswith("<!DOCTYPE html>"))
        self.assertIn('<meta charset="utf-8">', h)
        self.assertNotRegex(h, r"<(script|link|img|iframe)\b")
        self.assertNotRegex(h, r"(src|href)\s*=")
        self.assertNotIn("url(", h)
        self.assertNotIn("@import", h)
        # единственный «адрес» — пространство имён SVG
        self.assertEqual(set(re.findall(r"https?://[^\s\"']+", h)), {"http://www.w3.org/2000/svg"})

    def test_content(self):
        h = self.html
        from shared.config import settings
        self.assertIn(settings.agency_name, h)
        self.assertIn("Склад «Альфа»", h)
        self.assertIn("ООО «Клиент»", h)
        self.assertIn("01.11.2026", h)
        self.assertIn("02.11.2026", h)
        self.assertIn("Обходы выполнены на 80%", h)
        self.assertIn("Зафиксировано 3 происшествия", h)
        self.assertIn("Кража", h)
        self.assertIn("SOS (тревожная кнопка)", h)
        self.assertIn("В работе", h)
        self.assertGreaterEqual(h.count("<svg"), 3)   # обходы, происшествия по дням и по типам
        self.assertIn("size: A4", h)
        self.assertIn("Пропала коробка &lt;A&amp;B&gt;", h)   # пользовательский текст экранирован
        self.assertNotIn("<A&B>", h)

    def test_no_incidents_report(self):
        h = build.build_report_html(self.ids["c"], D1, D2)
        self.assertIn("происшествий не зафиксировано", h)

    def test_labels_and_wrapping(self):
        h = self.html
        self.assertIn("Подтверждены геолокацией", h)
        self.assertNotIn("Отметки с геолокацией", h)
        self.assertNotIn("С геолокацией", h)
        self.assertIn("в радиусе", h)                       # методика: радиус точки / объекта
        self.assertIn("table.data td { overflow-wrap: anywhere; }", h)
        self.assertNotRegex(h, r'<td class="nw">[^<]*Иванов')  # ФИО может переноситься

    def test_css_string(self):
        from reports.html_report import _css_string
        self.assertEqual(_css_string("ТЦ\r«Альфа»\f \n\t\"кв\" <b>\\"),
                         '"ТЦ «Альфа» \\"кв\\" \\3C b>\\\\"')

    def test_long_unbroken_text(self):
        url = "https://example.com/" + "a" * 330
        fixtures.incident(self.ids["g1"], self.ids["a"], "2026-11-02 04:00:00", "other", "new", url)
        try:
            h = build.build_report_html(self.ids["a"], D1, D2)
            self.assertIn(url, h)
        finally:
            fixtures.ex("DELETE FROM incidents WHERE text = ?", (url,))


class DigestTest(Base):
    def test_digest(self):
        text = build.daily_digest_text(D2)
        self.assertIn("Сводка за 02.11.2026", text)
        self.assertIn("SOS", text)
        self.assertIn("Петров П. П.", text)
        self.assertLessEqual(len(text), 4096)
        self._check_tags(text)
        self.assertIn("Пропущено <b>1</b> из 3", text)   # 02.11: 2 ok + 1 missed

    def test_digest_day1(self):
        text = build.daily_digest_text(D1)
        # 01.11: окна 9 + на объекте B нет точек -> 6 из 9
        self.assertIn("Выполнено <b>67%</b> (6 из 9)", text)
        self.assertIn("&lt;A&amp;B&gt;", text)
        self._check_tags(text)

    def test_sos_without_object(self):
        iid = fixtures.incident(self.ids["g2"], None, "2026-11-02 06:00:00", "sos", "new", "Без объекта")
        try:
            text = build.daily_digest_text(D2)
            self.assertIn("без объекта", text)
            self.assertNotIn("None", text)
            self._check_tags(text)
        finally:
            fixtures.ex("DELETE FROM incidents WHERE id = ?", (iid,))

    def test_quiet_day(self):
        text = build.daily_digest_text("2020-01-01")
        self.assertIn("Смен не было", text)
        self.assertIn("Серьёзных нарушений нет", text)

    def _check_tags(self, text: str):
        tags = re.findall(r"</?([a-zA-Z]+)[^>]*>", text)
        self.assertTrue(set(tags) <= {"b", "i"}, set(tags))
        self.assertEqual(text.count("<b>"), text.count("</b>"))
        self.assertEqual(text.count("<i>"), text.count("</i>"))


class DigestLimitTest(unittest.TestCase):
    def setUp(self):
        fixtures.reset()
        o = fixtures.obj("Большой объект")
        g = fixtures.guard("Очень Длинная Фамилия Охранника")
        s = fixtures.shift(g, o, "2026-11-01 00:00:00", "2026-11-01 23:59:00")
        for i in range(300):
            fixtures.incident(g, o, f"2026-11-01 {i % 24:02d}:{i % 60:02d}:00",
                              ["sos", "theft", "other"][i % 3], "new", "Очень длинное описание " * 20, s)
            fixtures.awake(s, g, f"2026-11-01 {i % 24:02d}:{i % 60:02d}:30", "missed")
        p = mock.patch.object(common, "now_dt", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_limit(self):
        text = build.daily_digest_text(D1)
        self.assertLessEqual(len(text), 4096)
        self.assertEqual(text.count("<b>"), text.count("</b>"))
        self.assertEqual(text.count("<i>"), text.count("</i>"))


class NoCoordsTest(unittest.TestCase):
    """Нет координат ни у точек, ни у объекта: бот пишет lat, distance_m=NULL, verified=0."""

    def setUp(self):
        fixtures.reset()
        self.o = fixtures.obj("Объект без координат", coords=False)
        cps = [fixtures.cp(self.o, f"Т{i}") for i in range(4)]
        self.g = fixtures.guard("Без Координат Карим")
        s = fixtures.shift(self.g, self.o, "2026-11-01 08:00:00", "2026-11-01 16:00:00", None)
        for hour in (8, 10, 12, 14):                     # 4 окна по 120 мин, в каждом все 4 точки
            for k in range(4):
                fixtures.scan(s, self.g, cps[k], f"2026-11-01 {hour:02d}:1{k}:00", verified=0,
                              distance=None)
        self.s, self.cps = s, cps
        p = mock.patch.object(common, "now_dt", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_not_penalized(self):
        st = build.object_stats(self.o, D1, D1)
        sc = st["scans"]
        self.assertEqual((sc["total"], sc["checkable"], sc["no_coords"], sc["verified"]), (16, 0, 16, 0))
        self.assertIsNone(sc["verified_pct"])
        self.assertEqual(st["quality"]["points"]["geo"], 15.0)
        self.assertEqual(st["rounds"]["pct"], 100.0)          # обход засчитан
        r = build.guard_rating(D1, D1)[0]
        self.assertEqual((r["scans_unverified"], r["verified_pct"], r["points"]["geo"]), (0, None, 15.0))
        self.assertEqual(r["details"]["scans_no_coords"], 16)
        h = build.build_report_html(self.o, D1, D1)
        self.assertIn("нечем проверить", h)
        self.assertNotIn("0% отметок", h)

    def test_no_location_still_unverified(self):
        # охранник не прислал координаты (lat IS NULL) — отметка проверяемая и неподтверждённая
        fixtures.scan(self.s, self.g, self.cps[0], "2026-11-01 08:30:00", verified=0, lat=None)
        st = build.object_stats(self.o, D1, D1)
        self.assertEqual((st["scans"]["checkable"], st["scans"]["no_location"]), (1, 1))
        self.assertEqual(st["scans"]["verified_pct"], 0.0)


class FewDataTest(unittest.TestCase):
    """Одна смена на 5 минут и половина отметок без подтверждения — не «92 · отлично»."""

    def setUp(self):
        fixtures.reset()
        self.o = fixtures.obj("Объект на пять минут")
        cps = [fixtures.cp(self.o, f"Т{i}") for i in range(2)]
        self.g = fixtures.guard("Короткая Смена Сабина")
        s = fixtures.shift(self.g, self.o, "2026-11-01 08:00:00", "2026-11-01 08:05:00")
        fixtures.scan(s, self.g, cps[0], "2026-11-01 08:01:00", verified=1)
        fixtures.scan(s, self.g, cps[1], "2026-11-01 08:02:00", verified=0)
        p = mock.patch.object(common, "now_dt", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_rating_not_scored(self):
        r = build.guard_rating(D1, D1)
        self.assertEqual(len(r), 1)
        x = r[0]
        self.assertEqual((x["score"], x["level"], x["points"]), (None, "мало данных", None))
        self.assertEqual((x["shifts"], x["hours"], x["verified_pct"]), (1, 0.1, 50.0))
        self.assertIn("мало данных", build._rating_table(r))

    def test_object_not_scored(self):
        st = build.object_stats(self.o, D1, D1)
        self.assertEqual((st["quality"]["score"], st["quality"]["level"]), (None, "мало данных"))
        h = build.build_report_html(self.o, D1, D1)
        self.assertIn("Индекс не рассчитан — мало данных: под охраной 0,1 ч, нужно не меньше 8 ч", h)
        self.assertNotIn("Индекс качества охраны:", h)


class AddedCheckpointTest(unittest.TestCase):
    """Точку добавили после периода: старые отчёты не должны меняться задним числом."""

    def setUp(self):
        fixtures.reset()
        self.o = fixtures.obj("Объект с новыми точками")
        old = [fixtures.cp(self.o, f"Старая {i}") for i in range(5)]
        g = fixtures.guard("Обходчик Олег")
        s = fixtures.shift(g, self.o, "2026-11-01 08:00:00", "2026-11-01 12:00:00")
        for w in ("08", "10"):                      # 2 окна, в каждом 4 из 5 старых точек
            for k in range(4):
                fixtures.scan(s, g, old[k], f"2026-11-01 {w}:1{k}:00")
        new = [fixtures.cp(self.o, f"Новая {i}") for i in range(5)]   # добавлены позже
        s2 = fixtures.shift(g, self.o, "2026-11-10 08:00:00", "2026-11-10 12:00:00")
        for k in range(4):
            fixtures.scan(s2, g, old[k], f"2026-11-10 08:1{k}:00")
            fixtures.scan(s2, g, old[k], f"2026-11-10 10:1{k}:00")
        for k in range(3):                          # три новые точки впервые отмечены 10.11 в 08:3x
            fixtures.scan(s2, g, new[k], f"2026-11-10 08:3{k}:00")
        p = mock.patch.object(common, "now_dt", return_value=NOW)
        p.start()
        self.addCleanup(p.stop)

    def test_old_period_unchanged(self):
        st = build.object_stats(self.o, D1, D1)
        self.assertEqual(st["object"]["checkpoints_active"], 10)
        self.assertEqual((st["rounds"]["windows_done"], st["rounds"]["windows_total"]), (2, 2))
        self.assertEqual(st["rounds"]["pct"], 100.0)

    def test_new_points_required_after_first_scan(self):
        st = build.object_stats(self.o, "2026-11-10", "2026-11-10")
        # 08–10: 4 старые + 3 новые из 7 — выполнено; 10–12: те же 7 точек в наборе, отмечено 4 — нет
        self.assertEqual((st["rounds"]["windows_done"], st["rounds"]["windows_total"]), (1, 2))
        missed = st["rounds"]["missed_windows"][0]
        self.assertEqual((missed["scanned"], missed["required"], missed["pool"]), (4, 6, 7))
        self.assertEqual(len(st["rounds"]["never_scanned"]), 3)   # 1 старая + 2 новые без отметок


class HelpersTest(unittest.TestCase):
    def test_ceil_share(self):
        self.assertEqual([common.ceil_share(n) for n in (1, 2, 3, 4, 5, 10, 15)], [1, 2, 3, 4, 4, 8, 12])

    def test_plural(self):
        p = lambda n: common.plural(n, "смена", "смены", "смен")  # noqa: E731
        self.assertEqual([p(n) for n in (1, 2, 5, 11, 12, 21, 22, 25, 111)],
                         ["смена", "смены", "смен", "смен", "смен", "смена", "смены", "смен", "смен"])

    def test_fmt_pct(self):
        self.assertEqual(common.fmt_pct(94.4), "94%")
        self.assertEqual(common.fmt_pct(99.6), "99,6%")
        self.assertEqual(common.fmt_pct(100.0), "100%")
        self.assertEqual(common.fmt_pct(None), "—")

    def test_union(self):
        d = lambda h: datetime(2026, 1, 1, h)  # noqa: E731
        self.assertEqual(common.union_seconds([(d(8), d(20)), (d(12), d(22)), (d(1), d(2))]) / 3600, 15)


class PdfTest(unittest.TestCase):
    def test_edge_refused(self):
        with self.assertRaises(pdfmod.PdfRenderError):
            pdfmod.find_chrome("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")

    def test_chrome_not_found(self):
        with mock.patch.object(pdfmod, "_standard_chrome_paths", return_value=[]):
            with self.assertRaises(pdfmod.ChromeNotFoundError) as cm:
                pdfmod.find_chrome("C:/нет/такого/chrome.exe")
        self.assertIn("CHROME_PATH", str(cm.exception))
        self.assertIsInstance(cm.exception, FileNotFoundError)

    def test_mkdir_error_wrapped(self):
        try:
            pdfmod.find_chrome()
        except pdfmod.ChromeNotFoundError:
            self.skipTest("Google Chrome не установлен")
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "файл"
            blocker.write_text("x", encoding="utf-8")
            with self.assertRaises(pdfmod.PdfRenderError):
                build.render_pdf("<html></html>", blocker / "вложенная" / "отчёт.pdf")

    def test_copy_error_wrapped(self):
        try:
            pdfmod.find_chrome()
        except pdfmod.ChromeNotFoundError:
            self.skipTest("Google Chrome не установлен")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(pdfmod.shutil, "copyfile", side_effect=PermissionError("занят")):
            with self.assertRaises(pdfmod.PdfRenderError) as cm:
                build.render_pdf("<html><body>тест</body></html>", Path(tmp) / "отчёт.pdf")
        self.assertIn("Не удалось сохранить PDF", str(cm.exception))

    def test_render_cyrillic_path(self):
        try:
            pdfmod.find_chrome()
        except pdfmod.ChromeNotFoundError:
            self.skipTest("Google Chrome не установлен")
        html = ("<!DOCTYPE html><html lang='ru'><meta charset='utf-8'><body>"
                "<h1>Проверка печати: Ёлка, щука, «кавычки»</h1></body></html>")
        with tempfile.TemporaryDirectory(prefix="отчёт_") as tmp:
            out = Path(tmp) / "Папка с пробелом" / "отчёт №1.pdf"
            res = build.render_pdf(html, out)
            self.assertEqual(res, out.resolve())
            data = out.read_bytes()
            self.assertTrue(data.startswith(b"%PDF-"))
            self.assertGreater(len(data), 1000)


if __name__ == "__main__":
    unittest.main()
