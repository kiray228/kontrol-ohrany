"""Smoke-тесты веб-панели: вход, все страницы, JSON-эндпоинты, основные действия,
плюс регрессии по ревью безопасности и корректности (классы ниже ReportsTests).

Запуск из корня проекта:
    .\\.venv\\Scripts\\python.exe -m unittest discover -s tests/web -t . -v

База и медиа — во временной папке (DB_PATH и MEDIA_DIR выставляются до импорта shared).
"""
from __future__ import annotations

import hmac
import inspect
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="oxrana_web_test_"))
_ENV = {
    "DB_PATH": str(_TMP / "test.db"),
    "MEDIA_DIR": str(_TMP / "media"),
    "ADMIN_PASSWORD": "test-pass-123",
    "SECRET_KEY": "test-secret-key",
    "BOT_USERNAME": "",
}
os.environ.update(_ENV)

_settings_backup = None
if "shared.config" in sys.modules:  # shared уже импортирован другим тестом в этом процессе
    import dataclasses

    import shared.config as _cfg

    _settings_backup = dataclasses.asdict(_cfg.settings)
    for _k, _v in {"db_path": Path(_ENV["DB_PATH"]), "media_dir": Path(_ENV["MEDIA_DIR"]),
                   "admin_password": _ENV["ADMIN_PASSWORD"], "secret_key": _ENV["SECRET_KEY"],
                   "bot_username": ""}.items():
        object.__setattr__(_cfg.settings, _k, _v)

from fastapi.testclient import TestClient  # noqa: E402

from shared.config import settings  # noqa: E402
from shared.db import execute, fmt, init_db, row, rows  # noqa: E402
from tests.web.fixtures import populate  # noqa: E402
from web.app import app  # noqa: E402

ORIGIN = {"Origin": "http://testserver"}  # формы и fetch из браузера всегда шлют Origin своей страницы
HUGE = "99999999999999999999"  # больше int64: раньше sqlite падал с OverflowError -> 500

PAGES = ["/", "/objects", "/objects/new", "/guards", "/guards/new", "/shifts", "/incidents", "/reports"]


_DB_SEQ = [0]


def fresh_db() -> dict:
    """Новая база для класса тестов. Каждый раз новый файл: при OXRANA_DB_REUSE=1 (как в живой панели)
    потоки держат постоянные соединения к старому файлу, и удалить его на Windows нельзя."""
    _DB_SEQ[0] += 1
    object.__setattr__(settings, "db_path", _TMP / f"test{_DB_SEQ[0]}.db")
    shutil.rmtree(settings.media_dir, ignore_errors=True)
    init_db()
    return populate()


def tearDownModule():
    if _settings_backup is not None:
        import shared.config as cfg
        for k, v in _settings_backup.items():
            object.__setattr__(cfg.settings, k, v)
    shutil.rmtree(_TMP, ignore_errors=True)


class WebTestCase(unittest.TestCase):
    client: TestClient
    data: dict

    @classmethod
    def setUpClass(cls):
        assert str(settings.db_path).startswith(str(_TMP)), "тесты должны работать с временной БД"
        cls.data = fresh_db()
        cls.client = TestClient(app, headers=ORIGIN)
        cls.client.__enter__()
        r = cls.client.post("/login", data={"password": "test-pass-123", "next": "/"}, follow_redirects=False)
        assert r.status_code == 303, r.text

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)


class AuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fresh_db()

    def setUp(self):
        self.client = TestClient(app, headers=ORIGIN)

    def test_pages_redirect_to_login(self):
        for path in PAGES + ["/shifts/1", "/objects/1/qr", "/media/selfies/s_red.jpg", "/thumb/selfies/s_red.jpg"]:
            with self.subTest(path=path):
                r = self.client.get(path, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                self.assertTrue(r.headers["location"].startswith("/login"))

    def test_api_requires_login(self):
        self.assertEqual(self.client.get("/api/now").status_code, 401)
        self.assertEqual(self.client.get("/api/alerts").status_code, 401)
        self.assertEqual(self.client.post("/api/alerts/seen-all").status_code, 401)

    def test_login_page_and_static_are_public(self):
        r = self.client.get("/login")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Вход в панель", r.text)
        self.assertEqual(self.client.get("/static/app.css").status_code, 200)

    def test_wrong_password(self):
        r = self.client.post("/login", data={"password": "nope"}, follow_redirects=False)
        self.assertEqual(r.status_code, 401)
        self.assertIn("Неверный пароль", r.text)
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 303)

    def test_login_redirects_to_next_and_logout(self):
        r = self.client.post("/login", data={"password": "test-pass-123", "next": "/guards"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/guards")
        self.assertEqual(self.client.get("/guards").status_code, 200)
        r = self.client.post("/login", data={"password": "test-pass-123", "next": "//evil.example"},
                             follow_redirects=False)
        self.assertEqual(r.headers["location"], "/")
        self.client.post("/logout")
        self.assertEqual(self.client.get("/guards", follow_redirects=False).status_code, 303)


class HealthTests(unittest.TestCase):
    """/health открыт без входа: 200, когда бот подаёт сигнал, иначе 503."""

    @classmethod
    def setUpClass(cls):
        fresh_db()

    def setUp(self):
        from shared import health
        self.health = health
        health.heartbeat_path().unlink(missing_ok=True)
        self.client = TestClient(app)

    def tearDown(self):
        self.health.heartbeat_path().unlink(missing_ok=True)

    def test_no_bot_signal_is_503_without_login(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.json()["bot"], "нет сигнала")
        self.assertEqual(r.json()["db"], "ok")
        self.assertEqual(r.headers.get("cache-control"), "no-store")

    def test_fresh_signal_is_200(self):
        self.health.beat()
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["bot"], "ok")
        self.assertLessEqual(r.json()["bot_seen_sec"], 5)
        self.assertEqual(self.client.head("/health").status_code, 200)

    def test_old_signal_is_503(self):
        import time
        self.health.beat(time.time() - self.health.stale_after_sec() - 5)
        self.assertEqual(self.client.get("/health").status_code, 503)

    def test_does_not_leak_data(self):
        self.health.beat()
        self.assertEqual(set(self.client.get("/health").json()), {"panel", "db", "bot", "bot_seen_sec"})


class PagesTests(WebTestCase):
    def test_all_pages_ok(self):
        d = self.data
        paths = PAGES + [
            f"/objects/{d['objects'][0]}", f"/objects/{d['objects'][0]}/qr", f"/objects/{d['objects'][0]}/qr?layout=1",
            f"/guards/{d['guards'][0]}", f"/guards/{d['guards'][4]}",
            f"/shifts/{d['shifts']['green']}", f"/shifts/{d['shifts']['red']}", f"/shifts/{d['closed'][0]}",
            f"/incidents/{d['incidents']['sos']}", f"/incidents/{d['incidents']['damage']}",
            "/shifts?date_from=2020-01-01&date_to=2030-12-31", f"/shifts?object_id={d['objects'][1]}&page=1",
            f"/incidents?status=open&kind=sos&guard_id={d['guards'][2]}", "/incidents?date_from=bad&object_id=x",
            f"/reports?object_id={d['objects'][0]}&show=1",
        ]
        for path in paths:
            with self.subTest(path=path):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 200, r.text[:500])
                self.assertIn("<html", r.text[:300])

    def test_russian_dates_and_content(self):
        r = self.client.get("/")
        self.assertIn("На смене", r.text)
        self.assertIn("Ахметов Ерлан Серикович", r.text)
        self.assertRegex(r.text, r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}|\d{2}:\d{2}")
        r = self.client.get("/shifts")
        self.assertRegex(r.text, r"\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}")

    def test_shift_timeline_groups_rounds(self):
        r = self.client.get(f"/shifts/{self.data['shifts']['green']}")
        self.assertIn("Обход: 4 точки", r.text)
        self.assertIn("не подтверждено геолокацией: 1", r.text)
        self.assertIn("Заступил на смену", r.text)
        r = self.client.get(f"/shifts/{self.data['shifts']['red']}")
        self.assertIn("Не ответил до", r.text)
        self.assertIn("Происшествие", r.text)

    def test_important_alerts_filter(self):
        d = self.client.get("/api/alerts?important=1").json()
        self.assertTrue(d["items"])
        self.assertTrue(all(a["severity"] in ("warning", "critical") for a in d["items"]))
        self.assertEqual(self.client.get("/api/alerts?limit=0").json()["items"], [])

    def test_not_found(self):
        r = self.client.get("/objects/999999")
        self.assertEqual(r.status_code, 404)
        self.assertIn("Объект не найден", r.text)
        self.assertEqual(self.client.get("/shifts/999999").status_code, 404)
        self.assertEqual(self.client.get("/incidents/999999").status_code, 404)
        self.assertEqual(self.client.get("/guards/999999").status_code, 404)

    def test_qr_print(self):
        r = self.client.get(f"/objects/{self.data['objects'][0]}/qr")
        self.assertIn("Наведите камеру телефона", r.text)
        self.assertEqual(r.text.count('class="qr-card"'), 4)  # одна из 5 точек выключена
        self.assertIn("<svg", r.text)
        self.assertIn("BOT_USERNAME", r.text)  # предупреждение: имя бота не задано

    def test_media_and_thumbs(self):
        r = self.client.get("/media/selfies/s_red.jpg")
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/thumb/selfies/s_red.jpg")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "image/jpeg")
        self.assertLess(len(r.content), 30000)
        self.assertEqual(self.client.get("/thumb/../test.db").status_code, 404)
        self.assertEqual(self.client.get("/thumb/selfies/missing.jpg").status_code, 404)


