"""Сигнал жизни бота (shared/health.py): запись, возраст, порог «нет сигнала»."""
import os
import tempfile
import time
import unittest

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="oxrana_core_"), "t.db")
os.environ["MEDIA_DIR"] = os.path.join(os.path.dirname(os.environ["DB_PATH"]), "media")

from shared import health  # noqa: E402
from shared.config import settings  # noqa: E402


class HealthTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(str(health.heartbeat_path()).startswith(tempfile.gettempdir()),
                        "тест должен писать сигнал во временную папку")
        health.heartbeat_path().unlink(missing_ok=True)

    def test_no_signal(self) -> None:
        self.assertIsNone(health.bot_age_sec())
        self.assertFalse(health.bot_alive())

    def test_fresh_and_stale(self) -> None:
        now = time.time()
        health.beat(now - 10)
        self.assertAlmostEqual(health.bot_age_sec(now), 10, delta=1)
        self.assertTrue(health.bot_alive(now))
        health.beat(now - health.stale_after_sec() - 1)
        self.assertFalse(health.bot_alive(now))

    def test_garbage_file_means_no_signal(self) -> None:
        health.heartbeat_path().parent.mkdir(parents=True, exist_ok=True)
        health.heartbeat_path().write_text("мусор", encoding="utf-8")
        self.assertIsNone(health.bot_age_sec())

    def test_threshold_covers_several_ticks(self) -> None:
        self.assertGreaterEqual(health.stale_after_sec(), 6 * settings.watch_tick_sec)
        self.assertGreaterEqual(health.stale_after_sec(), 180)


if __name__ == "__main__":
    unittest.main()
