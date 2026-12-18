"""Крайние случаи отчётов: каждая найденная ошибка закреплена тестом.

Запуск из корня проекта:
    .\\.venv\\Scripts\\python.exe -m unittest discover -s tests/reports -v
"""
from __future__ import annotations

import re
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402  (выставляет DB_PATH до импорта shared)

from reports import build, common, html_report, style  # noqa: E402
from reports import pdf as pdfmod  # noqa: E402

NOW = datetime(2026, 12, 17, 12, 0, 0)
D1, D2 = "2026-11-01", "2026-11-02"
XSS = "<script>alert(1)</script>"


def setUpModule():
    fixtures.use_test_db()


def tearDownModule():
    fixtures.restore_db()


class NowMixin:
    def freeze(self, now: datetime = NOW) -> None:
        p = mock.patch.object(common, "now_dt", return_value=now)
        p.start()
        self.addCleanup(p.stop)


def style_block(html: str) -> str:
    return html[html.index("<style>") + len("<style>"): html.index("</style>")]


def page_box(html: str, box: str) -> str:
    """Строка content из @page { @<box> { content: "…" } }."""
    m = re.search(r"@" + box + r" \{ content: (\"(?:[^\"\\]|\\.)*\")", html)
    assert m, box
    return m.group(1)


# ====================================================================== числа и подписи

class PercentTest(unittest.TestCase):
    """Ошибка: 2499 из 2500 показывалось как «100%», 1 из 5000 — как «0%»."""

    def test_pct_never_rounds_partial_to_full(self):
        self.assertEqual(common.pct(2499, 2500), 99.9)
        self.assertEqual(common.pct(9999, 10000), 99.9)
        self.assertEqual(common.pct(5, 5), 100.0)
        self.assertEqual(common.pct(1, 5000), 0.1)
        self.assertEqual(common.pct(0, 5), 0.0)
        self.assertIsNone(common.pct(3, 0))      # деление на ноль — «нет данных», а не ошибка
        self.assertIsNone(common.pct(0, 0))

    def test_fmt_pct_edges(self):
        self.assertEqual(common.fmt_pct(99.97), "99,9%")
        self.assertEqual(common.fmt_pct(99.95), "99,9%")
        self.assertEqual(common.fmt_pct(99.5), "99,5%")
        self.assertEqual(common.fmt_pct(0.02), "0,1%")
        self.assertEqual(common.fmt_pct(0.0), "0%")
        self.assertEqual(common.fmt_pct(100.0), "100%")
        self.assertEqual(common.fmt_pct(common.pct(2499, 2500)), "99,9%")

    def test_text_helpers(self):
        self.assertEqual(common.one_line("  ТЦ\n«Альфа»\t\r 2 "), "ТЦ «Альфа» 2")
        self.assertEqual(common.clip_text("абвгдеёжз", 5), "абвг…")
        self.assertEqual(common.clip_text("коротко", 50), "коротко")
        self.assertEqual(common.quoted("Склад\nСевер"), "«Склад Север»")
        self.assertEqual(common.short_name("Ли\n"), "Ли")
        self.assertLessEqual(len(common.kind_label("x" * 200)), 40)
        self.assertEqual(common.kind_label("sos"), "SOS (тревожная кнопка)")


class PeriodLimitsTest(unittest.TestCase):
    """Ошибка: 9999-12-31 давало OverflowError вместо обещанного ValueError."""

    def test_out_of_range_dates(self):
        for d1, d2 in (("2026-01-01", "9999-12-31"), ("0001-01-01", "2026-01-01"),
                       ("2000-01-01", "2200-12-31")):
            with self.subTest(d1=d1, d2=d2), self.assertRaises(ValueError):
                common.make_period(d1, d2)
        # весь диапазон веб-панели (2000–2100) допустим
        self.assertEqual(len(common.make_period("2000-01-01", "2100-12-31").days), 36890)

    def test_intervals(self):
        d = lambda day, h: datetime(2026, 11, day, h)  # noqa: E731
        merged = common.merge_intervals([(d(1, 20), d(2, 8)), (d(1, 22), d(2, 2)), (d(2, 8), d(2, 9))])
        self.assertEqual(merged, [(d(1, 20), d(2, 9))])
        by_day = common.seconds_by_day([(d(1, 22), d(2, 6)), (d(1, 23), d(2, 1))])
        self.assertEqual({k.day: v / 3600 for k, v in by_day.items()}, {1: 2.0, 2: 6.0})


