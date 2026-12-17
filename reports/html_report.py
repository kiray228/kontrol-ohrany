"""HTML-отчёт для клиента по объекту: самодостаточный документ, готовый к печати на A4."""
from __future__ import annotations

import math
from datetime import date, timedelta
from html import escape

from shared.config import settings

from .common import (
    MONTHS_NOM, WEEKDAYS_SHORT, fmt_date, fmt_dt, fmt_hours, fmt_pct, kind_label, num, plural,
    quoted, short_name,
)
from .stats import ROUNDS_TARGET_PCT, WEIGHTS

# Цвета графиков (проверенная палитра: серия 1 — синий, серия 2 — оранжевый)
C_SERIES_1 = "#257de0"
C_SERIES_2 = "#f47230"
C_GRID = "#e7e7e7"
C_AXIS = "#c2c2c2"
C_TEXT = "#191919"
C_TEXT_2 = "#666666"
FONT = "'Segoe UI', system-ui, Arial, sans-serif"


def e(value) -> str:
    return escape("" if value is None else str(value))


# ====================================================================== группировка по дням

def _buckets(daily: list[dict]) -> tuple[list[dict], str]:
    """Дни -> корзины для графиков: по дням (до 62 дней), по неделям (до 400), иначе по месяцам."""
    n = len(daily)
    if n <= 62:
        out = []
        for d in daily:
            dd = date.fromisoformat(d["date"])
            out.append(dict(d, label=dd.strftime("%d.%m"), title=fmt_date(dd), first=dd, last=dd))
        return out, "day"
    mode = "week" if n <= 400 else "month"
    groups: dict[tuple, list[dict]] = {}
    for d in daily:
        dd = date.fromisoformat(d["date"])
        key = (dd - timedelta(days=dd.weekday()),) if mode == "week" else (dd.year, dd.month)
        groups.setdefault(key, []).append(d)
    out = []
    for key, items in groups.items():
        first, last = date.fromisoformat(items[0]["date"]), date.fromisoformat(items[-1]["date"])
        agg = {k: sum(i[k] for i in items) for k in (
            "shifts", "hours", "windows_total", "windows_done", "scans", "scans_checkable",
            "scans_verified",
            "incidents", "awake_ok", "awake_missed", "far_starts")}
        agg["future"] = all(i["future"] for i in items)
        agg["rounds_pct"] = (round(100 * agg["windows_done"] / agg["windows_total"], 1)
                             if agg["windows_total"] else None)
        hours_avail = sum(24 for i in items if not i["future"])
        agg["coverage_pct"] = round(100 * agg["hours"] / hours_avail, 1) if hours_avail else None
        if mode == "week":
            label = first.strftime("%d.%m")
            title = f"{fmt_date(first)} – {fmt_date(last)}"
        else:
            label = f"{MONTHS_NOM[first.month - 1][:3]} {first:%y}"
            title = f"{MONTHS_NOM[first.month - 1]} {first.year}"
        out.append(dict(agg, label=label, title=title, first=first, last=last))
    return out, mode


# ====================================================================== SVG

