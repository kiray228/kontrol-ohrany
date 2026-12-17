"""Журнал смен и карточка смены с таймлайном."""
from __future__ import annotations

from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request

from shared.config import settings
from shared.db import fmt, row, rows

from ..common import (fmt_minutes, minutes_between, next_day, parse_period, plural, q_int,
                      render, to_dt)

router = APIRouter()

PAGE_SIZE = 50


def _filter_options() -> tuple[list[dict], list[dict]]:
    objects = rows("SELECT id, name FROM objects ORDER BY active DESC, name")
    guards = rows("SELECT id, full_name FROM guards ORDER BY active DESC, full_name")
    return objects, guards


@router.get("/shifts")
def shifts_list(request: Request, date_from: str | None = None, date_to: str | None = None,
                object_id: str | None = None, guard_id: str | None = None, page: str | None = None):
    d_from, d_to = parse_period(date_from, date_to, default_days=7)
    oid, gid = q_int(object_id), q_int(guard_id)
    pg = max(1, q_int(page) or 1)
    where = ["s.started_at < ?", "(s.ended_at IS NULL OR s.ended_at >= ?)"]
    params: list = [next_day(d_to), d_from]
    if oid:
        where.append("s.object_id = ?")
        params.append(oid)
    if gid:
        where.append("s.guard_id = ?")
        params.append(gid)
    where_sql = " AND ".join(where)
    total = row(f"SELECT COUNT(*) AS n FROM shifts s WHERE {where_sql}", tuple(params))["n"]
    items = rows(
        "SELECT s.*, g.full_name AS guard_name, o.name AS object_name, o.radius_m,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id) AS scans,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 1) AS scans_ok,"
        "  (SELECT COUNT(*) FROM awake_checks a WHERE a.shift_id = s.id AND a.status = 'ok') AS awake_ok,"
        "  (SELECT COUNT(*) FROM awake_checks a WHERE a.shift_id = s.id AND a.status = 'missed') AS awake_missed,"
        "  (SELECT COUNT(*) FROM incidents i WHERE i.shift_id = s.id) AS incidents"
        " FROM shifts s JOIN guards g ON g.id = s.guard_id JOIN objects o ON o.id = s.object_id"
        f" WHERE {where_sql} ORDER BY s.started_at DESC LIMIT ? OFFSET ?",
        tuple(params) + (PAGE_SIZE, (pg - 1) * PAGE_SIZE),
    )
    summary = period_summary(where_sql, tuple(params), d_from, next_day(d_to))
    filters = {"date_from": d_from, "date_to": d_to, "object_id": oid or "", "guard_id": gid or ""}
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    base_qs = urlencode({k: v for k, v in filters.items() if v})
    objects, guards = _filter_options()
    return render(request, "shifts_list.html", active="shifts", items=items, filters=filters,
                  objects=objects, guards=guards, total=total, page=pg, pages=pages, base_qs=base_qs,
                  summary=summary)


def period_summary(where_sql: str, params: tuple, start: str, end: str, at: datetime | None = None) -> dict:
    """Итоги по сменам, попавшим в фильтр, но только в пределах периода [start, end).

    Смена 20:00–08:00 через полночь в отчёт за второй день попадает восемью часами,
    а отметки и пропуски проверок считаются по их собственному времени.
    """
    now_s = fmt(at or datetime.now())
    return row(
        f"WITH sel AS (SELECT s.id, s.object_id, s.started_at, s.ended_at, s.start_distance_m"
        f"             FROM shifts s WHERE {where_sql})"
        " SELECT (SELECT COUNT(*) FROM sel) AS shifts,"
        "  (SELECT COALESCE(SUM(MAX(0, julianday(MIN(COALESCE(sel.ended_at, ?), ?))"
        "                            - julianday(MAX(sel.started_at, ?)))), 0) * 1440 FROM sel) AS minutes,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs JOIN sel ON sel.id = cs.shift_id"
        "     WHERE cs.verified = 1 AND cs.scanned_at >= ? AND cs.scanned_at < ?) AS scans,"
        "  (SELECT COUNT(*) FROM checkpoint_scans cs JOIN sel ON sel.id = cs.shift_id"
        "     WHERE cs.verified = 0 AND cs.scanned_at >= ? AND cs.scanned_at < ?) AS scans_unverified,"
        "  (SELECT COUNT(*) FROM awake_checks a JOIN sel ON sel.id = a.shift_id"
        "     WHERE a.status = 'missed' AND a.sent_at >= ? AND a.sent_at < ?) AS awake_missed,"
        "  (SELECT COUNT(*) FROM sel JOIN objects o ON o.id = sel.object_id"
        "     WHERE sel.start_distance_m > o.radius_m) AS far",
        tuple(params) + (now_s, end, start, start, end, start, end, start, end),
    ) or {"shifts": 0, "minutes": 0, "scans": 0, "scans_unverified": 0, "awake_missed": 0, "far": 0}