class TimezoneTest(unittest.TestCase):
    """Часовой пояс: время в базе местное, в документе указано, какое именно.

    TZ здесь не меняется: на Windows TZ=Asia/Almaty внутри процесса переводит время в UTC
    (библиотека C не понимает такие имена) — поэтому функции подписи чистые.
    """

    def test_offset_label(self):
        self.assertEqual(common.offset_label(timedelta(hours=5)), "UTC+5")
        self.assertEqual(common.offset_label(timedelta(hours=5, minutes=30)), "UTC+5:30")
        self.assertEqual(common.offset_label(timedelta(hours=-3)), "UTC−3")
        self.assertEqual(common.offset_label(timedelta(0)), "UTC+0")
        self.assertEqual(common.offset_label(None), "")

    def test_time_note(self):
        # Linux-сервер с TZ=Asia/Almaty: пояс применяется — пишем название и смещение
        self.assertEqual(common.time_note("Asia/Almaty", True, "UTC+5"),
                         "время местное (Asia/Almaty, UTC+5)")
        # Windows: TZ с таким именем не действует — пишем только фактическое смещение
        self.assertEqual(common.time_note("Asia/Almaty", False, "UTC+5"), "время местное (UTC+5)")
        self.assertEqual(common.time_note("", True, "UTC+5"), "время местное (UTC+5)")
        self.assertEqual(common.time_note("", True, ""), "время местное")
        self.assertTrue(common.local_time_note().startswith("время местное"))


class DayBoundaryTest(NowMixin, unittest.TestCase):
    """Смена через полночь и границы суток: никакого сдвига на UTC, 23:59:59 — ещё тот же день."""

    def setUp(self):
        fixtures.reset()
        self.freeze()
        self.o = fixtures.obj("Ночной объект")
        cps = [fixtures.cp(self.o, f"Т{i}") for i in range(3)]       # нужно 3 из 3
        self.g = fixtures.guard("Ночной Нурлан")
        s = fixtures.shift(self.g, self.o, "2026-11-01 22:00:00", "2026-11-02 06:00:00")
        for day, hour in (("01", 22), ("02", 0), ("02", 2), ("02", 4)):
            for k in range(3 if hour != 2 else 1):                    # окно 02–04 не выполнено
                fixtures.scan(s, self.g, cps[k], f"2026-11-{day} {hour:02d}:1{k}:00")
        fixtures.awake(s, self.g, "2026-11-01 23:30:00", "ok")
        fixtures.awake(s, self.g, "2026-11-02 03:30:00", "missed")
        fixtures.incident(self.g, self.o, "2026-11-01 23:59:59", "other", "new", "До полуночи", s)
        fixtures.incident(self.g, self.o, "2026-11-02 00:00:00", "tech", "new", "Ровно в полночь", s)

    def test_daily_split(self):
        st = build.object_stats(self.o, D1, D2)
        d1, d2 = st["daily"]
        self.assertEqual((d1["hours"], d2["hours"]), (2.0, 6.0))
        self.assertEqual((d1["windows_total"], d2["windows_total"]), (1, 3))
        self.assertEqual((d1["windows_done"], d2["windows_done"]), (1, 2))
        self.assertEqual((d1["incidents"], d2["incidents"]), (1, 1))
        self.assertEqual((d1["awake_ok"], d2["awake_missed"]), (1, 1))
        self.assertEqual((d1["shifts"], d2["shifts"]), (1, 0))   # смена начата 01.11
        self.assertEqual(st["shifts"]["covered_hours"], 8.0)
        # время показано как записано в базе, без пересчёта поясов
        h = build.build_report_html(self.o, D1, D2)
        self.assertIn("01.11.2026 23:59", h)
        self.assertIn("02.11.2026 00:00", h)
        self.assertIn("02:00–04:00", h)                          # пропущенный обход ночью

    def test_single_days(self):
        day1 = build.object_stats(self.o, D1, D1)
        self.assertEqual((day1["shifts"]["covered_hours"], day1["rounds"]["windows_total"]), (2.0, 1))
        self.assertEqual(day1["incidents"]["total"], 1)
        day2 = build.object_stats(self.o, D2, D2)
        self.assertEqual((day2["shifts"]["count"], day2["shifts"]["started_in_period"]), (1, 0))
        self.assertEqual((day2["shifts"]["covered_hours"], day2["rounds"]["windows_total"]), (6.0, 3))

    def test_digest_night_shift(self):
        t1 = build.daily_digest_text(D1)
        self.assertIn("Смен: <b>1</b>", t1)
        self.assertIn("2 чел.-ч; заступлений за сутки: 1", t1)
        self.assertIn("23:59", t1)
        t2 = build.daily_digest_text(D2)
        self.assertIn("6 чел.-ч; заступлений за сутки: 0", t2)
        self.assertIn("Пропущено <b>1</b> из 1", t2)
        self.assertIn("00:00", t2)
        self.assertNotIn("23:59", t2)


