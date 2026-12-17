"""Что происходит сейчас: статусы объектов и смен, KPI, лента тревог.

Цвет объекта на карте:
  red    — непросмотренная тревога SOS или awake_missed за последний час;
  yellow — обход просрочен: последняя ПОДТВЕРЖДЁННАЯ отметка (или начало смены) старше
           round_interval_min. Как в фоновом контроле (watch): отметка без геолокации или далеко
           от точки (verified = 0) обход не продлевает — иначе «фото QR-кода из дома» давало бы зелёный;
  green  — смена идёт, обход в норме;
  grey   — нет охраны (нет открытой смены).
Если у объекта нет ни одной активной точки обхода, обход не требуется и просрочки нет.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from shared.db import fmt, row, rows

from .common import alert_kind_label, fmt_minutes, to_dt

RED_KINDS = ("sos", "awake_missed")
STATUS_ORDER = {"grey": 0, "green": 1, "yellow": 2, "red": 3}
STATUS_LABEL = {"green": "Обход в норме", "yellow": "Обход просрочен", "red": "Тревога", "grey": "Нет охраны"}


def _alarms(at: datetime) -> list[dict]:
    return rows(
        "SELECT a.id, a.kind, a.created_at, a.guard_id, a.shift_id, a.text,"
        "       COALESCE(a.object_id, s.object_id) AS obj"
        " FROM alerts a LEFT JOIN shifts s ON s.id = a.shift_id"
        " WHERE a.seen = 0 AND a.kind IN ('sos', 'awake_missed') AND a.created_at >= ?"
        " ORDER BY a.created_at DESC",
        (fmt(at - timedelta(hours=1)),),
    )


def open_shifts(at: datetime | None = None, alarms: list[dict] | None = None) -> list[dict]:
    """Открытые смены с расчётом обхода: last_scan_at, cp_done/cp_total, overdue_min, status."""
    at = at or datetime.now()
    alarms = _alarms(at) if alarms is None else alarms
    shifts = rows(
        "SELECT s.id, s.guard_id, s.object_id, s.started_at, s.start_distance_m, s.start_selfie,"
        "       g.full_name AS guard_name, g.phone AS guard_phone, g.tg_username,"
        "       o.name AS object_name, o.round_interval_min, o.radius_m,"
        "       (SELECT MAX(cs.scanned_at) FROM checkpoint_scans cs"
        "         WHERE cs.shift_id = s.id AND cs.verified = 1) AS last_scan_at,"
        # Отметки без подтверждения после последней подтверждённой: видны диспетчеру, но обход не продлевают.
        "       (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 0"
        "         AND cs.scanned_at >= COALESCE((SELECT MAX(v.scanned_at) FROM checkpoint_scans v"
        "                                        WHERE v.shift_id = s.id AND v.verified = 1), s.started_at)"
        "       ) AS unverified_since,"
        "       (SELECT MAX(cs.scanned_at) FROM checkpoint_scans cs"
        "         WHERE cs.shift_id = s.id AND cs.verified = 0) AS last_unverified_at,"
        "       (SELECT COUNT(*) FROM checkpoints c WHERE c.object_id = s.object_id AND c.active = 1) AS cp_total,"
        # Точки, отмеченные за текущий интервал обхода (но не раньше начала смены).
        "       (SELECT COUNT(DISTINCT cs.checkpoint_id) FROM checkpoint_scans cs"
        "          JOIN checkpoints c ON c.id = cs.checkpoint_id AND c.active = 1"
        "         WHERE cs.shift_id = s.id AND cs.verified = 1 AND cs.scanned_at >= MAX(s.started_at,"
        "               datetime(?, '-' || MAX(1, COALESCE(NULLIF(o.round_interval_min, 0), 120)) || ' minutes'))"
        "       ) AS cp_done"
        " FROM shifts s JOIN guards g ON g.id = s.guard_id JOIN objects o ON o.id = s.object_id"
        " WHERE s.ended_at IS NULL ORDER BY o.name, s.started_at",
        (fmt(at),),
    )
    for s in shifts:
        interval = max(1, int(s["round_interval_min"] or 120))
        started = to_dt(s["started_at"]) or at
        s["cp_done"] = int(s["cp_done"] or 0)
        s["unverified_since"] = int(s["unverified_since"] or 0)
        ref = to_dt(s["last_scan_at"]) or started
        due = ref + timedelta(minutes=interval)
        s["next_round_at"] = fmt(due)
        overdue = (at - due).total_seconds() / 60
        s["overdue_min"] = int(overdue) if overdue > 0 and s["cp_total"] else 0
        s["overdue"] = bool(s["overdue_min"])
        # Тревога красит только смену своего охранника. Тревога без смены (например, SOS
        # от охранника вне смены) относится ко всем сменам объекта.
        hits = [a for a in alarms
                if a["shift_id"] == s["id"] or (a["shift_id"] is None and a["obj"] == s["object_id"])]
        s["alarm"] = bool(hits)
        s["alarm_kinds"] = sorted({a["kind"] for a in hits})
        if s["alarm"]:
            s["status"] = "red"
            s["status_text"] = ", ".join(alert_kind_label(k) for k in s["alarm_kinds"])
        elif s["overdue"]:
            s["status"] = "yellow"
            s["status_text"] = f"Обход просрочен на {fmt_minutes(s['overdue_min'])}"
        else:
            s["status"] = "green"
            s["status_text"] = "Обход в норме" if s["cp_total"] else "Точек обхода нет"
    return shifts


def snapshot(at: datetime | None = None) -> dict:
    """Всё для страницы «Сейчас»: KPI, объекты со статусами, открытые смены."""
    at = at or datetime.now()
    alarms = _alarms(at)
    shifts = open_shifts(at, alarms)
    objects = rows(
        "SELECT o.id, o.name, o.address, o.lat, o.lon, o.radius_m, o.round_interval_min, o.active"
        " FROM objects o"
        " WHERE o.active = 1 OR o.id IN (SELECT object_id FROM shifts WHERE ended_at IS NULL)"
        " ORDER BY o.name"
    )
    for o in objects:
        mine = [s for s in shifts if s["object_id"] == o["id"]]
        obj_alarms = [a for a in alarms if a["obj"] == o["id"]]
        o["guards"] = [s["guard_name"] for s in mine]
        o["shift_ids"] = [s["id"] for s in mine]
        if obj_alarms:
            o["status"] = "red"
            o["status_text"] = ", ".join(sorted({alert_kind_label(a["kind"]) for a in obj_alarms}))
        elif not mine:
            o["status"] = "grey"
            o["status_text"] = STATUS_LABEL["grey"]
        else:
            worst = max(mine, key=lambda s: STATUS_ORDER[s["status"]])
            o["status"] = worst["status"]
            o["status_text"] = worst["status_text"]

    day_ago = fmt(at - timedelta(days=1))
    a24 = row(
        "SELECT COUNT(*) AS n, COALESCE(SUM(CASE WHEN seen = 0 THEN 1 ELSE 0 END), 0) AS unseen"
        " FROM alerts WHERE created_at >= ? AND severity IN ('warning', 'critical')",
        (day_ago,),
    ) or {"n": 0, "unseen": 0}
    active_objects = [o for o in objects if o["active"]]
    guarded = sum(1 for o in active_objects if o["guards"])
    kpi = {
        "on_shift": len({s["guard_id"] for s in shifts}),
        "guarded": guarded,
        "unguarded": len(active_objects) - guarded,
        "objects_total": len(active_objects),
        "alerts_24h": int(a24["n"]),
        "alerts_24h_unseen": int(a24["unseen"]),
        "overdue": sum(1 for s in shifts if s["overdue"]),
        "alarm_objects": sum(1 for o in objects if o["status"] == "red"),
    }
    return {"generated_at": fmt(at), "kpi": kpi, "objects": objects, "shifts": shifts}


def alert_link(a: dict) -> str:
    """Куда ведёт клик по тревоге."""
    if a.get("kind") in ("sos", "incident") and a.get("ref_id"):
        return f"/incidents/{a['ref_id']}"
    if a.get("shift_id"):
        return f"/shifts/{a['shift_id']}"
    if a.get("kind") == "license_expiring" and a.get("guard_id"):
        return f"/guards/{a['guard_id']}"
    if a.get("object_id"):
        return f"/objects/{a['object_id']}"
    return ""


def alerts_feed(limit: int = 40, important_only: bool = False) -> dict:
    where = "WHERE a.severity IN ('warning', 'critical')" if important_only else ""
    items = rows(
        "SELECT a.*, o.name AS object_name, g.full_name AS guard_name"
        " FROM alerts a LEFT JOIN objects o ON o.id = a.object_id"
        " LEFT JOIN guards g ON g.id = a.guard_id "
        f"{where} ORDER BY a.created_at DESC, a.id DESC LIMIT ?",
        (max(0, min(int(limit), 200)),),
    )
    for a in items:
        a["kind_label"] = alert_kind_label(a["kind"])
        a["link"] = alert_link(a)
    counts = row(
        "SELECT COUNT(*) AS unseen,"
        "       COALESCE(SUM(CASE WHEN severity IN ('warning', 'critical') THEN 1 ELSE 0 END), 0) AS important"
        " FROM alerts WHERE seen = 0"
    ) or {"unseen": 0, "important": 0}
    return {"items": items, "unseen": int(counts["unseen"]), "unseen_important": int(counts["important"])}
