"""Печатный рейтинг охранников (HTML для A4, печать в PDF через Google Chrome).

Данные — результат ``guard_rating`` (``stats.compute_guard_rating``); формулы оценки там же.
"""
from __future__ import annotations

from collections import Counter

from shared.config import settings

from .common import (
    clip_text, fmt_date, fmt_dt, fmt_pct, local_time_note, make_period, num, plural,
    sql_dt,
)
from .stats import LEVEL_FEW_DATA, MIN_RATED_HOURS, WEIGHT_LABELS, WEIGHTS
from .style import BASE_CSS, INK, INK_2, INK_3, NAVY, e, kpi, masthead, meter, page_css

LEVELS = ["отлично", "хорошо", "удовлетворительно", "неудовлетворительно", LEVEL_FEW_DATA]
LEVEL_RANGES = {"отлично": "90–100", "хорошо": "75–89", "удовлетворительно": "60–74",
                "неудовлетворительно": "ниже 60", LEVEL_FEW_DATA: f"меньше {num(MIN_RATED_HOURS)} ч на сменах"}
OBJECTS_SHOWN = 3

RATING_CSS = f"""
.overview {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 7px; break-inside: avoid; }}
.dist {{ border: 0.75pt solid #c5ccd5; border-radius: 4px; padding: 7px 10px 8px; break-inside: avoid;
         margin-top: 7px; }}
.dist .lbl {{ font-size: 7.2pt; color: {INK_2}; text-transform: uppercase; letter-spacing: .05em;
              font-weight: 600; margin-bottom: 4px; }}
.dist .row {{ display: grid; grid-template-columns: 38mm 1fr 18mm 30mm; gap: 8px; align-items: center;
              font-size: 8.2pt; padding: 2px 0; }}
.dist .row .v {{ text-align: right; font-weight: 700; font-variant-numeric: tabular-nums; }}
.dist .row .r {{ color: {INK_3}; font-size: 7.6pt; }}
.dist .meter {{ margin-top: 0; height: 7px; }}
table.rating {{ table-layout: fixed; }}
table.rating td {{ vertical-align: top; }}
table.rating td.rank {{ font-weight: 700; color: {NAVY}; }}
table.rating .score {{ font-size: 11pt; font-weight: 700; font-variant-numeric: tabular-nums; line-height: 1.1; }}
table.rating .lvl {{ font-size: 7.1pt; color: {INK_2}; }}
table.rating .lvl.bad {{ color: {INK}; font-weight: 600; }}
table.rating .meter {{ margin-top: 3px; height: 4px; }}
table.rating .v {{ font-variant-numeric: tabular-nums; white-space: nowrap; }}
table.rating .cv {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; column-gap: 4px; }}
table.rating .pt {{ font-size: 7.4pt; color: {INK_2}; white-space: nowrap; font-variant-numeric: tabular-nums; }}
table.rating .lvl {{ white-space: nowrap; }}
table.rating td.weak .v {{ font-weight: 700; }}
table.rating td.weak .v::after {{ content: " ▼"; font-size: 6.5pt; vertical-align: 1px; }}
table.rating tr.nodata td {{ color: {INK_2}; }}
.legend-list {{ font-size: 7.7pt; color: {INK_2}; margin-top: 6px; }}
.legend-list b {{ color: {INK}; }}
"""


def _pts(v: float | None) -> str:
    """Баллы составляющей справа от показателя: «38 б.»."""
    if v is None:
        return ""
    return f'<span class="pt">{num(v, 1 if v % 1 else 0)}&nbsp;б.</span>'


def _weak(points: dict | None, key: str) -> bool:
    """Составляющая «просела»: набрано меньше 80% её веса."""
    return bool(points) and points[key] < 0.8 * WEIGHTS[key]