def _timeline(shift: dict, cp_total: int = 0, at: datetime | None = None) -> list[dict]:
    events: list[dict] = [{
        "at": shift["started_at"], "type": "start", "tone": "info", "title": "Заступил на смену",
    }]
    scans = rows(
        "SELECT cs.*, c.name AS cp_name, c.lat AS cp_lat, c.lon AS cp_lon FROM checkpoint_scans cs"
        " JOIN checkpoints c ON c.id = cs.checkpoint_id WHERE cs.shift_id = ? ORDER BY cs.scanned_at",
        (shift["id"],),
    )
    interval = max(1, int(shift["round_interval_min"] or 120))
    norm = f"Норма — не реже, чем раз в {fmt_minutes(interval)}"
    # Обход нужен, если у объекта есть активные точки (или отметки были — значит, точки были).
    rounds_required = bool(cp_total or scans)
    # Перерывы считаем, как фоновый контроль: только по подтверждённым отметкам (verified = 1).
    prev_at = shift["started_at"]
    skipped = 0  # неподтверждённые отметки внутри текущего перерыва
    for sc in scans:
        events.append({"at": sc["scanned_at"], "type": "scan", "tone": "ok" if sc["verified"] else "warn",
                       "title": f"Точка «{sc['cp_name']}»", "scan": sc})
        if not sc["verified"]:
            skipped += 1
            continue
        gap = minutes_between(prev_at, sc["scanned_at"])
        if rounds_required and gap is not None and gap > interval:
            events.append({"at": sc["scanned_at"], "type": "gap", "tone": "warn",
                           "title": f"Перерыв в обходе {fmt_minutes(gap)}", "sort": -1,
                           "text": norm + _skipped_note(skipped)})
        prev_at = sc["scanned_at"]
        skipped = 0
    has_verified = any(sc["verified"] for sc in scans)
    # Перерыв в конце смены или текущий: от последней отметки до сдачи смены (или до сейчас).
    end_at = shift["ended_at"] or fmt(at or datetime.now())
    tail = minutes_between(prev_at, end_at)
    if rounds_required and tail is not None and tail > interval:
        if shift["ended_at"]:
            events.append({"at": end_at, "type": "gap", "tone": "warn", "sort": -1,
                           "title": f"Перерыв в обходе {fmt_minutes(tail)}",
                           "text": f"До сдачи смены подтверждённых отметок не было. {norm}{_skipped_note(skipped)}"})
        else:
            events.append({"at": end_at, "type": "gap", "tone": "bad", "sort": 1,
                           "title": f"Нет обхода уже {fmt_minutes(tail)}",
                           "text": f"{'Последняя подтверждённая отметка' if has_verified else 'Начало смены'}"
                                   f" — {prev_at[11:16]}. {norm}{_skipped_note(skipped)}"})
    for a in rows("SELECT * FROM awake_checks WHERE shift_id = ? ORDER BY sent_at", (shift["id"],)):
        tone = {"ok": "ok", "missed": "bad"}.get(a["status"], "info")
        events.append({"at": a["sent_at"], "type": "awake", "tone": tone,
                       "title": "Проверка бодрствования", "awake": a})
    for i in rows("SELECT * FROM incidents WHERE shift_id = ? ORDER BY created_at", (shift["id"],)):
        events.append({"at": i["created_at"], "type": "incident", "tone": "bad" if i["kind"] == "sos" else "warn",
                       "title": "Происшествие", "incident": i})
    for al in rows("SELECT * FROM alerts WHERE shift_id = ? AND kind = 'round_missed' ORDER BY created_at",
                   (shift["id"],)):
        events.append({"at": al["created_at"], "type": "alert", "tone": "warn", "title": "Тревога: пропущен обход",
                       "text": al["text"]})
    if shift["ended_at"]:
        events.append({"at": shift["ended_at"], "type": "end", "tone": "info", "title": "Сдал смену"})
    events.sort(key=lambda e: (to_dt(e["at"]) or to_dt(shift["started_at"]), e.get("sort", 0)))
    return _group_rounds(events)


