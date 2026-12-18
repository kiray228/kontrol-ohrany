"""Отчёты: клиенту по объекту, рейтинг охранников, утренняя сводка.

ВЛАДЕЛЕЦ: сессия «Отчёты». См. CONTRACT.md. Сигнатуры ниже — контракт для веб-панели и бота.
Реализация разнесена по модулям пакета: ``stats`` (расчёты), ``html_report`` (документ для
клиента), ``rating_report`` (печатный рейтинг), ``style`` (общее оформление печатных
документов: A4, колонтитулы, таблицы, печатная палитра), ``digest`` (сводка в Telegram),
``pdf`` (печать через Google Chrome).

Запуск из корня проекта::

    .\\.venv\\Scripts\\python.exe -m reports.build --object 1 --from 2026-11-17 --to 2026-12-17 --pdf out.pdf
    .\\.venv\\Scripts\\python.exe -m reports.build --object 1 --from 2026-11-17 --to 2026-12-17 --html out.html
    .\\.venv\\Scripts\\python.exe -m reports.build --rating --from 2026-11-17 --to 2026-12-17
    .\\.venv\\Scripts\\python.exe -m reports.build --rating --from 2026-11-17 --to 2026-12-17 --pdf rating.pdf
    .\\.venv\\Scripts\\python.exe -m reports.build --digest 2026-12-16
"""
from __future__ import annotations

from pathlib import Path


def object_stats(object_id: int, date_from: str, date_to: str) -> dict:
    """Статистика объекта за период (даты 'YYYY-MM-DD', включительно).

    Период — с 00:00 ``date_from`` до 24:00 ``date_to``. Если период ещё не закончился,
    считается только прошедшая часть (до текущего момента). Смены, начатые до периода или
    закончившиеся после него, обрезаются по границам периода.

    Формулы:

    * **Смены** (``shifts.count``) — смены объекта, пересекающиеся с периодом.
      ``guard_hours`` — сумма их часов внутри периода (чел.-ч).
    * **Часы под охраной** (``shifts.covered_hours``) — длина объединения интервалов смен
      (одновременные смены не суммируются). **Покрытие**
      ``coverage_pct = covered_hours / прошедшие часы периода × 100``.
    * **Обходы.** Каждая смена режется на окна длиной ``round_interval_min`` от момента
      заступления; учитываются только полные окна, начавшиеся внутри периода (неполный хвост
      смены не учитывается). Набор точек окна (даты создания точки в схеме нет, поэтому
      приближение): точка входит в окно, если она активна сейчас и её первая отметка за всю
      историю не позже конца окна, либо если её отметили в этом окне; если же на объекте ни разу
      не отмечали ни одной точки — все активные точки (обходов не было вовсе, а не «нечего
      контролировать»). Окно выполнено, если в нём отмечено разных точек не меньше
      ``ceil(0,8 × размер набора)`` (отметка привязана к смене по ``shift_id``, а при его
      отсутствии — по охраннику, объекту и времени). Пустой набор —
      окно не учитывается. ``rounds.pct = выполненные окна / все окна × 100``; окон нет —
      ``pct = None``. ``rounds.required_per_window`` — по текущему набору активных точек,
      ``rounds.never_scanned`` — активные точки без единой отметки за период.
    * **Подтверждены геолокацией** — ``scans.verified_pct = verified / checkable × 100``.
      Отметка подтверждена, если охранник был в радиусе CHECKPOINT_RADIUS_M от точки, а если у
      точки нет координат — в радиусе объекта. «Непроверяемая» отметка (охранник прислал
      координаты, ``lat IS NOT NULL``, но ``distance_m IS NULL``: нет координат ни у точки, ни у
      объекта) не входит в знаменатель и считается отдельно (``scans.no_coords``). Отметка без
      координат охранника (``lat IS NULL``) — неподтверждённая (``scans.no_location``).
    * **Проверки бодрствования** — по ``sent_at`` в периоде: ``ok``, ``missed`` (а также
      ``pending`` с истёкшим ``deadline_at`` — считается пропущенной), ``pending``,
      ``cancelled`` — без ответа, а срок ответа истекал после сдачи смены
      (``deadline_at > shifts.ended_at``): такие проверки нигде не учитываются.
      ``ok_pct = ok / (ok + missed) × 100``.
    * **Происшествия** — по ``created_at`` в периоде: всего, открытые (статус не ``closed``),
      ``by_kind``, ``by_status``, список ``items`` с русскими подписями.
    * **Далёкие заступления** — смены, начатые в периоде, у которых
      ``start_distance_m > objects.radius_m``; ``no_geo`` — заступления без координат.
    * **Индекс качества** (``quality``) — та же формула, что и оценка охранника
      (см. ``guard_rating``), по данным всего объекта. Если смен в периоде не было —
      ``score = None``, ``level = "нет данных"``, ``points = None``; если под охраной было
      меньше ``min_hours`` (8 ч) — ``score = None``, ``level = "мало данных"``,
      ``points = None``.
    * ``by_guard`` — те же показатели по каждому охраннику; ``by_checkpoint`` — отметки
      по точкам; ``daily`` — ряд по дням для графиков (окно относится к дню своего начала).

    Проценты — числа с одним знаком после запятой или ``None``, если считать не из чего.
    Если объекта нет — ``LookupError``; если дата неверна или начало позже конца — ``ValueError``.

    Ключи верхнего уровня: ``object``, ``period``, ``generated_at``, ``shifts``, ``rounds``,
    ``scans``, ``awake``, ``incidents``, ``far_starts``, ``quality``, ``by_guard``,
    ``by_checkpoint``, ``daily``.
    """
    from .stats import compute_object_stats
    return compute_object_stats(object_id, date_from, date_to)


