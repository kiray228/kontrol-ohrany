"""Главная «Сейчас» и JSON-эндпоинты автообновления: /api/now, /api/alerts."""
from __future__ import annotations

import re

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from shared.config import settings
from shared.db import execute

from .. import status
from ..common import render, render_fragment

router = APIRouter()

FEED_LIMIT = 40


def _now_payload() -> dict:
    snap = status.snapshot()
    snap["html"] = {
        "kpi": render_fragment("_now_kpi.html", kpi=snap["kpi"]),
        "shifts": render_fragment("_now_shifts.html", shifts=snap["shifts"]),
        "objects": render_fragment("_now_objects.html", objects=snap["objects"]),
    }
    return snap


def _alerts_payload(limit: int = FEED_LIMIT, important: bool = False) -> dict:
    feed = status.alerts_feed(limit, important)
    feed["html"] = render_fragment("_alerts.html", feed=feed)
    return feed


def _counts() -> dict:
    return {k: v for k, v in status.alerts_feed(0).items() if k != "items"}


def _seen_all(max_id: str | None, important: str | None) -> None:
    """«Отметить все»: только тревоги, которые диспетчер уже видел в ленте (id <= max_id).

    Тревога, пришедшая между автообновлениями (например, свежий SOS), остаётся непросмотренной.
    В режиме «Важные» отмечаются только важные: остальные в ленте не показывались.
    """
    if not max_id or not re.fullmatch(r"\d{1,18}", max_id.strip()):
        raise HTTPException(400, "Не указан max_id — id последней показанной тревоги")
    sql = "UPDATE alerts SET seen = 1 WHERE seen = 0 AND id <= ?"
    if important in ("1", "true", "on"):
        sql += " AND severity IN ('warning', 'critical')"
    execute(sql, (int(max_id),))


@router.get("/")
def now_page(request: Request):
    snap = status.snapshot()
    feed = status.alerts_feed(FEED_LIMIT)
    center = settings.demo_center
    return render(request, "now.html", active="now", snap=snap, feed=feed, kpi=snap["kpi"],
                  shifts=snap["shifts"], objects=snap["objects"], map_center=[center[0], center[1]],
                  feed_max_id=max((a["id"] for a in feed["items"]), default=0))


@router.get("/api/now")
def api_now():
    return JSONResponse(_now_payload())


@router.get("/api/alerts")
def api_alerts(limit: int = FEED_LIMIT, important: int = 0):
    return JSONResponse(_alerts_payload(limit, bool(important)))


@router.post("/api/alerts/{alert_id:id}/seen")
def api_alert_seen(alert_id: int):
    execute("UPDATE alerts SET seen = 1 WHERE id = ?", (alert_id,))
    return JSONResponse({"ok": True, **_counts()})


@router.post("/api/alerts/seen-all")
def api_alerts_seen_all(max_id: str | None = Form(None), important: str | None = Form(None)):
    _seen_all(max_id, important)
    return JSONResponse({"ok": True, **_counts()})


# Формы без JavaScript: те же действия, но с возвратом на главную.
@router.post("/alerts/{alert_id:id}/seen")
def alert_seen_form(alert_id: int):
    execute("UPDATE alerts SET seen = 1 WHERE id = ?", (alert_id,))
    return RedirectResponse("/#alerts", status_code=303)


@router.post("/alerts/seen-all")
def alerts_seen_all_form(max_id: str | None = Form(None), important: str | None = Form(None)):
    _seen_all(max_id, important)
    return RedirectResponse("/#alerts", status_code=303)