def _skipped_note(n: int) -> str:
    return f". Отметок без подтверждения за это время: {n} — обход не засчитывают" if n else ""


ROUND_GAP_MIN = 30  # отметки, между которыми меньше 30 минут, считаем одним обходом


def _group_rounds(events: list[dict]) -> list[dict]:
    """Подряд идущие отметки точек сворачиваем в один пункт «Обход» — иначе 12-часовая смена нечитаема."""
    out: list[dict] = []
    run: list[dict] = []

    def flush():
        if len(run) == 1:
            out.append(run[0])
        elif run:
            scans = [e["scan"] for e in run]
            bad = sum(1 for s in scans if not s["verified"])
            points = len({s["checkpoint_id"] for s in scans if s["verified"]})  # засчитанные точки
            title = (f"Обход: {points} {plural(points, 'точка', 'точки', 'точек')}" if points
                     else "Отметки без подтверждения — обход не засчитан")
            out.append({
                "at": run[0]["at"], "end": run[-1]["at"], "type": "round", "tone": "warn" if bad else "ok",
                "title": title, "scans": scans, "unverified": bad,
            })
        run.clear()

    for e in events:
        if e["type"] == "scan":
            if run and (minutes_between(run[-1]["at"], e["at"]) or 0) > ROUND_GAP_MIN:
                flush()
            run.append(e)
        else:
            flush()
            out.append(e)
    flush()
    return out


@router.get("/shifts/{shift_id:id}")
def shift_detail(request: Request, shift_id: int):
    shift = row(
        "SELECT s.*, g.full_name AS guard_name, g.phone AS guard_phone, g.tg_username,"
        "  o.name AS object_name, o.address AS object_address, o.lat AS object_lat, o.lon AS object_lon,"
        "  o.radius_m, o.round_interval_min"
        " FROM shifts s JOIN guards g ON g.id = s.guard_id JOIN objects o ON o.id = s.object_id"
        " WHERE s.id = ?",
        (shift_id,),
    )
    if not shift:
        raise HTTPException(404, "Смена не найдена")
    checkpoints = rows("SELECT id, name, lat, lon FROM checkpoints WHERE object_id = ? AND active = 1"
                       " ORDER BY sort_order, id", (shift["object_id"],))
    events = _timeline(shift, cp_total=len(checkpoints))
    scans = [e["scan"] for e in events if e["type"] == "scan"]
    scans += [s for e in events if e["type"] == "round" for s in e["scans"]]
    scans.sort(key=lambda s: s["scanned_at"])
    counts = {
        "scans": len(scans),
        "scans_ok": sum(1 for s in scans if s["verified"]),
        "scans_unverified": sum(1 for s in scans if not s["verified"]),
        "cp_visited": len({s["checkpoint_id"] for s in scans if s["verified"]}),  # как в фоновом контроле
        "cp_total": len(checkpoints),
        "awake_ok": sum(1 for e in events if e["type"] == "awake" and e["awake"]["status"] == "ok"),
        "awake_missed": sum(1 for e in events if e["type"] == "awake" and e["awake"]["status"] == "missed"),
        "incidents": sum(1 for e in events if e["type"] == "incident"),
        "gaps": sum(1 for e in events if e["type"] == "gap"),
    }
    map_points = {
        "object": [shift["object_lat"], shift["object_lon"]] if shift["object_lat"] is not None else None,
        "radius": shift["radius_m"],
        "start": [shift["start_lat"], shift["start_lon"]] if shift["start_lat"] is not None else None,
        "end": [shift["end_lat"], shift["end_lon"]] if shift["end_lat"] is not None else None,
        "checkpoints": [{"name": c["name"], "lat": c["lat"], "lon": c["lon"]}
                        for c in checkpoints if c["lat"] is not None],
        "scans": [{"name": s["cp_name"], "lat": s["lat"], "lon": s["lon"], "ok": bool(s["verified"]),
                   "at": s["scanned_at"][11:16]} for s in scans if s["lat"] is not None],
        "center": list(settings.demo_center),
    }
    return render(request, "shift_detail.html", active="shifts", s=shift, events=events, counts=counts,
                  map_points=map_points, checkpoint_radius=settings.checkpoint_radius_m)