# ====================================================================== отчёт клиенту

class LongNamesAndEscapingTest(NowMixin, unittest.TestCase):
    """Длинные названия и HTML в пользовательских текстах."""

    LONG = "Торгово-развлекательный центр «" + "Очень длинное название " * 12 + "»"

    def setUp(self):
        fixtures.reset()
        self.freeze()
        self.o = fixtures.obj(self.LONG + " " + XSS + ' & "Ко"',
                              client="ТОО <b>Клиент</b> & партнёры",
                              address="ул. <i>Курсив</i>, 1\nкорпус 2")
        fixtures.ex("UPDATE objects SET client_contact = ? WHERE id = ?", ("<u>Иван</u> +7 700", self.o))
        cps = [fixtures.cp(self.o, f"Точка <b>{i}</b> &amp;") for i in range(2)]
        self.g = fixtures.guard("Константинопольский " + XSS + " " + "О" * 60)
        s = fixtures.shift(self.g, self.o, "2026-11-01 08:00:00", "2026-11-01 20:00:00", 900)
        for hour in (8, 10, 12):
            for k in range(2):
                fixtures.scan(s, self.g, cps[k], f"2026-11-01 {hour:02d}:1{k}:00")
        fixtures.incident(self.g, self.o, "2026-11-01 09:00:00", "theft", "closed",
                          "Комментарий " + XSS + " <b>жирный</b> & «кавычки» " + "x" * 600, s,
                          resolution="<i>решено</i> & закрыто")

    def test_escaped_everywhere(self):
        h = build.build_report_html(self.o, D1, D1)
        self.assertNotIn("<script", h)
        self.assertNotRegex(h, r"<(u|i)>")                       # теги из данных не прошли
        self.assertNotIn("<b>Клиент</b>", h)
        self.assertNotIn("<b>жирный</b>", h)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", h)
        self.assertIn("ТОО &lt;b&gt;Клиент&lt;/b&gt; &amp; партнёры", h)
        self.assertIn("&lt;i&gt;решено&lt;/i&gt; &amp; закрыто", h)
        self.assertIn("Точка &lt;b&gt;0&lt;/b&gt; &amp;amp;", h)
        self.assertIn("&lt;u&gt;Иван&lt;/u&gt;", h)
        # в блоке стилей нет '<' из данных: название в колонтитуле не закроет </style>
        self.assertNotIn("<", style_block(h))
        # длинный комментарий обрезан
        self.assertIn("…", h)
        self.assertNotIn("x" * 500, h)

    def test_page_boxes_clipped(self):
        """Ошибка: длинное название в колонтитуле наезжало на номер страницы."""
        h = build.build_report_html(self.o, D1, D1)
        top_right = page_box(h, "top-right")
        self.assertLessEqual(len(top_right), style.HEADER_LIMIT + 2)
        self.assertIn("…", top_right)
        self.assertTrue(top_right.endswith('01.11.2026 — 01.11.2026"'))   # период не обрезан
        for box in ("top-left", "bottom-left"):
            self.assertLessEqual(len(page_box(h, box)), style.HEADER_LIMIT + 22)
        self.assertIn('content: "Страница " counter(page) " из " counter(pages)', h)
        self.assertIn("@page :first", h)                       # на первой странице — шапка, не колонтитул

    def test_rating_escaped(self):
        h = build.build_rating_html(D1, D1)
        self.assertNotIn("<script", h)
        self.assertIn("&lt;script&gt;", h)
        self.assertNotIn("<", style_block(h))

    def test_digest_long_and_multiline_names(self):
        fixtures.ex("UPDATE objects SET name = ? WHERE id = ?", (self.LONG + "\nвторая строка <b>", self.o))
        text = build.daily_digest_text(D1)
        self.assertNotIn(self.LONG, text)                       # длинное название обрезано
        self.assertNotIn("<b>\n", text)
        self.assertNotIn("вторая строка", text)
        self.assertNotIn("<script", text)
        for line in text.split("\n"):
            self.assertLessEqual(len(line), 300, line)
        tags = re.findall(r"</?([a-zA-Z]+)[^>]*>", text)
        self.assertTrue(set(tags) <= {"b", "i"}, set(tags))