def render_rating(items: list[dict], date_from, date_to, *, generated_at: str | None = None) -> str:
    """HTML-документ рейтинга по списку из guard_rating(); период — для заголовка."""
    period = make_period(date_from, date_to)
    agency = settings.agency_name
    generated = fmt_dt(generated_at or sql_dt(period.now))
    d1, d2 = fmt_date(period.date_from), fmt_date(period.date_to)
    days = len(period.days)
    doc_no = f"Р-{period.date_to:%Y%m%d}"

    scored = [x for x in items if x["score"] is not None]
    avg = sum(x["score"] for x in scored) / len(scored) if scored else None
    levels = Counter(x["level"] for x in items)
    hours = sum(x["hours"] for x in items)
    shifts = sum(x["shifts"] for x in items)

    css = BASE_CSS + RATING_CSS + page_css(
        header_left=f"{agency} · Рейтинг охранников",
        header_right=f"{d1} — {d2}",
        footer_left=f"{agency} · Рейтинг № {doc_no}",
    )
    h: list[str] = ["<!DOCTYPE html>", '<html lang="ru"><head><meta charset="utf-8">',
                    '<meta name="viewport" content="width=device-width, initial-scale=1">',
                    f"<title>Рейтинг охранников — {d1}–{d2}</title>",
                    f"<style>{css}</style>", '</head><body><main class="sheet">']
    h.append(masthead(agency, doc_no, generated, local_time_note()))
    h.append('<h1 style="margin-top:14px">Рейтинг охранников</h1>')
    h.append(f'<div class="period">Период: <b>{d1} — {d2}</b> ({days} '
             f'{plural(days, "день", "дня", "дней")})'
             + ("" if period.is_complete else f' · данные по состоянию на {e(fmt_dt(sql_dt(period.effective_end)))}')
             + "</div>")

    # ---------- сводка
    h.append('<section class="keep"><h2><span class="no">1.</span>Сводка</h2>')
    h.append('<div class="overview">'
             + kpi("Охранников в рейтинге", num(len(items)),
                   e(f"с оценкой — {len(scored)}, мало данных — {len(items) - len(scored)}"
                     if items else "смен за период не было"))
             + kpi("Средняя оценка",
                   (num(avg, 1) + "<small>из 100</small>") if avg is not None else "—",
                   e("по охранникам с оценкой" if avg is not None else "оценок нет"),
                   meter(avg) if avg is not None else "")
             + kpi("Отработано", f'{num(round(hours))}<small>ч</small>',
                   e(f'{num(shifts)} {plural(shifts, "смена", "смены", "смен")}'))
             + "</div>")
    if items:
        top = max(levels.values())
        rows_html = "".join(
            f'<div class="row"><span>{e(lv.capitalize())}</span>{meter(100 * levels.get(lv, 0) / top)}'
            f'<span class="v">{levels.get(lv, 0)}</span><span class="r">{e(LEVEL_RANGES[lv])}</span></div>'
            for lv in LEVELS)
        h.append(f'<div class="dist"><div class="lbl">Распределение по уровням</div>{rows_html}</div>')
    h.append("</section>")

    # ---------- таблица
    h.append('<section class="section"><h2><span class="no">2.</span>Рейтинг</h2>')
    if not items:
        h.append('<p class="empty">За период нет охранников со сменами.</p>')
    else:
        trs = []
        for rank, x in enumerate(items, 1):
            pts, d = x["points"], x["details"]
            objs = x.get("objects") or []
            obj_txt = ", ".join(clip_text(o, 40) for o in objs[:OBJECTS_SHOWN])
            if len(objs) > OBJECTS_SHOWN:
                obj_txt += f" и ещё {len(objs) - OBJECTS_SHOWN}"
            if x["score"] is None:
                score_html = ('<div class="score">—</div>'
                              f'<div class="lvl">{e(x["level"])}</div>')
            else:
                bad = x["score"] < 60
                score_html = (f'<div class="score">{num(x["score"], 1)}</div>'
                              f'<div class="lvl{" bad" if bad else ""}">{e(x["level"])}</div>'
                              + meter(x["score"]))
            aw_total = d["awake_total"]
            cells = [
                ("rounds", f'{e(fmt_pct(x["rounds_pct"]))}',
                 f'{d["windows_done"]} из {d["windows_total"]}' if d["windows_total"] else "не было"),
                ("awake", f'{x["awake_missed"]} из {aw_total}' if aw_total else "—",
                 "без ответа" if aw_total else "проверок не было"),
                ("starts", f'{x["far_starts"]} из {d["starts"]}' if d["starts"] else "—",
                 "вне радиуса" if d["starts"] else "не было"),
                ("geo", e(fmt_pct(x["verified_pct"])),
                 f'{d["scans_verified"]} из {d["scans_checkable"]}' if d["scans_checkable"] else
                 ("нет координат" if d["scans"] else "не было")),
            ]
            tds = "".join(
                f'<td class="{"weak" if _weak(pts, k) else ""}"><div class="cv"><span class="v">{v}</span>'
                f'{_pts(pts[k] if pts else None)}</div><div class="sub">{e(sub)}</div></td>'
                for k, v, sub in cells)
            trs.append(
                f'<tr class="{"nodata" if x["score"] is None else ""}">'
                f'<td class="n rank">{rank}</td>'
                f'<td><b>{e(x["full_name"])}</b>'
                + (f'<div class="sub">{e(obj_txt)}</div>' if obj_txt else "") + "</td>"
                f'<td>{score_html}</td>{tds}'
                f'<td class="n"><div class="v">{x["shifts"]}</div>'
                f'<div class="sub">{num(round(x["hours"]))} ч</div></td></tr>')
        h.append('<table class="data rating"><thead><tr>'
                 '<th class="n" style="width:4%">№</th><th style="width:20%">Охранник, объекты</th>'
                 '<th style="width:17%">Оценка</th>'
                 f'<th style="width:13%">Обходы<br><span class="muted">до {WEIGHTS["rounds"]} б.</span></th>'
                 f'<th style="width:14%">Бодрствование<br><span class="muted">до {WEIGHTS["awake"]} б.</span></th>'
                 f'<th style="width:12%">Заступления<br><span class="muted">до {WEIGHTS["starts"]} б.</span></th>'
                 f'<th style="width:12%">Геолокация<br><span class="muted">до {WEIGHTS["geo"]} б.</span></th>'
                 '<th class="n">Смен,<br>часов</th></tr></thead><tbody>'
                 + "".join(trs) + "</tbody></table>")
        h.append('<p class="note">Справа от показателя — баллы, которые он дал в оценку; под ним — '
                 'из чего он сложился. ▼ и жирный шрифт — по составляющей набрано меньше 80% баллов.</p>')
    h.append("</section>")

    # ---------- методика
    h.append('<section class="section"><h2><span class="no">3.</span>Как считается оценка</h2>')
    h.append(
        '<div class="method">'
        f"<p><b>{e(WEIGHT_LABELS['rounds'])}</b> — до {WEIGHTS['rounds']} баллов × доля выполненных "
        "обходов. Смена делится на интервалы обхода объекта; интервал выполнен, если отмечено не "
        "меньше 80% точек.</p>"
        f"<p><b>{e(WEIGHT_LABELS['awake'])}</b> — {WEIGHTS['awake']} баллов без пропусков; при одном "
        "пропуске на две смены и чаще — 0. Считаются пропуски на смену, а не доля ответов: у ночного "
        "охранника проверок много, у дневного — единицы.</p>"
        f"<p><b>{e(WEIGHT_LABELS['starts'])}</b> — {WEIGHTS['starts']} × доля заступлений, при которых "
        "охранник был в пределах радиуса объекта.</p>"
        f"<p><b>{e(WEIGHT_LABELS['geo'])}</b> — {WEIGHTS['geo']} баллов, если все отметки точек "
        "подтверждены геолокацией; 75% — 7,5 балла; половина и меньше — 0. Отметки, которые "
        "проверить нечем (нет координат ни у точки, ни у объекта), не учитываются.</p>"
        "<p>Если по составляющей данных нет (не было обходов, заступлений или отметок), она "
        f"засчитывается полностью. Оценка ставится, если на сменах за период не меньше "
        f"{num(MIN_RATED_HOURS)} часов; иначе — «мало данных», такие охранники идут в конце списка. "
        "При равных баллах выше тот, у кого больше смен и часов.</p>"
        "<p>Уровни: 90 и выше — отлично, 75–89 — хорошо, 60–74 — удовлетворительно, ниже 60 — "
        f"неудовлетворительно. Время — {e(local_time_note())}.</p>"
        "</div></section>")
    h.append("</main></body></html>")
    return "\n".join(h)
