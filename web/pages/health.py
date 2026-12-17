"""/health — проверка доступности для внешнего наблюдения (без входа в панель).

200 — панель работает, база открывается, бот недавно подавал сигнал; иначе 503.
Кроме состояния ничего не раскрывает.
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from shared import health
from shared.db import row

router = APIRouter()


@router.get("/health")
def health_check() -> JSONResponse:
    try:
        db_ok = row("SELECT 1 AS ok") is not None
    except Exception:  # noqa: BLE001 — любая ошибка базы означает «нездоров»
        db_ok = False
    age = health.bot_age_sec()
    bot_ok = health.bot_alive()
    body = {
        "panel": "ok",
        "db": "ok" if db_ok else "ошибка",
        "bot": "ok" if bot_ok else "нет сигнала",
        "bot_seen_sec": None if age is None else int(age),
    }
    return JSONResponse(body, status_code=200 if db_ok and bot_ok else 503,
                        headers={"Cache-Control": "no-store"})