def _col_path(x: float, y_top: float, w: float, y_base: float, r: float = 4) -> str:
    """Столбик со скруглённым верхом и прямым основанием."""
    h = y_base - y_top
    if h <= 0.3:
        return ""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y_base:.1f}V{y_top + r:.1f}Q{x:.1f},{y_top:.1f} {x + r:.1f},{y_top:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{y_top:.1f} {x + w:.1f},{y_top + r:.1f}V{y_base:.1f}Z")


def _hbar_path(x0: float, y: float, length: float, h: float, r: float = 4) -> str:
    """Горизонтальная полоса: прямое начало у оси, скруглённый конец."""
    if length <= 0.3:
        return ""
    r = min(r, h / 2, length)
    x1 = x0 + length
    return (f"M{x0:.1f},{y:.1f}H{x1 - r:.1f}Q{x1:.1f},{y:.1f} {x1:.1f},{y + r:.1f}"
            f"V{y + h - r:.1f}Q{x1:.1f},{y + h:.1f} {x1 - r:.1f},{y + h:.1f}H{x0:.1f}Z")


def _svg_open(w: int, h: int, label: str) -> str:
    return (f'<svg class="chart" viewBox="0 0 {w} {h}" width="100%" role="img" '
            f'aria-label="{e(label)}" xmlns="http://www.w3.org/2000/svg" '
            f'font-family="{FONT}" font-size="10">')


def _x_labels(buckets: list[dict], x_of, band: float, y: float, min_gap: float = 34) -> str:
    step = max(1, math.ceil(min_gap / band))
    out = []
    for i, b in enumerate(buckets):
        if i % step:
            continue
        out.append(f'<text x="{x_of(i):.1f}" y="{y}" text-anchor="middle" fill="{C_TEXT_2}" '
                   f'font-variant-numeric="tabular-nums">{e(b["label"])}</text>')
    return "".join(out)


def rounds_chart(buckets: list[dict], target: float = ROUNDS_TARGET_PCT) -> str:
    """Столбики «выполнение обходов, %» по дням с линией норматива."""
    W, H = 688, 196
    ml, mr, mt, mb = 38, 92, 18, 28
    pw, ph = W - ml - mr, H - mt - mb
    n = max(1, len(buckets))
    band = pw / n
    bw = min(24.0, max(2.0, band * 0.64))
    base = mt + ph

    def y_of(v: float) -> float:
        return mt + ph * (1 - v / 100)

    def x_mid(i: int) -> float:
        return ml + band * i + band / 2

    parts = [_svg_open(W, H, "Выполнение обходов по дням, %")]
    for t in (0, 25, 50, 75, 100):
        y = y_of(t)
        color = C_AXIS if t == 0 else C_GRID
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" stroke="{color}" '
                     f'stroke-width="1" shape-rendering="crispEdges"/>')
        parts.append(f'<text x="{ml - 6}" y="{y + 3.5:.1f}" text-anchor="end" fill="{C_TEXT_2}" '
                     f'font-variant-numeric="tabular-nums">{t}%</text>')
    data_vals = [(i, b) for i, b in enumerate(buckets) if b["rounds_pct"] is not None]
    for i, b in enumerate(buckets):
        x = x_mid(i) - bw / 2
        if b["rounds_pct"] is None:
            if not b.get("future"):
                parts.append(f'<g><title>{e(b["title"])}: плановых обходов не было</title>'
                             f'<rect x="{x:.1f}" y="{base - 2:.1f}" width="{bw:.1f}" height="2" '
                             f'rx="1" fill="{C_AXIS}"/></g>')
            continue
        tip = (f'{b["title"]}: {fmt_pct(b["rounds_pct"])} — выполнено {b["windows_done"]} '
               f'из {b["windows_total"]}')
        d = _col_path(x, y_of(b["rounds_pct"]), bw, base)
        if d:
            parts.append(f'<path d="{d}" fill="{C_SERIES_1}"><title>{e(tip)}</title></path>')
    # линия норматива
    yt = y_of(target)
    parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{yt:.1f}" y2="{yt:.1f}" stroke="{C_TEXT_2}" '
                 f'stroke-width="1.5" stroke-dasharray="6 4"/>')
    parts.append(f'<text x="{ml + pw + 6}" y="{yt + 3.5:.1f}" fill="{C_TEXT_2}">'
                 f'норматив {fmt_pct(target)}</text>')
    # подпись минимума
    if data_vals:
        i_min, b_min = min(data_vals, key=lambda ib: (ib[1]["rounds_pct"], ib[0]))
        if b_min["rounds_pct"] < target:
            y = y_of(b_min["rounds_pct"]) - 5
            if abs(y - yt) < 10 and b_min["rounds_pct"] < target:
                y = y_of(b_min["rounds_pct"]) + 13 if b_min["rounds_pct"] > 12 else y
            parts.append(f'<text x="{x_mid(i_min):.1f}" y="{y:.1f}" text-anchor="middle" '
                         f'fill="{C_TEXT}" font-weight="600">{fmt_pct(b_min["rounds_pct"])}</text>')
    parts.append(_x_labels(buckets, x_mid, band, H - 8))
    parts.append("</svg>")
    return "".join(parts)


def _nice_max(v: int) -> tuple[int, int]:
    """Верх оси и шаг делений для целых значений."""
    if v <= 4:
        return max(v, 1), 1
    for step in (1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000):
        if v / step <= 5:
            return int(math.ceil(v / step) * step), step
    step = 10 ** int(math.log10(v))
    return int(math.ceil(v / step) * step), step


def incidents_day_chart(buckets: list[dict]) -> str:
    W, H = 430, 170
    ml, mr, mt, mb = 28, 8, 14, 28
    pw, ph = W - ml - mr, H - mt - mb
    n = max(1, len(buckets))
    band = pw / n
    bw = min(24.0, max(2.0, band * 0.64))
    base = mt + ph
    top, step = _nice_max(max((b["incidents"] for b in buckets), default=0))

    def y_of(v: float) -> float:
        return mt + ph * (1 - v / top)

    def x_mid(i: int) -> float:
        return ml + band * i + band / 2

    parts = [_svg_open(W, H, "Происшествия по дням")]
    for t in range(0, top + 1, step):
        y = y_of(t)
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                     f'stroke="{C_AXIS if t == 0 else C_GRID}" stroke-width="1" '
                     f'shape-rendering="crispEdges"/>')
        parts.append(f'<text x="{ml - 6}" y="{y + 3.5:.1f}" text-anchor="end" fill="{C_TEXT_2}" '
                     f'font-variant-numeric="tabular-nums">{t}</text>')
    for i, b in enumerate(buckets):
        if not b["incidents"]:
            continue
        x = x_mid(i) - bw / 2
        y = y_of(b["incidents"])
        tip = f'{b["title"]}: {b["incidents"]} {plural(b["incidents"], "происшествие", "происшествия", "происшествий")}'
        parts.append(f'<path d="{_col_path(x, y, bw, base)}" fill="{C_SERIES_2}"><title>{e(tip)}</title></path>')
        parts.append(f'<text x="{x_mid(i):.1f}" y="{y - 4:.1f}" text-anchor="middle" fill="{C_TEXT}" '
                     f'font-variant-numeric="tabular-nums">{b["incidents"]}</text>')
    parts.append(_x_labels(buckets, x_mid, band, H - 8, min_gap=36))
    parts.append("</svg>")
    return "".join(parts)


def incidents_kind_chart(by_kind: dict[str, int]) -> str:
    items = list(by_kind.items())
    row_h, gap = 16, 10
    W = 250
    label_w = 0  # подписи над полосами, чтобы длинные названия не обрезались
    H = 8 + len(items) * (row_h + gap + 14)
    max_v = max((v for _, v in items), default=1)
    track = W - 34
    parts = [_svg_open(W, H, "Происшествия по типам")]
    y = 6
    for kind, v in items:
        parts.append(f'<text x="{label_w}" y="{y + 10}" fill="{C_TEXT}">{e(kind_label(kind))}</text>')
        y += 14
        length = track * v / max_v
        parts.append(f'<path d="{_hbar_path(0, y, length, row_h)}" fill="{C_SERIES_2}">'
                     f'<title>{e(kind_label(kind))}: {v}</title></path>')
        parts.append(f'<text x="{length + 6:.1f}" y="{y + row_h - 4}" fill="{C_TEXT}" '
                     f'font-variant-numeric="tabular-nums">{v}</text>')
        y += row_h + gap
    parts.append("</svg>")
    return "".join(parts)