class NoCheckpointsTest(NowMixin, unittest.TestCase):
    """Объект без точек обхода и объект, где точки ни разу не отмечали."""

    def setUp(self):
        fixtures.reset()
        self.freeze()
        self.nocp = fixtures.obj("Без точек")
        g = fixtures.guard("Без Точек Борис")
        fixtures.shift(g, self.nocp, "2026-11-01 08:00:00", "2026-11-01 20:00:00")
        self.never = fixtures.obj("Точки есть, отметок нет")
        for i in range(3):
            fixtures.cp(self.never, f"Н{i}")
        self.lazy = fixtures.guard("Ленивый Лев")
        fixtures.shift(self.lazy, self.never, "2026-11-01 08:00:00", "2026-11-01 20:00:00")

    def test_no_checkpoints(self):
        st = build.object_stats(self.nocp, D1, D1)
        self.assertEqual((st["rounds"]["windows_total"], st["rounds"]["pct"]), (0, None))
        h = build.build_report_html(self.nocp, D1, D1)
        self.assertIn("нет активных точек обхода", h)
        self.assertIn("точки обхода не настроены", h)

    def test_never_scanned_counts_as_missed(self):
        """Ошибка: точки ни разу не отмечали — окна пропускались, обходы получали 40 из 40."""
        st = build.object_stats(self.never, D1, D1)
        rd = st["rounds"]
        self.assertEqual((rd["windows_total"], rd["windows_done"], rd["pct"]), (6, 0, 0.0))
        self.assertEqual(st["quality"]["points"]["rounds"], 0.0)
        self.assertLess(st["quality"]["score"], 100)
        r = {x["guard_id"]: x for x in build.guard_rating(D1, D1)}[self.lazy]
        self.assertEqual((r["rounds_pct"], r["points"]["rounds"]), (0.0, 0.0))
        h = build.build_report_html(self.never, D1, D1)
        self.assertIn("Обходы выполнены на 0%", h)
        self.assertIn("Ни одна точка обхода за период не отмечена", h)
        self.assertNotIn("Индекс качества охраны: 100", h)

    def test_replaced_points_keep_history(self):
        """Старые точки отключили и повесили новые: прошлые отчёты не портятся."""
        o = fixtures.obj("Замена точек")
        old = [fixtures.cp(o, f"Старая {i}") for i in range(2)]
        g = fixtures.guard("Обходчик Олег")
        s = fixtures.shift(g, o, "2026-11-01 08:00:00", "2026-11-01 12:00:00")
        for hour in (8, 10):
            for k in range(2):
                fixtures.scan(s, g, old[k], f"2026-11-01 {hour:02d}:1{k}:00")
        for cid in old:
            fixtures.ex("UPDATE checkpoints SET active = 0 WHERE id = ?", (cid,))
        for i in range(2):
            fixtures.cp(o, f"Новая {i}")                       # ещё ни разу не отмечены
        st = build.object_stats(o, D1, D1)
        self.assertEqual((st["rounds"]["windows_done"], st["rounds"]["windows_total"]), (2, 2))


