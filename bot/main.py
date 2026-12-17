"""Точка запуска Telegram-бота: python -m bot (или python -m bot.main) из корня проекта.

ВЛАДЕЛЕЦ: основная сессия. Сценарии охранника — bot/guard.py, фоновые проверки — bot/watch.py.
"""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramNetworkError, TelegramUnauthorizedError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, User
from aiogram.utils.token import TokenValidationError, validate_token

from shared.config import settings
from shared.db import enable_connection_reuse, init_db

from bot import guard, watch
from bot.storage import SQLiteStorage

TOKEN_HINT = ("Токен выдаёт @BotFather, он выглядит как 123456789:AAH... "
              "Скопируйте его целиком, без пробелов и кавычек.")


async def setup_bot_profile(bot: Bot) -> None:
    """Меню команд и описание бота (видны охраннику до первого сообщения). Ошибки не критичны."""
    try:
        await bot.set_my_commands(
            [BotCommand(command="start", description="Главное меню"),
             BotCommand(command="shift_start", description="Заступить на смену"),
             BotCommand(command="myshift", description="Моя смена"),
             BotCommand(command="incident", description="Сообщить о происшествии"),
             BotCommand(command="sos", description="SOS — тревога диспетчеру"),
             BotCommand(command="shift_end", description="Сдать смену"),
             BotCommand(command="cancel", description="Отменить текущее действие"),
             BotCommand(command="help", description="Как пользоваться ботом")],
            scope=BotCommandScopeAllPrivateChats(),
        )
        await bot.set_my_commands(
            [BotCommand(command="chatid", description="Показать id этого чата")],
            scope=BotCommandScopeAllGroupChats(),
        )
        await bot.set_my_short_description(
            f"{settings.agency_name}: смены, обходы, происшествия и SOS для охранников.")
        await bot.set_my_description(
            f"Бот охранника {settings.agency_name}.\n\n"
            "• Заступление на смену с селфи и геолокацией\n"
            "• Отметка точек обхода по QR-коду или NFC-метке\n"
            "• Происшествия с фото, видео и голосом\n"
            "• Кнопка SOS\n\n"
            "Для начала работы откройте ссылку-приглашение от руководителя.")
    except TelegramUnauthorizedError:
        raise
    except Exception as e:  # меню команд — удобство, без него бот работает
        logging.warning("Не удалось настроить меню и описание бота (не критично): %s", e)


async def connect(bot: Bot) -> User:
    """getMe с повторами: если сети ещё нет (компьютер только включился), ждём, а не падаем."""
    delay = 5
    while True:
        try:
            return await bot.get_me()
        except TelegramNetworkError as e:
            logging.warning("Нет связи с Telegram (%s). Повторю через %d с…", e, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


def build() -> tuple[Bot, Dispatcher]:
    """Бот и диспетчер со всеми роутерами (используется также scripts/dev_bot.py)."""
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    # Состояния диалогов в SQLite — переживают перезапуск. Изоляция событий: апдейты одного
    # пользователя обрабатываются по очереди (иначе альбом из нескольких фото гоняется сам с собой).
    dp = Dispatcher(storage=SQLiteStorage(), events_isolation=SimpleEventIsolation())
    # Порядок важен: watch ловит только свои callback'и (awake:*) и команды,
    # всё остальное проходит дальше в сценарии охранника.
    dp.include_router(watch.router)
    dp.include_router(guard.router)
    return bot, dp


def single_instance_lock():
    """Не даёт запустить второго бота с тем же токеном (Telegram отдаёт обновления только одному).

    Блокировка снимается системой при завершении процесса, даже аварийном.
    """
    path = settings.db_path.parent / "bot.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    f.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        raise SystemExit("Бот уже запущен в другом окне. Закройте его, чтобы перезапустить.") from None
    return f


async def main(extra_tasks=()) -> None:
    """extra_tasks — фабрики корутин вида f(bot, dp), запускаемых рядом с ботом (для отладки)."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if settings.bot_elsewhere:
        raise SystemExit(f"Бот этой установки работает в другом месте ({settings.bot_elsewhere}). "
                         "Здесь его запускать не нужно: два бота с одним токеном мешают друг другу. "
                         "Чтобы бот работал здесь, удалите строку BOT_ELSEWHERE из .env.")
    if not settings.bot_token:
        raise SystemExit("Заполните BOT_TOKEN в файле .env (токен выдаёт @BotFather).")
    try:
        validate_token(settings.bot_token)
    except TokenValidationError:
        raise SystemExit("BOT_TOKEN в .env записан неверно. " + TOKEN_HINT) from None
    lock = single_instance_lock()  # noqa: F841 — держим открытым до конца работы
    enable_connection_reuse()
    init_db()

    bot, dp = build()
    try:
        try:
            me = await connect(bot)
            await setup_bot_profile(bot)
        except TelegramUnauthorizedError:
            raise SystemExit("Telegram не принял BOT_TOKEN из .env: токен неверный или отозван. "
                             + TOKEN_HINT) from None
        if settings.bot_username and settings.bot_username.lower() != (me.username or "").lower():
            logging.warning("BOT_USERNAME в .env (%s) не совпадает с реальным (@%s): QR-ссылки будут неверны",
                            settings.bot_username, me.username)
        logging.info("Бот @%s запущен", me.username)

        background = [asyncio.create_task(watch.run_background(bot))]
        background += [asyncio.create_task(factory(bot, dp)) for factory in extra_tasks]
        try:
            await dp.start_polling(bot)
        finally:
            for task in background:
                task.cancel()
    finally:
        await bot.session.close()


def run(extra_tasks=()) -> None:
    """Запуск из консоли: Ctrl+C — тихая остановка без трассировки."""
    try:
        asyncio.run(main(extra_tasks))
    except KeyboardInterrupt:
        print("Бот остановлен.")


if __name__ == "__main__":
    run()
