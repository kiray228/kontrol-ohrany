"""Служебные команды для .cmd-скриптов (в самих .cmd кириллица ломается).

python -m scripts.manage setup   — .env из примера + создание БД
python -m scripts.manage demo    — заменить данные демонстрационными (с подтверждением)
python -m scripts.manage check   — проверить настройки перед запуском
                                   (код выхода 3 — бота запускать нельзя, панель можно)
python -m scripts.manage open    — дождаться панели и открыть её в Google Chrome
"""
from __future__ import annotations

import shutil
import sys

from shared.config import ROOT


WEAK_SECRETS = {"", "change-me-to-random-string", "dev-secret-change-me"}


def ensure_strong_secrets(env_path) -> str | None:
    """Заменяет в .env пароль панели 'admin' и заглушку SECRET_KEY на случайные значения.

    Возвращает новый пароль панели, если он был сгенерирован (чтобы показать его в консоли).
    """
    import re
    import secrets

    text = env_path.read_text(encoding="utf-8")
    new_password = None
    m = re.search(r"(?m)^ADMIN_PASSWORD=(.*)$", text)
    if m is None or m.group(1).strip() in ("", "admin"):
        new_password = secrets.token_urlsafe(9)
        line = f"ADMIN_PASSWORD={new_password}"
        text = re.sub(r"(?m)^ADMIN_PASSWORD=.*$", line, text) if m else text + f"\n{line}\n"
    m = re.search(r"(?m)^SECRET_KEY=(.*)$", text)
    if m is None or m.group(1).strip() in WEAK_SECRETS:
        line = f"SECRET_KEY={secrets.token_hex(32)}"
        text = re.sub(r"(?m)^SECRET_KEY=.*$", line, text) if m else text + f"\n{line}\n"
    env_path.write_text(text, encoding="utf-8")
    return new_password


def setup() -> None:
    env = ROOT / ".env"
    if not env.exists():
        shutil.copy(ROOT / ".env.example", env)
        print("Создан файл .env: впишите в него BOT_TOKEN, BOT_USERNAME и DISPATCHER_CHAT_ID.")
    password = ensure_strong_secrets(env)
    if password:
        print(f"Пароль веб-панели: {password}  (сохранён в .env, строка ADMIN_PASSWORD; его можно сменить)")
    from shared.db import init_db
    init_db()
    print("База готова.")
    print("Демо-данные: demo_data.cmd. Запуск бота и панели: start.cmd")


def demo() -> None:
    answer = input("ВНИМАНИЕ: все данные в базе будут заменены демонстрационными. Продолжить? (да/нет): ")
    if answer.strip().lower() not in ("да", "д", "yes", "y"):
        print("Отменено.")
        return
    import runpy
    sys.argv = ["seed_demo"]
    runpy.run_module("scripts.seed_demo", run_name="__main__")


BOT_CANNOT_START = 3
BOT_RUNS_ELSEWHERE = 4


def check() -> int:
    from shared.config import settings
    problems, fatal = [], False
    if settings.bot_elsewhere:
        print(f"Бот этой установки работает в другом месте: {settings.bot_elsewhere}.")
        print("Здесь запускается только веб-панель (строка BOT_ELSEWHERE в .env).")
        print(f"Веб-панель: {panel_url()}")
        return BOT_RUNS_ELSEWHERE
    if not settings.bot_token:
        problems.append("BOT_TOKEN пуст: создайте бота в @BotFather и впишите токен в .env")
        fatal = True
    else:
        from aiogram.utils.token import TokenValidationError, validate_token
        try:
            validate_token(settings.bot_token)
        except TokenValidationError:
            problems.append("BOT_TOKEN записан неверно: он выглядит как 123456789:AAH... "
                            "(скопируйте его из @BotFather целиком, без пробелов и кавычек)")
            fatal = True
    if not settings.bot_username:
        problems.append("BOT_USERNAME пуст: без него QR-коды и приглашения будут с неверной ссылкой")
    if not settings.dispatcher_chat_id:
        problems.append("DISPATCHER_CHAT_ID пуст: тревоги не будут приходить в Telegram "
                        "(добавьте бота в группу и напишите там /chatid)")
    if settings.admin_password in ("admin", "") or len(settings.admin_password) < 8:
        problems.append("ADMIN_PASSWORD слабый: запустите setup.cmd (он сгенерирует пароль) или впишите свой")
    if settings.secret_key in WEAK_SECRETS:
        problems.append("SECRET_KEY — заглушка: запустите setup.cmd, он сгенерирует случайный ключ")
    from pathlib import Path
    if not Path(settings.chrome_path).exists():
        problems.append(f"Google Chrome не найден ({settings.chrome_path}): без него не будет PDF-отчётов. "
                        "Установите Chrome или укажите путь в CHROME_PATH")
    if problems:
        print("Проверьте настройки в .env:")
        for p in problems:
            print("  -", p)
        if fatal:
            print("Бот не будет запущен, пока это не исправлено. Веб-панель запустится.")
    else:
        print("Настройки в порядке.")
    print(f"Веб-панель: {panel_url()}")
    return BOT_CANNOT_START if fatal else 0


def panel_url() -> str:
    from shared.config import settings
    host = settings.web_host
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{settings.web_port}"


def open_panel() -> int:
    """Ждёт, пока панель ответит (до 20 с), и открывает её в Google Chrome."""
    import subprocess
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    from shared.config import settings
    url = panel_url()
    for _ in range(40):
        try:
            urllib.request.urlopen(url + "/login", timeout=1)
            break
        except urllib.error.HTTPError:
            break  # сервер отвечает — уже хорошо
        except OSError:
            time.sleep(0.5)
    else:
        print(f"Панель пока не отвечает. Откройте вручную: {url}")
        return 1
    if Path(settings.chrome_path).exists():
        subprocess.Popen([settings.chrome_path, url])
    else:
        print(f"Откройте в браузере: {url}")
    return 0


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    commands = {"setup": setup, "demo": demo, "check": check, "open": open_panel}
    if command not in commands:
        print(__doc__)
        sys.exit(2)
    sys.exit(commands[command]() or 0)