def meter(value: float | None) -> str:
    if value is None:
        return '<div class="meter"><div class="meter-fill" style="width:0"></div></div>'
    w = max(0.0, min(100.0, value))
    return f'<div class="meter"><div class="meter-fill" style="width:{w:.1f}%"></div></div>'


# ====================================================================== тексты

KIND_PHRASE = {
    "sos": "SOS", "intruder": "посторонние на объекте", "theft": "кража",
    "damage": "повреждение имущества", "fire": "пожар или задымление", "conflict": "конфликт",
    "tech": "техническая неисправность", "other": "прочее",
}


def _kinds_phrase(by_kind: dict[str, int]) -> str:
    return "; ".join(f"{KIND_PHRASE.get(k, kind_label(k).lower())} — {v}" for k, v in by_kind.items())


def conclusions(st: dict) -> list[str]:
    """Автоматические выводы для клиента (обычный текст, по предложению на пункт)."""
    out: list[str] = []
    p, sh, rd, sc, aw, inc, far = (st["period"], st["shifts"], st["rounds"], st["scans"],
                                   st["awake"], st["incidents"], st["far_starts"])
    as_of = "" if p["complete"] else f" (по состоянию на {fmt_dt(p['as_of'])})"
    if sh["count"]:
        cov = sh["coverage_pct"]
        cov_txt = "всё время периода" if cov is not None and cov >= 99.95 else f"{fmt_pct(cov)} времени периода"
        out.append(
            f"За период с {fmt_date(p['date_from'])} по {fmt_date(p['date_to'])}{as_of} объект "
            f"находился под охраной {fmt_hours(sh['covered_hours'])} — {cov_txt}; отработано "
            f"{sh['count']} {plural(sh['count'], 'смена', 'смены', 'смен')}, на объекте "
            f"{plural(sh['guards'], 'работал', 'работали', 'работали')} {sh['guards']} "
            f"{plural(sh['guards'], 'охранник', 'охранника', 'охранников')}.")
    else:
        out.append(f"За период с {fmt_date(p['date_from'])} по {fmt_date(p['date_to'])}{as_of} "
                   f"смен на объекте не зарегистрировано.")

    if rd["windows_total"]:
        r = rd["pct"]
        s = (f"Обходы выполнены на {fmt_pct(r)} ({rd['windows_done']} из {rd['windows_total']} "
             f"{plural(rd['windows_total'], 'планового обхода', 'плановых обходов', 'плановых обходов')})")
        if r >= 95:
            s += " — обходы выполнялись регулярно и в полном объёме."
        elif r >= rd["target_pct"]:
            s += f" — уровень соответствует нормативу {fmt_pct(rd['target_pct'])}."
        else:
            s += (f" — ниже норматива {fmt_pct(rd['target_pct'])}; пропущенные обходы "
                  f"требуют разбора с персоналом.")
        out.append(s)
    elif not rd["checkpoints_active"]:
        out.append("Электронный контроль обходов на объекте не настроен (нет активных точек).")
    elif sh["count"]:
        out.append("Плановых обходов в периоде не было.")

    if sc["checkable"]:
        s = (f"{fmt_pct(sc['verified_pct'])} отметок точек обхода ({num(sc['verified'])} из "
             f"{num(sc['checkable'])}) подтверждены геолокацией охранника.")
        if sc["no_coords"]:
            s += (f" Ещё {num(sc['no_coords'])} "
                  f"{plural(sc['no_coords'], 'отметка не проверялась', 'отметки не проверялись', 'отметок не проверялись')}: "
                  f"не заданы координаты точки и объекта.")
        out.append(s)
    elif sc["total"]:
        out.append("Отметки точек по геолокации не проверялись: не заданы координаты точек и объекта.")
    if sh["count"] and rd["never_scanned"]:
        names = ", ".join(quoted(n) for n in rd["never_scanned"][:6])
        more = f" и ещё {len(rd['never_scanned']) - 6}" if len(rd["never_scanned"]) > 6 else ""
        n = len(rd["never_scanned"])
        out.append(f"{plural(n, 'Точка', 'Точки', 'Точки')} {names}{more} за период ни разу не "
                   f"{plural(n, 'отмечена', 'отмечены', 'отмечены')}.")

    if aw["ok"] + aw["missed"]:
        total = aw["ok"] + aw["missed"]
        s = (f"Проверки бодрствования: получено {aw['ok']} "
             f"{plural(aw['ok'], 'ответ', 'ответа', 'ответов')} на {total} "
             f"{plural(total, 'проверку', 'проверки', 'проверок')} ({fmt_pct(aw['ok_pct'])})")
        if aw["missed"]:
            s += (f"; {aw['missed']} {plural(aw['missed'], 'проверка осталась', 'проверки остались', 'проверок остались')}"
                  f" без ответа.")
        else:
            s += ", пропусков нет."
        out.append(s)

    if inc["total"] == 0:
        out.append("Происшествий за период не зафиксировано.")
    else:
        t = inc["total"]
        s = (f"Зафиксировано {t} {plural(t, 'происшествие', 'происшествия', 'происшествий')} "
             f"({_kinds_phrase(inc['by_kind'])})")
        if inc["open"] == 0:
            s += ", " + ("оно закрыто." if t == 1 else "все закрыты.")
        else:
            s += f"; закрыто {inc['closed']}, не закрыто {inc['open']}."
        out.append(s)

    if far["starts"]:
        with_geo = far["starts"] - far["no_geo"]
        if far["count"]:
            out.append(
                f"В {far['count']} {plural(far['count'], 'случае', 'случаях', 'случаях')} заступление на "
                f"смену зафиксировано дальше допустимых {st['object']['radius_m']} м от объекта.")
        elif with_geo:
            out.append("Все заступления на смену с геолокацией зафиксированы на объекте.")

    return out


