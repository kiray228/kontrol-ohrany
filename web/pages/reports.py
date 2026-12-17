"""Отчёты: просмотр отчёта клиенту, PDF, рейтинг охранников.

Модуль reports.build импортируется лениво (внутри обработчиков): пока он не готов
(ImportError / NotImplementedError), панель показывает «Отчёты пока недоступны».
"""
from __future__ import annotations

import logging
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from shared.db import row, rows

from ..common import parse_period, q_int, render, render_fragment

router = APIRouter()
log = logging.getLogger(__name__)

RATING_LABELS = {
    "score": "Оценка",
    "shifts": "Смен",
    "shifts_count": "Смен",
    "hours": "Часов",
    "total_hours": "Часов",
    "rounds_pct": "Обходы, %",
    "rounds_score": "Обходы",
    "round_score": "Обходы",
    "scans": "Отметок",
    "scans_verified_pct": "Подтверждено, %",
    "verified_pct": "Подтверждено, %",
    "awake_ok": "Проверок пройдено",
    "awake_missed": "Проверок пропущено",
    "awake_pct": "Бодрствование, %",
    "awake_score": "Бодрствование",
    "far_starts": "Заступлений далеко",
    "late_starts": "Опозданий",
    "incidents": "Происшествий",
    "gps_score": "Геолокация",
    "discipline_score": "Дисциплина",
    "scans_unverified": "Не подтверждены",
    "level": "Уровень",
}
HIDDEN_KEYS = {"guard_id", "full_name", "score", "object_id"}


class ReportsUnavailable(Exception):
    pass


def _reports_module():
    try:
        from reports import build  # noqa: PLC0415 — ленивый импорт по контракту
    except ImportError as exc:
        raise ReportsUnavailable(str(exc)) from exc
    return build


def _rating_columns(rating: list[dict]) -> list[tuple[str, str]]:
    cols: list[tuple[str, str]] = []
    for item in rating[:1]:
        for key, value in item.items():
            if key in HIDDEN_KEYS or not isinstance(value, (int, float, str, type(None))):
                continue
            cols.append((key, RATING_LABELS.get(key, key.replace("_", " ").capitalize())))
    return cols


def _params(object_id: str | None, date_from: str | None, date_to: str | None) -> tuple[int | None, str, str]:
    d_from, d_to = parse_period(date_from, date_to, default_days=30)
    return q_int(object_id), d_from, d_to


@router.get("/reports")
def reports_page(request: Request, object_id: str | None = None, date_from: str | None = None,
                 date_to: str | None = None, show: str | None = None):
    oid, d_from, d_to = _params(object_id, date_from, date_to)
    objects = rows("SELECT id, name, active FROM objects ORDER BY active DESC, name")
    if oid is None and objects:
        oid = objects[0]["id"]
    rating: list[dict] = []
    unavailable = False
    rating_error = ""
    try:
        rating = list(_reports_module().guard_rating(d_from, d_to) or [])
    except (ReportsUnavailable, NotImplementedError):
        unavailable = True
    except Exception as exc:  # отчёты — чужой модуль, панель не должна падать из-за него
        log.exception("guard_rating упал")
        rating_error = f"{type(exc).__name__}: {exc}"
    qs = urlencode({"object_id": oid or "", "date_from": d_from, "date_to": d_to})
    return render(request, "reports.html", active="reports", objects=objects,
                  filters={"object_id": oid, "date_from": d_from, "date_to": d_to}, qs=qs,
                  show=bool(show) and oid is not None, rating=rating, columns=_rating_columns(rating),
                  unavailable=unavailable, rating_error=rating_error)


def _unavailable_html(message: str = "") -> HTMLResponse:
    return HTMLResponse(render_fragment("report_unavailable.html", message=message))


@router.get("/reports/view")
def report_view(object_id: str | None = None, date_from: str | None = None, date_to: str | None = None):
    oid, d_from, d_to = _params(object_id, date_from, date_to)
    if oid is None or not row("SELECT id FROM objects WHERE id = ?", (oid,)):
        raise HTTPException(404, "Объект не найден")
    try:
        html = _reports_module().build_report_html(oid, d_from, d_to)
    except (ReportsUnavailable, NotImplementedError):
        return _unavailable_html()
    except Exception as exc:
        log.exception("build_report_html упал")
        return _unavailable_html(f"Ошибка построения отчёта: {type(exc).__name__}: {exc}")
    return HTMLResponse(html)


@router.get("/reports/pdf")
def report_pdf(request: Request, object_id: str | None = None, date_from: str | None = None,
               date_to: str | None = None):
    oid, d_from, d_to = _params(object_id, date_from, date_to)
    obj = row("SELECT id, name FROM objects WHERE id = ?", (oid,)) if oid else None
    if not obj:
        raise HTTPException(404, "Объект не найден")
    try:
        build = _reports_module()
        html = build.build_report_html(oid, d_from, d_to)
        with tempfile.TemporaryDirectory(prefix="oxrana_pdf_") as tmp:
            out = Path(build.render_pdf(html, Path(tmp) / "report.pdf"))
            data = out.read_bytes()
    except (ReportsUnavailable, NotImplementedError):
        return render(request, "report_unavailable_page.html", active="reports", message="")
    except Exception as exc:
        log.exception("PDF-отчёт не построен")
        return render(request, "report_unavailable_page.html", active="reports", status_code=500,
                      message=f"Не удалось построить PDF: {type(exc).__name__}: {exc}")
    safe_name = re.sub(r'[\\/:*?"<>|]+', " ", obj["name"]).strip() or "объект"
    filename = f"Отчёт {safe_name} {d_from} — {d_to}.pdf"
    ascii_name = f"report_{oid}_{d_from}_{d_to}.pdf"
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}",
    })
