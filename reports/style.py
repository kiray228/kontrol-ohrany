"""Общее оформление печатных документов модуля отчётов (отчёт клиенту, рейтинг охранников).

Документ — самодостаточный HTML без внешних ресурсов: стили встроены, графики — inline SVG
или блоки CSS. Печать — Google Chrome headless (``reports.pdf``) на A4.

Цвета только «печатные» и различимые в чёрно-белой печати: тёмно-синий для данных
(в ч/б — почти чёрный), светло-серые подложки и линии, штриховка для значений ниже нормы.
Смысл никогда не передаётся одним цветом: рядом всегда есть текст или знак (✓, ●, ◐).
"""
from __future__ import annotations

from html import escape

from .common import clip_text, one_line

# ---------------------------------------------------------------- палитра
INK = "#1b1f24"        # основной текст
INK_2 = "#4a525c"      # подписи
INK_3 = "#737b86"      # второстепенное
NAVY = "#1f3a5f"       # данные, заголовки, акцент
NAVY_2 = "#6f84a1"     # вторая серия / светлее
RULE = "#c5ccd5"       # линии таблиц
RULE_2 = "#e1e5ea"     # тонкие линии, сетка графиков
FILL = "#f2f4f7"       # подложки, чередование строк
TRACK = "#e3e7ec"      # дорожка полос-индикаторов

FONT = ("'Segoe UI', 'Noto Sans', 'DejaVu Sans', 'Liberation Sans', Arial, sans-serif")
FONT_SVG = "Segoe UI, Noto Sans, DejaVu Sans, Liberation Sans, Arial, sans-serif"

# Сколько символов названия помещается в колонтитул (иначе длинное название наезжает
# на номер страницы: поля страницы в Chrome не переносят и не обрезают текст сами).
HEADER_LIMIT = 70


def e(value) -> str:
    """Экранирование для HTML (текст и значения атрибутов)."""
    return escape("" if value is None else str(value))


def css_string(text: str) -> str:
    """Строка для CSS ``content``: одна строка, экранированы кавычки, ``\\`` и ``<``.

    ``<`` заменяется на ``\\3C``, чтобы название вида ``</style>`` не закрыло блок стилей.
    """
    text = one_line(text)
    out = text.replace("\\", "\\\\").replace('"', '\\"').replace("<", "\\3C ")
    return f'"{out}"'


def page_css(*, header_left: str, header_right: str, footer_left: str) -> str:
    """@page: A4, колонтитулы и нумерация «Страница N из M».

    Верхний колонтитул — со второй страницы (на первой есть шапка документа).
    """
    hl = css_string(clip_text(header_left, HEADER_LIMIT))
    hr = css_string(clip_text(header_right, HEADER_LIMIT))
    fl = css_string(clip_text(footer_left, HEADER_LIMIT + 20))
    box = f"font-family: {FONT}; font-size: 7pt; color: {INK_3};"
    return f"""
@page {{
  size: A4;
  margin: 17mm 14mm 15mm 14mm;
  @top-left {{ content: {hl}; {box} vertical-align: bottom; padding-bottom: 2.5mm; }}
  @top-right {{ content: {hr}; {box} vertical-align: bottom; padding-bottom: 2.5mm; text-align: right; }}
  @bottom-left {{ content: {fl}; {box} vertical-align: top; padding-top: 3mm; }}
  @bottom-right {{ content: "Страница " counter(page) " из " counter(pages); {box}
                   vertical-align: top; padding-top: 3mm; text-align: right; }}
}}
@page :first {{
  @top-left {{ content: none; }}
  @top-right {{ content: none; }}
}}
"""


