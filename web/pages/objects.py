"""Объекты, точки обхода и печать QR-карточек."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from shared.config import deep_link, settings
from shared.db import execute, get_conn, new_code, row, rows

from ..common import f_float, f_int, f_str, flash, form_data, q_int, render

router = APIRouter()

OBJECT_DEFAULTS = {
    "id": None, "name": "", "address": "", "client_name": "", "client_contact": "",
    "lat": None, "lon": None, "radius_m": 300, "round_interval_min": 120, "active": 1,
}


def _object_or_404(object_id: int) -> dict:
    obj = row("SELECT * FROM objects WHERE id = ?", (object_id,))
    if not obj:
        raise HTTPException(404, "Объект не найден")
    return obj


def _checkpoints(object_id: int) -> list[dict]:
    return rows(
        "SELECT c.*,"
        # Как в обходе: «отмечена» — только подтверждённые геолокацией отметки, остальные отдельно.
        "       (SELECT MAX(cs.scanned_at) FROM checkpoint_scans cs"
        "         WHERE cs.checkpoint_id = c.id AND cs.verified = 1) AS last_scan_at,"
        "       (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.checkpoint_id = c.id AND cs.verified = 1) AS scans,"
        "       (SELECT COUNT(*) FROM checkpoint_scans cs"
        "         WHERE cs.checkpoint_id = c.id AND cs.verified = 0) AS scans_unverified"
        " FROM checkpoints c WHERE c.object_id = ? ORDER BY c.active DESC, c.sort_order, c.id",
        (object_id,),
    )


def _read_object_form(form) -> tuple[dict, dict]:
    data = {
        "name": f_str(form, "name", 200),
        "address": f_str(form, "address", 300),
        "client_name": f_str(form, "client_name", 200),
        "client_contact": f_str(form, "client_contact", 300),
        "lat": f_float(form, "lat"),
        "lon": f_float(form, "lon"),
        "radius_m": f_int(form, "radius_m"),
        "round_interval_min": f_int(form, "round_interval_min"),
        "active": 1 if form.get("active") else 0,
    }
    errors: dict[str, str] = {}
    if not data["name"]:
        errors["name"] = "Укажите название объекта"
    if (data["lat"] is None) != (data["lon"] is None):
        errors["lat"] = "Укажите обе координаты или ни одной"
    if data["lat"] is not None and not -90 <= data["lat"] <= 90:
        errors["lat"] = "Широта должна быть от −90 до 90"
    if data["lon"] is not None and not -180 <= data["lon"] <= 180:
        errors["lon"] = "Долгота должна быть от −180 до 180"
    if f_str(form, "lat") and data["lat"] is None:
        errors["lat"] = "Широта — число, например 43.2380"
    if f_str(form, "lon") and data["lon"] is None:
        errors["lon"] = "Долгота — число, например 76.9450"
    if data["radius_m"] is None or not 10 <= data["radius_m"] <= 10000:
        errors["radius_m"] = "Радиус — от 10 до 10 000 м"
    if data["round_interval_min"] is None or not 10 <= data["round_interval_min"] <= 1440:
        errors["round_interval_min"] = "Интервал обхода — от 10 до 1440 минут"
    return data, errors


# ---------- объекты ----------

@router.get("/objects")
def objects_list(request: Request):
    items = rows(
        "SELECT o.*,"
        "  (SELECT COUNT(*) FROM checkpoints c WHERE c.object_id = o.id AND c.active = 1) AS cp_active,"
        "  (SELECT COUNT(*) FROM checkpoints c WHERE c.object_id = o.id) AS cp_total,"
        "  (SELECT GROUP_CONCAT(g.full_name, ', ') FROM shifts s JOIN guards g ON g.id = s.guard_id"
        "     WHERE s.object_id = o.id AND s.ended_at IS NULL) AS on_duty,"
        "  (SELECT COUNT(*) FROM incidents i WHERE i.object_id = o.id AND i.status != 'closed') AS open_incidents"
        " FROM objects o ORDER BY o.active DESC, o.name"
    )
    return render(request, "objects_list.html", active="objects", items=items)


@router.get("/objects/new")
def object_new(request: Request):
    return render(request, "object_form.html", active="objects", obj=dict(OBJECT_DEFAULTS),
                  errors={}, checkpoints=[], recent=[], guards=[])


@router.post("/objects/new")
def object_create(request: Request, form=Depends(form_data)):
    data, errors = _read_object_form(form)
    if errors:
        return render(request, "object_form.html", status_code=400, active="objects",
                      obj={**OBJECT_DEFAULTS, **data}, errors=errors, checkpoints=[], recent=[], guards=[])
    object_id = execute(
        "INSERT INTO objects (name, address, client_name, client_contact, lat, lon, radius_m,"
        " round_interval_min, active) VALUES (:name, :address, :client_name, :client_contact,"
        " :lat, :lon, :radius_m, :round_interval_min, :active)",
        data,
    )
    flash(request, f"Объект «{data['name']}» создан. Добавьте точки обхода.")
    return RedirectResponse(f"/objects/{object_id}#checkpoints", status_code=303)


def _object_side(object_id: int) -> dict:
    """Боковые блоки карточки объекта: точки, последние смены, закреплённые охранники."""
    recent = rows(
        "SELECT s.id, s.started_at, s.ended_at, g.full_name AS guard_name,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 1) AS scans,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 0) AS scans_unverified"
        " FROM shifts s JOIN guards g ON g.id = s.guard_id WHERE s.object_id = ?"
        " ORDER BY s.started_at DESC LIMIT 8",
        (object_id,),
    )
    guards = rows("SELECT id, full_name FROM guards WHERE object_id = ? AND active = 1 ORDER BY full_name",
                  (object_id,))
    return {"checkpoints": _checkpoints(object_id), "recent": recent, "guards": guards}


@router.get("/objects/{object_id:id}")
def object_edit(request: Request, object_id: int):
    obj = _object_or_404(object_id)
    return render(request, "object_form.html", active="objects", obj=obj, errors={}, **_object_side(object_id))


@router.post("/objects/{object_id:id}")
def object_update(request: Request, object_id: int, form=Depends(form_data)):
    obj = _object_or_404(object_id)
    data, errors = _read_object_form(form)
    if errors:
        return render(request, "object_form.html", status_code=400, active="objects",
                      obj={**obj, **data}, errors=errors, **_object_side(object_id))
    execute(
        "UPDATE objects SET name = :name, address = :address, client_name = :client_name,"
        " client_contact = :client_contact, lat = :lat, lon = :lon, radius_m = :radius_m,"
        " round_interval_min = :round_interval_min, active = :active WHERE id = :id",
        {**data, "id": object_id},
    )
    flash(request, "Изменения сохранены")
    return RedirectResponse(f"/objects/{object_id}", status_code=303)


# ---------- точки обхода ----------

def _insert_checkpoint(object_id: int, name: str, lat: float | None, lon: float | None) -> int:
    nxt = row("SELECT COALESCE(MAX(sort_order), 0) + 10 AS n FROM checkpoints WHERE object_id = ?",
              (object_id,))
    for _ in range(5):
        try:
            return execute(
                "INSERT INTO checkpoints (object_id, name, code, lat, lon, sort_order) VALUES (?, ?, ?, ?, ?, ?)",
                (object_id, name, new_code(), lat, lon, nxt["n"] if nxt else 10),
            )
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("Не удалось подобрать уникальный код точки")


def _cp_or_404(object_id: int, cp_id: int) -> dict:
    cp = row("SELECT * FROM checkpoints WHERE id = ? AND object_id = ?", (cp_id, object_id))
    if not cp:
        raise HTTPException(404, "Точка обхода не найдена")
    return cp


def _cp_coords(form, prefix: str) -> tuple[float | None, float | None, str | None]:
    lat, lon = f_float(form, f"{prefix}lat"), f_float(form, f"{prefix}lon")
    # Опечатка (43,2501,5) не должна молча стирать координаты: f_float вернёт None.
    if f_str(form, f"{prefix}lat") and lat is None:
        return None, None, "Широта точки — число, например 43.2380 (можно с запятой: 43,2380)"
    if f_str(form, f"{prefix}lon") and lon is None:
        return None, None, "Долгота точки — число, например 76.9450 (можно с запятой: 76,9450)"
    if (lat is None) != (lon is None):
        return None, None, "Укажите обе координаты точки или ни одной"
    if lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None, None, "Координаты точки вне допустимого диапазона"
    return lat, lon, None


@router.post("/objects/{object_id:id}/checkpoints")
def checkpoint_add(request: Request, object_id: int, form=Depends(form_data)):
    _object_or_404(object_id)
    name = f_str(form, "name", 120)
    lat, lon, err = _cp_coords(form, "")
    if not name:
        flash(request, "Укажите название точки", "bad")
    elif err:
        flash(request, err, "bad")
    else:
        _insert_checkpoint(object_id, name, lat, lon)
        flash(request, f"Точка «{name}» добавлена")
    return RedirectResponse(f"/objects/{object_id}#checkpoints", status_code=303)


@router.post("/objects/{object_id:id}/checkpoints/{cp_id:id}")
def checkpoint_update(request: Request, object_id: int, cp_id: int, form=Depends(form_data)):
    _cp_or_404(object_id, cp_id)
    name = f_str(form, "name", 120)
    lat, lon, err = _cp_coords(form, "")
    if not name:
        flash(request, "Название точки не может быть пустым", "bad")
    elif err:
        flash(request, err, "bad")
    else:
        execute("UPDATE checkpoints SET name = ?, lat = ?, lon = ? WHERE id = ?", (name, lat, lon, cp_id))
        flash(request, f"Точка «{name}» сохранена")
    return RedirectResponse(f"/objects/{object_id}#cp-{cp_id}", status_code=303)


@router.post("/objects/{object_id:id}/checkpoints/{cp_id:id}/toggle")
def checkpoint_toggle(request: Request, object_id: int, cp_id: int):
    cp = _cp_or_404(object_id, cp_id)
    execute("UPDATE checkpoints SET active = ? WHERE id = ?", (0 if cp["active"] else 1, cp_id))
    flash(request, f"Точка «{cp['name']}» {'выключена' if cp['active'] else 'включена'}")
    return RedirectResponse(f"/objects/{object_id}#checkpoints", status_code=303)


@router.post("/objects/{object_id:id}/checkpoints/{cp_id:id}/move")
def checkpoint_move(request: Request, object_id: int, cp_id: int, form=Depends(form_data)):
    _cp_or_404(object_id, cp_id)
    direction = f_str(form, "dir", 10)
    with get_conn() as c:
        ids = [r["id"] for r in c.execute(
            "SELECT id FROM checkpoints WHERE object_id = ? AND active = 1 ORDER BY sort_order, id",
            (object_id,))]
        if cp_id in ids:
            i = ids.index(cp_id)
            j = i - 1 if direction == "up" else i + 1
            if 0 <= j < len(ids):
                ids[i], ids[j] = ids[j], ids[i]
            for n, cid in enumerate(ids, start=1):
                c.execute("UPDATE checkpoints SET sort_order = ? WHERE id = ?", (n * 10, cid))
    return RedirectResponse(f"/objects/{object_id}#cp-{cp_id}", status_code=303)


@router.post("/objects/{object_id:id}/checkpoints/{cp_id:id}/recode")
def checkpoint_recode(request: Request, object_id: int, cp_id: int):
    cp = _cp_or_404(object_id, cp_id)
    for _ in range(5):
        try:
            execute("UPDATE checkpoints SET code = ? WHERE id = ?", (new_code(), cp_id))
            break
        except sqlite3.IntegrityError:
            continue
    flash(request, f"У точки «{cp['name']}» новый код. Распечатайте и повесьте новый QR — старый больше не работает.",
          "warn")
    return RedirectResponse(f"/objects/{object_id}#cp-{cp_id}", status_code=303)


# ---------- печать QR ----------

@router.get("/objects/{object_id:id}/qr")
def object_qr(request: Request, object_id: int, layout: str = "4", cp: str | None = None):
    obj = _object_or_404(object_id)
    cp = q_int(cp)
    items = rows(
        "SELECT * FROM checkpoints WHERE object_id = ? AND active = 1"
        + (" AND id = ?" if cp else "") + " ORDER BY sort_order, id",
        (object_id, cp) if cp else (object_id,),
    )
    for n, item in enumerate(items, start=1):
        item["n"] = n
        item["link"] = deep_link("cp_" + item["code"])
    per_page = 1 if layout == "1" else 4
    pages = [items[i:i + per_page] for i in range(0, len(items), per_page)]
    return render(request, "object_qr.html", obj=obj, items=items, pages=pages,
                  layout="1" if per_page == 1 else "4", cp=cp, bot_missing=not settings.bot_username)