class EmptyAndFuturePeriodTest(NowMixin, unittest.TestCase):
    def setUp(self):
        fixtures.reset()
        self.freeze()
        self.o = fixtures.obj("Тихий объект")
        fixtures.cp(self.o, "Т1")

    def test_empty_period(self):
        st = build.object_stats(self.o, "2026-11-01", "2026-11-30")
        self.assertEqual(st["shifts"]["coverage_pct"], 0.0)
        self.assertIsNone(st["rounds"]["pct"])
        h = build.build_report_html(self.o, "2026-11-01", "2026-11-30")
        self.assertIn("Данных за период нет.", h)
        self.assertNotIn("<table class=\"data compact\">", h)    # нет таблицы из 30 пустых строк
        self.assertIn("Индекс не рассчитан — смен не было", h)
        self.assertEqual(build.guard_rating("2026-11-01", "2026-11-30"), [])
        self.assertIn("За период нет охранников со сменами.", build.build_rating_html("2026-11-01", "2026-11-30"))

    def test_future_period(self):
        """Ошибка: для будущего периода писалось «данные по состоянию на 01.01.2027 00:00»."""
        st = build.object_stats(self.o, "2027-01-01", "2027-01-31")
        self.assertEqual(st["period"]["elapsed_hours"], 0.0)
        self.assertIsNone(st["shifts"]["coverage_pct"])
        h = build.build_report_html(self.o, "2027-01-01", "2027-01-31")
        self.assertIn("период ещё не начался", h)
        self.assertNotIn("по состоянию на", h)

    def test_one_day_today(self):
        p = mock.patch.object(common, "now_dt", return_value=datetime(2026, 11, 1, 0, 0, 0))
        p.start()
        self.addCleanup(p.stop)
        st = build.object_stats(self.o, D1, D1)                 # ровно полночь: прошло 0 ч
        self.assertIsNone(st["shifts"]["coverage_pct"])
        build.build_report_html(self.o, D1, D1)                 # без деления на ноль