class NowTests(WebTestCase):
    def test_1_statuses(self):
        d = self.client.get("/api/now").json()
        by_id = {o["id"]: o for o in d["objects"]}
        o = self.data["objects"]
        self.assertEqual(by_id[o[0]]["status"], "green")
        self.assertEqual(by_id[o[1]]["status"], "yellow")
        self.assertEqual(by_id[o[2]]["status"], "red")
        self.assertEqual(by_id[o[3]]["status"], "grey")
        self.assertNotIn(o[4], by_id)  # неактивный объект без смены не показываем
        k = d["kpi"]
        self.assertEqual(k["on_shift"], 3)
        self.assertEqual(k["guarded"], 3)
        self.assertEqual(k["unguarded"], 1)
        self.assertEqual(k["overdue"], 1)
        self.assertGreaterEqual(k["alerts_24h"], 4)
        self.assertIn("kpi", d["html"])
        self.assertIn("Жумабаев", d["html"]["shifts"])
        shifts = {s["id"]: s for s in d["shifts"]}
        green = shifts[self.data["shifts"]["green"]]
        # за последний интервал 4 отметки, одна без подтверждения геолокацией — засчитано 3 точки
        self.assertEqual((green["cp_done"], green["cp_total"]), (3, 4))

    def test_2_alerts_seen(self):
        d = self.client.get("/api/alerts").json()
        self.assertGreater(d["unseen"], 0)
        self.assertIn("Просмотрено", d["html"])
        unseen = [a for a in d["items"] if not a["seen"]]
        r = self.client.post(f"/api/alerts/{unseen[0]['id']}/seen").json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["unseen"], d["unseen"] - 1)
        self.assertEqual(self.client.post("/api/alerts/seen-all").status_code, 400)  # без max_id нельзя
        max_id = max(a["id"] for a in d["items"])
        r = self.client.post("/api/alerts/seen-all", data={"max_id": str(max_id)}).json()
        self.assertEqual(r["unseen"], 0)
        # тревоги просмотрены -> красного объекта больше нет
        now = self.client.get("/api/now").json()
        self.assertNotIn("red", {o["status"] for o in now["objects"]})
        # форма без JS
        r = self.client.post("/alerts/seen-all", data={"max_id": str(max_id)}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)