BASE_CSS = f"""
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; }}
body {{
  background: #dfe3e8; color: {INK};
  font-family: {FONT}; font-size: 9.3pt; line-height: 1.45;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
  font-variant-numeric: lining-nums;
}}
.sheet {{
  width: 210mm; min-height: 297mm; margin: 24px auto; padding: 16mm 14mm;
  background: #fff; box-shadow: 0 2px 18px rgba(15, 30, 60, .18);
}}
@media print {{
  body {{ background: #fff; }}
  .sheet {{ width: auto; min-height: 0; margin: 0; padding: 0; box-shadow: none; }}
}}
.num, td.n, th.n {{ font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }}
td.nw {{ white-space: nowrap; }}
table.data td {{ overflow-wrap: anywhere; }}      /* длинные URL и слова без пробелов */
.req td, .summary li, .note, .wrap {{ overflow-wrap: anywhere; }}
.muted {{ color: {INK_3}; }}
b, strong {{ font-weight: 600; }}

/* ---------- шапка документа */
.masthead {{ display: flex; justify-content: space-between; align-items: flex-end; gap: 16px;
             padding-bottom: 9px; border-bottom: 2.4pt solid {NAVY}; }}
.brand {{ display: flex; align-items: center; gap: 11px; min-width: 0; }}
.brand svg {{ width: 34px; height: 38px; flex: none; }}
.agency {{ font-size: 14pt; font-weight: 700; color: {NAVY}; line-height: 1.15;
           overflow-wrap: anywhere; }}
.agency-sub {{ font-size: 7.8pt; color: {INK_3}; letter-spacing: .03em; margin-top: 1px; }}
.doc-no {{ text-align: right; flex: none; font-size: 8pt; color: {INK_2}; line-height: 1.55; }}
.doc-no .no {{ font-size: 10.5pt; font-weight: 700; color: {INK}; letter-spacing: .02em; }}
.doc-kind {{ margin: 16px 0 0; font-size: 8pt; font-weight: 600; letter-spacing: .14em;
             text-transform: uppercase; color: {INK_3}; }}
h1 {{ font-size: 19pt; line-height: 1.15; margin: 3px 0 0; font-weight: 700; color: {INK};
      overflow-wrap: anywhere; }}
.period {{ margin: 5px 0 12px; font-size: 10pt; color: {INK_2}; }}
.period b {{ color: {INK}; }}

/* реквизиты */
.req {{ width: 100%; border-collapse: collapse; font-size: 8.6pt; border: 0.75pt solid {RULE};
        break-inside: avoid; table-layout: fixed; }}
.req th {{ text-align: left; font-weight: 400; color: {INK_3}; background: {FILL};
           padding: 4px 8px; vertical-align: top; border-bottom: 0.75pt solid {RULE_2}; }}
.req td {{ padding: 4px 8px; vertical-align: top; border-bottom: 0.75pt solid {RULE_2}; }}
.req tr:last-child th, .req tr:last-child td {{ border-bottom: none; }}
.req td + th {{ border-left: 0.75pt solid {RULE}; }}
.req .strong {{ font-weight: 600; }}

/* ---------- разделы */
h2 {{ font-size: 11.5pt; color: {NAVY}; margin: 20px 0 8px; padding-bottom: 4px; font-weight: 700;
      border-bottom: 0.9pt solid {NAVY}; break-after: avoid; page-break-after: avoid; }}
h2 .no {{ display: inline-block; min-width: 20px; color: {INK_3}; font-weight: 600; }}
h3 {{ font-size: 9.5pt; margin: 12px 0 5px; font-weight: 600; color: {INK};
      break-after: avoid; page-break-after: avoid; }}
.keep {{ break-inside: avoid; page-break-inside: avoid; }}
.section {{ break-inside: auto; }}
.page-break {{ break-before: page; page-break-before: always; }}
.note {{ color: {INK_2}; font-size: 7.8pt; margin: 5px 0 0; }}
.empty {{ color: {INK_2}; font-style: italic; padding: 8px 10px; border: 0.75pt dashed {RULE};
          border-radius: 3px; margin: 4px 0; }}

/* ---------- плитки показателей */
.kpis {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 7px; }}
.kpi {{ border: 0.75pt solid {RULE}; border-radius: 4px; padding: 7px 9px 8px; break-inside: avoid;
        min-width: 0; display: flex; flex-direction: column; }}
.kpi > .meter {{ margin-top: auto; }}          /* полосы в ряду плиток — на одной высоте */
.kpi .lbl {{ font-size: 7.2pt; color: {INK_2}; text-transform: uppercase; letter-spacing: .05em;
             font-weight: 600; }}
.kpi .val {{ font-size: 20pt; font-weight: 700; line-height: 1.1; margin-top: 3px; color: {INK};
             font-variant-numeric: tabular-nums; white-space: nowrap; }}
.kpi .val small {{ font-size: 10pt; font-weight: 400; color: {INK_2}; margin-left: 2px; }}
.kpi .sub {{ font-size: 7.6pt; color: {INK_2}; margin: 2px 0 6px; line-height: 1.35; }}

/* полоса-индикатор: дорожка + заливка + (необязательно) риска норматива */
.meter {{ position: relative; height: 5px; background: {TRACK}; border-radius: 1px; margin-top: 6px; }}
.meter .fill {{ position: absolute; left: 0; top: 0; bottom: 0; background: {NAVY}; border-radius: 1px; }}
.meter .fill.low {{ background: repeating-linear-gradient(135deg, {NAVY} 0 1.6px, #fff 1.6px 3.4px);
                    box-shadow: inset 0 0 0 0.75px {NAVY}; }}
.meter .tick {{ position: absolute; top: -2px; bottom: -2px; width: 0; border-left: 1.2px solid {INK}; }}

/* ---------- таблицы */
table.data {{ width: 100%; border-collapse: collapse; font-size: 8.4pt; }}
table.data thead {{ display: table-header-group; }}  /* шапка повторяется на каждой странице */
table.data th {{ text-align: left; font-weight: 600; color: {INK}; background: {FILL};
                 padding: 5px 6px 4px; border-top: 0.75pt solid {RULE};
                 border-bottom: 1.2pt solid {NAVY}; vertical-align: bottom; font-size: 7.6pt;
                 line-height: 1.25; }}
table.data th.n {{ text-align: right; }}
table.data td {{ padding: 4px 6px; border-bottom: 0.6pt solid {RULE_2}; vertical-align: top; }}
table.data tbody tr:nth-child(even) td {{ background: {FILL}; }}
table.data tr {{ break-inside: avoid; page-break-inside: avoid; }}
table.data tfoot {{ display: table-row-group; }}   /* «Итого» — один раз, в конце таблицы */
table.data tfoot td {{ font-weight: 700; border-top: 1.2pt solid {NAVY}; border-bottom: 0.75pt solid {RULE};
                       background: #fff; }}
table.data .sub {{ color: {INK_3}; font-size: 7.4pt; margin-top: 1px; line-height: 1.3; }}
table.compact {{ font-size: 7.7pt; }}
table.compact td, table.compact th {{ padding: 2.6px 5px; }}
td.bar-cell {{ width: 22%; }}
.cellbar {{ display: flex; align-items: center; gap: 6px; }}
.cellbar .meter {{ flex: 1; margin-top: 0; }}
.cellbar .v {{ flex: none; min-width: 34px; text-align: right; font-variant-numeric: tabular-nums; }}

/* статусы: смысл передаёт знак и текст, а не цвет */
.st {{ white-space: nowrap; }}
.st .mk {{ display: inline-block; width: 1.1em; text-align: center; margin-right: 2px; }}
.st-new {{ font-weight: 700; }}

/* ---------- подписи */
.signs {{ display: grid; grid-template-columns: 1fr 1fr; gap: 28px; margin-top: 18px; font-size: 8.6pt;
          break-inside: avoid; align-items: end; }}
.signs .who {{ font-weight: 600; }}
.signs .org {{ color: {INK_2}; font-size: 8pt; overflow-wrap: anywhere; }}
.signs .line {{ border-bottom: 0.75pt solid {INK}; height: 30px; }}
.signs .cap {{ color: {INK_3}; font-size: 7.2pt; margin-top: 3px; }}
.signs .mp {{ color: {INK_3}; font-size: 7.2pt; margin-top: 10px; }}

.method {{ font-size: 7.7pt; color: {INK_2}; columns: 2; column-gap: 18px; }}
.method p {{ margin: 0 0 5px; break-inside: avoid; }}
.method b {{ color: {INK}; }}
.chart {{ display: block; }}
"""

