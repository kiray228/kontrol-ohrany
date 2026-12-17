"""Очистка рабочих данных: всё удаляется, копия базы и фотографий остаётся, бот должен быть остановлен."""
import contextlib
import gzip
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="oxrana_core_"), "t.db")
os.environ["MEDIA_DIR"] = os.path.join(os.path.dirname(os.environ["DB_PATH"]), "media")

from scripts import reset_data, seed_demo  # noqa: E402
from shared.config import settings  # noqa: E402
from shared.db import get_conn, init_db, now  # noqa: E402


def setUpModule() -> None:
    """Тесты пересоздают и стирают базу: работать можно только во временной папке."""
    tmp = Path(tempfile.gettempdir()).resolve()
    for path in (Path(settings.db_path), Path(settings.media_dir)):
        if tmp not in path.resolve().parents:
            raise RuntimeError(f"Тесты очистки отказались работать: {path} не во временной папке.")


def quiet(fn, *args):
    with contextlib.redirect_stdout(io.StringIO()):
        return fn(*args)


class ResetDataTest(unittest.TestCase):
    def setUp(self) -> None:
        init_db()
        quiet(seed_demo.main, ["--days", "3"])
        with get_conn() as c:
            inc = c.execute("SELECT id FROM incidents LIMIT 1").fetchone()[0]
            c.execute("INSERT INTO incident_events (incident_id, action, by_name, created_at)"
                      " VALUES (?, 'work', 'Диспетчер', ?)", (inc, now()))
            c.execute("INSERT INTO dispatch_outbox (created_at, text) VALUES (?, 'тест')", (now(),))
            c.execute("INSERT INTO fsm_state (key, state, updated_at) VALUES ('fsm:1:1:default', 'X:y', ?)",
                      (now(),))
        self.media = Path(settings.media_dir)
        (self.media / "selfies").mkdir(parents=True, exist_ok=True)
        (self.media / "selfies" / "test.jpg").write_bytes(b"jpg")
        self.backups = Path(tempfile.mkdtemp(prefix="oxrana_reset_bk_"))

    def total(self) -> int:
        return sum(quiet(reset_data.counts).values())

    def test_dry_run_deletes_nothing(self) -> None:
        before = self.total()
        self.assertGreater(before, 0)
        self.assertEqual(quiet(reset_data.main, ["--backup-dir", str(self.backups)]), 1)
        self.assertEqual(self.total(), before)
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_wipe_with_backup(self) -> None:
        with get_conn() as c:
            shifts_before = c.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        self.assertEqual(quiet(reset_data.main, ["--yes", "--backup-dir", str(self.backups)]), 0)
        self.assertEqual(self.total(), 0)
        self.assertEqual(reset_data.media_files(self.media), [])
        self.assertTrue((self.media / "selfies").is_dir(), "папки для фото остаются")
        db_copy = next(self.backups.glob("oxrana-*.db.gz"))
        restored = self.backups / "restored.db"
        restored.write_bytes(gzip.open(db_copy).read())
        conn = sqlite3.connect(restored)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM shifts").fetchone()[0], shifts_before)
        finally:
            conn.close()
        self.assertTrue(list(self.backups.glob("media-*.tar.gz")))
        # Новые записи после очистки начинаются с id 1
        with get_conn() as c:
            c.execute("INSERT INTO objects (name, address, lat, lon, created_at) VALUES ('Новый', '', 0, 0, ?)",
                      (now(),))
            self.assertEqual(c.execute("SELECT MAX(id) FROM objects").fetchone()[0], 1)

    def test_refuses_while_bot_runs(self) -> None:
        from bot.main import single_instance_lock
        lock = single_instance_lock()
        try:
            self.assertEqual(quiet(reset_data.main, ["--yes", "--backup-dir", str(self.backups)]), 2)
        finally:
            lock.close()
        self.assertGreater(self.total(), 0)

    def test_unknown_table_stops(self) -> None:
        with get_conn() as c:
            c.execute("CREATE TABLE extra_test (id INTEGER)")
        try:
            with self.assertRaises(SystemExit):
                quiet(reset_data.counts)
        finally:
            with get_conn() as c:
                c.execute("DROP TABLE extra_test")


if __name__ == "__main__":
    unittest.main()
