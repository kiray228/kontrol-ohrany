"""Происшествия: список с фильтрами, карточка, смена статуса new → in_work → closed."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from shared.db import execute, now, row, rows

from ..common import (INCIDENT_KINDS, INCIDENT_STATUS, f_str, flash, form_data, next_day, parse_period,
                      q_int, render)

router = APIRouter()

PAGE_SIZE = 30

BASE_SQL = (
    "SELECT i.*, g.full_name AS guard_name, g.phone AS guard_phone, o.name AS object_name,"
    "  o.address AS object_address"
    " FROM incidents i JOIN guards g ON g.id = i.guard_id LEFT JOIN objects o ON o.id = i.object_id"
)


@router.get("/incidents")
def incidents_list(request: Request, date_from: str | None = None, date_to: str | None = None,
                   object_id: str | None = None, guard_id: str | None = None, status: str | None = None,
                   kind: str | None = None, page: str | None = None):
    oid, gid = q_int(object_id), q_int(guard_id)
    st = status if status in INCIDENT_STATUS or status == "open" else ""
    kd = kind if kind in INCIDENT_KINDS else ""
    pg = max(1, q_int(page) or 1)
    # «Незакрытые» без явно заданного периода — за всё время: иначе старое незакрытое
    # происшествие пропадает из списка, хотя счётчик на странице объектов его видит.
    all_time = st == "open" and not ((date_from or "").strip() or (date_to or "").strip())
    if all_time:
        d_from = d_to = ""
        where: list[str] = ["1 = 1"]
        params: list = []
    else:
        d_from, d_to = parse_period(date_from, date_to, default_days=30)
        where = ["i.created_at >= ?", "i.created_at < ?"]
        params = [d_from, next_day(d_to)]
    if oid:
        where.append("i.object_id = ?")
        params.append(oid)
    if gid:
        where.append("i.guard_id = ?")
        params.append(gid)
    if kd:
        where.append("i.kind = ?")
        params.append(kd)
    # Счётчики по статусам — без фильтра по статусу: видно, сколько новых, в работе и закрытых.
    counts_sql = " WHERE " + " AND ".join(where)
    by_status = {r["status"]: r["n"] for r in rows(
        "SELECT i.status, COUNT(*) AS n FROM incidents i" + counts_sql + " GROUP BY i.status", tuple(params))}
    if st == "open":
        where.append("i.status != 'closed'")
    elif st:
        where.append("i.status = ?")
        params.append(st)
    where_sql = " WHERE " + " AND ".join(where)
    total = row("SELECT COUNT(*) AS n FROM incidents i" + where_sql, tuple(params))["n"]
    items = rows(BASE_SQL + where_sql + " ORDER BY i.created_at DESC LIMIT ? OFFSET ?",
                 tuple(params) + (PAGE_SIZE, (pg - 1) * PAGE_SIZE))
    filters = {"date_from": d_from, "date_to": d_to, "object_id": oid or "", "guard_id": gid or "",
               "status": st, "kind": kd}
    objects = rows("SELECT id, name FROM objects ORDER BY active DESC, name")
    guards = rows("SELECT id, full_name FROM guards ORDER BY active DESC, full_name")
    # Счётчики по статусам — ссылки: тот же фильтр, но с этим статусом (повторный клик снимает статус).
    status_links = {key: "/incidents?" + urlencode({k: v for k, v in {**filters, "status": "" if st == key else key}
                                                    .items() if v})
                    for key in INCIDENT_STATUS}
    return render(request, "incidents_list.html", active="incidents", items=items, filters=filters,
                  objects=objects, guards=guards, total=total, page=pg,
                  pages=max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE), by_status=by_status,
                  base_qs=urlencode({k: v for k, v in filters.items() if v}), status_links=status_links)


@router.get("/incidents/{incident_id:id}")
def incident_detail(request: Request, incident_id: int):
    inc = row(BASE_SQL + " WHERE i.id = ?", (incident_id,))
    if not inc:
        raise HTTPException(404, "Происшествие не найдено")
    return render(request, "incident_detail.html", active="incidents", i=inc, error="")


@router.post("/incidents/{incident_id:id}/status")
def incident_status(request: Request, incident_id: int, form=Depends(form_data)):
    inc = row(BASE_SQL + " WHERE i.id = ?", (incident_id,))
    if not inc:
        raise HTTPException(404, "Происшествие не найдено")
    new_status = f_str(form, "status", 20)
    # Кнопка «Взять в работу» в списке шлёт только статус: резолюцию тогда не трогаем.
    resolution = f_str(form, "resolution", 2000) if "resolution" in form else (inc["resolution"] or "")
    typed = {**inc, "resolution": resolution}  # при ошибке показываем то, что диспетчер уже ввёл
    if new_status not in INCIDENT_STATUS:
        return render(request, "incident_detail.html", status_code=400, active="incidents", i=typed,
                      error="Выберите статус")
    if new_status == "closed" and not resolution:
        return render(request, "incident_detail.html", status_code=400, active="incidents", i=typed,
                      selected=new_status, error="Чтобы закрыть происшествие, опишите, чем оно решилось")
    resolved_at = (inc["resolved_at"] or now()) if new_status == "closed" else None
    execute("UPDATE incidents SET status = ?, resolution = ?, resolved_at = ? WHERE id = ?",
            (new_status, resolution or None, resolved_at, incident_id))
    # Тревоги по этому происшествию считаем просмотренными: диспетчер его уже взял в работу.
    if new_status != "new":
        execute("UPDATE alerts SET seen = 1 WHERE ref_id = ? AND kind IN ('sos', 'incident')", (incident_id,))
    flash(request, f"Статус: {INCIDENT_STATUS[new_status].lower()}")
    back = f_str(form, "back", 500)
    if back.startswith("/incidents") and not back.startswith("//"):
        return RedirectResponse(back, status_code=303)
    return RedirectResponse(f"/incidents/{incident_id}", status_code=303)
