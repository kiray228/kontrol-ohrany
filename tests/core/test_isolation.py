"""Автотесты не должны видеть рабочую установку: ни файл .env, ни настоящую базу.

17.12.2026 тест очистки стёр рабочую базу: запускалка тестов читала .env и передавала
путь к настоящей базе дочерним процессам.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts.run_tests import ROOT, child_env


class TestIsolation(unittest.TestCase):
    def test_child_env_points_to_temp(self) -> None:
        tmp = tempfile.mkdtemp(prefix="oxrana_iso_")
        saved = {k: os.environ.get(k) for k in ("DB_PATH", "WEB_HTTPS")}
        os.environ["DB_PATH"] = "/srv/рабочая/oxrana.db"
        os.environ["WEB_HTTPS"] = "1"
        try:
            env = child_env(tmp)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(env["OXRANA_NO_DOTENV"], "1")
        self.assertNotIn("WEB_HTTPS", env)
        self.assertEqual(Path(env["DB_PATH"]).parent, Path(tmp))
        self.assertEqual(Path(env["MEDIA_DIR"]).parent, Path(tmp))

    def test_suite_process_ignores_dotenv(self) -> None:
        tmp = tempfile.mkdtemp(prefix="oxrana_iso_")
        env = child_env(tmp)
        for key in ("SECRET_KEY", "BOT_TOKEN", "ADMIN_PASSWORD", "WEB_HTTPS"):
            env.pop(key, None)
        code = ("import os; from shared.config import settings; "
                "print(settings.db_path); print(os.environ.get('SECRET_KEY'))")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                             capture_output=True, text=True, encoding="utf-8", check=True).stdout.splitlines()
        self.assertEqual(Path(out[0]), Path(tmp) / "tests.db")
        self.assertEqual(out[1], "None", "файл .env прочитан в тестах")


if __name__ == "__main__":
    unittest.main()
