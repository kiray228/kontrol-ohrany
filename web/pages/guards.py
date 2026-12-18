"""Охранники: список, карточка, приглашение в бота, деактивация."""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from shared.config import deep_link, settings
from shared.db import execute, new_code, row, rows

from ..common import ROLES, days_left, f_int, f_str, flash, form_data, render, to_dt

router = APIRouter()

GUARD_DEFAULTS = {
    "id": None, "full_name": "", "phone": "", "role": "guard", "object_id": None,
    "license_until": "", "active": 1, "invite_code": None, "tg_user_id": None, "tg_username": None,
}


def _guard_or_404(guard_id: int) -> dict:
    g = row("SELECT * FROM guards WHERE id = ?", (guard_id,))
    if not g:
        raise HTTPException(404, "Охранник не найден")
    return g


def _objects() -> list[dict]:
    return rows("SELECT id, name, active FROM objects ORDER BY active DESC, name")


def _read_guard_form(form) -> tuple[dict, dict]:
    data = {
        "full_name": f_str(form, "full_name", 200),
        "phone": f_str(form, "phone", 40),
        "role": f_str(form, "role", 20) or "guard",
        "object_id": f_int(form, "object_id"),
        "license_until": f_str(form, "license_until", 10) or None,
    }
    errors: dict[str, str] = {}
    if not data["full_name"]:
        errors["full_name"] = "Укажите ФИО"
    if data["role"] not in ROLES:
        errors["role"] = "Неизвестная роль"
    if data["license_until"]:
        lic = to_dt(data["license_until"])
        if not lic:
            errors["license_until"] = "Дата в формате ГГГГ-ММ-ДД, например 2027-05-31"
        elif not 2000 <= lic.year <= 2100:
            errors["license_until"] = "Проверьте год: похоже на опечатку"
    if data["phone"] and sum(ch.isdigit() for ch in data["phone"]) < 5:
        errors["phone"] = "Укажите номер полностью, например +7 700 000 00 00"
    if data["object_id"] is not None and not row("SELECT id FROM objects WHERE id = ?", (data["object_id"],)):
        data["object_id"] = None
    return data, errors


def _new_invite(guard_id: int) -> None:
    for _ in range(5):
        try:
            execute("UPDATE guards SET invite_code = ?, tg_user_id = NULL, tg_username = NULL WHERE id = ?",
                    (new_code(), guard_id))
            return
        except sqlite3.IntegrityError:
            continue
    raise RuntimeError("Не удалось подобрать уникальный код приглашения")


@router.get("/guards")
def guards_list(request: Request):
    items = rows(
        "SELECT g.*, o.name AS object_name,"
        "  s.id AS shift_id, s.started_at AS shift_started_at, so.name AS shift_object,"
        "  (SELECT MAX(x.started_at) FROM shifts x WHERE x.guard_id = g.id) AS last_shift_at"
        " FROM guards g"
        " LEFT JOIN objects o ON o.id = g.object_id"
        " LEFT JOIN shifts s ON s.id = (SELECT id FROM shifts WHERE guard_id = g.id AND ended_at IS NULL"
        "                               ORDER BY started_at DESC LIMIT 1)"
        " LEFT JOIN objects so ON so.id = s.object_id"
        " ORDER BY g.active DESC, g.full_name"
    )
    active = [g for g in items if g["active"]]
    stats = {
        "total": len(active),
        "on_shift": sum(1 for g in active if g["shift_id"]),
        "unlinked": sum(1 for g in active if not g["tg_user_id"]),
        "license_soon": sum(1 for g in active
                            if (d := days_left(g["license_until"])) is not None and d < 30),
    }
    return render(request, "guards_list.html", active="guards", items=items, stats=stats)


@router.get("/guards/new")
def guard_new(request: Request):
    return render(request, "guard_form.html", active="guards", g=dict(GUARD_DEFAULTS), errors={},
                  objects=_objects(), shifts=[], open_shift=None, bot_missing=not settings.bot_username)


