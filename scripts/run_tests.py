"""Запуск всех автотестов проекта: python -m scripts.run_tests

Каждый набор запускается отдельным процессом: тесты подменяют DB_PATH на временную
папку до импорта shared, поэтому их нельзя смешивать в одном процессе.
"""
from __future__ import annotations

import subprocess
import sys

from shared.config import ROOT

SUITES = [
    ("Общий код бота", ["-s", "tests/core", "-t", "."]),
    ("Бот охранника", ["-s", "tests/guard", "-t", "."]),
    ("Фоновые проверки", ["-s", "tests/watch", "-t", "."]),
    ("Веб-панель", ["-s", "tests/web", "-t", "."]),
    ("Отчёты", ["-s", "tests/reports"]),
]


def main() -> int:
    failed = []
    for title, args in SUITES:
        print(f"\n=== {title} ===", flush=True)
        code = subprocess.call([sys.executable, "-m", "unittest", "discover", *args], cwd=ROOT)
        if code:
            failed.append(title)
    print("\n" + ("Все тесты прошли." if not failed else "Упали: " + ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
