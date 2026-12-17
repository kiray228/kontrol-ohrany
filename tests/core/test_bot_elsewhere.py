"""BOT_ELSEWHERE: бот работает в другом месте — здесь он не запускается, start.cmd поднимает только панель."""
import asyncio
import contextlib
import dataclasses
import io
import os
import tempfile
import unittest
from unittest import mock

os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="oxrana_core_"), "t.db")
os.environ["MEDIA_DIR"] = os.path.join(os.path.dirname(os.environ["DB_PATH"]), "media")

import shared.config as cfg  # noqa: E402
from bot import main as bot_main  # noqa: E402
from scripts import manage  # noqa: E402

ELSEWHERE = "на сервере https://ohrana.example.kz"


class BotElsewhereTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = dataclasses.replace(cfg.settings, bot_elsewhere=ELSEWHERE,
                                       bot_token="123456789:AAHtesttesttesttesttesttesttesttest")

    def test_bot_refuses_to_start(self) -> None:
        with mock.patch.object(bot_main, "settings", self.cfg), \
                mock.patch.object(bot_main, "single_instance_lock") as lock:
            with self.assertRaises(SystemExit) as err:
                asyncio.run(bot_main.main())
        self.assertIn("в другом месте", str(err.exception))
        self.assertIn(ELSEWHERE, str(err.exception))
        lock.assert_not_called()  # до блокировки и до подключения к Telegram

    def test_check_starts_only_panel(self) -> None:
        out = io.StringIO()
        with mock.patch.object(cfg, "settings", self.cfg), contextlib.redirect_stdout(out):
            code = manage.check()
        self.assertEqual(code, manage.BOT_RUNS_ELSEWHERE)
        self.assertNotEqual(code, 0)  # start.cmd запускает бота только при коде 0
        self.assertIn(ELSEWHERE, out.getvalue())


if __name__ == "__main__":
    unittest.main()
