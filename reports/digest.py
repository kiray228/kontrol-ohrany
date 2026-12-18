"""Сводка за сутки для чата диспетчеров (Telegram HTML: <b>, <i>, не длиннее 4096 символов)."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from html import escape

from shared.config import settings
from shared.db import rows

from .common import (
    WEEKDAYS_SHORT, clip_text, fmt_distance, fmt_pct, kind_short, make_period, num, pct, plural,
    quoted, short_name, status_label,
)
from .stats import collect

TG_LIMIT = 4096
LIST_LIMIT = 5          # сколько строк показывать в каждом списке
NAME_LIMIT = 60         # длинные названия объектов обрезаются: сводку читают с телефона
ROUNDS_ALERT_PCT = 80.0  # ниже — объект попадает в «главное»
GEO_ALERT_PCT = 70.0


def t(value) -> str:
    """Экранирование для Telegram HTML."""
    return escape("" if value is None else str(value), quote=False)


def q(name) -> str:
    """Экранированное название в «кавычках», в одну строку и не длиннее NAME_LIMIT."""
    return t(quoted(clip_text(name, NAME_LIMIT)))


def _hm(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def _cut(text: str | None, n: int = 70) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _more(total: int, shown: int) -> list[str]:
    return [f"   <i>…и ещё {total - shown}</i>"] if total > shown else []


def build_digest(day) -> str:
    period = make_period(day, day)
    d = period.date_from
    data = collect(period)
    objects = {o["id"]: o for o in rows("SELECT id, name, active FROM objects")}

    def obj_name(oid) -> str:
        if oid is None:
            return "без объекта"
        return objects.get(oid, {}).get("name") or f"объект №{oid}"

    def where(oid) -> str:
        """«Название» в кавычках или «без объекта» без кавычек."""
        return "без объекта" if oid is None or oid not in objects else q(obj_name(oid))

    lines: list[str] = []
    title_day = f"{d:%d.%m.%Y}, {WEEKDAYS_SHORT[d.weekday()]}"
    lines.append(f"<b>📋 Сводка за {title_day}</b>")
    sub = t(settings.agency_name)
    if not period.is_complete:
        sub += f" · на {period.effective_end:%H:%M}"
    lines.append(f"<i>{sub}</i>")

    # ---------------- исходные данные
    shifts = data.shifts
    starts = data.starts()
    far = [s for s in starts if s.is_far]
    hours = sum(s.hours for s in shifts)
    incidents = data.incidents
    sos = [i for i in incidents if i["kind"] == "sos"]
    other_inc = [i for i in incidents if i["kind"] != "sos"]
    missed = [a for a in data.awake if a["eff_status"] == "missed"]
    awake_total = sum(1 for a in data.awake if a["eff_status"] in ("ok", "missed"))
    windows = data.windows
    w_done = sum(1 for w in windows if w.done)

    obj_w: dict[int, list] = defaultdict(list)
    for w in windows:
        obj_w[w.object_id].append(w)
    obj_scans: dict[int, list] = defaultdict(list)
    for sc in data.scans:
        obj_scans[sc["object_id"]].append(sc)
    active_objects = [o for o in objects.values() if o["active"]]
    shift_objects = {s.object_id for s in shifts}
    no_shift_objects = [o for o in active_objects if o["id"] not in shift_objects]

    # ---------------- главное
    problems: list[str] = []
    for i in sos:
        if i["status"] != "closed":
            place = f"на {where(i['object_id'])}" if i["object_id"] in objects else "без объекта"
            problems.append(f"🆘 SOS {_hm(i['dt'])} {place} "
                            f"({t(short_name(i['guard_name']))}) — <b>{t(status_label(i['status']).lower())}</b>")
    by_guard_missed = Counter((a["guard_id"], a["guard_name"], a["object_id"]) for a in missed)
    for (gid, name, oid), n in by_guard_missed.most_common():
        problems.append(f"😴 {t(short_name(name))}: без ответа {n} "
                        f"{plural(n, 'проверка', 'проверки', 'проверок')} бодрствования "
                        f"({q(obj_name(oid))})")
    bad_rounds = []
    for oid, ws in obj_w.items():
        p = pct(sum(1 for w in ws if w.done), len(ws))
        if p is not None and p < ROUNDS_ALERT_PCT:
            bad_rounds.append((p, oid, ws))
    for p, oid, ws in sorted(bad_rounds, key=lambda x: x[0]):
        miss = sum(1 for w in ws if not w.done)
        problems.append(f"🚶 {q(obj_name(oid))}: обходы выполнены на {fmt_pct(p)}, "
                        f"просрочено {miss} из {len(ws)}")
    open_other = [i for i in other_inc if i["status"] != "closed"]
    if open_other:
        problems.append(f"⚠️ Не закрыто {len(open_other)} "
                        f"{plural(len(open_other), 'происшествие', 'происшествия', 'происшествий')}")
    for s in far:
        problems.append(f"📍 {t(short_name(s.guard_name))}: заступление в "
                        f"{fmt_distance(s.start_distance_m)} от {q(s.object_name)}")
    for oid, scs in obj_scans.items():
        chk = [s for s in scs if s["checkable"]]   # без координат точки/объекта проверить нельзя
        p = pct(sum(1 for s in chk if s["verified"]), len(chk))
        if p is not None and p < GEO_ALERT_PCT and len(chk) >= 5:
            problems.append(f"🛰 {q(obj_name(oid))}: только {fmt_pct(p)} отметок подтверждены геолокацией")
    if no_shift_objects and shifts:
        names = ", ".join(f"{q(o['name'])}" for o in no_shift_objects[:4])
        more = f" и ещё {len(no_shift_objects) - 4}" if len(no_shift_objects) > 4 else ""
        problems.append(f"🏢 Без смен за сутки: {names}{more}")

    lines.append("")
    lines.append("<b>❗ Главное</b>")
    if problems:
        shown = problems[:LIST_LIMIT]
        lines += [f"{k}. {p}" for k, p in enumerate(shown, 1)]
        lines += _more(len(problems), len(shown))
    else:
        lines.append("✅ Серьёзных нарушений нет")

    # ---------------- смены
    lines.append("")
    lines.append("<b>👮 Смены</b>")
    if shifts:
        lines.append(f"Смен: <b>{len(shifts)}</b> на {len(shift_objects)} "
                     f"{plural(len(shift_objects), 'объекте', 'объектах', 'объектах')}, "
                     f"{num(round(hours))} чел.-ч; заступлений за сутки: {len(starts)}")
    else:
        lines.append("Смен не было")
    open_now = rows("SELECT COUNT(*) AS n FROM shifts WHERE ended_at IS NULL")[0]["n"]
    lines.append(f"Сейчас на посту: <b>{open_now}</b>")

    # ---------------- SOS и происшествия
    lines.append("")
    lines.append("<b>🆘 SOS и происшествия</b>")
    if not incidents:
        lines.append("Не было ✅")
    else:
        if sos:
            lines.append(f"SOS: <b>{len(sos)}</b>")
            for i in sos[:LIST_LIMIT]:
                lines.append(f" • {_hm(i['dt'])} {where(i['object_id'])} — "
                             f"{t(short_name(i['guard_name']))}, <i>{t(status_label(i['status']).lower())}</i>")
            lines += _more(len(sos), LIST_LIMIT)
        if other_inc:
            kinds = Counter(i["kind"] for i in other_inc)
            kinds_txt = ", ".join(f"{t(kind_short(k))} {n}" for k, n in kinds.most_common())
            closed = sum(1 for i in other_inc if i["status"] == "closed")
            lines.append(f"Происшествий: <b>{len(other_inc)}</b> ({kinds_txt}), закрыто {closed}")
            for i in other_inc[:LIST_LIMIT]:
                txt = _cut(i["text"])
                quote = f": {q(txt)}" if txt else ""
                lines.append(f" • {_hm(i['dt'])} {where(i['object_id'])} — "
                             f"{t(kind_short(i['kind']))}{quote}, <i>{t(status_label(i['status']).lower())}</i>")
            lines += _more(len(other_inc), LIST_LIMIT)

    # ---------------- проверки бодрствования
    lines.append("")
    lines.append("<b>😴 Проверки бодрствования</b>")
    if not awake_total:
        lines.append("Проверок не было")
    elif not missed:
        lines.append("Ответ получен на единственную проверку ✅" if awake_total == 1 else
                     f"Ответ получен на все {awake_total} "
                     f"{plural(awake_total, 'проверку', 'проверки', 'проверок')} ✅")
    else:
        lines.append(f"Пропущено <b>{len(missed)}</b> из {awake_total}")
        items = by_guard_missed.most_common()
        for (gid, name, oid), n in items[:LIST_LIMIT]:
            times = ", ".join(_hm(a["dt"]) for a in missed if a["guard_id"] == gid and a["object_id"] == oid)
            lines.append(f" • {t(short_name(name))} ({q(obj_name(oid))}) — {n}: {times}")
        lines += _more(len(items), LIST_LIMIT)

    # ---------------- обходы
    lines.append("")
    lines.append("<b>🚶 Обходы</b>")
    if not windows:
        lines.append("Плановых обходов не было")
    else:
        if w_done == len(windows):
            lines.append(f"Выполнено <b>100%</b> ({w_done} из {len(windows)}), без просрочек ✅")
        else:
            lines.append(f"Выполнено <b>{fmt_pct(pct(w_done, len(windows)))}</b> ({w_done} из {len(windows)}), "
                         f"просрочено {len(windows) - w_done}")
        overdue = []
        for oid, ws in obj_w.items():
            miss = sum(1 for w in ws if not w.done)
            if miss:
                overdue.append((miss, oid, ws))
        overdue.sort(key=lambda x: (-x[0], obj_name(x[1])))
        for miss, oid, ws in overdue[:LIST_LIMIT]:
            p = pct(len(ws) - miss, len(ws))
            lines.append(f" • {q(obj_name(oid))} — просрочено {miss} из {len(ws)} ({fmt_pct(p)})")
        lines += _more(len(overdue), LIST_LIMIT)

    # ---------------- далёкие заступления
    if far:
        lines.append("")
        lines.append("<b>📍 Заступления далеко от объекта</b>")
        for s in far[:LIST_LIMIT]:
            lines.append(f" • {_hm(s.started)} {t(short_name(s.guard_name))} — "
                         f"{fmt_distance(s.start_distance_m)} от {q(s.object_name)}")
        lines += _more(len(far), LIST_LIMIT)

    return _fit("\n".join(lines))


def _fit(text: str, limit: int = TG_LIMIT) -> str:
    """Обрезает текст по границе строки (теги в строках сбалансированы), если он длиннее лимита."""
    if len(text) <= limit:
        return text
    tail = "\n<i>…сводка сокращена, подробности в веб-панели</i>"
    cut = text[: limit - len(tail)]
    nl = cut.rfind("\n")
    if nl > 0:
        cut = cut[:nl]
    return cut + tail