class ObjectsTests(WebTestCase):
    def test_object_crud_and_checkpoints(self):
        r = self.client.post("/objects/new", data={"name": "", "radius_m": "300", "round_interval_min": "120"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Укажите название объекта", r.text)
        r = self.client.post("/objects/new", data={
            "name": "Новый склад", "address": "ул. Тестовая, 1", "lat": "43,25", "lon": "76.95",
            "radius_m": "250", "round_interval_min": "60", "active": "1"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        oid = int(re.search(r"/objects/(\d+)", r.headers["location"]).group(1))
        obj = row("SELECT * FROM objects WHERE id = ?", (oid,))
        self.assertAlmostEqual(obj["lat"], 43.25)
        self.assertEqual(obj["round_interval_min"], 60)

        for name in ("Вход", "Склад", "Крыша"):
            r = self.client.post(f"/objects/{oid}/checkpoints", data={"name": name, "lat": "43.2501", "lon": "76.9501"},
                                 follow_redirects=False)
            self.assertEqual(r.status_code, 303)
        cps = rows("SELECT * FROM checkpoints WHERE object_id = ? ORDER BY sort_order", (oid,))
        self.assertEqual([c["name"] for c in cps], ["Вход", "Склад", "Крыша"])
        self.assertTrue(all(re.fullmatch(r"[0-9a-f]{8}", c["code"]) for c in cps))

        self.client.post(f"/objects/{oid}/checkpoints/{cps[2]['id']}/move", data={"dir": "up"})
        names = [c["name"] for c in rows("SELECT name FROM checkpoints WHERE object_id = ? ORDER BY sort_order", (oid,))]
        self.assertEqual(names, ["Вход", "Крыша", "Склад"])

        self.client.post(f"/objects/{oid}/checkpoints/{cps[0]['id']}", data={"name": "Главный вход", "lat": "", "lon": ""})
        cp0 = row("SELECT * FROM checkpoints WHERE id = ?", (cps[0]["id"],))
        self.assertEqual(cp0["name"], "Главный вход")
        self.assertIsNone(cp0["lat"])

        self.client.post(f"/objects/{oid}/checkpoints/{cps[1]['id']}/toggle")
        self.assertEqual(row("SELECT active FROM checkpoints WHERE id = ?", (cps[1]["id"],))["active"], 0)

        old = cps[0]["code"]
        self.client.post(f"/objects/{oid}/checkpoints/{cps[0]['id']}/recode")
        self.assertNotEqual(row("SELECT code FROM checkpoints WHERE id = ?", (cps[0]["id"],))["code"], old)

        r = self.client.post(f"/objects/{oid}", data={"name": "Склад (переименован)", "lat": "200", "lon": "1",
                                                       "radius_m": "250", "round_interval_min": "60"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/objects/{oid}", data={"name": "Склад (переименован)", "lat": "", "lon": "",
                                                       "radius_m": "250", "round_interval_min": "60"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        obj = row("SELECT * FROM objects WHERE id = ?", (oid,))
        self.assertEqual(obj["name"], "Склад (переименован)")
        self.assertEqual(obj["active"], 0)  # чекбокс не отмечен
        page = self.client.get(f"/objects/{oid}")
        self.assertIn("Главный вход", page.text)


class GuardsTests(WebTestCase):
    def test_guard_create_invite_deactivate(self):
        r = self.client.post("/guards/new", data={"full_name": ""})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/guards/new", data={
            "full_name": "Тестов Тест Тестович", "phone": "+7 700 000 00 00", "role": "guard",
            "object_id": str(self.data["objects"][0]), "license_until": "2027-01-05"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        gid = int(re.search(r"/guards/(\d+)", r.headers["location"]).group(1))
        g = row("SELECT * FROM guards WHERE id = ?", (gid,))
        self.assertTrue(g["invite_code"])
        page = self.client.get(f"/guards/{gid}")
        self.assertIn("start=inv_" + g["invite_code"], page.text)
        self.assertIn("<svg", page.text)

        linked = self.data["guards"][0]
        old = row("SELECT invite_code FROM guards WHERE id = ?", (linked,))["invite_code"]
        self.client.post(f"/guards/{linked}/invite")
        g2 = row("SELECT * FROM guards WHERE id = ?", (linked,))
        self.assertIsNone(g2["tg_user_id"])
        self.assertNotEqual(g2["invite_code"], old)

        self.client.post(f"/guards/{gid}/active")
        self.assertEqual(row("SELECT active FROM guards WHERE id = ?", (gid,))["active"], 0)
        self.client.post(f"/guards/{gid}/active")
        self.assertEqual(row("SELECT active FROM guards WHERE id = ?", (gid,))["active"], 1)

        lst = self.client.get("/guards").text
        self.assertIn("просрочено", lst)   # у Жумабаева удостоверение просрочено
        self.assertIn("lic-warn", lst)      # у Петренко меньше 30 дней


class IncidentsTests(WebTestCase):
    def test_status_flow(self):
        iid = self.data["incidents"]["sos"]
        r = self.client.post(f"/incidents/{iid}/status", data={"status": "in_work"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(row("SELECT status FROM incidents WHERE id = ?", (iid,))["status"], "in_work")
        self.assertEqual(row("SELECT seen FROM alerts WHERE kind = 'sos' AND ref_id = ?", (iid,))["seen"], 1)
        r = self.client.post(f"/incidents/{iid}/status", data={"status": "closed", "resolution": ""})
        self.assertEqual(r.status_code, 400)
        r = self.client.post(f"/incidents/{iid}/status", data={"status": "closed", "resolution": "Вызван наряд"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        inc = row("SELECT * FROM incidents WHERE id = ?", (iid,))
        self.assertEqual((inc["status"], inc["resolution"]), ("closed", "Вызван наряд"))
        self.assertIsNotNone(inc["resolved_at"])
        self.client.post(f"/incidents/{iid}/status", data={"status": "new"})
        self.assertIsNone(row("SELECT resolved_at FROM incidents WHERE id = ?", (iid,))["resolved_at"])
        page = self.client.get("/incidents")
        self.assertIn("<audio", page.text)  # голосовое .ogg


class ReportsTests(WebTestCase):
    def test_reports_page_never_crashes(self):
        oid = self.data["objects"][0]
        r = self.client.get(f"/reports?object_id={oid}&date_from=2026-01-01&date_to=2026-12-31&show=1")
        self.assertEqual(r.status_code, 200)
        self.assertTrue("Отчёты пока недоступны" in r.text or "Рейтинг охранников" in r.text)
        r = self.client.get(f"/reports/view?object_id={oid}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<html", r.text.lower())
        self.assertEqual(self.client.get("/reports/view?object_id=999999").status_code, 404)

    def test_rating_new_keys_and_empty_score(self):
        """Ключи рейтинга из reports/: подпись «Не подтверждены», score=None — прочерк, вложенное не в колонках."""
        fake = mock.Mock()
        fake.guard_rating.return_value = [
            {"guard_id": self.data["guards"][0], "full_name": "Первый", "score": 91.5, "shifts": 3,
             "scans_unverified": 2, "verified_pct": 87.5, "level": "отлично",
             "points": {"rounds": 40}, "details": {"scans_checkable": 16, "scans_no_coords": 1}},
            {"guard_id": None, "full_name": "Без данных", "score": None, "shifts": 0,
             "scans_unverified": 0, "verified_pct": None, "level": None, "points": {}, "details": {}},
        ]
        with mock.patch("web.pages.reports._reports_module", return_value=fake):
            r = self.client.get(f"/reports?object_id={self.data['objects'][0]}&show=1")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<th>Не подтверждены</th>", r.text)
        self.assertIn("<th>Уровень</th>", r.text)
        self.assertNotIn("scans_checkable", r.text)
        self.assertIn('title="Нет данных за период">—', r.text)
        self.assertIn("87,5", r.text)


def _fake_render_pdf(html: str, out_path: Path) -> Path:
    """Подмена reports.build.render_pdf: без Chrome, пишет «PDF» с кусочком HTML."""
    out_path = Path(out_path)
    out_path.write_bytes(b"%PDF-1.4 fake " + html[:40].encode("utf-8"))
    return out_path


class RatingReportTests(WebTestCase):
    """Печатный рейтинг охранников: /reports/rating/view и /reports/rating/pdf."""

    def test_rating_view_is_html_document(self):
        r = self.client.get("/reports/rating/view?date_from=2026-01-01&date_to=2026-12-31")
        self.assertEqual(r.status_code, 200)
        self.assertIn("<html", r.text.lower())
        fake = mock.Mock()
        fake.build_rating_html.return_value = "<!DOCTYPE html><html><body>РЕЙТИНГ-ТЕСТ</body></html>"
        with mock.patch("web.pages.reports._reports_module", return_value=fake):
            r = self.client.get("/reports/rating/view?date_from=2026-12-01&date_to=2026-12-18")
        self.assertIn("РЕЙТИНГ-ТЕСТ", r.text)
        fake.build_rating_html.assert_called_once_with("2026-12-01", "2026-12-18")

    def test_rating_view_survives_broken_module(self):
        fake = mock.Mock()
        fake.build_rating_html.side_effect = ValueError("сломалось")
        with mock.patch("web.pages.reports._reports_module", return_value=fake):
            r = self.client.get("/reports/rating/view")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Ошибка построения рейтинга", r.text)
        with mock.patch("web.pages.reports._reports_module", return_value=mock.Mock(spec=[])):
            r = self.client.get("/reports/rating/view")  # старая версия reports/ без функции
        self.assertEqual(r.status_code, 200)
        self.assertIn("<html", r.text.lower())

    def test_rating_pdf_download(self):
        with mock.patch("reports.build.render_pdf", side_effect=_fake_render_pdf) as rp:
            r = self.client.get("/reports/rating/pdf?date_from=2026-12-01&date_to=2026-12-18")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        cd = r.headers["content-disposition"]
        self.assertIn('filename="rating_01.12.2026-18.12.2026.pdf"', cd)
        self.assertIn("filename*=UTF-8''", cd)
        self.assertEqual(Path(rp.call_args.args[1]).name, "rating.pdf")

    def test_rating_pdf_without_chrome_is_clear_page(self):
        from reports.pdf import ChromeNotFoundError
        with mock.patch("reports.build.render_pdf", side_effect=ChromeNotFoundError("chrome.exe не найден")):
            r = self.client.get("/reports/rating/pdf")
        self.assertEqual(r.status_code, 500)
        self.assertIn("<html", r.text[:300])
        self.assertIn("Google Chrome", r.text)
        self.assertIn("CHROME_PATH", r.text)

    def test_client_report_pdf_download(self):
        oid = self.data["objects"][0]
        with mock.patch("reports.build.render_pdf", side_effect=_fake_render_pdf):
            r = self.client.get(f"/reports/pdf?object_id={oid}&date_from=2026-12-01&date_to=2026-12-18")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers["content-type"], "application/pdf")
        self.assertIn(f'filename="report_{oid}_2026-12-01_2026-12-18.pdf"', r.headers["content-disposition"])
        self.assertEqual(self.client.get("/reports/pdf?object_id=999999").status_code, 404)

    def test_rating_buttons_on_reports_page(self):
        fake = mock.Mock()
        fake.guard_rating.return_value = [{"guard_id": self.data["guards"][0], "full_name": "Первый",
                                           "score": 80, "shifts": 2, "level": "хорошо"}]
        with mock.patch("web.pages.reports._reports_module", return_value=fake):
            r = self.client.get("/reports?date_from=2026-12-01&date_to=2026-12-18")
        self.assertIn('href="/reports/rating/pdf?date_from=2026-12-01&amp;date_to=2026-12-18"', r.text)
        self.assertIn('href="/reports/rating/view?date_from=2026-12-01&amp;date_to=2026-12-18"', r.text)
        self.assertIn("Рейтинг (PDF)", r.text)
        self.assertIn("Открыть рейтинг", r.text)
        fake.guard_rating.return_value = []  # нечего печатать — кнопок нет
        with mock.patch("web.pages.reports._reports_module", return_value=fake):
            r = self.client.get("/reports")
        self.assertNotIn("Рейтинг (PDF)", r.text)

    def test_rating_routes_require_login(self):
        anon = TestClient(app, headers=ORIGIN)
        for path in ("/reports/rating/view", "/reports/rating/pdf", "/reports/pdf?object_id=1"):
            with self.subTest(path=path):
                r = anon.get(path, follow_redirects=False)
                self.assertEqual(r.status_code, 303)
                self.assertTrue(r.headers["location"].startswith("/login"))



class DesignUxTests(WebTestCase):
    """Оформление и удобство: тема, подтверждения, понятные ошибки, мобильная карта."""

    WEB = ROOT / "web"

    def test_theme_switch_and_early_theme_script(self):
        anon = TestClient(app, headers=ORIGIN)
        pages = [(anon, "/login")] + [(self.client, p) for p in PAGES]
        for client, path in pages:
            with self.subTest(path=path):
                html = client.get(path).text
                head = html.split("</head>", 1)[0]
                self.assertIn("oxrana.theme", head)  # тема ставится до отрисовки — без «вспышки» светлой
                self.assertIn('data-theme-set="dark"', html)
                self.assertIn('data-theme-set="auto"', html)

    def test_static_versions_are_consistent(self):
        """У каждого статического файла во всех шаблонах один и тот же ?v= (иначе браузер держит старый)."""
        seen: dict[str, set[str]] = {}
        for tpl in (self.WEB / "templates").glob("*.html"):
            for name, ver in re.findall(r"/static/([\w./-]+\.(?:css|js))\?v=(\d+)", tpl.read_text(encoding="utf-8")):
                seen.setdefault(name, set()).add(ver)
        self.assertIn("app.css", seen)
        for name, vers in seen.items():
            self.assertEqual(len(vers), 1, f"{name}: разные версии {vers}")
        self.assertGreaterEqual(int(next(iter(seen["app.css"]))), 21)

    def test_api_now_has_objects_strip(self):
        data = self.client.get("/api/now").json()
        self.assertIn("objects", data["html"])
        self.assertIn("obj-chip", data["html"]["objects"])
        self.assertIn('id="now-objects"', self.client.get("/").text)

    def test_incident_status_counts_ignore_status_filter(self):
        period = "date_from=2000-01-01&date_to=2100-12-31"
        counts = []
        for st in ("", "closed", "new"):
            html = self.client.get(f"/incidents?{period}&status={st}").text
            counts.append(re.findall(r"(Новое|В работе|Закрыто): <b>(\d+)</b>", html))
        self.assertEqual(len(counts[0]), 3)
        self.assertEqual(counts[0], counts[1])
        self.assertEqual(counts[0], counts[2])
        html = self.client.get(f"/incidents?{period}&status=closed").text
        self.assertRegex(html, r'href="/incidents\?date_from=2000-01-01&amp;date_to=2100-12-31"\s+aria-current="true"')

    def test_guard_form_clear_errors(self):
        r = self.client.post("/guards/new", data={"full_name": "Тест Ошибок", "phone": "12",
                                                  "license_until": "31.05.2027"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Дата в формате ГГГГ-ММ-ДД", r.text)
        self.assertIn("Укажите номер полностью", r.text)
        self.assertIn('aria-invalid="true" aria-describedby="err-license_until"', r.text)
        self.assertIn('id="err-phone"', r.text)
        self.assertIsNone(row("SELECT id FROM guards WHERE full_name = 'Тест Ошибок'"))
        r = self.client.post("/guards/new", data={"full_name": "Тест Ошибок", "license_until": "1027-05-31"})
        self.assertIn("похоже на опечатку", r.text)

    def test_error_page_shows_code_and_way_back(self):
        r = self.client.get("/objects/999999")
        self.assertIn('<div class="error-code" aria-hidden="true">404</div>', r.text)
        self.assertIn("Объект не найден", r.text)
        self.assertIn("data-history-back", r.text)

    def test_irreversible_actions_ask_confirmation(self):
        gid = self.data["guards"][0]
        html = self.client.get(f"/guards/{gid}").text
        self.assertIn('data-confirm-title="Деактивировать охранника?"', html)
        html = self.client.get(f"/objects/{self.data['objects'][0]}").text
        self.assertIn('data-confirm-title="Выпустить новый код?"', html)
        self.assertIn('id="confirm-dialog"', html)

    def test_mobile_map_keeps_height_and_print_cut_lines(self):
        css = (self.WEB / "static" / "app.css").read_text(encoding="utf-8")
        # flex: 1 в колонке без высоты схлопывал карту «Сейчас» на телефоне в 0 px
        self.assertIn(".map-now { flex: none; height: 300px;", css)
        self.assertRegex(css, r":root\[data-theme=\"dark\"\]")
        pcss = (self.WEB / "static" / "print.css").read_text(encoding="utf-8")
        # неполный лист 4-на-листе: у последних карточек остаются линии разреза
        self.assertIn(".layout-4 .qr-card:nth-child(odd):not(:last-child) { border-right: 0; }", pcss)


# ======================= регрессии по ревью =======================

class AlertsSeenAllTests(WebTestCase):
    """п.1: «Отметить все» не гасит тревоги, пришедшие после отрисовки ленты."""

    def test_seen_all_respects_max_id(self):
        from shared.alerts import add_alert
        feed = self.client.get("/api/alerts?limit=200").json()
        max_id = max(a["id"] for a in feed["items"])
        late = add_alert("sos", "Новая тревога после отрисовки", object_id=self.data["objects"][0])
        self.assertGreater(late, max_id)
        r = self.client.post("/api/alerts/seen-all", data={"max_id": str(max_id)})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["unseen"], 1)
        self.assertEqual(row("SELECT seen FROM alerts WHERE id = ?", (late,))["seen"], 0)
        self.assertEqual(row("SELECT COUNT(*) AS n FROM alerts WHERE seen = 0 AND id <= ?", (max_id,))["n"], 0)
        for bad in ("", "abc", "-1", HUGE):
            with self.subTest(max_id=bad):
                self.assertEqual(self.client.post("/api/alerts/seen-all", data={"max_id": bad}).status_code, 400)

    def test_seen_all_important_only(self):
        from shared.alerts import add_alert
        info = add_alert("shift_started", "Заступил", severity="info")
        warn = add_alert("round_missed", "Пропущен обход", severity="warning")
        r = self.client.post("/alerts/seen-all", data={"max_id": str(warn), "important": "1"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(row("SELECT seen FROM alerts WHERE id = ?", (warn,))["seen"], 1)
        self.assertEqual(row("SELECT seen FROM alerts WHERE id = ?", (info,))["seen"], 0)


class SecurityTests(WebTestCase):
    """п.2–4, 10: CSRF, XSS в подсказках карты, токен сессии, слабый пароль, 404 без входа."""

    def _bare_client(self) -> TestClient:
        c = TestClient(app)  # без Origin по умолчанию, но с cookie вошедшего диспетчера
        c.cookies = self.client.cookies
        return c

    def test_csrf_requires_same_origin(self):
        c = self._bare_client()
        alert_id = rows("SELECT id FROM alerts ORDER BY id LIMIT 1")[0]["id"]
        iid = self.data["incidents"]["damage"]
        # без Origin и Referer
        self.assertEqual(c.post(f"/api/alerts/{alert_id}/seen").status_code, 403)
        r = c.post(f"/incidents/{iid}/status", data={"status": "closed", "resolution": "x"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(row("SELECT status FROM incidents WHERE id = ?", (iid,))["status"], "in_work")
        self.assertEqual(c.post("/login", data={"password": "test-pass-123"}).status_code, 403)
        # чужой источник, в том числе другой порт того же хоста
        for origin in ("http://evil.example", "http://testserver:8080", "null"):
            with self.subTest(origin=origin):
                r = c.post(f"/api/alerts/{alert_id}/seen", headers={"Origin": origin})
                self.assertEqual(r.status_code, 403)
        r = c.post(f"/api/alerts/{alert_id}/seen", headers={"Referer": "http://evil.example/page"})
        self.assertEqual(r.status_code, 403)
        # свой Origin или свой Referer — проходит
        self.assertEqual(c.post(f"/api/alerts/{alert_id}/seen", headers=ORIGIN).status_code, 200)
        r = c.post(f"/api/alerts/{alert_id}/seen", headers={"Referer": "http://testserver/#alerts"})
        self.assertEqual(r.status_code, 200)
        # GET без Origin работает как раньше
        self.assertEqual(c.get("/").status_code, 200)

    def test_map_tooltips_are_escaped(self):
        static = Path(__file__).resolve().parents[2] / "web" / "static"
        allowed_plain = {"popupHtml(o)", "label"}  # popupHtml экранирует сам; label — только литералы
        for js in sorted(static.glob("*.js")):
            text = js.read_text(encoding="utf-8")
            for m in re.finditer(r"\.bind(?:Tooltip|Popup)\((.+?)\)(?:;|\s*$)", text, re.M):
                arg = m.group(1).split(", {")[0].strip()
                with self.subTest(file=js.name, arg=arg):
                    literal = re.fullmatch(r'"[^"+]*"', arg)
                    self.assertTrue(literal or "esc(" in arg or arg in allowed_plain, arg)
        objects_js = (static / "objects.js").read_text(encoding="utf-8")
        self.assertIn('bindTooltip(esc(n + ". " + c.name))', objects_js)
        self.assertNotIn("innerHTML = \"Клик", objects_js)
        for violet in re.findall(r"violet\([^,]+,\s*(.+?)\);", (static / "shift.js").read_text(encoding="utf-8")):
            self.assertRegex(violet, r'^"[^"]*"$')

    def test_session_token_and_max_age(self):
        from web.common import auth_token
        expected = hmac.new(b"test-secret-key", b"test-pass-123", "sha256").hexdigest()
        self.assertEqual(auth_token(), expected)
        c = TestClient(app, headers=ORIGIN)
        r = c.post("/login", data={"password": "test-pass-123"}, follow_redirects=False)
        cookie = r.headers["set-cookie"]
        self.assertIn("Max-Age=43200", cookie)
        self.assertIn("samesite=lax", cookie.lower())
        self.assertEqual(c.get("/", follow_redirects=False).status_code, 200)
        # сменили SECRET_KEY -> старые входы недействительны
        old = settings.secret_key
        object.__setattr__(settings, "secret_key", "another-secret")
        try:
            self.assertNotEqual(auth_token(), expected)
            self.assertEqual(c.get("/", follow_redirects=False).status_code, 303)
        finally:
            object.__setattr__(settings, "secret_key", old)
        self.assertEqual(c.get("/", follow_redirects=False).status_code, 200)

    def test_weak_password_startup(self):
        from web.__main__ import main, startup_check
        for pw in ("admin", "", "ADMIN", "short7!"):
            with self.subTest(pw=pw):
                ok, msg = startup_check(pw, "127.0.0.1")
                self.assertTrue(ok)
                self.assertIn("ВНИМАНИЕ", msg)
                self.assertTrue(startup_check(pw, "localhost")[0])
                ok, msg = startup_check(pw, "0.0.0.0")
                self.assertFalse(ok)
                self.assertIn("ОТКАЗ", msg)
        self.assertEqual(startup_check("long-enough-pass", "0.0.0.0"), (True, None))
        old = (settings.admin_password, settings.web_host)
        object.__setattr__(settings, "admin_password", "admin")
        object.__setattr__(settings, "web_host", "0.0.0.0")
        try:
            with mock.patch("uvicorn.run") as run, mock.patch("sys.stderr"), \
                    mock.patch("web.__main__.port_is_busy", return_value=False):
                with self.assertRaises(SystemExit) as cm:
                    main()
            self.assertEqual(cm.exception.code, 2)
            run.assert_not_called()
        finally:
            object.__setattr__(settings, "admin_password", old[0])
            object.__setattr__(settings, "web_host", old[1])

    def test_static_404_without_login_is_plain(self):
        anon = TestClient(app, headers=ORIGIN)
        with mock.patch("web.common.unseen_important", side_effect=AssertionError("нет запросов к БД")):
            r = anon.get("/static/nope.css")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(r.headers["content-type"].startswith("text/plain"))
        self.assertNotIn("<nav", r.text)
        self.assertEqual(anon.get("/objects/1", follow_redirects=False).status_code, 303)
        r = self.client.get("/objects/999999")  # с входом — обычная страница ошибки
        self.assertEqual(r.status_code, 404)
        self.assertIn("<html", r.text[:300])


class StatusTests(WebTestCase):
    """п.5 и п.8: тревога красит только свою смену; число запросов не растёт со сменами."""

    def _open_shift(self, guard_idx: int, obj_idx: int, minutes_ago: int = 10) -> int:
        return execute(
            "INSERT INTO shifts (guard_id, object_id, started_at) VALUES (?, ?, ?)",
            (self.data["guards"][guard_idx], self.data["objects"][obj_idx],
             fmt(datetime.now() - timedelta(minutes=minutes_ago))),
        )

    def test_1_alarm_colors_only_own_shift(self):
        second = self._open_shift(3, 2)  # второй охранник на «красном» объекте
        d = self.client.get("/api/now").json()
        shifts = {s["id"]: s for s in d["shifts"]}
        self.assertEqual(shifts[self.data["shifts"]["red"]]["status"], "red")
        self.assertEqual(shifts[second]["status"], "green")
        obj = {o["id"]: o for o in d["objects"]}[self.data["objects"][2]]
        self.assertEqual(obj["status"], "red")  # цвет объекта на карте прежний
        # тревога без смены относится ко всем сменам объекта
        from shared.alerts import add_alert
        add_alert("sos", "SOS вне смены", object_id=self.data["objects"][2])
        shifts = {s["id"]: s for s in self.client.get("/api/now").json()["shifts"]}
        self.assertEqual(shifts[second]["status"], "red")

    def test_2_connections_do_not_grow_with_shifts(self):
        import shared.db
        from web.status import snapshot

        def count() -> int:
            with mock.patch("shared.db.connect", wraps=shared.db.connect) as conn:
                snapshot()
            return conn.call_count

        before = count()
        self._open_shift(4, 0)
        self._open_shift(0, 3)
        self._open_shift(1, 3)
        self.assertEqual(count(), before)
        green = {s["id"]: s for s in snapshot()["shifts"]}[self.data["shifts"]["green"]]
        self.assertEqual((green["cp_done"], green["cp_total"]), (3, 4))

    def test_handlers_do_not_block_event_loop(self):
        from fastapi.routing import APIRoute
        async_ok = {"/login", "/logout", "/favicon.ico"}  # без обращений к БД
        for route in app.routes:
            if isinstance(route, APIRoute) and route.path not in async_ok:
                with self.subTest(path=route.path):
                    self.assertFalse(inspect.iscoroutinefunction(route.endpoint), route.path)


class ShiftsTests(WebTestCase):
    """п.6 и п.7: перерыв в конце смены; сводка журнала в пределах периода."""

    def test_trailing_gap_in_timeline(self):
        r = self.client.get(f"/shifts/{self.data['shifts']['yellow']}")  # отметка 3 ч 10 мин назад, норма 90 мин
        self.assertIn("Нет обхода уже 3 ч", r.text)
        self.assertRegex(r.text, r"Перерывов в обходе: <b>[1-9]")

        at = datetime.now() - timedelta(days=1)
        oid, gid = self.data["objects"][0], self.data["guards"][0]
        sid = execute("INSERT INTO shifts (guard_id, object_id, started_at, ended_at) VALUES (?, ?, ?, ?)",
                      (gid, oid, fmt(at), fmt(at + timedelta(hours=6))))
        cp = rows("SELECT id FROM checkpoints WHERE object_id = ? AND active = 1", (oid,))[0]["id"]
        execute("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, verified)"
                " VALUES (?, ?, ?, ?, 1)", (sid, gid, cp, fmt(at + timedelta(hours=1))))
        r = self.client.get(f"/shifts/{sid}")
        self.assertIn("Перерыв в обходе 5 ч", r.text)
        self.assertIn("До сдачи смены подтверждённых отметок не было", r.text)

        # объект без точек обхода: перерывов нет
        empty = execute("INSERT INTO objects (name, round_interval_min) VALUES ('Без точек', 60)")
        sid = execute("INSERT INTO shifts (guard_id, object_id, started_at, ended_at) VALUES (?, ?, ?, ?)",
                      (gid, empty, fmt(at), fmt(at + timedelta(hours=6))))
        r = self.client.get(f"/shifts/{sid}")
        self.assertNotIn("Перерыв в обходе", r.text)
        self.assertNotIn("Нет обхода", r.text)

    def test_summary_is_clipped_to_period(self):
        from web.common import next_day
        from web.pages.shifts import period_summary
        day = (datetime.now() - timedelta(days=20)).replace(hour=0, minute=0, second=0, microsecond=0)
        d = day.strftime("%Y-%m-%d")
        oid = execute("INSERT INTO objects (name, round_interval_min) VALUES ('Ночной объект', 120)")
        gid = self.data["guards"][0]
        cp = execute("INSERT INTO checkpoints (object_id, name, code) VALUES (?, 'Вход', 'nightcp1')", (oid,))
        sid = execute("INSERT INTO shifts (guard_id, object_id, started_at, ended_at) VALUES (?, ?, ?, ?)",
                      (gid, oid, fmt(day - timedelta(hours=4)), fmt(day + timedelta(hours=8))))
        for h in (-2, 2):  # 22:00 накануне и 02:00 в отчётный день
            execute("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, verified)"
                    " VALUES (?, ?, ?, ?, 1)", (sid, gid, cp, fmt(day + timedelta(hours=h))))
            execute("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status)"
                    " VALUES (?, ?, ?, ?, 'missed')",
                    (sid, gid, fmt(day + timedelta(hours=h, minutes=30)), fmt(day + timedelta(hours=h, minutes=35))))
        where = "s.started_at < ? AND (s.ended_at IS NULL OR s.ended_at >= ?) AND s.object_id = ?"
        summ = period_summary(where, (next_day(d), d, oid), d, next_day(d))
        self.assertEqual(summ["shifts"], 1)
        self.assertAlmostEqual(summ["minutes"], 480, delta=0.5)
        self.assertEqual((summ["scans"], summ["awake_missed"]), (1, 1))
        r = self.client.get(f"/shifts?date_from={d}&date_to={d}&object_id={oid}")
        self.assertIn("Отработано: <b>8 ч</b>", r.text)
        self.assertIn("Отметок точек: <b>1</b>", r.text)
        # весь период смены: 12 часов и обе отметки
        prev = (day - timedelta(days=1)).strftime("%Y-%m-%d")
        summ = period_summary(where, (next_day(d), prev, oid), prev, next_day(d))
        self.assertAlmostEqual(summ["minutes"], 720, delta=0.5)
        self.assertEqual(summ["scans"], 2)


class BadInputTests(WebTestCase):
    """п.9: огромные id и даты дают 404/значения по умолчанию, а не 500."""

    def test_huge_ids_are_404(self):
        for path in (f"/objects/{HUGE}", f"/guards/{HUGE}", f"/shifts/{HUGE}", f"/incidents/{HUGE}",
                     f"/objects/{HUGE}/qr"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
        for path in (f"/api/alerts/{HUGE}/seen", f"/alerts/{HUGE}/seen", f"/objects/{HUGE}/checkpoints",
                     f"/incidents/{HUGE}/status", f"/guards/{HUGE}/active"):
            with self.subTest(path=path):
                self.assertEqual(self.client.post(path, data={"status": "closed"}).status_code, 404)
        r = self.client.post(f"/api/alerts/{HUGE}/seen")
        self.assertEqual(r.headers["content-type"], "application/json")
        oid = self.data["objects"][0]
        r = self.client.get(f"/objects/{oid}/qr?cp={HUGE}")
        self.assertEqual(r.status_code, 200)

    def test_form_numbers_and_dates(self):
        from web.common import f_float, f_int, next_day, parse_period
        for v in ("inf", "-inf", "1e400", "nan", "abc", HUGE + "e9"):
            with self.subTest(v=v):
                self.assertIsNone(f_int({"x": v}, "x"))
                if v != HUGE + "e9":  # конечное число: f_float вернёт его, диапазон проверяет форма
                    self.assertIsNone(f_float({"x": v}, "x"))
        self.assertEqual(f_int({"x": "12,7"}, "x"), 12)
        default = parse_period(None, None)
        self.assertEqual(parse_period("0001-01-01", "9999-12-31"), default)
        self.assertEqual(next_day("9999-12-31"), next_day(datetime.now().strftime("%Y-%m-%d")))
        self.assertEqual(next_day("2026-12-31"), "2027-01-01")
        oid = self.data["objects"][0]
        r = self.client.post("/objects/new", data={"name": "Бесконечность", "lat": "inf", "lon": "1e400",
                                                   "radius_m": "1e400", "round_interval_min": "inf"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/guards/new", data={"full_name": "Тест Переполнения", "object_id": HUGE + "0"},
                             follow_redirects=False)
        self.assertIn(r.status_code, (303, 400))
        for path in ("/shifts?date_from=0001-01-01&date_to=9999-12-31", "/shifts?date_to=9999-12-31",
                     "/incidents?date_from=0001-01-01&date_to=9999-12-31",
                     f"/reports?object_id={oid}&date_from=0001-01-01&date_to=9999-12-31&show=1",
                     f"/shifts?page={HUGE}&object_id={HUGE}&guard_id={HUGE}"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)


class SmallFixesTests(WebTestCase):
    """п.11 и п.12."""

    def test_take_in_work_keeps_resolution(self):
        iid = row("SELECT id FROM incidents WHERE kind = 'intruder'")["id"]
        execute("UPDATE incidents SET resolution = 'Черновик: вызвать наряд' WHERE id = ?", (iid,))
        r = self.client.post(f"/incidents/{iid}/status", data={"status": "in_work", "back": "/incidents"},
                             follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        inc = row("SELECT status, resolution FROM incidents WHERE id = ?", (iid,))
        self.assertEqual((inc["status"], inc["resolution"]), ("in_work", "Черновик: вызвать наряд"))
        # из карточки поле есть: пустое значение очищает резолюцию
        self.client.post(f"/incidents/{iid}/status", data={"status": "in_work", "resolution": ""})
        self.assertIsNone(row("SELECT resolution FROM incidents WHERE id = ?", (iid,))["resolution"])

    def test_qr_layout_switch_keeps_cp(self):
        oid = self.data["objects"][0]
        cp = rows("SELECT id FROM checkpoints WHERE object_id = ? AND active = 1 ORDER BY sort_order, id",
                  (oid,))[1]["id"]
        r = self.client.get(f"/objects/{oid}/qr?cp={cp}")
        self.assertEqual(r.text.count('class="qr-card"'), 1)
        self.assertIn(f'href="?layout=1&amp;cp={cp}"', r.text)
        self.assertIn(f'href="?layout=4&amp;cp={cp}"', r.text)
        r = self.client.get(f"/objects/{oid}/qr?layout=1&cp={cp}")
        self.assertEqual(r.text.count('class="qr-card"'), 1)
        r = self.client.get(f"/objects/{oid}/qr?layout=1")
        self.assertEqual(r.text.count('class="qr-card"'), 4)
        self.assertIn('href="?layout=4"', r.text)



# ======================= регрессии по QA-прогону =======================

def _login(client: TestClient) -> None:
    r = client.post("/login", data={"password": "test-pass-123"}, follow_redirects=False)
    assert r.status_code == 303, r.status_code


class QAIncidentsAndFormsTests(WebTestCase):
    """QA п.1, 2, 7, 13."""

    def test_open_incidents_ignore_default_period(self):
        oid = self.data["objects"][3]
        old = fmt(datetime.now() - timedelta(days=60))
        iid = execute("INSERT INTO incidents (guard_id, object_id, created_at, kind, text, status)"
                      " VALUES (?, ?, ?, 'other', 'Старое незакрытое происшествие', 'in_work')",
                      (self.data["guards"][3], oid, old))
        objects_page = self.client.get("/objects").text
        self.assertRegex(objects_page, rf'/incidents\?object_id={oid}&(amp;)?status=open')
        r = self.client.get(f"/incidents?object_id={oid}&status=open")
        self.assertIn("Старое незакрытое происшествие", r.text)
        self.assertIn("За всё время", r.text)
        # явный период и обычный список по-прежнему ограничены периодом
        self.assertNotIn("Старое незакрытое", self.client.get(f"/incidents?object_id={oid}").text)
        today = datetime.now().strftime("%Y-%m-%d")
        r = self.client.get(f"/incidents?object_id={oid}&status=open&date_from={today}&date_to={today}")
        self.assertNotIn("Старое незакрытое", r.text)
        execute("DELETE FROM incidents WHERE id = ?", (iid,))

    def test_checkpoint_coordinate_typo_is_an_error(self):
        oid = self.data["objects"][0]
        cp = rows("SELECT * FROM checkpoints WHERE object_id = ? AND lat IS NOT NULL", (oid,))[0]
        r = self.client.post(f"/objects/{oid}/checkpoints/{cp['id']}",
                             data={"name": cp["name"], "lat": "43,2501,5", "lon": "76.95.02"})
        self.assertIn("Широта точки — число", r.text)  # редирект на карточку с сообщением
        saved = row("SELECT lat, lon FROM checkpoints WHERE id = ?", (cp["id"],))
        self.assertEqual((saved["lat"], saved["lon"]), (cp["lat"], cp["lon"]))
        r = self.client.post(f"/objects/{oid}/checkpoints/{cp['id']}",
                             data={"name": cp["name"], "lat": "43.25", "lon": "76.95.02"})
        self.assertIn("Долгота точки — число", r.text)
        n = row("SELECT COUNT(*) AS n FROM checkpoints WHERE object_id = ?", (oid,))["n"]
        self.client.post(f"/objects/{oid}/checkpoints", data={"name": "Опечатка", "lat": "43..1", "lon": "76.9"})
        self.assertEqual(row("SELECT COUNT(*) AS n FROM checkpoints WHERE object_id = ?", (oid,))["n"], n)
        # запятая как десятичный разделитель — допустима
        self.client.post(f"/objects/{oid}/checkpoints/{cp['id']}", data={"name": cp["name"], "lat": "43,25",
                                                                          "lon": " 76,95 "})
        saved = row("SELECT lat, lon FROM checkpoints WHERE id = ?", (cp["id"],))
        self.assertEqual((saved["lat"], saved["lon"]), (43.25, 76.95))

    def test_form_errors_keep_side_blocks_and_typed_text(self):
        oid = self.data["objects"][0]
        r = self.client.post(f"/objects/{oid}", data={"name": "", "radius_m": "300", "round_interval_min": "120"})
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("Смен на объекте ещё не было", r.text)
        self.assertNotIn("Нет охранников с этим основным объектом", r.text)
        self.assertIn("Ахметов", r.text)
        gid = self.data["guards"][0]
        r = self.client.post(f"/guards/{gid}", data={"full_name": ""})
        self.assertEqual(r.status_code, 400)
        self.assertNotIn("Смен ещё не было", r.text)
        iid = self.data["incidents"]["damage"]
        r = self.client.post(f"/incidents/{iid}/status", data={"status": "bogus", "resolution": "Мой черновик"})
        self.assertEqual(r.status_code, 400)
        self.assertIn(">Мой черновик</textarea>", r.text)

    def test_guard_page_get_does_not_create_invite(self):
        gid = execute("INSERT INTO guards (full_name, role) VALUES ('Без приглашения', 'guard')")
        r = self.client.get(f"/guards/{gid}")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(row("SELECT invite_code FROM guards WHERE id = ?", (gid,))["invite_code"])
        self.assertIn("Создать приглашение", r.text)
        r = self.client.post(f"/guards/{gid}/invite")
        code = row("SELECT invite_code FROM guards WHERE id = ?", (gid,))["invite_code"]
        self.assertTrue(code)
        self.assertIn("Приглашение создано", r.text)
        self.assertIn("start=inv_" + code, r.text)

    def test_media_is_private_cache(self):
        r = self.client.get("/media/selfies/s_red.jpg")
        self.assertEqual(r.status_code, 200)
        self.assertIn("private", r.headers.get("cache-control", ""))


class QALoginTests(unittest.TestCase):
    """QA п.3 и п.8: перебор пароля, выход отзывает cookie, Secure-cookie по WEB_HTTPS."""

    @classmethod
    def setUpClass(cls):
        fresh_db()

    def setUp(self):
        from web.security import login_limiter
        self.limiter = login_limiter
        self.limiter.reset()
        self.clock = mock.patch.object(self.limiter, "clock", side_effect=lambda: self.now)
        self.now = 1000.0
        self.clock.start()
        self.delay = mock.patch("web.pages.auth.FAIL_DELAY_S", 0)
        self.delay.start()

    def tearDown(self):
        self.clock.stop()
        self.delay.stop()
        self.limiter.reset()

    def test_brute_force_is_blocked_per_ip(self):
        c = TestClient(app, headers=ORIGIN)
        codes = [c.post("/login", data={"password": f"wrong{i}"}).status_code for i in range(5)]
        self.assertEqual(codes, [401, 401, 401, 401, 429])
        r = c.post("/login", data={"password": "test-pass-123"}, follow_redirects=False)
        self.assertEqual(r.status_code, 429)  # даже верный пароль, пока блок
        self.assertIn("Слишком много неудачных попыток", r.text)
        self.assertEqual(r.headers["retry-after"], "300")
        self.now += 301
        self.assertEqual(c.post("/login", data={"password": "test-pass-123"}, follow_redirects=False).status_code, 303)

    def test_success_resets_counter(self):
        c = TestClient(app, headers=ORIGIN)
        for _ in range(4):
            self.assertEqual(c.post("/login", data={"password": "nope"}).status_code, 401)
        _login(c)
        for _ in range(4):
            self.assertEqual(c.post("/login", data={"password": "nope"}).status_code, 401)

    def test_global_limit(self):
        from web.security import LoginLimiter
        t = [0.0]
        lim = LoginLimiter(per_ip=5, total=30, clock=lambda: t[0])
        for i in range(30):
            self.assertEqual(lim.retry_after(f"10.0.0.{i}"), 0)
            lim.failure(f"10.0.0.{i}")
        self.assertGreater(lim.retry_after("192.168.1.1"), 0)  # новый адрес тоже ждёт
        t[0] += 301
        self.assertEqual(lim.retry_after("192.168.1.1"), 0)
        for _ in range(4):
            lim.failure("1.1.1.1")
            t[0] += 100  # неудачи вне 5-минутного окна не копятся
        self.assertEqual(lim.retry_after("1.1.1.1"), 0)

    def test_logout_revokes_copied_cookie(self):
        a = TestClient(app, headers=ORIGIN)
        _login(a)
        stolen = TestClient(app, headers=ORIGIN)
        stolen.cookies = dict(a.cookies)
        other = TestClient(app, headers=ORIGIN)  # второй диспетчер на другом компьютере
        _login(other)
        self.assertEqual(stolen.get("/", follow_redirects=False).status_code, 200)
        a.post("/logout")
        self.assertEqual(stolen.get("/", follow_redirects=False).status_code, 303)
        self.assertEqual(stolen.get("/api/now").status_code, 401)
        self.assertEqual(other.get("/", follow_redirects=False).status_code, 200)

    def test_https_only_cookie_option(self):
        from starlette.middleware.sessions import SessionMiddleware

        from web.security import https_only
        with mock.patch.dict(os.environ, {"WEB_HTTPS": "1"}):
            self.assertTrue(https_only())
        with mock.patch.dict(os.environ, {"WEB_HTTPS": ""}):
            self.assertFalse(https_only())
        mw = next(m for m in app.user_middleware if m.cls is SessionMiddleware)
        self.assertEqual(mw.kwargs["https_only"], https_only())


class QAHttpTests(WebTestCase):
    """QA п.6, 9, 10, 12."""

    def test_security_headers(self):
        anon = TestClient(app, headers=ORIGIN)
        for client, path in ((self.client, "/"), (self.client, "/api/now"), (anon, "/login"),
                             (anon, "/api/now"), (self.client, "/static/app.css")):
            with self.subTest(path=path):
                h = client.get(path, follow_redirects=False).headers
                self.assertEqual(h["x-frame-options"], "DENY")
                self.assertEqual(h["content-security-policy"], "frame-ancestors 'none'")
                self.assertEqual(h["x-content-type-options"], "nosniff")
                self.assertEqual(h["referrer-policy"], "same-origin")
        h = self.client.get(f"/reports/view?object_id={self.data['objects'][0]}").headers
        self.assertEqual(h["x-frame-options"], "SAMEORIGIN")  # отчёт показывается во iframe на /reports
        self.assertEqual(h["content-security-policy"], "frame-ancestors 'self'")

    def test_head_works_on_get_routes(self):
        for path in ("/", "/objects", f"/shifts/{self.data['shifts']['green']}", "/api/now", "/api/alerts",
                     "/static/app.css", "/login"):
            with self.subTest(path=path):
                r = self.client.head(path)
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.content, b"")
        anon = TestClient(app, headers=ORIGIN)
        self.assertEqual(anon.head("/", follow_redirects=False).status_code, 303)
        self.assertEqual(anon.head("/api/now").status_code, 401)

    def test_bad_windows_paths_are_404(self):
        anon = TestClient(app, headers=ORIGIN)
        paths = ["/static/" + "a" * 3000, '/static/a"><img>.css', "/static/app.css::$DATA",
                 '/media/incidents/a"><img>.jpg', "/media/" + "b" * 3000, "/media/selfies/s_red.jpg::$DATA",
                 "/thumb/selfies::$DATA", "/thumb/selfies/s_red.jpg:Zone.Identifier", '/thumb/a"<>.jpg',
                 "/thumb/" + "c" * 3000, "/media/con.jpg", "/media/selfies/s_red.jpg:Zone.Identifier"]
        for client in (self.client, anon):
            for path in paths:
                with self.subTest(path=path[:40], authed=client is self.client):
                    r = client.get(path, follow_redirects=False)  # 500 поднял бы исключение в TestClient
                    if client is anon and not path.startswith("/static/"):
                        self.assertEqual(r.status_code, 303)  # без входа /media и /thumb ведут на вход
                    else:
                        self.assertEqual(r.status_code, 404)
        r = anon.get("/static/" + "a" * 3000)
        self.assertTrue(r.headers["content-type"].startswith("text/plain"))

    def test_text_is_sanitized(self):
        from web.common import f_str
        self.assertEqual(f_str({"x": "  a\x00b\u202ec\u2066d\x07\r\ne\tf\x85 "}, "x"), "abcd\ne\tf")
        r = self.client.post("/objects/new", data={"name": "Склад\u202e\x00 №1", "radius_m": "300",
                                                   "round_interval_min": "120"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        oid = int(re.search(r"/objects/(\d+)", r.headers["location"]).group(1))
        self.assertEqual(row("SELECT name FROM objects WHERE id = ?", (oid,))["name"], "Склад №1")

    def test_invalid_utf8_form_is_rejected(self):
        before = row("SELECT COUNT(*) AS n FROM objects")["n"]
        for body in (b"name=%FF%FE&radius_m=300&round_interval_min=120",
                     b"name=\xff\xfe\xfd&radius_m=300&round_interval_min=120"):
            with self.subTest(body=body):
                r = self.client.post("/objects/new", content=body,
                                     headers={"content-type": "application/x-www-form-urlencoded"})
                self.assertEqual(r.status_code, 400)
                self.assertIn("кодировке", r.text)
        self.assertEqual(row("SELECT COUNT(*) AS n FROM objects")["n"], before)
        # обычная кириллица в %XX проходит
        r = self.client.post("/objects/new", data={"name": "Объект ёЁ", "radius_m": "300",
                                                   "round_interval_min": "120"}, follow_redirects=False)
        self.assertEqual(r.status_code, 303)


class QALayoutTests(WebTestCase):
    """QA п.4, 5, 11 — разметка и стили (живую вёрстку проверяли в браузере)."""

    def test_long_checkpoint_name_on_qr(self):
        oid = self.data["objects"][0]
        long_name = "Очень длинное название точки обхода " * 3  # ~110 символов
        execute("INSERT INTO checkpoints (object_id, name, code) VALUES (?, ?, 'longname1')", (oid, long_name.strip()))
        r = self.client.get(f"/objects/{oid}/qr")
        self.assertIn('class="qr-name qr-name-xlong"', r.text)
        css = (Path(__file__).resolve().parents[2] / "web" / "static" / "print.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.qr-card \{[^}]*overflow: hidden")
        self.assertRegex(css, r"\.qr-name \{ -webkit-line-clamp: 3; \}")
        self.assertRegex(css, r"\.qr-card > \* \{ flex: none;")
        self.assertIn(".qr-name.qr-name-xlong { font-size: 12pt;", css)  # специфичнее, чем .qr-name ниже по файлу

    def test_css_overflow_rules(self):
        css = (Path(__file__).resolve().parents[2] / "web" / "static" / "app.css").read_text(encoding="utf-8")
        # anywhere на ячейках рвал обычные слова в узком окне — переносы даёт фильтр |wb
        self.assertNotRegex(css, r"\.table td \{[^}]*overflow-wrap: anywhere")
        self.assertIn(".seg-opt { position: relative; }", css)
        self.assertRegex(css, r"\.seg-opt input \{[^}]*inset: 0")



class VerifiedRoundsTests(WebTestCase):
    """Обход засчитывается только по отметкам verified = 1 — то же правило, что в фоновом контроле."""

    def _scan(self, sid: int, gid: int, cp: int, when: datetime, verified: int) -> None:
        execute("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, verified)"
                " VALUES (?, ?, ?, ?, ?)", (sid, gid, cp, fmt(when), verified))

    def test_1_photo_of_qr_from_home_is_not_a_round(self):
        oid, gid = self.data["objects"][3], self.data["guards"][3]  # «Автостоянка №3», интервал 120 мин
        now = datetime.now()
        sid = execute("INSERT INTO shifts (guard_id, object_id, started_at) VALUES (?, ?, ?)",
                      (gid, oid, fmt(now - timedelta(hours=3))))
        cps = [c["id"] for c in rows("SELECT id FROM checkpoints WHERE object_id = ? AND active = 1", (oid,))]
        for cp in cps:  # «фото QR-кода из дома»: отметки без геолокации 10 минут назад
            self._scan(sid, gid, cp, now - timedelta(minutes=10), 0)

        d = self.client.get("/api/now").json()
        sh = {s["id"]: s for s in d["shifts"]}[sid]
        self.assertEqual(sh["status"], "yellow")
        self.assertIsNone(sh["last_scan_at"])
        self.assertEqual((sh["cp_done"], sh["unverified_since"]), (0, len(cps)))
        self.assertGreaterEqual(sh["overdue_min"], 59)
        self.assertEqual({o["id"]: o for o in d["objects"]}[oid]["status"], "yellow")
        self.assertIn(f"отмечено без подтверждения: {len(cps)}", d["html"]["shifts"])

        page = self.client.get(f"/shifts/{sid}").text
        self.assertIn("Нет обхода уже 3 ч", page)
        self.assertIn(f"Отметок без подтверждения за это время: {len(cps)}", page)
        self.assertIn("Отметки без подтверждения — обход не засчитан", page)
        self.assertIn(f"Без подтверждения: <b>{len(cps)}</b>", page)
        self.assertIn(f"Точек посещено: <b>0/{len(cps)}</b>", page)

        # подтверждённая отметка возвращает зелёный, старые неподтверждённые больше не «висят»
        self._scan(sid, gid, cps[0], now - timedelta(minutes=5), 1)
        sh = {s["id"]: s for s in self.client.get("/api/now").json()["shifts"]}[sid]
        self.assertEqual(sh["status"], "green")
        self.assertEqual((sh["cp_done"], sh["unverified_since"]), (1, 0))
        self.assertEqual(sh["last_scan_at"], fmt(now - timedelta(minutes=5)))
        execute("UPDATE shifts SET ended_at = ? WHERE id = ?", (fmt(now), sid))

    def test_2_gaps_ignore_unverified_scans(self):
        oid, gid = self.data["objects"][0], self.data["guards"][4]  # интервал 120 мин
        cp = rows("SELECT id FROM checkpoints WHERE object_id = ? AND active = 1", (oid,))[0]["id"]
        start = datetime.now() - timedelta(days=2)
        sid = execute("INSERT INTO shifts (guard_id, object_id, started_at, ended_at) VALUES (?, ?, ?, ?)",
                      (gid, oid, fmt(start), fmt(start + timedelta(hours=5))))
        for h, ok in ((1, 1), (2, 0), (3, 0), (4, 1)):  # между подтверждёнными — 3 часа
            self._scan(sid, gid, cp, start + timedelta(hours=h), ok)
        page = self.client.get(f"/shifts/{sid}").text
        self.assertIn("Перерыв в обходе 3 ч", page)
        self.assertIn("Отметок без подтверждения за это время: 2", page)
        self.assertRegex(page, r"Перерывов в обходе: <b>1</b>")
        self.assertIn("Отметок: <b>2</b>", page)

        # журнал смен: подтверждённые отдельно от неподтверждённых
        from web.common import next_day
        from web.pages.shifts import period_summary
        day = start.strftime("%Y-%m-%d")
        where = "s.started_at < ? AND (s.ended_at IS NULL OR s.ended_at >= ?) AND s.id = ?"
        summ = period_summary(where, (next_day(day), day, sid), day, next_day(day))
        self.assertEqual((summ["scans"], summ["scans_unverified"]), (2, 2))
        lst = self.client.get(f"/shifts?date_from={day}&date_to={day}&guard_id={gid}").text
        self.assertIn("+2 без подтв.", lst)
        self.assertIn("Без подтверждения: <b>2</b>", lst)

    def test_3_cards_show_verified_scans(self):
        oid = self.data["objects"][0]
        green = self.data["shifts"]["green"]
        ok = row("SELECT COUNT(*) AS n FROM checkpoint_scans WHERE shift_id = ? AND verified = 1", (green,))["n"]
        page = self.client.get(f"/objects/{oid}").text
        # последние смены объекта: подтверждённые отметки и отдельно «без подтв.»
        self.assertIn(f'идёт · отметок {ok} <span class="text-warn">+1 без подтв.</span>', page)
        cp = self.data["checkpoints"][oid][2]  # у этой точки есть отметка без геолокации
        unv = row("SELECT COUNT(*) AS n FROM checkpoint_scans WHERE checkpoint_id = ? AND verified = 0", (cp,))["n"]
        self.assertGreater(unv, 0)
        self.assertIn(f"без подтв.: {unv}</span>", page)
        page = self.client.get(f"/guards/{self.data['guards'][0]}").text
        self.assertIn(f'<td data-label="Отметок">{ok} <span class="small text-warn"', page)


    def test_long_words_get_soft_breaks(self):
        from markupsafe import Markup

        from web.common import soft_wrap
        self.assertEqual(soft_wrap("Сейткалиев Арман Болатович"), "Сейткалиев Арман Болатович")
        self.assertEqual(soft_wrap("неудовлетворительно"), "неудовлетворительно")  # 19 символов — без разрывов
        w = soft_wrap("ТОО «Сверхдлинноеназваниеклиента<b>без</b>пробелов»")
        self.assertIsInstance(w, Markup)
        self.assertIn("<wbr>", w)
        self.assertNotIn("<b>", w)  # экранирование сохраняется
        self.assertEqual(str(w).replace("<wbr>", ""), str(Markup.escape("ТОО «Сверхдлинноеназваниеклиента<b>без</b>пробелов»")))
        execute("UPDATE objects SET client_name = 'ТОО«Сверхдлинноеназваниеклиентабезпробела»' WHERE id = ?",
                (self.data["objects"][1],))
        page = self.client.get("/objects").text
        expected = str(soft_wrap("ТОО«Сверхдлинноеназваниеклиентабезпробела»"))
        self.assertEqual(expected.count("<wbr>"), 3)
        self.assertIn(expected, page)


if __name__ == "__main__":
    unittest.main()


class MapAssetsTests(WebTestCase):
    """Карта: Leaflet с нашего сервера (без внешнего CDN), подложка через map.js.

    Серверы OpenStreetMap без заголовка Referer отдают вместо карты картинку «Access blocked»,
    а панель шлёт Referrer-Policy: same-origin. Поэтому у картинок карты своя политика
    strict-origin-when-cross-origin — она задана в map.js.
    """

    def test_map_pages_use_local_leaflet(self):
        oid = row("SELECT id FROM objects ORDER BY id LIMIT 1")["id"]
        sid = row("SELECT id FROM shifts ORDER BY id LIMIT 1")["id"]
        for path in ("/", f"/objects/{oid}", f"/shifts/{sid}"):
            with self.subTest(path=path):
                html = self.client.get(path).text
                self.assertIn("/static/vendor/leaflet/leaflet.js", html)
                self.assertIn("/static/vendor/leaflet/leaflet.css", html)
                self.assertIn("/static/map.js", html)
                self.assertNotIn("unpkg.com", html)

    def test_vendor_files_served_and_match_integrity(self):
        import base64
        import hashlib
        html = self.client.get("/").text
        for name in ("leaflet.js", "leaflet.css"):
            with self.subTest(name=name):
                r = self.client.get(f"/static/vendor/leaflet/{name}")
                self.assertEqual(r.status_code, 200)
                sri = "sha256-" + base64.b64encode(hashlib.sha256(r.content).digest()).decode()
                self.assertIn(f'integrity="{sri}"', html)
        self.assertEqual(self.client.get("/static/vendor/leaflet/images/layers.png").status_code, 200)

    def test_tiles_send_origin_referrer(self):
        js = self.client.get("/static/map.js").text
        self.assertIn('"strict-origin-when-cross-origin"', js)
        self.assertIn("referrerPolicy: REFERRER", js)
        self.assertNotIn("{s}.tile.openstreetmap.org", js)
        for name in ("now.js", "objects.js", "shift.js"):
            with self.subTest(name=name):
                self.assertIn("OxMap.base(map)", self.client.get(f"/static/{name}").text)
