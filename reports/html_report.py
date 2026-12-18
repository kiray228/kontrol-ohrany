"""HTML-отчёт для клиента по объекту: самодостаточный документ, готовый к печати на A4.

Оформление (палитра, колонтитулы, таблицы) — в ``reports.style``; здесь — содержание
документа, графики (inline SVG) и автоматические выводы.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta

from shared.config import settings

from .common import (
    MONTHS_NOM, WEEKDAYS_SHORT, clip_text, fmt_date, fmt_dt, fmt_hours, fmt_pct, kind_label,
    local_time_note, num, plural, quoted, short_name,
)
from .stats import ROUNDS_TARGET_PCT, WEIGHT_LABELS, WEIGHTS
from .style import (
    BASE_CSS, FILL, FONT_SVG, INK, INK_2, INK_3, NAVY, RULE, RULE_2, css_string, e, kpi,
    masthead, meter, page_css, signatures,
)

# Совместимость: раньше функция жила здесь (её проверяют тесты).
_css_string = css_string

STATUS_MARK = {"closed": "✓", "in_work": "◐", "new": "●"}
MISSED_ROWS = 15        # сколько пропущенных обходов показывать списком
INCIDENT_TEXT_LIMIT = 400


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
    for items in groups.values():
        first, last = date.fromisoformat(items[0]["date"]), date.fromisoformat(items[-1]["date"])
        agg = {k: sum(i[k] for i in items) for k in (
            "shifts", "hours", "windows_total", "windows_done", "scans", "scans_checkable",
            "scans_verified", "incidents", "awake_ok", "awake_missed", "far_starts")}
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


def _trim_buckets(buckets: list[dict]) -> list[dict]:
    """Для длинных периодов (по неделям, месяцам): без пустых недель/месяцев в начале и без
    будущих в конце. Отчёт «за всё время» с 2000 года не должен начинаться с сотни пустых строк."""
    def active(b: dict) -> bool:
        return bool(b["hours"] or b["windows_total"] or b["scans"] or b["incidents"]
                    or b["awake_ok"] or b["awake_missed"])
    first = next((i for i, b in enumerate(buckets) if active(b)), None)
    if first is None:
        return buckets
    trimmed = [b for b in buckets[first:] if not b["future"]]
    return trimmed or buckets


# ====================================================================== SVG

CHART_W = 688                    # ширина области содержимого A4 (182 мм) в px
PLOT_L, PLOT_R = 34, 74          # поля графиков: слева подписи оси, справа подпись норматива


def _svg_open(w: int, h: int, label: str) -> str:
    return (f'<svg class="chart" viewBox="0 0 {w} {h}" width="100%" role="img" '
            f'aria-label="{e(label)}" xmlns="http://www.w3.org/2000/svg" '
            f'font-family="{FONT_SVG}" font-size="9.5">')


def _x_labels(buckets: list[dict], x_of, band: float, y: float, min_gap: float = 34) -> str:
    step = max(1, math.ceil(min_gap / band)) if band > 0 else 1
    out = []
    for i, b in enumerate(buckets):
        if i % step:
            continue
        out.append(f'<text x="{x_of(i):.1f}" y="{y}" text-anchor="middle" fill="{INK_2}" '
                   f'font-variant-numeric="tabular-nums">{e(b["label"])}</text>')
    return "".join(out)


def _hatch(x: float, y: float, w: float, h: float, step: float = 3.2) -> str:
    """Штриховка «/» внутри прямоугольника — отрезками, без шаблонов и ссылок url(#…)."""
    segs = []
    c = -h + step / 2
    while c < w:
        x0, x1 = max(0.0, c), min(w, h + c)
        if x1 - x0 > 0.2:
            segs.append(f"M{x + x0:.1f},{y + h - (x0 - c):.1f}L{x + x1:.1f},{y + h - (x1 - c):.1f}")
        c += step
    return "".join(segs)


def _bar(x: float, y_top: float, w: float, y_base: float, low: bool, tip: str) -> str:
    """Столбик: сплошной — норматив выполнен, заштрихованный — ниже норматива."""
    h = y_base - y_top
    title = f"<title>{e(tip)}</title>"
    if h < 0.8:      # 0% — видимая черта у оси, а не пустое место
        return (f'<g>{title}<rect x="{x:.1f}" y="{y_base - 1.6:.1f}" width="{w:.1f}" height="1.6" '
                f'fill="{NAVY}"/></g>')
    if not low:
        return (f'<rect x="{x:.1f}" y="{y_top:.1f}" width="{w:.1f}" height="{h:.1f}" fill="{NAVY}">'
                f'{title}</rect>')
    return (f'<g>{title}<rect x="{x + .4:.1f}" y="{y_top + .4:.1f}" width="{max(w - .8, .4):.1f}" '
            f'height="{max(h - .4, .4):.1f}" fill="#fff" stroke="{NAVY}" stroke-width="0.8"/>'
            f'<path d="{_hatch(x, y_top, w, h)}" stroke="{NAVY}" stroke-width="0.8" fill="none"/></g>')


def rounds_chart(buckets: list[dict], target: float = ROUNDS_TARGET_PCT) -> str:
    """Столбики «выполнение обходов, %» по дням (неделям, месяцам) с линией норматива."""
    W, H = CHART_W, 186
    ml, mr, mt, mb = PLOT_L, PLOT_R, 14, 24
    pw, ph = W - ml - mr, H - mt - mb
    n = max(1, len(buckets))
    band = pw / n
    bw = min(26.0, max(2.0, band * 0.66))
    base = mt + ph

    def y_of(v: float) -> float:
        return mt + ph * (1 - v / 100)

    def x_mid(i: int) -> float:
        return ml + band * i + band / 2

    parts = [_svg_open(W, H, "Выполнение обходов, %")]
    for t in (0, 25, 50, 75, 100):
        y = y_of(t)
        parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" '
                     f'stroke="{INK_3 if t == 0 else RULE_2}" stroke-width="{1 if t == 0 else .7}" '
                     f'shape-rendering="crispEdges"/>')
        parts.append(f'<text x="{ml - 6}" y="{y + 3.3:.1f}" text-anchor="end" fill="{INK_2}" '
                     f'font-variant-numeric="tabular-nums">{t}%</text>')
    labelled: list[tuple[int, dict]] = []
    for i, b in enumerate(buckets):
        x = x_mid(i) - bw / 2
        v = b["rounds_pct"]
        if v is None:
            if not b.get("future"):
                parts.append(f'<g><title>{e(b["title"])}: плановых обходов не было</title>'
                             f'<rect x="{x_mid(i) - 2:.1f}" y="{base - 3:.1f}" width="4" height="3" '
                             f'fill="{RULE}"/></g>')
            continue
        low = v < target
        tip = f'{b["title"]}: {fmt_pct(v)} — выполнено {b["windows_done"]} из {b["windows_total"]}'
        parts.append(_bar(x, y_of(v), bw, base, low, tip))
        if low:
            labelled.append((i, b))
    # Значения подписываем у столбиков ниже норматива (их немного — иначе только минимум).
    if len(labelled) > max(6, n // 3):
        labelled = [min(labelled, key=lambda ib: (ib[1]["rounds_pct"], ib[0]))]
    yt = y_of(target)
    parts.append(f'<line x1="{ml}" x2="{ml + pw}" y1="{yt:.1f}" y2="{yt:.1f}" stroke="{INK}" '
                 f'stroke-width="1.1" stroke-dasharray="5 3"/>')
    parts.append(f'<text x="{ml + pw + 6}" y="{yt + 3.3:.1f}" fill="{INK}">норматив</text>'
                 f'<text x="{ml + pw + 6}" y="{yt + 14:.1f}" fill="{INK}" font-weight="600">'
                 f'{e(fmt_pct(target))}</text>')
    for i, b in labelled:
        y = y_of(b["rounds_pct"]) - 4
        if yt - 12 < y < yt + 9:      # подпись легла бы на линию норматива — ставим над ней
            y = yt - 4
        # белая обводка отделяет цифры от штриховки и линий сетки
        parts.append(f'<text x="{x_mid(i):.1f}" y="{max(y, mt - 2):.1f}" text-anchor="middle" '
                     f'fill="{INK}" font-weight="600" font-size="{8.5 if band < 22 else 9.5}" '
                     f'stroke="#fff" stroke-width="3" paint-order="stroke" stroke-linejoin="round">'
                     f'{e(fmt_pct(b["rounds_pct"]))}</text>')
    parts.append(_x_labels(buckets, x_mid, band, H - 7))
    parts.append("</svg>")
    return "".join(parts)


def incidents_strip(buckets: list[dict]) -> str:
    """Лента по дням (неделям, месяцам): ячейка с числом — были происшествия, пустая — не было.

    Шкала совпадает с графиком обходов, поэтому дни стоят друг под другом.
    """
    W, H = CHART_W, 50
    ml, mr = PLOT_L, PLOT_R
    pw = W - ml - mr
    n = max(1, len(buckets))
    band = pw / n
    gap = 1.5 if band > 6 else 0.5
    y0, ch = 4, 22

    def x_mid(i: int) -> float:
        return ml + band * i + band / 2

    parts = [_svg_open(W, H, "Происшествия по дням")]
    for i, b in enumerate(buckets):
        x = ml + band * i + gap / 2
        w = max(band - gap, 0.5)
        cnt = b["incidents"]
        if b.get("future"):
            parts.append(f'<rect x="{x:.1f}" y="{y0}" width="{w:.1f}" height="{ch}" fill="{FILL}"/>')
            continue
        tip = (f'{b["title"]}: {cnt} {plural(cnt, "происшествие", "происшествия", "происшествий")}'
               if cnt else f'{b["title"]}: происшествий нет')
        fill, stroke = (NAVY, NAVY) if cnt else ("#fff", RULE)
        parts.append(f'<g><title>{e(tip)}</title><rect x="{x:.1f}" y="{y0}" width="{w:.1f}" '
                     f'height="{ch}" fill="{fill}" stroke="{stroke}" stroke-width="0.6"/>')
        if cnt and band >= 9:
            parts.append(f'<text x="{x_mid(i):.1f}" y="{y0 + ch / 2 + 3.4:.1f}" text-anchor="middle" '
                         f'fill="#fff" font-weight="700" font-size="{9 if band >= 14 else 8}">{cnt}</text>')
        parts.append("</g>")
    parts.append(_x_labels(buckets, x_mid, band, H - 6))
    parts.append("</svg>")
    return "".join(parts)


def hbars(items: list[tuple[str, int]]) -> str:
    """Горизонтальные полосы (HTML): длинные подписи переносятся, а не обрезаются."""
    top = max((v for _, v in items), default=0) or 1
    rows_html = []
    for label, v in items:
        rows_html.append(
            f'<div class="hb"><div class="hb-l">{e(label)}</div>'
            f'<div class="hb-b">{meter(100 * v / top)}</div><div class="hb-v">{num(v)}</div></div>')
    return '<div class="hbars">' + "".join(rows_html) + "</div>"


# ====================================================================== тексты

KIND_PHRASE = {
    "sos": "SOS", "intruder": "посторонние на объекте", "theft": "кража",
    "damage": "повреждение имущества", "fire": "пожар или задымление", "conflict": "конфликт",
    "tech": "техническая неисправность", "other": "прочее",
}


def _kinds_phrase(by_kind: dict[str, int]) -> str:
    return "; ".join(f"{KIND_PHRASE.get(k, kind_label(k).lower())} — {v}" for k, v in by_kind.items())


def index_sentence(st: dict) -> str:
    """Первая строка заключения: индекс качества или причина, по которой он не рассчитан."""
    q, sh = st["quality"], st["shifts"]
    if q["score"] is not None:
        return f'Индекс качества охраны: {num(q["score"])} из 100 — {q["level"]}.'
    if not sh["count"]:
        return "Индекс не рассчитан — смен не было."
    return (f"Индекс не рассчитан — мало данных: под охраной {fmt_hours(sh['covered_hours'])}, "
            f"нужно не меньше {fmt_hours(q.get('min_hours') or 8)}.")


def conclusions(st: dict) -> list[str]:
    """Автоматические выводы для клиента (обычный текст, по предложению на пункт)."""
    out: list[str] = []
    p, sh, rd, sc, aw, inc, far = (st["period"], st["shifts"], st["rounds"], st["scans"],
                                   st["awake"], st["incidents"], st["far_starts"])
    period_txt = f"За период с {fmt_date(p['date_from'])} по {fmt_date(p['date_to'])}"
    if not p.get("elapsed_hours"):
        return [f"{period_txt}: период ещё не начался, данных нет."]
    as_of = "" if p["complete"] else f" (по состоянию на {fmt_dt(p['as_of'])})"
    if sh["count"]:
        cov = sh["coverage_pct"]
        if cov is None:
            cov_txt = ""
        elif cov >= 99.95:
            cov_txt = " — всё время периода"
        else:
            cov_txt = f" — {fmt_pct(cov)} времени периода"
        out.append(
            f"{period_txt}{as_of} объект находился под охраной {fmt_hours(sh['covered_hours'])}"
            f"{cov_txt}; отработано {sh['count']} {plural(sh['count'], 'смена', 'смены', 'смен')}, "
            f"на объекте {plural(sh['guards'], 'работал', 'работали', 'работали')} {sh['guards']} "
            f"{plural(sh['guards'], 'охранник', 'охранника', 'охранников')}.")
    else:
        out.append(f"{period_txt}{as_of} смен на объекте не зарегистрировано.")

    all_never = (rd["checkpoints_active"] > 0
                 and len(rd["never_scanned"]) >= rd["checkpoints_active"])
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
    elif sh["count"] and not sc["total"]:
        out.append("Выполнение обходов не подтверждено: за период не отмечена ни одна точка обхода.")
    elif sh["count"]:
        out.append("Плановых обходов в периоде не было: смены были короче интервала обхода.")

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
    if sh["count"] and all_never and rd["windows_total"]:
        out.append("Ни одна точка обхода за период не отмечена.")
    elif sh["count"] and rd["never_scanned"] and not all_never:
        names = ", ".join(quoted(clip_text(n, 60)) for n in rd["never_scanned"][:6])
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

REPORT_CSS = f"""
.objline {{ font-size: 12.5pt; margin: 6px 0 0; color: {INK}; overflow-wrap: anywhere; }}
.objline .k {{ color: {INK_3}; font-size: 9pt; margin-right: 6px; }}
.objline b {{ font-weight: 700; }}

.overview {{ display: grid; grid-template-columns: 52mm 1fr; gap: 7px; break-inside: avoid; }}
.index {{ border: 1.4pt solid {NAVY}; border-radius: 4px; padding: 8px 10px 9px; }}
.index .lbl {{ font-size: 7.2pt; color: {INK_2}; text-transform: uppercase; letter-spacing: .05em;
               font-weight: 600; }}
.index .score {{ font-size: 30pt; font-weight: 700; line-height: 1; margin-top: 5px; color: {NAVY};
                 font-variant-numeric: tabular-nums; }}
.index .score small {{ font-size: 10pt; color: {INK_2}; font-weight: 400; margin-left: 3px; }}
.index .level {{ font-size: 10pt; font-weight: 700; margin-top: 3px; }}
.index .why {{ font-size: 7.8pt; color: {INK_2}; margin-top: 4px; line-height: 1.35; }}
.index .parts {{ margin-top: 8px; border-top: 0.75pt solid {RULE_2}; padding-top: 5px; }}
.index .part {{ font-size: 7.5pt; margin-top: 4px; }}
.index .part .row {{ display: flex; justify-content: space-between; gap: 6px; }}
.index .part .v {{ font-variant-numeric: tabular-nums; white-space: nowrap; }}
.index .part .meter {{ margin-top: 2px; height: 4px; }}

.summary {{ border-left: 2.4pt solid {NAVY}; padding: 2px 0 2px 12px; break-inside: avoid; }}
.summary .lead {{ font-weight: 700; margin: 0 0 4px; }}
.summary ul {{ margin: 0; padding-left: 16px; }}
.summary li {{ margin: 2.5px 0; }}

.chart-box {{ border: 0.75pt solid {RULE}; border-radius: 4px; padding: 9px 12px 6px; break-inside: avoid; }}
.chart-title {{ font-weight: 600; font-size: 9pt; }}
.chart-sub {{ font-size: 7.8pt; color: {INK_2}; margin: 1px 0 6px; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 4px 16px; font-size: 7.6pt; color: {INK_2}; margin-top: 2px; }}
.legend .sw {{ display: inline-block; width: 11px; height: 9px; vertical-align: -1px; margin-right: 4px;
               border: 0.75pt solid {NAVY}; }}
.legend .sw.solid {{ background: {NAVY}; }}
.legend .sw.hatch {{ background: repeating-linear-gradient(135deg, {NAVY} 0 1.3px, #fff 1.3px 3px); }}
.legend .sw.line {{ border: none; border-top: 1.2pt dashed {INK}; height: 0; vertical-align: 3px; }}
.legend .sw.none {{ border: none; background: {RULE}; width: 5px; height: 4px; vertical-align: 1px; }}

.inc-top {{ display: grid; grid-template-columns: 1.25fr 1fr; gap: 8px; margin-top: 8px; break-inside: avoid; }}
.hbars {{ margin-top: 2px; }}
.hb {{ display: grid; grid-template-columns: minmax(0, 46%) 1fr 26px; gap: 8px; align-items: center;
       font-size: 8pt; margin: 3px 0; }}
.hb-l {{ overflow-wrap: anywhere; line-height: 1.25; }}
.hb-b .meter {{ margin-top: 0; height: 7px; }}
.hb-v {{ text-align: right; font-weight: 600; font-variant-numeric: tabular-nums; }}
.statuses {{ font-size: 8.3pt; }}
.statuses div {{ display: flex; justify-content: space-between; padding: 3px 0;
                 border-bottom: 0.6pt solid {RULE_2}; }}
.statuses div:last-child {{ border-bottom: none; }}
.statuses .v {{ font-weight: 700; font-variant-numeric: tabular-nums; }}

td.below {{ font-weight: 700; }}
td.below::after {{ content: " ▲"; font-size: 6.5pt; vertical-align: 1px; }}
.final td.c {{ color: {INK_2}; }}
"""


def _hours_num(h: float) -> str:
    """Часы для плиток: целые, а меньше 10 ч — с десятыми (как в тексте заключения)."""
    return num(h, 1) if h < 10 and abs(h - round(h)) >= 0.05 else num(round(h))


def _pct_cell(p: float | None) -> str:
    return e(fmt_pct(p)) if p is not None else '<span class="muted">—</span>'


def _status(it: dict) -> str:
    st = it.get("status") or ""
    mark = STATUS_MARK.get(st, "○")
    return (f'<span class="st st-{e(st)}"><span class="mk">{mark}</span>{e(it.get("status_label"))}</span>')


def _points(v: float) -> str:
    return num(v, 1 if v % 1 else 0)


def _index_panel(st: dict) -> str:
    q, sh = st["quality"], st["shifts"]
    if q["score"] is None:
        why = ("смен в периоде не было" if not sh["count"] else
               f"мало данных: под охраной {fmt_hours(sh['covered_hours'])}, нужно не меньше "
               f"{fmt_hours(q.get('min_hours') or 8)}")
        return ('<div class="index"><div class="lbl">Индекс качества охраны</div>'
                '<div class="score">—</div><div class="level">не рассчитан</div>'
                f'<div class="why">{e(why)}</div></div>')
    parts = []
    for k, w in WEIGHTS.items():
        v = q["points"][k]
        parts.append(f'<div class="part"><div class="row"><span>{e(WEIGHT_LABELS[k])}</span>'
                     f'<span class="v">{_points(v)} из {w}</span></div>{meter(100 * v / w)}</div>')
    return ('<div class="index"><div class="lbl">Индекс качества охраны</div>'
            f'<div class="score">{num(q["score"])}<small>из 100</small></div>'
            f'<div class="level">{e(q["level"])}</div>'
            f'<div class="parts">{"".join(parts)}</div></div>')


def _kpi_tiles(st: dict) -> str:
    sh, rd, sc, aw, inc = st["shifts"], st["rounds"], st["scans"], st["awake"], st["incidents"]
    cov = sh["coverage_pct"]
    awake_total = aw["ok"] + aw["missed"]
    target = rd["target_pct"]
    if rd["windows_total"]:
        rounds_sub = f'{num(rd["windows_done"])} из {num(rd["windows_total"])} плановых обходов'
    elif not rd["checkpoints_active"]:
        rounds_sub = "точки обхода не настроены"
    elif sh["count"] and not sc["total"]:
        rounds_sub = "ни одной отметки точек"
    else:
        rounds_sub = "плановых обходов не было"
    if sc["checkable"]:
        geo_sub = f'{num(sc["verified"])} из {num(sc["checkable"])} отметок точек'
        if sc["no_coords"]:
            geo_sub += f' · не проверялись (нет координат) — {num(sc["no_coords"])}'
    elif sc["total"]:
        geo_sub = "нечем проверить: нет координат точки и объекта"
    else:
        geo_sub = "отметок не было"
    tiles = [
        kpi("Под охраной", f'{_hours_num(sh["covered_hours"])}<small>ч</small>',
            e(f"{fmt_pct(cov)} времени периода" if cov is not None else "нет данных"),
            meter(cov) if cov is not None else ""),
        kpi("Отработано смен", num(sh["count"]),
            e(f'{sh["guards"]} {plural(sh["guards"], "охранник", "охранника", "охранников")} · '
              f'{_hours_num(sh["guard_hours"])} чел.-ч')),
        kpi("Обходы выполнены", e(fmt_pct(rd["pct"])), e(rounds_sub),
            meter(rd["pct"], target=target, low=rd["pct"] < target) if rd["pct"] is not None else ""),
        kpi("Подтверждены геолокацией", e(fmt_pct(sc["verified_pct"])), e(geo_sub),
            meter(sc["verified_pct"]) if sc["verified_pct"] is not None else ""),
        kpi("Проверки бодрствования", e(fmt_pct(aw["ok_pct"])),
            e(f'ответ на {aw["ok"]} из {awake_total}' + (f', пропущено {aw["missed"]}' if aw["missed"] else "")
              if awake_total else "проверок не было"),
            meter(aw["ok_pct"]) if aw["ok_pct"] is not None else ""),
        kpi("Происшествия", num(inc["total"]),
            e("не зафиксировано" if not inc["total"] else
              ("все закрыты" if not inc["open"] else f'закрыто {inc["closed"]}, не закрыто {inc["open"]}'))),
    ]
    return '<div class="kpis">' + "".join(tiles) + "</div>"


def _missed_table(rd: dict) -> str:
    items = sorted(rd["missed_windows"], key=lambda w: w["start"])
    total = rd["windows_missed"]
    if not items:
        return ""
    shown = items[:MISSED_ROWS]
    trs = []
    for i, w in enumerate(shown, 1):
        s, en = datetime.strptime(w["start"], "%Y-%m-%d %H:%M:%S"), datetime.strptime(w["end"], "%Y-%m-%d %H:%M:%S")
        span = f"{s:%H:%M}–{en:%H:%M}" + (f" ({en:%d.%m})" if en.date() != s.date() and en.time() != datetime.min.time() else "")
        trs.append(f'<tr><td class="n">{i}</td><td class="nw">{s:%d.%m.%Y}</td><td class="nw">{e(span)}</td>'
                   f'<td>{e(w["full_name"])}</td>'
                   f'<td class="n">{w["scanned"]} из {w["required"]}</td></tr>')
    more = (f'<p class="note">Показаны первые {len(shown)} из {total}; полный список — в веб-панели.</p>'
            if total > len(shown) else "")
    return ('<div class="keep"><h3>Пропущенные обходы</h3>'
            '<table class="data compact"><thead><tr><th class="n">№</th><th style="width:14%">Дата</th>'
            '<th style="width:18%">Интервал</th><th>Охранник</th>'
            '<th class="n" style="width:20%">Отмечено точек (нужно)</th></tr></thead><tbody>'
            + "".join(trs) + "</tbody></table>" + more + "</div>")


def render_report(st: dict) -> str:
    """Собирает HTML-документ из результата object_stats()."""
    obj, p, sh, rd, sc, aw, inc, far, q = (st["object"], st["period"], st["shifts"], st["rounds"],
                                          st["scans"], st["awake"], st["incidents"],
                                          st["far_starts"], st["quality"])
    agency = settings.agency_name
    generated = fmt_dt(st["generated_at"])
    report_no = f"{obj['id']:03d}-{p['date_to'].replace('-', '')}"
    d1, d2 = fmt_date(p["date_from"]), fmt_date(p["date_to"])
    days_word = plural(p["days"], "день", "дня", "дней")
    buckets, bucket_mode = _buckets(st["daily"])
    if bucket_mode != "day":
        buckets = _trim_buckets(buckets)
    mode_word = {"day": "по дням", "week": "по неделям", "month": "по месяцам"}[bucket_mode]
    target = rd["target_pct"]
    has_data = bool(sh["count"] or sc["total"] or inc["total"] or aw["ok"] + aw["missed"])

    css = BASE_CSS + REPORT_CSS + page_css(
        header_left=f"{agency} · Отчёт об оказании охранных услуг",
        header_right=f"{clip_text(obj['name'], 42)} · {d1} — {d2}",
        footer_left=f"{agency} · Отчёт № {report_no}",
    )

    h: list[str] = []
    h.append("<!DOCTYPE html>")
    h.append('<html lang="ru"><head><meta charset="utf-8">')
    h.append('<meta name="viewport" content="width=device-width, initial-scale=1">')
    h.append(f"<title>Отчёт об охране — {e(clip_text(obj['name'], 120))} — {d1}–{d2}</title>")
    h.append(f"<style>{css}</style>")
    h.append('</head><body><main class="sheet">')

    # ---------- шапка и реквизиты
    h.append(masthead(agency, report_no, generated, local_time_note()))
    h.append('<h1 style="margin-top:14px">Отчёт об оказании охранных услуг</h1>')
    h.append(f'<div class="objline"><span class="k">Объект</span><b>{e(obj["name"])}</b></div>')
    if p["complete"]:
        state = ""
    elif not p.get("elapsed_hours"):
        state = " · период ещё не начался"
    else:
        state = f' · данные по состоянию на {e(fmt_dt(p["as_of"]))}'
    h.append(f'<div class="period">Отчётный период: <b>{d1} — {d2}</b> ({p["days"]} {days_word})'
             f'{state}</div>')
    regime = (f"обход каждые {obj['round_interval_min']} мин; {obj['checkpoints_active']} "
              f"{plural(obj['checkpoints_active'], 'активная точка', 'активные точки', 'активных точек')} обхода; "
              f"допустимое расстояние при заступлении — {obj['radius_m']} м")
    h.append('<table class="req"><colgroup><col style="width:16%"><col style="width:38%">'
             '<col style="width:16%"><col style="width:30%"></colgroup>'
             f'<tr><th>Заказчик</th><td class="strong">{e(obj["client_name"] or "—")}</td>'
             f'<th>Исполнитель</th><td class="strong">{e(agency)}</td></tr>'
             f'<tr><th>Адрес объекта</th><td>{e(obj["address"] or "—")}</td>'
             f'<th>Контактное лицо</th><td>{e(obj.get("client_contact") or "—")}</td></tr>'
             f'<tr><th>Режим контроля</th><td colspan="3">{e(regime)}</td></tr>'
             "</table>")

    sec = 0

    def h2(title: str) -> str:
        nonlocal sec
        sec += 1
        return f'<h2><span class="no">{sec}.</span>{e(title)}</h2>'

    # ---------- 1. Ключевые показатели
    h.append('<section class="keep">' + h2("Ключевые показатели"))
    h.append('<div class="overview">' + _index_panel(st) + _kpi_tiles(st) + "</div></section>")

    # ---------- 2. Заключение
    h.append('<section class="keep">' + h2("Заключение"))
    h.append(f'<div class="summary"><p class="lead">{e(index_sentence(st))}</p><ul>'
             + "".join(f"<li>{e(t)}</li>" for t in conclusions(st)) + "</ul></div></section>")

    # ---------- 3. Обходы
    h.append('<section class="section">' + h2("Выполнение обходов"))
    if rd["windows_total"]:
        h.append('<div class="chart-box">'
                 f'<div class="chart-title">Доля выполненных обходов {mode_word}, %</div>'
                 f'<div class="chart-sub">Обход засчитан, если за интервал {e(rd["interval_min"])} мин '
                 f'отмечено не меньше 80% точек (сейчас — {rd["required_per_window"]} из '
                 f'{rd["checkpoints_active"]}).</div>'
                 + rounds_chart(buckets, target) +
                 '<div class="legend">'
                 f'<span><span class="sw solid"></span>не ниже норматива {e(fmt_pct(target))}</span>'
                 '<span><span class="sw hatch"></span>ниже норматива</span>'
                 '<span><span class="sw line"></span>норматив</span>'
                 '<span><span class="sw none"></span>плановых обходов не было</span>'
                 "</div></div>")
        h.append(_missed_table(rd))
    elif not rd["checkpoints_active"]:
        h.append('<p class="empty">На объекте нет активных точек обхода — электронный контроль '
                 'обходов не ведётся.</p>')
    elif sh["count"] and not sc["total"]:
        h.append('<p class="empty">За период не отмечена ни одна точка обхода — выполнение обходов '
                 'не подтверждено.</p>')
    else:
        h.append('<p class="empty">Плановых обходов в периоде не было.</p>')
    h.append("</section>")

    # ---------- 4. Происшествия
    h.append('<section class="section">' + h2("Происшествия"))
    if inc["total"]:
        status_rows = "".join(
            f'<div><span class="st st-{e(k)}"><span class="mk">{STATUS_MARK[k]}</span>{e(lbl)}</span>'
            f'<span class="v">{inc["by_status"].get(k, 0)}</span></div>'
            for k, lbl in (("closed", "Закрыто"), ("in_work", "В работе"), ("new", "Новые")))
        h.append('<div class="chart-box">'
                 f'<div class="chart-title">Происшествия {mode_word}</div>'
                 '<div class="chart-sub">Тёмная ячейка — были происшествия (число — сколько), '
                 'светлая — не было.</div>'
                 + incidents_strip(buckets) + "</div>")
        h.append('<div class="inc-top">'
                 '<div class="chart-box"><div class="chart-title">По типам</div>'
                 '<div class="chart-sub">Всего за период</div>'
                 + hbars([(kind_label(k), v) for k, v in inc["by_kind"].items()]) + "</div>"
                 '<div class="chart-box"><div class="chart-title">По статусу</div>'
                 f'<div class="chart-sub">На {e(fmt_dt(p["as_of"] if not p["complete"] else st["generated_at"]))}</div>'
                 f'<div class="statuses">{status_rows}</div></div></div>')
        rows_html = []
        for i, it in enumerate(inc["items"], 1):
            text = (it["text"] or "").strip()
            if len(text) > INCIDENT_TEXT_LIMIT:
                text = text[: INCIDENT_TEXT_LIMIT - 3].rstrip() + "…"
            desc = e(text) if text else '<span class="muted">без описания</span>'
            if it.get("resolution"):
                desc += f'<div class="sub">Решение: {e(it["resolution"])}</div>'
            if it.get("guard_name"):
                desc += f'<div class="sub">Сообщил: {e(short_name(it["guard_name"]))}</div>'
            resolved = (f'<div class="sub">{e(fmt_dt(it["resolved_at"]))}</div>'
                        if it.get("resolved_at") and it["status"] == "closed" else "")
            rows_html.append(
                f'<tr><td class="n">{i}</td><td class="nw">{e(fmt_dt(it["created_at"]))}</td>'
                f'<td>{e(it["kind_label"])}</td><td class="wrap">{desc}</td>'
                f'<td>{_status(it)}{resolved}</td></tr>')
        h.append('<h3>Журнал происшествий</h3>'
                 '<table class="data"><thead><tr><th class="n">№</th>'
                 '<th style="width:16%">Дата и время</th><th style="width:18%">Тип</th>'
                 '<th>Описание</th><th style="width:15%">Статус</th></tr></thead><tbody>'
                 + "".join(rows_html) + "</tbody></table>")
        h.append('<p class="note">Статусы: ✓ — закрыто, ◐ — в работе, ● — новое (не взято в работу).</p>')
    else:
        h.append('<p class="empty">За период происшествий не зафиксировано.</p>')
    h.append("</section>")

    # ---------- 5. Охранники
    small = len(st["by_guard"]) <= 12  # короткую таблицу не разрываем между страницами
    h.append(f'<section class="{"keep" if small else "section"}">' + h2("Работа охранников на объекте"))
    if st["by_guard"]:
        trs = []
        for gd in st["by_guard"]:
            aw_total = gd["awake_ok"] + gd["awake_missed"]
            below = gd["rounds_pct"] is not None and gd["rounds_pct"] < target
            trs.append(
                f'<tr><td class="name">{e(gd["full_name"])}</td><td class="n">{gd["shifts"]}</td>'
                f'<td class="n">{num(round(gd["hours"]))}</td>'
                f'<td class="n{" below" if below else ""}">{_pct_cell(gd["rounds_pct"])}'
                + (f' <span class="muted">({gd["windows_done"]}/{gd["windows_total"]})</span>' if gd["windows_total"] else "")
                + f'</td><td class="n">{_pct_cell(gd["verified_pct"])}</td>'
                f'<td class="n">{(str(gd["awake_ok"]) + " из " + str(aw_total)) if aw_total else "—"}</td>'
                f'<td class="n">{gd["far_starts"] or "—"}</td></tr>')
        tot_aw = aw["ok"] + aw["missed"]
        h.append('<table class="data"><thead><tr><th>Охранник</th><th class="n">Смен</th>'
                 '<th class="n">Часов</th><th class="n">Обходы</th><th class="n">Подтверждены<br>геолокацией</th>'
                 '<th class="n">Ответы<br>на проверки</th><th class="n">Заступления<br>вне объекта</th></tr></thead><tbody>'
                 + "".join(trs) + "</tbody>"
                 f'<tfoot><tr><td>Итого</td><td class="n">{sh["count"]}</td>'
                 f'<td class="n">{num(round(sh["guard_hours"]))}</td>'
                 f'<td class="n">{_pct_cell(rd["pct"])}'
                 + (f' <span class="muted">({rd["windows_done"]}/{rd["windows_total"]})</span>' if rd["windows_total"] else "")
                 + f'</td><td class="n">{_pct_cell(sc["verified_pct"])}</td>'
                 f'<td class="n">{(str(aw["ok"]) + " из " + str(tot_aw)) if tot_aw else "—"}</td>'
                 f'<td class="n">{far["count"] or "—"}</td></tr></tfoot></table>')
        notes = []
        if any(gd["rounds_pct"] is not None and gd["rounds_pct"] < target for gd in st["by_guard"]):
            notes.append(f"▲ — обходы ниже норматива {fmt_pct(target)}")
        if far["items"]:
            lst = "; ".join(f'{fmt_dt(x["started_at"])} — {short_name(x["full_name"])}, '
                            f'{num(x["distance_m"])} м' for x in far["items"][:12])
            more = f" и ещё {len(far['items']) - 12}" if len(far["items"]) > 12 else ""
            notes.append(f"Заступления дальше {obj['radius_m']} м от объекта: {lst}{more}")
        if notes:
            h.append('<p class="note">' + ". ".join(e(n) for n in notes) + ".</p>")
    else:
        h.append('<p class="empty">Смен в периоде не было.</p>')
    h.append("</section>")

    # ---------- 6. Точки обхода
    if st["by_checkpoint"]:
        small = len(st["by_checkpoint"]) <= 15
        h.append(f'<section class="{"keep" if small else "section"}">' + h2("Точки обхода"))
        trs = []
        for i, cp in enumerate(st["by_checkpoint"], 1):
            name = e(cp["name"]) + ("" if cp["active"] else ' <span class="muted">(отключена)</span>')
            if cp["scans_checkable"] or not cp["scans"]:
                ver = _pct_cell(cp["verified_pct"])
            else:
                ver = '<span class="muted">нет координат</span>'
            last = e(fmt_dt(cp["last_scan"])) if cp["last_scan"] else "<b>не отмечалась</b>"
            trs.append(f'<tr><td class="n">{i}</td><td>{name}</td><td class="n">{num(cp["scans"])}</td>'
                       f'<td class="n">{ver}</td><td class="nw">{last}</td></tr>')
        h.append('<table class="data"><thead><tr><th class="n">№</th><th>Точка</th><th class="n">Отметок</th>'
                 '<th class="n">Подтверждены геолокацией</th><th style="width:20%">Последняя отметка</th></tr></thead>'
                 "<tbody>" + "".join(trs) + "</tbody></table></section>")

    # ---------- 7. По дням
    h.append('<section class="section">' + h2("Показатели " + mode_word))
    trs = []
    for b in buckets:
        if b.get("future"):
            continue
        if bucket_mode == "day":
            first = b["first"]
            wd = WEEKDAYS_SHORT[first.weekday()]
            label = f'{first:%d.%m.%Y}&nbsp;<span class="muted">{wd}</span>'
        else:
            label = e(b["title"])
        aw_n = b["awake_ok"] + b["awake_missed"]
        below = b["rounds_pct"] is not None and b["rounds_pct"] < target
        ver = round(100 * b["scans_verified"] / b["scans_checkable"], 1) if b["scans_checkable"] else None
        trs.append(
            f'<tr><td class="nw">{label}</td><td class="n">{e(fmt_hours(b["hours"]))}</td>'
            f'<td class="n">{b["shifts"] or "—"}</td>'
            f'<td class="n">{(str(b["windows_done"]) + " / " + str(b["windows_total"])) if b["windows_total"] else "—"}</td>'
            f'<td class="n{" below" if below else ""}">{_pct_cell(b["rounds_pct"])}</td>'
            f'<td class="n">{num(b["scans"]) if b["scans"] else "—"}</td>'
            f'<td class="n">{_pct_cell(ver)}</td>'
            f'<td class="n">{(str(aw_n) + " / " + str(b["awake_missed"])) if aw_n else "—"}</td>'
            f'<td class="n">{b["incidents"] or "—"}</td></tr>')
    if has_data and trs:
        h.append('<table class="data compact"><thead><tr><th>' + ("Дата" if bucket_mode == "day" else "Период")
                 + '</th><th class="n">Под<br>охраной</th><th class="n">Начато<br>смен</th>'
                 '<th class="n">Обходы<br>вып. / план</th><th class="n">Обходы,<br>%</th>'
                 '<th class="n">Отметок<br>точек</th><th class="n">Подтв.<br>геолок.</th>'
                 '<th class="n">Проверки<br>всего / пропущ.</th><th class="n">Проис&shy;шествий</th></tr></thead><tbody>'
                 + "".join(trs) + "</tbody></table>")
        h.append(f'<p class="note">▲ и жирный шрифт — выполнение обходов ниже норматива {e(fmt_pct(target))}. '
                 'Обход относится к дню, в котором начался его интервал; ночная смена делится между '
                 'днями по часам.</p>')
    else:
        h.append('<p class="empty">Данных за период нет.</p>')
    h.append("</section>")

    # ---------- 8. Итоги и подписи
    h.append('<section class="keep">' + h2("Итоги"))
    cov = sh["coverage_pct"]
    rows_final = [
        ("Время под охраной",
         f"{fmt_hours(sh['covered_hours'])}" + (f" — {fmt_pct(cov)} времени периода" if cov is not None else ""),
         f"{sh['count']} {plural(sh['count'], 'смена', 'смены', 'смен')}, "
         f"{sh['guards']} {plural(sh['guards'], 'охранник', 'охранника', 'охранников')}"),
        ("Выполнение обходов",
         f"{fmt_pct(rd['pct'])} ({rd['windows_done']} из {rd['windows_total']})" if rd["windows_total"] else "—",
         ("" if rd["pct"] is None else
          (f"соответствует нормативу {fmt_pct(target)}" if rd["pct"] >= target
           else f"ниже норматива {fmt_pct(target)}"))),
        ("Подтверждение геолокацией",
         f"{fmt_pct(sc['verified_pct'])} ({num(sc['verified'])} из {num(sc['checkable'])})" if sc["checkable"] else "—",
         "" if sc["checkable"] or not sc["total"] else "координаты точек не заданы"),
        ("Проверки бодрствования",
         f"{fmt_pct(aw['ok_pct'])} ответов ({aw['ok']} из {aw['ok'] + aw['missed']})" if aw["ok"] + aw["missed"] else "—",
         (f"без ответа — {aw['missed']}" if aw["missed"] else ("пропусков нет" if aw["ok"] else ""))),
        ("Заступления вне объекта",
         f"{far['count']} из {far['starts']}" if far["starts"] else "—",
         f"дальше {obj['radius_m']} м от объекта" if far["count"] else ""),
        ("Происшествия", num(inc["total"]),
         ("" if not inc["total"] else
          ("все закрыты" if not inc["open"] else f"закрыто {inc['closed']}, не закрыто {inc['open']}"))),
        ("Индекс качества охраны",
         f"{num(q['score'])} из 100" if q["score"] is not None else "не рассчитан",
         q["level"] if q["score"] is not None else ("смен не было" if not sh["count"] else "мало данных")),
    ]
    h.append('<table class="data final"><thead><tr><th class="n" style="width:5%">№</th>'
             '<th style="width:32%">Показатель</th><th style="width:33%">Результат за период</th>'
             '<th>Комментарий</th></tr></thead><tbody>'
             + "".join(f'<tr><td class="n">{i}</td><td>{e(a)}</td><td><b>{e(b)}</b></td>'
                       f'<td class="c">{e(c) or "—"}</td></tr>'
                       for i, (a, b, c) in enumerate(rows_final, 1))
             + "</tbody></table>")
    h.append(signatures("Представитель исполнителя", agency,
                        "Представитель заказчика", obj.get("client_name") or ""))
    h.append("</section>")

    # ---------- Приложение: методика
    h.append('<section class="section"><h2>Приложение. Как рассчитаны показатели</h2>')
    h.append(
        '<div class="method">'
        "<p><b>Под охраной</b> — суммарное время, когда на объекте была открыта хотя бы одна смена; "
        "одновременные смены не суммируются. Доля считается от прошедшей части периода. Смена, "
        "начатая до периода или закончившаяся после него, учитывается только в пределах периода.</p>"
        f"<p><b>Обходы.</b> Каждая смена делится на интервалы по {e(rd['interval_min'])} мин от момента "
        f"заступления. Обход в интервале засчитан, если отмечено не меньше 80% точек, которые уже "
        f"были в работе: активных сейчас и хотя бы раз отмеченных до конца интервала, а также "
        f"отмеченных в нём самом (сейчас — {rd['required_per_window']} из {rd['checkpoints_active']}). "
        f"Неполный последний интервал смены не учитывается. Норматив — {e(fmt_pct(target))} "
        "выполненных обходов.</p>"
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
        "не рассчитывается — данных для оценки слишком мало. Уровни: 90 и выше — высокий, "
        "75–89 — хороший, 60–74 — удовлетворительный, ниже 60 — требует внимания.</p>"
        f"<p><b>Время</b> в отчёте — {e(local_time_note())}. Сутки — с 00:00 до 24:00.</p>"
        "</div></section>")
    h.append("</main></body></html>")
    return "\n".join(h)
