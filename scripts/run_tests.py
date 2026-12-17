"""Запуск всех автотестов проекта: python -m scripts.run_tests

Каждый набор запускается отдельным процессом: тесты подменяют DB_PATH на временную
папку до импорта shared, поэтому их нельзя смешивать в одном процессе.

Тесты никогда не видят рабочую установку: файл .env не читается (OXRANA_NO_DOTENV=1),
а DB_PATH и MEDIA_DIR по умолчанию указывают на новую временную папку.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Не импортируем shared.config: он прочитал бы .env в этот процесс, а дочерние процессы
# унаследовали бы путь к рабочей базе.
ROOT = Path(__file__).resolve().parent.parent

SUITES = [
    ("Общий код бота", ["-s", "tests/core", "-t", "."]),
    ("Бот охранника", ["-s", "tests/guard", "-t", "."]),
    ("Фоновые проверки", ["-s", "tests/watch", "-t", "."]),
    ("Веб-панель", ["-s", "tests/web", "-t", "."]),
    ("Отчёты", ["-s", "tests/reports"]),
]


# Настройки конкретной установки: в тестах их не должно быть, даже если они заданы в системе.
INSTALL_KEYS = ("DB_PATH", "MEDIA_DIR", "WEB_HTTPS", "BOT_TOKEN", "ADMIN_PASSWORD", "SECRET_KEY",
                "DISPATCHER_CHAT_ID")


def child_env(tmp: str) -> dict[str, str]:
    """Окружение набора тестов: без .env и с базой во временной папке."""
    env = {k: v for k, v in os.environ.items() if k not in INSTALL_KEYS}
    env["OXRANA_NO_DOTENV"] = "1"
    env["DB_PATH"] = str(Path(tmp) / "tests.db")
    env["MEDIA_DIR"] = str(Path(tmp) / "media")
    return env


def main() -> int:
    failed = []
    for title, args in SUITES:
        print(f"\n=== {title} ===", flush=True)
        tmp = tempfile.mkdtemp(prefix="oxrana_suite_")
        code = subprocess.call([sys.executable, "-m", "unittest", "discover", *args], cwd=ROOT,
                               env=child_env(tmp))
        if code:
            failed.append(title)
    print("\n" + ("Все тесты прошли." if not failed else "Упали: " + ", ".join(failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
