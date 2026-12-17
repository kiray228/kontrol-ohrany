"""Лента тревог (таблица alerts). Пишут бот и фоновые проверки, читает веб-панель."""
from __future__ import annotations

from .db import execute, now

KINDS = {
    "sos": "SOS",
    "incident": "Происшествие",
    "awake_missed": "Не ответил на проверку",
    "round_missed": "Пропущен обход",
    "far_from_object": "Заступил далеко от объекта",
    "checkpoint_far": "Точка отмечена не на месте",
    "shift_started": "Заступил на смену",
    "shift_ended": "Сдал смену",
    "license_expiring": "Истекает удостоверение",
}

SEVERITY = {
    "sos": "critical",
    "awake_missed": "critical",
    "incident": "warning",
    "round_missed": "warning",
    "far_from_object": "warning",
    "checkpoint_far": "warning",
    "license_expiring": "warning",
    "shift_started": "info",
    "shift_ended": "info",
}


def add_alert(kind: str, text: str, *, object_id: int | None = None,
              guard_id: int | None = None, shift_id: int | None = None,
              ref_id: int | None = None, severity: str | None = None,
              created_at: str | None = None) -> int:
    """Добавляет запись в ленту тревог. Возвращает id. created_at — по умолчанию сейчас."""
    return execute(
        "INSERT INTO alerts (created_at, kind, severity, object_id, guard_id, shift_id, ref_id, text)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (created_at or now(), kind, severity or SEVERITY.get(kind, "info"), object_id, guard_id,
         shift_id, ref_id, text),
    )
