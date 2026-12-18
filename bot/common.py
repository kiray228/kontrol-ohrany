"""Общие помощники бота: БД-запросы, отправка диспетчеру, сохранение медиа.

ВЛАДЕЛЕЦ: основная сессия. Модули guard.py и watch.py только используют этот файл.
"""
from __future__ import annotations

import logging
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import TelegramMigrateToChat
from aiogram.types import FSInputFile, Message

from shared.config import settings
from shared.db import new_code, row

log = logging.getLogger(__name__)


# ---------- запросы ----------

def guard_by_tg(tg_user_id: int) -> dict | None:
    """Активный охранник, привязанный к этому Telegram-аккаунту."""
    return row("SELECT * FROM guards WHERE tg_user_id = ? AND active = 1", (tg_user_id,))


def active_shift(guard_id: int) -> dict | None:
    """Открытая смена охранника вместе с данными объекта (поля object_*)."""
    return row(
        "SELECT s.*, o.name AS object_name, o.lat AS object_lat, o.lon AS object_lon,"
        "       o.radius_m AS object_radius_m, o.round_interval_min AS object_round_interval_min"
        " FROM shifts s JOIN objects o ON o.id = s.object_id"
        " WHERE s.guard_id = ? AND s.ended_at IS NULL"
        " ORDER BY s.started_at DESC LIMIT 1",
        (guard_id,),
    )


# ---------- медиа ----------

async def save_media(bot: Bot, file_id: str, subdir: str, ext: str) -> str:
    """Скачивает файл из Telegram в MEDIA_DIR/<subdir>/ и возвращает путь относительно MEDIA_DIR.

    subdir: 'selfies' | 'incidents'; ext: 'jpg' | 'mp4' | 'ogg'.
    """
    # Хвост file_id у фото одного размера одинаковый, поэтому имя — время + случайный код:
    # два селфи в одну секунду (пересменка) не перезапишут друг друга.
    name = f"{datetime.now():%Y%m%d_%H%M%S}_{new_code(5)}.{ext}"
    rel = f"{subdir}/{name}"
    dest = settings.media_dir / subdir
    dest.mkdir(parents=True, exist_ok=True)
    await bot.download(file_id, destination=dest / name)
    return rel


# ---------- диспетчерская ----------

MIGRATED_NOTICE = (
    "⚠️ Эта группа стала супергруппой, и у неё теперь новый номер в Telegram: {new}.\n"
    "Бот уже пишет сюда, но после перезапуска снова начнёт с прежнего номера. Попросите "
    "администратора указать в настройках программы DISPATCHER_CHAT_ID={new}."
)
_noticed_migrations: set[int] = set()


def follow_migration(exc: TelegramMigrateToChat) -> int:
    """Группа диспетчеров стала супергруппой (Telegram меняет ей номер): дальше пишем по новому.

    Номер меняется только в памяти, файл настроек программа сама не правит: после перезапуска
    первое сообщение снова получит эту ошибку и снова перейдёт в новый чат, а группа получит
    напоминание обновить DISPATCHER_CHAT_ID.
    """
    new_id = int(exc.migrate_to_chat_id)
    if settings.dispatcher_chat_id != new_id:
        log.error("Группа диспетчеров %s стала супергруппой %s. Укажите в .env DISPATCHER_CHAT_ID=%s",
                  settings.dispatcher_chat_id, new_id, new_id)
        object.__setattr__(settings, "dispatcher_chat_id", new_id)
    return new_id


async def notice_migration(bot: Bot, new_id: int) -> None:
    """Один раз за запуск говорит диспетчерам, что администратору нужно обновить настройку."""
    if new_id in _noticed_migrations:
        return
    _noticed_migrations.add(new_id)
    try:
        await bot.send_message(new_id, MIGRATED_NOTICE.format(new=new_id))
    except Exception:
        log.exception("Не удалось предупредить диспетчеров о новом номере группы")


async def call_dispatcher(bot: Bot, send, *args, **kwargs):
    """send(<чат диспетчеров>, *args, **kwargs); если группа стала супергруппой — повтор в новый чат."""
    try:
        return await send(settings.dispatcher_chat_id, *args, **kwargs)
    except TelegramMigrateToChat as exc:
        new_id = follow_migration(exc)
        result = await send(new_id, *args, **kwargs)
        await notice_migration(bot, new_id)
        return result


async def to_dispatcher(bot: Bot, text: str, *, media_path: str | None = None,
                        media_type: str | None = None, reply_markup=None) -> Message | None:
    """Сообщение в чат диспетчеров (DISPATCHER_CHAT_ID). Ошибки не пробрасывает, только логирует.

    media_path — путь относительно MEDIA_DIR, media_type — 'photo' | 'video' | 'voice'.
    Возвращает отправленное сообщение с текстом и кнопками (чтобы потом его можно было
    отредактировать) или None. Если медиа отправить не удалось, диспетчер всё равно
    получает текст.
    """
    chat_id = settings.dispatcher_chat_id
    if not chat_id:
        log.warning("DISPATCHER_CHAT_ID не задан, сообщение диспетчеру не отправлено: %s", text)
        return None
    if media_path and media_type:
        try:
            file = FSInputFile(settings.media_dir / media_path)
            caption = text if len(text) <= 1024 else None
            send = {"photo": bot.send_photo, "video": bot.send_video, "voice": bot.send_voice}[media_type]
            sent = await call_dispatcher(bot, send, file, caption=caption,
                                         reply_markup=reply_markup if caption else None)
            if caption is not None:
                return sent
        except Exception:
            log.exception("Не удалось отправить медиа диспетчеру, отправляю только текст")
    try:
        return await call_dispatcher(bot, bot.send_message, text, reply_markup=reply_markup)
    except Exception:
        log.exception("Не удалось отправить сообщение диспетчеру")
        return None


async def location_to_dispatcher(bot: Bot, lat: float, lon: float) -> None:
    if not settings.dispatcher_chat_id:
        return
    try:
        await call_dispatcher(bot, bot.send_location, latitude=lat, longitude=lon)
    except Exception:
        log.exception("Не удалось отправить геолокацию диспетчеру")