def build_report_html(object_id: int, date_from: str, date_to: str) -> str:
    """Готовый к печати HTML-документ отчёта для клиента.

    Полный самодостаточный документ (без внешних ресурсов, графики — inline SVG),
    вёрстка под A4 (``@page``), нумерация страниц в нижнем колонтитуле.
    """
    from .html_report import render_report
    from .stats import compute_object_stats
    return render_report(compute_object_stats(object_id, date_from, date_to))


def guard_rating(date_from: str, date_to: str) -> list[dict]:
    """Рейтинг охранников за период, по убыванию score (0–100).

    В рейтинг попадают охранники, у которых есть смены, пересекающиеся с периодом
    (на любых объектах). Показатели считаются так же, как в ``object_stats``.

    Оценка — сумма баллов по четырём составляющим::

        score = 40 × (выполненные окна обходов / все окна)
              + 25 × max(0, 1 − 2 × пропущенные проверки бодрствования / смены)
              + 20 × (1 − заступления дальше радиуса объекта / заступления в периоде)
              + 15 × max(0, 2 × доля подтверждённых − 1)

    где доля подтверждённых = подтверждённые геолокацией отметки / проверяемые отметки:
    100% — 15 баллов, 75% — 7,5, 50% и ниже — 0 (с половиной отметок не у точки оценка
    не выше 85, то есть не «отлично»).

    Проверки бодрствования считаются по пропускам на смену: 0 пропусков — 25 баллов,
    один пропуск на две смены и чаще — 0. (Доля ответов не годится: у ночного охранника
    сотни проверок, и десяток пропусков почти не менял бы оценку, а у дневного единственный
    пропуск 0 из 1 отнимал бы всё.) Просроченная проверка в статусе pending — пропуск.

    Если по составляющей нет данных (не было окон, заступлений или отметок), она
    засчитывается полностью — отсутствие данных не штрафуется. Поэтому оценка ставится
    только при достаточном объёме: не меньше 8 часов на сменах за период (сумма по сменам,
    в пределах периода). Меньше — ``score = None``, ``level = "мало данных"``,
    ``points = None``; такие охранники идут в конце списка. Порог в часах, а не в сменах:
    три смены по пять минут — тоже не данные. Количество смен и часов в оценку не входит,
    но используется при равенстве баллов (больше смен — выше).
    Словесная оценка ``level``: ≥90 — «отлично», ≥75 — «хорошо», ≥60 — «удовлетворительно»,
    ниже — «неудовлетворительно», без оценки — «мало данных».

    Ключи элемента (сверху — то, что удобно показывать колонками):
    ``guard_id``, ``full_name``, ``score``, ``shifts``, ``hours``, ``rounds_pct``,
    ``awake_missed``, ``far_starts``, ``scans_unverified``, ``verified_pct``, ``level``
    (словесная оценка); вложенные: ``points`` (баллы по составляющим rounds/awake/starts/geo),
    ``objects`` (названия объектов), ``details`` (``windows_total``, ``windows_done``,
    ``awake_total``, ``awake_ok``, ``awake_ok_pct``, ``awake_missed_per_shift``, ``starts``,
    ``starts_no_geo``, ``scans``, ``scans_checkable``, ``scans_no_coords``, ``scans_verified``,
    ``incidents``). ``scans_unverified`` и ``verified_pct`` считаются только по проверяемым
    отметкам (см. ``object_stats``). Место в рейтинге —
    позиция в списке.
    """
    from .stats import compute_guard_rating
    return compute_guard_rating(date_from, date_to)


