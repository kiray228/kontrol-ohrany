"""TZ=Asia/Almaty в .env не должен сдвигать время на Windows (библиотека C считает его UTC)."""
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# Смещение местного времени от UTC в минутах — не зависит от того, когда запущен тест.
PROBE = ("import datetime as d, shared.config, os; "
         "off = d.datetime.now() - d.datetime.now(d.timezone.utc).replace(tzinfo=None); "
         "print(round(off.total_seconds() / 60), os.environ.get('TZ', '-'))")


def _run(extra_env: dict[str, str]) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "TZ"}
    env.update({"OXRANA_NO_DOTENV": "1", **extra_env})
    out = subprocess.run([sys.executable, "-c", PROBE], cwd=ROOT, env=env, capture_output=True,
                         text=True, check=True, timeout=60).stdout.split()
    return out


@unittest.skipUnless(sys.platform == "win32", "проблема есть только на Windows")
class WindowsTzTest(unittest.TestCase):
    def test_iana_tz_is_dropped_and_time_unchanged(self):
        plain_offset, _ = _run({})
        tz_offset, tz_left = _run({"TZ": "Asia/Almaty"})
        self.assertEqual(tz_left, "-", "TZ вида Area/City на Windows должен убираться")
        self.assertEqual(tz_offset, plain_offset, "местное время не должно меняться из-за TZ")


if __name__ == "__main__":
    unittest.main()