@router.post("/guards/new")
def guard_create(request: Request, form=Depends(form_data)):
    data, errors = _read_guard_form(form)
    if errors:
        return render(request, "guard_form.html", status_code=400, active="guards",
                      g={**GUARD_DEFAULTS, **data}, errors=errors, objects=_objects(), shifts=[],
                      open_shift=None, bot_missing=not settings.bot_username)
    guard_id = execute(
        "INSERT INTO guards (full_name, phone, role, object_id, license_until)"
        " VALUES (:full_name, :phone, :role, :object_id, :license_until)",
        data,
    )
    _new_invite(guard_id)
    flash(request, f"Охранник «{data['full_name']}» добавлен. Отправьте ему ссылку-приглашение.")
    return RedirectResponse(f"/guards/{guard_id}#invite", status_code=303)


def _guard_side(g: dict) -> dict:
    """Боковые блоки карточки охранника: последние смены, текущая смена, ссылка-приглашение."""
    shifts = rows(
        "SELECT s.*, o.name AS object_name, o.radius_m,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 1) AS scans,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 0) AS scans_unverified,"
        "  (SELECT COUNT(*) FROM awake_checks a WHERE a.shift_id = s.id AND a.status = 'missed') AS awake_missed"
        " FROM shifts s JOIN objects o ON o.id = s.object_id WHERE s.guard_id = ?"
        " ORDER BY s.started_at DESC LIMIT 10",
        (g["id"],),
    )
    return {
        "shifts": shifts,
        "open_shift": next((s for s in shifts if not s["ended_at"]), None),
        "bot_missing": not settings.bot_username,
        "invite_link": deep_link("inv_" + g["invite_code"]) if g["invite_code"] else "",
    }


@router.get("/guards/{guard_id:id}")
def guard_edit(request: Request, guard_id: int):
    # GET ничего не меняет: приглашение создаётся при добавлении охранника или кнопкой (POST /invite).
    g = _guard_or_404(guard_id)
    return render(request, "guard_form.html", active="guards", g=g, errors={}, objects=_objects(),
                  **_guard_side(g))


@router.post("/guards/{guard_id:id}")
def guard_update(request: Request, guard_id: int, form=Depends(form_data)):
    g = _guard_or_404(guard_id)
    data, errors = _read_guard_form(form)
    if errors:
        return render(request, "guard_form.html", status_code=400, active="guards", g={**g, **data},
                      errors=errors, objects=_objects(), **_guard_side(g))
    execute(
        "UPDATE guards SET full_name = :full_name, phone = :phone, role = :role, object_id = :object_id,"
        " license_until = :license_until WHERE id = :id",
        {**data, "id": guard_id},
    )
    flash(request, "Изменения сохранены")
    return RedirectResponse(f"/guards/{guard_id}", status_code=303)


@router.post("/guards/{guard_id:id}/invite")
def guard_invite(request: Request, guard_id: int):
    g = _guard_or_404(guard_id)
    _new_invite(guard_id)
    if not g["invite_code"] and not g["tg_user_id"]:
        flash(request, "Приглашение создано. Отправьте ссылку охраннику.")
    else:
        msg = "Создано новое приглашение. Старая ссылка больше не работает"
        if g["tg_user_id"]:
            msg += ", привязка к Telegram сброшена"
        flash(request, msg + ".", "warn")
    return RedirectResponse(f"/guards/{guard_id}#invite", status_code=303)


@router.post("/guards/{guard_id:id}/active")
def guard_toggle_active(request: Request, guard_id: int):
    g = _guard_or_404(guard_id)
    execute("UPDATE guards SET active = ? WHERE id = ?", (0 if g["active"] else 1, guard_id))
    if g["active"]:
        flash(request, f"«{g['full_name']}» деактивирован: бот больше не будет его принимать.", "warn")
    else:
        flash(request, f"«{g['full_name']}» снова активен.")
    return RedirectResponse(f"/guards/{guard_id}", status_code=303)