class ReportDesignTest(NowMixin, unittest.TestCase):
    """Печатный вид: таблицы, разрывы страниц, графики без внешних ресурсов, печатная палитра."""

    @classmethod
    def setUpClass(cls):
        fixtures.use_test_db()
        cls.ids = fixtures.seed_known()

    def setUp(self):
        self.freeze()
        self.h = build.build_report_html(self.ids["a"], D1, D2)

    def test_print_rules(self):
        css = style_block(self.h)
        self.assertIn("table.data thead { display: table-header-group; }", css)   # шапка повторяется
        self.assertIn("table.data tr { break-inside: avoid; page-break-inside: avoid; }", css)
        self.assertIn("tbody tr:nth-child(even) td", css)                          # чередование строк
        self.assertIn("print-color-adjust: exact", css)
        # яркие «экранные» цвета прежней версии в ч/б печати сливались — их больше нет
        for legacy in ("#257de0", "#f47230", "#0aac23", "#dc3c3d", "#fbb315"):
            self.assertNotIn(legacy, self.h)

    def test_sections(self):
        h = self.h
        for title in ("Ключевые показатели", "Заключение", "Выполнение обходов", "Пропущенные обходы",
                      "Происшествия", "Журнал происшествий", "Работа охранников на объекте",
                      "Точки обхода", "Показатели по дням", "Итоги",
                      "Приложение. Как рассчитаны показатели"):
            self.assertIn(title, h)
        self.assertIn("Индекс качества охраны: 57 из 100 — требует внимания.", h)
        self.assertIn("Представитель заказчика", h)
        self.assertIn("время местное", h)
        self.assertIn("✓", h)                     # статусы различимы знаком, а не только цветом
        self.assertIn("◐", h)

    def test_status_marks(self):
        self.assertIn('<span class="st st-closed"><span class="mk">✓</span>Закрыто</span>', self.h)
        self.assertIn('<span class="st st-in_work"><span class="mk">◐</span>В работе</span>', self.h)

    def test_no_external_resources(self):
        self.assertNotRegex(self.h, r"<(script|link|img|iframe)\b")
        self.assertNotIn("url(", self.h)          # штриховка нарисована отрезками, не шаблоном

    def test_rounds_chart_marks(self):
        buckets = [
            dict(rounds_pct=100.0, windows_done=5, windows_total=5, title="01.11", label="01.11"),
            dict(rounds_pct=50.0, windows_done=1, windows_total=2, title="02.11", label="02.11"),
            dict(rounds_pct=0.0, windows_done=0, windows_total=3, title="03.11", label="03.11"),
            dict(rounds_pct=None, windows_done=0, windows_total=0, title="04.11", label="04.11"),
        ]
        svg = html_report.rounds_chart(buckets)
        self.assertIn('stroke-dasharray="5 3"', svg)              # линия норматива
        self.assertEqual(svg.count('stroke-width="0.8" fill="none"'), 1)   # штриховка — у 50%
        # Ошибка: столбик 0% не рисовался вовсе — день выглядел как «обходов не было»
        self.assertIn('height="1.6"', svg)
        self.assertIn(">0%</text>", svg)
        self.assertIn(">50%</text>", svg)
        self.assertIn("03.11: 0% — выполнено 0 из 3", svg)
        self.assertIn("04.11: плановых обходов не было", svg)

    def test_hatch_geometry(self):
        d = html_report._hatch(0, 0, 10, 20)
        for x, y in re.findall(r"[ML]([\d.]+),([\d.]+)", d):
            self.assertTrue(0 <= float(x) <= 10 and 0 <= float(y) <= 20, (x, y))

    def test_incidents_strip(self):
        buckets = [dict(incidents=0, title="01.11", label="01.11"),
                   dict(incidents=3, title="02.11", label="02.11"),
                   dict(incidents=0, title="03.11", label="03.11", future=True)]
        svg = html_report.incidents_strip(buckets)
        self.assertIn("02.11: 3 происшествия", svg)
        self.assertIn("01.11: происшествий нет", svg)
        self.assertIn(">3</text>", svg)

    def test_hbars_long_label(self):
        out = html_report.hbars([("Очень " * 30, 2), ("Коротко <b>", 0)])
        self.assertIn("Коротко &lt;b&gt;", out)
        self.assertIn("width:100.0%", out)


class LongPeriodTest(NowMixin, unittest.TestCase):
    """Ошибка: отчёт за 100 лет строился ~12 с (перебор всех записей для каждого дня)
    и начинался с сотен пустых месяцев."""

    @classmethod
    def setUpClass(cls):
        fixtures.use_test_db()
        cls.ids = fixtures.seed_known()

    def setUp(self):
        self.freeze()

    def test_daily_consistent(self):
        st = build.object_stats(self.ids["a"], "2026-10-01", "2026-11-30")
        daily = st["daily"]
        self.assertAlmostEqual(sum(d["hours"] for d in daily), st["shifts"]["covered_hours"], places=1)
        self.assertEqual(sum(d["windows_total"] for d in daily), st["rounds"]["windows_total"])
        self.assertEqual(sum(d["windows_done"] for d in daily), st["rounds"]["windows_done"])
        self.assertEqual(sum(d["incidents"] for d in daily), st["incidents"]["total"])
        self.assertEqual(sum(d["scans"] for d in daily), st["scans"]["total"])

    def test_all_time_report(self):
        import time
        t = time.perf_counter()
        h = build.build_report_html(self.ids["a"], "2000-01-01", "2100-12-31")
        self.assertLess(time.perf_counter() - t, 10)
        self.assertIn("Показатели по месяцам", h)
        self.assertIn("октябрь 2026", h)            # первый месяц с данными
        self.assertNotIn("январь 2000", h)           # пустые месяцы в начале не выводятся
        self.assertNotIn("декабрь 2100", h)          # будущие — тоже