# ====================================================================== документ

CSS = """
@page {
  size: A4;
  margin: 14mm 14mm 16mm 14mm;
  @bottom-right {
    content: "Страница " counter(page) " из " counter(pages);
    font-family: 'Segoe UI', Arial, sans-serif; font-size: 7.5pt; color: #8a8f98;
  }
}
:root { color-scheme: light; }
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  background: #e9edf2; color: #191919;
  font-family: 'Segoe UI', system-ui, Arial, sans-serif; font-size: 9.5pt; line-height: 1.45;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}
.sheet {
  width: 210mm; min-height: 297mm; margin: 24px auto; padding: 14mm;
  background: #fff; box-shadow: 0 2px 16px rgba(15, 30, 60, .14);
}
@media print {
  body { background: #fff; }
  .sheet { width: auto; min-height: 0; margin: 0; padding: 0; box-shadow: none; }
}
.num, td.n { font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
table.data th.n { text-align: right; }
td.nw { white-space: nowrap; }
table.data td { overflow-wrap: anywhere; }      /* длинные URL и слова без пробелов */
.details td, .summary li, .note { overflow-wrap: anywhere; }

/* шапка */
.top { display: flex; justify-content: space-between; align-items: flex-end;
       padding-bottom: 8px; border-bottom: 2.5px solid #0e3d7e; }
.brand { display: flex; align-items: center; gap: 10px; }
.brand svg { width: 30px; height: 34px; flex: none; }
.agency { font-size: 13pt; font-weight: 700; color: #0e3d7e; letter-spacing: .02em; }
.agency-sub { font-size: 8pt; color: #666; }
.doc-meta { text-align: right; font-size: 8pt; color: #666; line-height: 1.5; }
.doc-meta b { color: #191919; font-weight: 600; }
h1 { font-size: 17pt; line-height: 1.2; margin: 14px 0 2px; font-weight: 700; color: #191919; }
.subtitle { color: #555; font-size: 10pt; margin-bottom: 10px; }
.details { width: 100%; border-collapse: collapse; margin: 6px 0 4px; font-size: 9pt; }
.details th { text-align: left; font-weight: 400; color: #666; width: 23%; padding: 3px 10px 3px 0;
              vertical-align: top; white-space: nowrap; }
.details td { padding: 3px 0; vertical-align: top; }
.details td.strong { font-weight: 600; }

/* разделы */
h2 { font-size: 11.5pt; color: #0e3d7e; margin: 18px 0 8px; padding-bottom: 4px;
     border-bottom: 1px solid #d9dee6; break-after: avoid; page-break-after: avoid; }
h2 .no { color: #8a8f98; font-weight: 600; margin-right: 6px; }
.section { break-inside: auto; }
.keep { break-inside: avoid; page-break-inside: avoid; }
.note { color: #666; font-size: 8pt; margin: 4px 0 0; }

/* KPI */
.kpis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; break-inside: avoid; }
.kpi { border: 1px solid #e3e6ea; border-radius: 6px; padding: 8px 10px 9px; background: #f7f9fb;
       break-inside: avoid; }
.kpi .lbl { font-size: 7.8pt; color: #5f6368; text-transform: uppercase; letter-spacing: .04em; }
.kpi .val { font-size: 19pt; font-weight: 600; line-height: 1.15; margin-top: 3px; color: #191919; }
.kpi .val small { font-size: 10pt; font-weight: 400; color: #5f6368; margin-left: 2px; }
.kpi .sub { font-size: 8pt; color: #5f6368; margin-top: 2px; }
.meter { height: 5px; background: #cce3fd; border-radius: 3px; margin-top: 6px; overflow: hidden; }
.meter-fill { height: 100%; background: #257de0; border-radius: 3px; }

/* выводы */
.summary { border: 1px solid #d5e3f5; background: #f4f8fd; border-radius: 6px; padding: 10px 14px 10px;
           break-inside: avoid; }
.summary ul { margin: 6px 0 0; padding-left: 18px; }
.summary li { margin: 3px 0; }
.badge { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; font-size: 9.5pt;
         padding: 3px 10px 3px 6px; border-radius: 999px; background: #fff; border: 1px solid #d5e3f5; }
.badge .ic { display: inline-flex; width: 16px; height: 16px; border-radius: 50%; color: #fff;
             font-size: 10px; line-height: 16px; justify-content: center; font-weight: 700; }
.lvl-good .ic { background: #0aac23; }
.lvl-ok .ic { background: #257de0; }
.lvl-warn .ic { background: #fbb315; color: #0b0b0b; }
.lvl-bad .ic { background: #dc3c3d; }
.lvl-none .ic { background: #8a8f98; }
.score-parts { display: flex; flex-wrap: wrap; gap: 4px 16px; margin-top: 8px; font-size: 8pt; color: #5f6368; }
.score-parts b { color: #191919; font-weight: 600; }

/* графики */
.chart { display: block; }
.chart-box { border: 1px solid #e3e6ea; border-radius: 6px; padding: 10px 12px 6px; break-inside: avoid; }
.chart-title { font-weight: 600; font-size: 9pt; margin-bottom: 2px; }
.chart-sub { font-size: 8pt; color: #666; margin-bottom: 6px; }
.two { display: grid; grid-template-columns: 1.65fr 1fr; gap: 10px; break-inside: avoid; }
.empty { color: #666; font-style: italic; padding: 8px 0; }

/* таблицы */
table.data { width: 100%; border-collapse: collapse; font-size: 8.5pt; }
table.data thead { display: table-header-group; }
table.data th { text-align: left; font-weight: 600; color: #3c4043; background: #eef2f7;
                padding: 5px 6px; border-bottom: 1px solid #c9d1dc; vertical-align: bottom; font-size: 8pt; }
table.data td { padding: 4px 6px; border-bottom: 1px solid #e7eaee; vertical-align: top; }
table.data tr { break-inside: avoid; page-break-inside: avoid; }
table.data tfoot { display: table-row-group; }  /* «Итого» — один раз, в конце таблицы */
table.data tfoot td { font-weight: 600; border-top: 1.5px solid #c9d1dc; border-bottom: none; background: #f7f9fb; }
table.data .sub { color: #666; font-size: 7.8pt; margin-top: 2px; }
table.compact { font-size: 7.8pt; }
table.compact td, table.compact th { padding: 2.5px 5px; }
.muted { color: #8a8f98; }
.st { white-space: nowrap; }
.st i { display: inline-block; width: 7px; height: 7px; border-radius: 50%; margin-right: 5px;
        vertical-align: 1px; }
.st-closed i { background: #0aac23; }
.st-in_work i { background: #fbb315; }
.st-new i { background: #dc3c3d; }

.method { font-size: 7.8pt; color: #555; columns: 2; column-gap: 18px; }
.method p { margin: 0 0 5px; break-inside: avoid; }
.signs { display: grid; grid-template-columns: 1fr 1fr; gap: 24px; margin-top: 22px; font-size: 8.5pt;
         break-inside: avoid; align-items: end; }
.signs .line { border-bottom: 1px solid #191919; height: 26px; }
.signs .cap { color: #666; font-size: 7.5pt; margin-top: 3px; }
"""

