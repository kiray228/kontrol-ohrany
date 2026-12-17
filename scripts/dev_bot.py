"""Бот в режиме отладки: всё как в bot.main, плюс подстановка геолокации «с телефона».

Нужен для проверки сценариев с компьютера: Telegram Desktop не умеет отправлять свою
геолокацию. Запуск: .venv\\Scripts\\python.exe -m scripts.dev_bot

Чтобы «отправить» геолокацию от имени охранника, допишите в data/dev_gps.txt строку
    <tg_user_id> <широта> <долгота>
Бот обработает её так же, как настоящее сообщение с геолокацией из этого чата.
В рабочей эксплуатации этот скрипт не используется.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Location, Message, Update, User

from bot.main import run
from shared.config import ROOT

INBOX = ROOT / "data" / "dev_gps.txt"
_ids = itertools.count(10**9)


def fake_location_update(tg_user_id: int, lat: float, lon: float) -> Update:
    user = User(id=tg_user_id, is_bot=False, first_name="dev")
    msg = Message(message_id=next(_ids), date=datetime.now(timezone.utc),
                  chat=Chat(id=tg_user_id, type="private"), from_user=user,
                  location=Location(latitude=lat, longitude=lon))
    return Update(update_id=next(_ids), message=msg)


async def gps_inbox(bot: Bot, dp: Dispatcher) -> None:
    log = logging.getLogger("dev_gps")
    INBOX.parent.mkdir(parents=True, exist_ok=True)
    INBOX.write_text("", encoding="utf-8")
    log.info("Подстановка геолокации: пишите '<tg_user_id> <lat> <lon>' в %s", INBOX)
    while True:
        await asyncio.sleep(1)
        text = INBOX.read_text(encoding="utf-8-sig").replace("﻿", "")
        lines = [ln.split() for ln in text.splitlines() if ln.strip()]
        if not lines:
            continue
        INBOX.write_text("", encoding="utf-8")
        for parts in lines:
            try:
                uid, lat, lon = int(parts[0]), float(parts[1]), float(parts[2])
                log.info("Геолокация от %s: %s, %s", uid, lat, lon)
                await dp.feed_update(bot, fake_location_update(uid, lat, lon))
            except Exception:
                log.exception("Не удалось обработать строку %r", parts)


if __name__ == "__main__":
    run(extra_tasks=[gps_inbox])