SHIELD = (
    '<svg viewBox="0 0 30 34" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">'
    f'<path d="M15 1 L28 6 V16 C28 24.5 22.5 30 15 33 C7.5 30 2 24.5 2 16 V6 Z" fill="{NAVY}"/>'
    '<path d="M9.5 17.2 L13.4 21 L21 12.8" fill="none" stroke="#fff" stroke-width="2.6" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


def masthead(agency: str, doc_no: str, generated: str, tz_note: str = "") -> str:
    """Шапка первой страницы: агентство слева, номер и дата документа справа."""
    when = e(generated) + (f'<br><span class="muted">{e(tz_note)}</span>' if tz_note else "")
    return ('<header class="masthead"><div class="brand">' + SHIELD +
            f'<div><div class="agency">{e(agency)}</div>'
            '<div class="agency-sub">Система «Контроль охраны»</div></div></div>'
            f'<div class="doc-no"><span class="no">№ {e(doc_no)}</span><br>от {when}</div></header>')


def meter(value: float | None, *, target: float | None = None, low: bool = False) -> str:
    """Полоса 0–100%: заливка (штриховка, если ниже нормы) и риска норматива."""
    w = 0.0 if value is None else max(0.0, min(100.0, float(value)))
    fill = f'<div class="fill{" low" if low else ""}" style="width:{w:.1f}%"></div>' if w > 0 else ""
    tick = (f'<div class="tick" style="left:{max(0.0, min(100.0, target)):.1f}%"></div>'
            if target is not None else "")
    return f'<div class="meter">{fill}{tick}</div>'


def kpi(label: str, value_html: str, sub_html: str = "", meter_html: str = "") -> str:
    """Плитка показателя. value_html и sub_html — уже готовый (экранированный) HTML."""
    return (f'<div class="kpi"><div class="lbl">{e(label)}</div><div class="val">{value_html}</div>'
            f'<div class="sub">{sub_html}</div>{meter_html}</div>')


def signatures(left_who: str, left_org: str, right_who: str, right_org: str,
               right_cap: str = "с отчётом ознакомлен: подпись, Ф. И. О., дата") -> str:
    def side(who: str, org: str, cap: str) -> str:
        return (f'<div><div class="who">{e(who)}</div>'
                + (f'<div class="org">{e(org)}</div>' if org else "")
                + f'<div class="line"></div><div class="cap">{e(cap)}</div></div>')
    return ('<div class="signs">' + side(left_who, left_org, "должность, подпись, Ф. И. О.")
            + side(right_who, right_org, right_cap) + "</div>")