SHIELD = (
    '<svg viewBox="0 0 30 34" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    '<path d="M15 1 L28 6 V16 C28 24.5 22.5 30 15 33 C7.5 30 2 24.5 2 16 V6 Z" fill="#0e3d7e"/>'
    '<path d="M9.5 17.2 L13.4 21 L21 12.8" fill="none" stroke="#fff" stroke-width="2.6" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def _hours_num(h: float) -> str:
    """Часы для плиток: целые, а меньше 10 ч — с десятыми (как в тексте заключения)."""
    return num(h, 1) if h < 10 and abs(h - round(h)) >= 0.05 else num(round(h))


def _level_class(score: float | None) -> tuple[str, str]:
    if score is None:
        return "lvl-none", "–"
    if score >= 90:
        return "lvl-good", "✓"
    if score >= 75:
        return "lvl-ok", "✓"
    if score >= 60:
        return "lvl-warn", "!"
    return "lvl-bad", "!"


def _kpi(label: str, value: str, sub: str = "", meter_value: float | None = None,
         show_meter: bool = False) -> str:
    m = meter(meter_value) if show_meter else ""
    return (f'<div class="kpi"><div class="lbl">{e(label)}</div><div class="val">{value}</div>'
            f'<div class="sub">{sub}</div>{m}</div>')


def _css_string(text: str) -> str:
    """Строка для CSS content: экранирует кавычки, обратную косую черту и '<'."""
    text = " ".join(text.split())   # \r, \n, \f, табуляции -> один пробел
    out = text.replace("\\", "\\\\").replace('"', '\\"').replace("<", "\\3C ").replace("\n", " ")
    return f'"{out}"'


def _pct_cell(p: float | None) -> str:
    return fmt_pct(p) if p is not None else '<span class="muted">—</span>'


def render_report(st: dict) -> str:
    """Собирает HTML-документ из результата object_stats()."""
    obj, p, sh, rd, sc, aw, inc, far, q = (st["object"], st["period"], st["shifts"], st["rounds"],
                                          st["scans"], st["awake"], st["incidents"],
                                          st["far_starts"], st["quality"])
    agency = settings.agency_name
    generated = fmt_dt(st["generated_at"])
    report_no = f"{obj['id']:03d}-{p['date_to'].replace('-', '')}"
    days_word = plural(p["days"], "день", "дня", "дней")
    buckets, bucket_mode = _buckets(st["daily"])
    mode_word = {"day": "по дням", "week": "по неделям", "month": "по месяцам"}[bucket_mode]

    foot_left = f"{agency} · Отчёт № {report_no} · {obj['name']}"
    foot_css = _css_string(foot_left)

    h: list[str] = []
    h.append("<!DOCTYPE html>")
    h.append('<html lang="ru"><head><meta charset="utf-8">')
    h.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    h.append(f"<title>Отчёт об охране — {e(obj['name'])} — {fmt_date(p['date_from'])}–{fmt_date(p['date_to'])}</title>")
    h.append(f"<style>{CSS}\n@page {{ @bottom-left {{ content: {foot_css}; "
             f"font-family: 'Segoe UI', Arial, sans-serif; font-size: 7.5pt; color: #8a8f98; }} }}</style>")
    h.append('</head><body><main class="sheet">')

    # ---------- шапка
    h.append('<div class="top"><div class="brand">' + SHIELD +
             f'<div><div class="agency">{e(agency)}</div>'
             f'<div class="agency-sub">Система «Контроль охраны»</div></div></div>'
             f'<div class="doc-meta">Отчёт № <b>{e(report_no)}</b><br>Сформирован <b>{e(generated)}</b></div></div>')
    h.append("<h1>Отчёт об оказании охранных услуг</h1>")
    h.append(f'<div class="subtitle">Период: {fmt_date(p["date_from"])} — {fmt_date(p["date_to"])} '
             f'({p["days"]} {days_word})'
             + ("" if p["complete"] else f', данные по состоянию на {fmt_dt(p["as_of"])}') + "</div>")
    regime = (f"обход каждые {obj['round_interval_min']} мин, {obj['checkpoints_active']} "
              f"{plural(obj['checkpoints_active'], 'точка', 'точки', 'точек')} обхода; "
              f"допустимое расстояние при заступлении — {obj['radius_m']} м")
    h.append('<table class="details">'
             f'<tr><th>Объект</th><td class="strong">{e(obj["name"])}</td></tr>'
             f'<tr><th>Адрес</th><td>{e(obj["address"] or "—")}</td></tr>'
             f'<tr><th>Клиент</th><td>{e(obj["client_name"] or "—")}</td></tr>'
             + (f'<tr><th>Контактное лицо</th><td>{e(obj["client_contact"])}</td></tr>'
                if obj.get("client_contact") else "") +
             f'<tr><th>Режим контроля</th><td>{e(regime)}</td></tr>'
             f'<tr><th>Исполнитель</th><td>{e(agency)}</td></tr>'
             "</table>")

    # ---------- 1. KPI
    sec = 0

    def h2(title: str) -> str:
        nonlocal sec
        sec += 1
        return f'<h2><span class="no">{sec}.</span>{e(title)}</h2>'

    h.append('<div class="keep">' + h2("Ключевые показатели"))
    cov = sh["coverage_pct"]
    awake_total = aw["ok"] + aw["missed"]
    tiles = [
        _kpi("Под охраной", f'{_hours_num(sh["covered_hours"])}<small>ч</small>',
             f"{fmt_pct(cov)} времени периода" if cov is not None else "нет данных", cov, True),
        _kpi("Отработано смен", num(sh["count"]),
             f'{sh["guards"]} {plural(sh["guards"], "охранник", "охранника", "охранников")} · '
             f'{_hours_num(sh["guard_hours"])} чел.-ч'),
        _kpi("Обходы выполнены", fmt_pct(rd["pct"]),
             (f'{num(rd["windows_done"])} из {num(rd["windows_total"])} плановых обходов'
              if rd["windows_total"] else "плановых обходов не было"), rd["pct"], True),
        _kpi("Подтверждены геолокацией", fmt_pct(sc["verified_pct"]),
             (f'{num(sc["verified"])} из {num(sc["checkable"])} отметок точек'
              + (f' · не проверялись (нет координат) — {num(sc["no_coords"])}' if sc["no_coords"] else "")
              if sc["checkable"] else
              ("нечем проверить: нет координат точки и объекта" if sc["total"] else "отметок не было")),
             sc["verified_pct"], True),
        _kpi("Проверки бодрствования", fmt_pct(aw["ok_pct"]),
             (f'ответ на {aw["ok"]} из {awake_total}' + (f', пропущено {aw["missed"]}' if aw["missed"] else "")
              if awake_total else "проверок не было"), aw["ok_pct"], True),
        _kpi("Происшествия", num(inc["total"]),
             ("не зафиксировано" if not inc["total"] else
              ("все закрыты" if not inc["open"] else f'закрыто {inc["closed"]}, не закрыто {inc["open"]}'))),
    ]
    h.append('<div class="kpis">' + "".join(tiles) + "</div></div>")

    # ---------- 2. Выводы
    cls, icon = _level_class(q["score"])
    if q["score"] is None:
        sh_ = st["shifts"]
        badge_txt = ("Индекс не рассчитан — смен не было" if not sh_["count"] else
                     f"Индекс не рассчитан — мало данных: под охраной {fmt_hours(sh_['covered_hours'])}, "
                     f"нужно не меньше {fmt_hours(q.get('min_hours') or 8)}")
        parts_html = ""
    else:
        badge_txt = f'Индекс качества охраны: {num(q["score"])} из 100 · {q["level"]}'
        short = {"rounds": "Обходы", "awake": "Бодрствование", "starts": "Заступления",
                 "geo": "Геолокация"}
        parts_html = ('<div class="score-parts"><span>Составляющие индекса:</span>' + " ".join(
            f'<span>{e(short[k])} <b>{num(q["points"][k], 1 if q["points"][k] % 1 else 0)}</b> '
            f'из {WEIGHTS[k]}</span>' for k in WEIGHTS) + "</div>")
    h.append('<div class="keep">' + h2("Заключение"))
    h.append(f'<div class="summary"><span class="badge {cls}"><span class="ic">{icon}</span>'
             f'{e(badge_txt)}</span>'
             '<ul>' + "".join(f"<li>{e(t)}</li>" for t in conclusions(st)) + "</ul>"
             f'{parts_html}</div></div>')

    # ---------- 3. Обходы
    h.append('<div class="keep">' + h2("Выполнение обходов"))
    if rd["windows_total"]:
        h.append('<div class="chart-box">'
                 f'<div class="chart-title">Доля выполненных обходов {mode_word}, %</div>'
                 f'<div class="chart-sub">Обход засчитан, если за интервал {rd["interval_min"]} мин отмечено '
                 f'не меньше 80% точек (сейчас — {rd["required_per_window"]} из {rd["checkpoints_active"]}). '
                 f'Пунктир — норматив {fmt_pct(rd["target_pct"])}.</div>'
                 + rounds_chart(buckets, rd["target_pct"]) + "</div>")
    else:
        h.append('<p class="empty">Плановых обходов в периоде не было или на объекте нет активных точек обхода.</p>')
    h.append("</div>")

    # ---------- 4. Происшествия
    h.append('<div class="section">' + h2("Происшествия"))
    if inc["total"]:
        h.append('<div class="two">'
                 f'<div class="chart-box"><div class="chart-title">Происшествия {mode_word}</div>'
                 f'<div class="chart-sub">Количество зарегистрированных происшествий</div>'
                 + incidents_day_chart(buckets) + "</div>"
                 '<div class="chart-box"><div class="chart-title">По типам</div>'
                 '<div class="chart-sub">Всего за период</div>'
                 + incidents_kind_chart(inc["by_kind"]) + "</div></div>")
        rows_html = []
        for i, it in enumerate(inc["items"], 1):
            text = (it["text"] or "").strip()
            if len(text) > 400:
                text = text[:397].rstrip() + "…"
            desc = e(text) if text else '<span class="muted">без описания</span>'
            if it.get("resolution"):
                desc += f'<div class="sub">Решение: {e(it["resolution"])}</div>'
            if it.get("guard_name"):
                desc += f'<div class="sub">Сообщил: {e(short_name(it["guard_name"]))}</div>'
            rows_html.append(
                f'<tr><td class="n">{i}</td><td class="nw">{e(fmt_dt(it["created_at"]))}</td>'
                f'<td>{e(it["kind_label"])}</td><td>{desc}</td>'
                f'<td><span class="st st-{e(it["status"])}"><i></i>{e(it["status_label"])}</span>'
                + (f'<div class="sub">{e(fmt_dt(it["resolved_at"]))}</div>' if it.get("resolved_at") and it["status"] == "closed" else "")
                + "</td></tr>")
        h.append('<table class="data" style="margin-top:10px"><thead><tr><th class="n">№</th>'
                 '<th style="width:17%">Дата и время</th><th style="width:20%">Тип</th>'
                 '<th>Описание</th><th style="width:14%">Статус</th></tr></thead><tbody>'
                 + "".join(rows_html) + "</tbody></table>")
    else:
        h.append('<p class="empty">За период происшествий не зафиксировано.</p>')
    h.append("</div>")

    # ---------- 5. Охранники
    small = len(st["by_guard"]) <= 12  # короткую таблицу не разрываем между страницами
    h.append(f'<div class="{"keep" if small else "section"}">' + h2("Работа охранников на объекте"))
    if st["by_guard"]:
        trs = []
        for gd in st["by_guard"]:
            aw_total = gd["awake_ok"] + gd["awake_missed"]
            trs.append(
                f'<tr><td class="name">{e(gd["full_name"])}</td><td class="n">{gd["shifts"]}</td>'
                f'<td class="n">{num(round(gd["hours"]))}</td>'
                f'<td class="n">{_pct_cell(gd["rounds_pct"])}'
                + (f' <span class="muted">({gd["windows_done"]}/{gd["windows_total"]})</span>' if gd["windows_total"] else "")
                + f'</td><td class="n">{_pct_cell(gd["verified_pct"])}</td>'
                f'<td class="n">{(str(gd["awake_ok"]) + " из " + str(aw_total)) if aw_total else "—"}</td>'
                f'<td class="n">{gd["far_starts"] or "—"}</td></tr>')
        tot_aw = aw["ok"] + aw["missed"]
        h.append('<table class="data"><thead><tr><th>Охранник</th><th class="n">Смен</th>'
                 '<th class="n">Часов</th><th class="n">Обходы</th><th class="n">Подтверждены геолокацией</th>'
                 '<th class="n">Ответы на проверки</th><th class="n">Заступления вне объекта</th></tr></thead><tbody>'
                 + "".join(trs) + "</tbody>"
                 f'<tfoot><tr><td>Итого</td><td class="n">{sh["count"]}</td>'
                 f'<td class="n">{num(round(sh["guard_hours"]))}</td>'
                 f'<td class="n">{_pct_cell(rd["pct"])}'
                 + (f' <span class="muted">({rd["windows_done"]}/{rd["windows_total"]})</span>' if rd["windows_total"] else "")
                 + f'</td><td class="n">{_pct_cell(sc["verified_pct"])}</td>'
                 f'<td class="n">{(str(aw["ok"]) + " из " + str(tot_aw)) if tot_aw else "—"}</td>'
                 f'<td class="n">{far["count"] or "—"}</td></tr></tfoot></table>')
        if far["items"]:
            lst = "; ".join(f'{fmt_dt(x["started_at"])} — {short_name(x["full_name"])}, '
                            f'{num(x["distance_m"])} м' for x in far["items"][:12])
            more = f" и ещё {len(far['items']) - 12}" if len(far["items"]) > 12 else ""
            h.append(f'<p class="note">Заступления дальше {obj["radius_m"]} м от объекта: {e(lst)}{more}.</p>')
    else:
        h.append('<p class="empty">Смен в периоде не было.</p>')
    h.append("</div>")

    # ---------- 6. Точки обхода
    if st["by_checkpoint"]:
        small = len(st["by_checkpoint"]) <= 15
        h.append(f'<div class="{"keep" if small else "section"}">' + h2("Точки обхода"))
        trs = []
        for i, cp in enumerate(st["by_checkpoint"], 1):
            name = e(cp["name"]) + ("" if cp["active"] else ' <span class="muted">(отключена)</span>')
            trs.append(f'<tr><td class="n">{i}</td><td>{name}</td><td class="n">{num(cp["scans"])}</td>'
                       f'<td class="n">{_pct_cell(cp["verified_pct"]) if cp["scans_checkable"] or not cp["scans"] else '<span class="muted">нет координат</span>'}</td>'
                       f'<td class="num" style="text-align:left">{e(fmt_dt(cp["last_scan"])) if cp["last_scan"] else "—"}</td></tr>')
        h.append('<table class="data"><thead><tr><th class="n">№</th><th>Точка</th><th class="n">Отметок</th>'
                 '<th class="n">Подтверждены геолокацией</th><th style="width:22%">Последняя отметка</th></tr></thead>'
                 "<tbody>" + "".join(trs) + "</tbody></table></div>")

    # ---------- 7. По дням
    h.append('<div class="section">' + h2("Показатели " + mode_word))
    trs = []
    for b in buckets:
        if b.get("future"):
            continue
        if bucket_mode == "day":
            first = b["first"]
            label = f'{first:%d.%m.%Y}&nbsp;<span class="muted">{WEEKDAYS_SHORT[first.weekday()]}</span>'
        else:
            label = e(b["title"])
        trs.append(
            f'<tr><td class="nw">{label}</td><td class="n">{fmt_hours(b["hours"])}</td><td class="n">{b["shifts"]}</td>'
            f'<td class="n">{(str(b["windows_done"]) + " / " + str(b["windows_total"])) if b["windows_total"] else "—"}</td>'
            f'<td class="n">{_pct_cell(b["rounds_pct"])}</td><td class="n">{num(b["scans"])}</td>'
            f'<td class="n">{_pct_cell(round(100 * b["scans_verified"] / b["scans_checkable"], 1) if b["scans_checkable"] else None)}</td>'
            f'<td class="n">{(str(b["awake_ok"] + b["awake_missed"]) + (" / " + str(b["awake_missed"]) if b["awake_missed"] else " / 0")) if (b["awake_ok"] + b["awake_missed"]) else "—"}</td>'
            f'<td class="n">{b["incidents"] or "—"}</td></tr>')
    h.append('<table class="data compact"><thead><tr><th>' + ("Дата" if bucket_mode == "day" else "Период")
             + '</th><th class="n">Под охраной</th><th class="n">Смен</th><th class="n">Обходы, вып. / план</th>'
             '<th class="n">Обходы, %</th><th class="n">Отметок</th><th class="n">Подтверждены</th>'
             '<th class="n">Проверки / пропущено</th><th class="n">Происшествий</th></tr></thead><tbody>'
             + "".join(trs) + "</tbody></table></div>")

    # ---------- Методика и подписи
    h.append('<div class="section">' + h2("Как рассчитаны показатели"))
    h.append(
        '<div class="method">'
        "<p><b>Под охраной</b> — суммарное время, когда на объекте была открыта хотя бы одна смена; "
        "одновременные смены не суммируются. Доля считается от прошедшей части периода.</p>"
        f"<p><b>Обходы.</b> Каждая смена делится на интервалы по {rd['interval_min']} мин от момента "
        f"заступления. Обход в интервале засчитан, если отмечено не меньше 80% точек, которые уже "
        f"были в работе: активных сейчас и хотя бы раз отмеченных до конца интервала, а также "
        f"отмеченных в нём самом (сейчас — {rd['required_per_window']} из {rd['checkpoints_active']}). "
        "Неполный последний интервал смены не учитывается.</p>"
        f"<p><b>Подтверждены геолокацией</b> — в момент отметки телефон охранника был в радиусе "
        f"{settings.checkpoint_radius_m} м от точки, а если у точки нет координат — в радиусе "
        f"объекта ({obj['radius_m']} м). Отметки, которые проверить нечем (координат нет ни у точки, "
        "ни у объекта), в долю не входят.</p>"
        "<p><b>Проверки бодрствования</b> — в случайное время ночью охраннику приходит запрос "
        "«Вы на посту?»; учитывается, ответил ли он в отведённое время. Проверки, срок ответа "
        "на которые истекал уже после сдачи смены, не учитываются.</p>"
        f"<p><b>Заступление вне объекта</b> — при начале смены охранник находился дальше "
        f"{obj['radius_m']} м от объекта.</p>"
        "<p><b>Индекс качества охраны</b> (0–100): обходы — 40 баллов × доля выполненных; "
        "проверки бодрствования — 25 баллов без пропусков, со снижением до 0 при одном пропуске "
        "на две смены; заступления — 20 × доля заступлений на объекте; геолокация — 15 баллов, "
        "если подтверждены все отметки, со снижением до 0, когда подтверждена половина и меньше. "
        "Если данных по составляющей нет, она засчитывается полностью. "
        f"Если под охраной было меньше {fmt_hours(q.get('min_hours') or 8)} за период, индекс "
        "не рассчитывается — данных для оценки слишком мало.</p>"
        "</div></div>")
    h.append('<div class="signs">'
             f'<div><div>Представитель исполнителя ({e(agency)})</div><div class="line"></div>'
             '<div class="cap">должность, подпись, Ф. И. О.</div></div>'
             f'<div><div>Представитель клиента{(" (" + e(obj["client_name"]) + ")") if obj.get("client_name") else ""}</div>'
             '<div class="line"></div><div class="cap">с отчётом ознакомлен: подпись, Ф. И. О., дата</div></div>'
             "</div>")
    h.append("</main></body></html>")
    return "\n".join(h)
