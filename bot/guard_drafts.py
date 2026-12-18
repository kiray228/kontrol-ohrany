"""Незавершённые шаги охранника: черновик происшествия и напоминания.

ВЛАДЕЛЕЦ: сессия «Бот охранника». Вызывается фоновым циклом (bot/watch.py) на каждом шаге.

Неопытный охранник часто считает дело сделанным на шаг раньше:
  * описал происшествие и убрал телефон, не отправив геолокацию и не нажав «Пропустить», —
    происшествие так и не уходит диспетчеру. Через DRAFT_AUTOSEND_MIN минут бот отправляет
    его сам, без геолокации, и сообщает об этом охраннику;
  * выбрал объект, но не прислал селфи или геолокацию, — смена не начата (нет проверок
    и контроля обходов);
  * нажал «Да, сдать смену» и ушёл — смена не сдана, ночью придут проверки «Вы на посту?».
    В этих двух случаях бот один раз напоминает, что шаг не закончен.

Шаги лежат в таблице fsm_state (bot/storage.py). Запись меняется условным UPDATE по прежним
state, data и updated_at: если охранник успел что-то нажать, запись уже другая и фоновая
проверка её не трогает.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Callable

from aiogram import Bot
from aiogram.types import ReplyKeyboardMarkup

from bot import guard
from bot import guard_service as svc
from bot import guard_texts as T
from shared.db import fmt, get_conn, parse, rows

log = logging.getLogger(__name__)

DRAFT_AUTOSEND_MIN = 5   # черновик происшествия без ответа столько минут — отправляем сами
REMIND_MIN = 5           # шаг заступления или сдачи смены без ответа — одно напоминание
AUTOSEND_TRIES = 3       # столько попыток сохранить черновик, если база отвечает ошибкой

_INCIDENT = guard.IncidentFlow.location.state
_REMIND: dict[str, tuple[str, Callable[[], ReplyKeyboardMarkup]]] = {
    guard.ShiftStart.selfie.state: (T.REMIND_SHIFT_SELFIE, lambda: guard.cancel_kb()),
    guard.ShiftStart.location.state: (T.REMIND_SHIFT_START, lambda: guard.location_kb()),
    guard.ShiftEnd.location.state: (T.REMIND_SHIFT_END_LOCATION, lambda: guard.location_kb(skip=True)),
    guard.ShiftEnd.note.state: (T.REMIND_SHIFT_END_NOTE, lambda: guard.cancel_kb(skip=True)),
}


def private_chat(key: str) -> int | None:
    """'fsm:<chat>:<user>:default' -> id личного чата охранника; None для групп и чужих ключей."""
    parts = key.split(":")
    if len(parts) != 4 or parts[0] != "fsm" or parts[3] != "default":
        return None
    try:
        chat_id, user_id = int(parts[1]), int(parts[2])
    except ValueError:
        return None
    return user_id if chat_id == user_id and user_id > 0 else None


def _stale(now: datetime) -> list[dict]:
    states = [_INCIDENT, *_REMIND]
    since = fmt(now - timedelta(minutes=min(DRAFT_AUTOSEND_MIN, REMIND_MIN)))
    marks = ",".join("?" * len(states))
    return rows(f"SELECT key, state, data, updated_at FROM fsm_state WHERE state IN ({marks})"
                " AND updated_at <= ? ORDER BY updated_at", (*states, since))


def _swap(r: dict, state: str | None, data: dict[str, Any], now: datetime) -> bool:
    """Меняет шаг, только если с момента чтения его никто не трогал."""
    with get_conn() as c:
        cur = c.execute(
            "UPDATE fsm_state SET state = ?, data = ?, updated_at = ?"
            " WHERE key = ? AND state = ? AND data = ? AND updated_at = ?",
            (state, json.dumps(data, ensure_ascii=False), fmt(now), r["key"], r["state"], r["data"],
             r["updated_at"]),
        )
    return cur.rowcount == 1


def _last_incident_id() -> int:
    return int(rows("SELECT COALESCE(MAX(id), 0) AS m FROM incidents")[0]["m"])


def _restore_draft(r: dict, data: dict[str, Any], pending: dict[str, Any], g: dict, before_id: int) -> bool:
    """Сохранение черновика упало. Если происшествие не записалось (например, база была занята),
    возвращаем черновик на место — следующий проход повторит, но не больше AUTOSEND_TRIES раз.
    Возвращает False, если попытки кончились и черновик пропал.

    «Записалось ли» смотрим только среди записей, появившихся после начала попытки (id > before_id):
    по времени и виду не отличить другое происшествие того же охранника, созданное в ту же секунду."""
    if rows("SELECT id FROM incidents WHERE guard_id = ? AND id > ? AND kind = ?",
            (g["id"], before_id, data["kind"])):
        return True
    tries = int(data.get("autosend_tries") or 0) + 1
    marker = json.dumps(pending, ensure_ascii=False)
    with get_conn() as c:
        if tries < AUTOSEND_TRIES:
            c.execute("UPDATE fsm_state SET state = ?, data = ?, updated_at = ?"
                      " WHERE key = ? AND state IS NULL AND data = ?",
                      (r["state"], json.dumps({**data, "autosend_tries": tries}, ensure_ascii=False),
                       r["updated_at"], r["key"], marker))
            return True
        c.execute("UPDATE fsm_state SET data = '{}' WHERE key = ? AND state IS NULL AND data = ?",
                  (r["key"], marker))
    return False


async def autosend_draft(bot: Bot, r: dict, data: dict[str, Any], chat_id: int, now: datetime) -> bool:
    """Черновик происшествия с описанием, по которому охранник замолчал: отправляем без геолокации."""
    if not data.get("kind"):
        return False
    g = svc.guard_by_tg(chat_id) or svc.former_guard_by_tg(chat_id)
    if g is None:
        return False
    # Сначала забираем шаг себе (охранник, нажавший «Пропустить» в эту секунду, получит «уже»),
    # потом сохраняем: так происшествие не создаётся дважды.
    pending = {"done": "⏳ Происшествие уже отправляется диспетчеру.", "done_at": fmt(now)}
    if not _swap(r, None, pending, now):
        return False
    before_id = _last_incident_id()
    try:
        inc, delivered = await guard.save_incident(bot, chat_id, g, data, None, at=r["updated_at"])
    except Exception:
        if not _restore_draft(r, data, pending, g, before_id):
            await guard.send_to_user(bot, chat_id, T.DRAFT_SAVE_FAILED, reply_markup=guard.menu_for(g))
        raise
    done = (f"✅ Происшествие №{inc['id']} уже передано диспетчеру." if delivered
            else f"📝 Происшествие №{inc['id']} уже сохранено.")
    with get_conn() as c:   # отметка для «Пропустить» и поздней геолокации (bot/guard.py, recent_done)
        c.execute("UPDATE fsm_state SET data = ? WHERE key = ? AND state IS NULL AND data = ?",
                  (json.dumps({"done": done, "done_at": fmt(now), "incident_id": inc["id"]}, ensure_ascii=False),
                   r["key"], json.dumps(pending, ensure_ascii=False)))
    await guard.send_to_user(bot, chat_id, T.draft_autosent(inc["id"], delivered, DRAFT_AUTOSEND_MIN),
                             reply_markup=guard.menu_for(g))
    log.info("Черновик происшествия охранника %s отправлен автоматически: №%s", g["id"], inc["id"])
    return True


def _step_still_needed(state: str, data: dict[str, Any], chat_id: int) -> bool:
    """Шаг ещё актуален: смену не открыли и не закрыли другим путём (например, в веб-панели)."""
    if state in (guard.ShiftStart.selfie.state, guard.ShiftStart.location.state):
        g = svc.guard_by_tg(chat_id)
        return g is not None and svc.open_shift(g["id"]) is None
    shift = svc.get_shift(int(data["shift_id"])) if data.get("shift_id") else None
    return shift is not None and shift["ended_at"] is None


async def remind(bot: Bot, r: dict, data: dict[str, Any], chat_id: int, now: datetime) -> bool:
    """Одно напоминание о незаконченном заступлении или сдаче смены."""
    if data.get("reminded") or not _step_still_needed(r["state"], data, chat_id):
        return False
    if not _swap(r, r["state"], {**data, "reminded": True}, now):
        return False
    text, keyboard = _REMIND[r["state"]]
    await guard.send_to_user(bot, chat_id, text, reply_markup=keyboard())
    return True


async def process_stale_steps(bot: Bot, now: datetime) -> int:
    """Один проход по незавершённым шагам. Возвращает, сколько обработано."""
    handled = 0
    for r in _stale(now):
        chat_id = private_chat(r["key"])
        updated = parse(r["updated_at"])
        if chat_id is None or updated is None:
            continue
        try:
            data = json.loads(r["data"] or "{}")
            if r["state"] == _INCIDENT:
                ok = (now - updated >= timedelta(minutes=DRAFT_AUTOSEND_MIN)
                      and await autosend_draft(bot, r, data, chat_id, now))
            else:
                ok = now - updated >= timedelta(minutes=REMIND_MIN) and await remind(bot, r, data, chat_id, now)
        except Exception:  # noqa: BLE001 — один охранник не должен мешать остальным
            log.exception("Не удалось обработать незавершённый шаг %s", r["key"])
            continue
        handled += int(bool(ok))
    return handled