class RatingDocumentTest(NowMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.use_test_db()
        cls.ids = fixtures.seed_known()

    def setUp(self):
        self.freeze()

    def test_rating_html(self):
        h = build.build_rating_html(D1, D2)
        self.assertTrue(h.startswith("<!DOCTYPE html>"))
        self.assertIn("Рейтинг охранников", h)
        self.assertIn("01.11.2026 — 02.11.2026", h)
        for name in ("Иванов Иван Иванович", "Петров Пётр Петрович", "Сидоров Семён",
                     "Алиев Арман", "Бекова Бибигуль"):
            self.assertIn(name, h)
        self.assertNotIn("Без смен Борис", h)
        self.assertEqual(h.count('<td class="n rank">'), 5)
        self.assertIn("мало данных", h)                     # у Сидорова 2 ч смены
        self.assertIn("59,0", h)                            # Иванов: 59 баллов
        self.assertIn("неудовлетворительно", h)
        self.assertIn("Распределение по уровням", h)
        self.assertNotRegex(h, r"<(script|link|img|iframe)\b")
        self.assertNotIn("url(", h)
        self.assertIn("size: A4", h)

    def test_rating_text_table(self):
        r = build.guard_rating(D1, D2)
        t = build._rating_table(r)
        self.assertIn("59,0", t)
        self.assertIn("мало данных", t)
        self.assertIn("Иванов Иван Иванович", t)
        self.assertIn("За период нет охранников со сменами.", build._rating_table([]))

    def test_cli_rating_html(self):
        with tempfile.TemporaryDirectory(prefix="рейтинг_") as tmp:
            out = Path(tmp) / "рейтинг.html"
            with mock.patch("builtins.print"):
                code = build.main(["--rating", "--from", D1, "--to", D2, "--html", str(out)])
            self.assertEqual(code, 0)
            self.assertIn("Рейтинг охранников", out.read_text(encoding="utf-8"))

    def test_rating_period_errors(self):
        with self.assertRaises(ValueError):
            build.build_rating_html(D2, D1)


class DigestWordingTest(NowMixin, unittest.TestCase):
    def setUp(self):
        fixtures.reset()
        self.freeze()
        o = fixtures.obj("Объект «Дельта»")
        g = fixtures.guard("Бекова Бибигуль")
        s = fixtures.shift(g, o, "2026-11-01 08:00:00", "2026-11-01 20:00:00", 900)
        fixtures.awake(s, g, "2026-11-01 10:00:00", "ok")

    def test_single_check_and_neutral_wording(self):
        text = build.daily_digest_text(D1)
        self.assertIn("Ответ получен на единственную проверку", text)
        self.assertNotIn("Все 1 с ответом", text)              # ошибка: «Все 1 с ответом»
        self.assertIn("Бекова Б.: заступление в 900 м", text)  # без «заступил» для любого охранника
        self.assertNotIn("заступил ", text)

    def test_rounds_all_done(self):
        o = fixtures.obj("Образцовый объект")
        c = fixtures.cp(o, "Т1")
        g = fixtures.guard("Образцовый Олжас")
        s = fixtures.shift(g, o, "2026-11-01 08:00:00", "2026-11-01 12:00:00")
        fixtures.scan(s, g, c, "2026-11-01 08:30:00")
        fixtures.scan(s, g, c, "2026-11-01 10:30:00")
        self.assertIn("Выполнено <b>100%</b> (2 из 2), без просрочек ✅", build.daily_digest_text(D1))


class ClientReportPdfTest(NowMixin, unittest.TestCase):
    """Настоящая печать отчёта через Google Chrome: документ на нескольких страницах A4."""

    @classmethod
    def setUpClass(cls):
        try:
            pdfmod.find_chrome()
        except pdfmod.ChromeNotFoundError:
            raise unittest.SkipTest("Google Chrome не установлен")
        fixtures.use_test_db()
        cls.ids = fixtures.seed_known()

    def setUp(self):
        self.freeze()

    def test_pdf_pages(self):
        html = build.build_report_html(self.ids["a"], D1, D2)
        with tempfile.TemporaryDirectory(prefix="отчёт_") as tmp:
            data = build.render_pdf(html, Path(tmp) / "отчёт.pdf").read_bytes()
        self.assertTrue(data.startswith(b"%PDF-"))
        pages = int(re.search(rb"/Count\s+(\d+)", data).group(1))
        self.assertGreaterEqual(pages, 3)
        self.assertLessEqual(pages, 8)


if __name__ == "__main__":
    unittest.main()