def build_rating_html(date_from: str, date_to: str) -> str:
    """Готовый к печати HTML-документ рейтинга охранников за период (A4, как отчёт клиенту).

    Данные — ``guard_rating(date_from, date_to)``: сводка (средняя оценка, распределение по
    уровням), таблица с составляющими оценки по каждому охраннику и методика. Для PDF —
    ``render_pdf(build_rating_html(...), path)``.
    """
    from .rating_report import render_rating
    from .stats import compute_guard_rating
    return render_rating(compute_guard_rating(date_from, date_to), date_from, date_to)


def daily_digest_text(day: str) -> str:
    """Короткая сводка за сутки для чата диспетчеров (Telegram HTML).

    Разделы: главное (до 5 проблем по важности: открытые SOS, пропущенные проверки,
    объекты с обходами ниже 80%, незакрытые происшествия, далёкие заступления, мало
    геоподтверждённых отметок, объекты без смен), смены, SOS и происшествия, проверки
    бодрствования, просроченные обходы, далёкие заступления. Только теги ``<b>`` и ``<i>``,
    пользовательский текст экранирован, длина не больше 4096 символов.
    """
    from .digest import build_digest
    return build_digest(day)


def render_pdf(html: str, out_path: Path) -> Path:
    """HTML -> PDF через Google Chrome в headless-режиме (CHROME_PATH).

    HTML пишется во временную папку, Chrome запускается с отдельным временным профилем
    (``--headless=new --disable-gpu --no-pdf-header-footer --print-to-pdf=...``), таймаут
    90 с. Возвращает абсолютный путь к PDF. Ошибки: ``reports.pdf.ChromeNotFoundError``
    (Chrome не найден), ``reports.pdf.PdfRenderError`` (остальное; оба — ``RuntimeError``).
    Microsoft Edge не используется никогда.
    """
    from .pdf import html_to_pdf
    return html_to_pdf(html, out_path)


# ====================================================================== CLI

def _print(text: str, out: str | None) -> None:
    import sys
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
        print(f"Сохранено: {Path(out).resolve()}")
        return
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    print(text)


def _rating_table(items: list[dict]) -> str:
    """Рейтинг текстовой таблицей для консоли и файла (моноширинный шрифт)."""
    from .common import clip_text, fmt_pct, num

    def score(x) -> str:
        return "—" if x["score"] is None else num(x["score"], 1)

    cols = [("№", 3, ">"), ("Охранник", 30, "<"), ("Балл", 5, ">"), ("Оценка", 19, "<"),
            ("Смен", 4, ">"), ("Часов", 5, ">"), ("Обходы", 6, ">"), ("Пропуски", 8, ">"),
            ("Далеко", 6, ">"), ("Геолок.", 7, ">")]

    def line(values) -> str:
        return "  ".join(f"{str(v):{a}{w}}" for v, (_, w, a) in zip(values, cols)).rstrip()

    head = line([c[0] for c in cols])
    out = [head, "─" * len(head)]
    for rank, x in enumerate(items, 1):
        out.append(line([
            rank, clip_text(x["full_name"], 30), score(x), x["level"], x["shifts"],
            num(round(x["hours"])), fmt_pct(x["rounds_pct"]), x["awake_missed"], x["far_starts"],
            fmt_pct(x["verified_pct"]),
        ]))
    if not items:
        out.append("За период нет охранников со сменами.")
    else:
        out.append("─" * len(head))
        out.append("Пропуски — пропущенные проверки бодрствования; Далеко — заступления дальше "
                   "радиуса объекта; Геолок. — доля отметок, подтверждённых геолокацией.")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json
    from datetime import date, timedelta

    ap = argparse.ArgumentParser(
        prog="python -m reports.build",
        description="Отчёты «Контроль охраны»: отчёт по объекту (HTML/PDF), рейтинг, сводка за сутки.")
    ap.add_argument("--object", type=int, metavar="ID", help="id объекта для отчёта клиенту")
    ap.add_argument("--from", dest="date_from", metavar="ГГГГ-ММ-ДД", help="начало периода (по умолчанию 30 дней назад)")
    ap.add_argument("--to", dest="date_to", metavar="ГГГГ-ММ-ДД", help="конец периода включительно (по умолчанию сегодня)")
    ap.add_argument("--pdf", metavar="ФАЙЛ", help="сохранить в PDF отчёт по объекту (с --object) или рейтинг (с --rating)")
    ap.add_argument("--html", metavar="ФАЙЛ", help="сохранить в HTML отчёт по объекту (с --object) или рейтинг (с --rating)")
    ap.add_argument("--stats", action="store_true", help="вывести object_stats в JSON")
    ap.add_argument("--rating", action="store_true", help="рейтинг охранников за период")
    ap.add_argument("--json", action="store_true", help="для --rating: вывести JSON вместо таблицы")
    ap.add_argument("--digest", metavar="ГГГГ-ММ-ДД", help="сводка за сутки (Telegram HTML)")
    ap.add_argument("--out", metavar="ФАЙЛ", help="записать текстовый вывод (рейтинг/сводка/JSON) в файл UTF-8")
    args = ap.parse_args(argv)

    from shared.db import init_db
    init_db()

    to = args.date_to or date.today().isoformat()
    frm = args.date_from or (date.fromisoformat(to[:10]) - timedelta(days=29)).isoformat()  # 30 дней включительно, как в панели
    did = False
    try:
        if args.object is not None:
            if not (args.pdf or args.html or args.stats):
                ap.error("для --object укажите --pdf ФАЙЛ, --html ФАЙЛ или --stats")
            if args.stats:
                _print(json.dumps(object_stats(args.object, frm, to), ensure_ascii=False, indent=2), args.out)
            if args.pdf or args.html:
                html = build_report_html(args.object, frm, to)
                if args.html:
                    Path(args.html).parent.mkdir(parents=True, exist_ok=True)
                    Path(args.html).write_text(html, encoding="utf-8")
                    print(f"HTML: {Path(args.html).resolve()}")
                if args.pdf:
                    print(f"PDF: {render_pdf(html, Path(args.pdf))}")
            did = True
        if args.rating:
            if args.object is None and (args.pdf or args.html):
                html = build_rating_html(frm, to)
                if args.html:
                    Path(args.html).parent.mkdir(parents=True, exist_ok=True)
                    Path(args.html).write_text(html, encoding="utf-8")
                    print(f"HTML: {Path(args.html).resolve()}")
                if args.pdf:
                    print(f"PDF: {render_pdf(html, Path(args.pdf))}")
            else:
                items = guard_rating(frm, to)
                text = json.dumps(items, ensure_ascii=False, indent=2) if args.json else (
                    f"Рейтинг охранников за {frm} — {to}\n\n" + _rating_table(items))
                _print(text, args.out)
            did = True
        if args.digest:
            _print(daily_digest_text(args.digest), args.out)
            did = True
    except (LookupError, ValueError, RuntimeError, OSError) as exc:
        print(f"Ошибка: {exc}")
        return 1
    if not did:
        ap.print_help()
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
