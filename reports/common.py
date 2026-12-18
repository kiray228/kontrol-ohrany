"""Общие помощники модуля отчётов: период, интервалы времени, подписи и форматирование."""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

# ---------- подписи ----------

KIND_LABELS: dict[str, str] = {
    "sos": "SOS (тревожная кнопка)",
    "intruder": "Посторонние на объекте",
    "theft": "Кража",
    "damage": "Повреждение имущества",
    "fire": "Пожар или задымление",
    "conflict": "Конфликт",
    "tech": "Техническая неисправность",
    "other": "Прочее",
}
# Короткие подписи для Telegram и узких мест
KIND_SHORT: dict[str, str] = {
    "sos": "SOS",
    "intruder": "посторонние",
    "theft": "кража",
    "damage": "повреждение",
    "fire": "пожар",
    "conflict": "конфликт",
    "tech": "техника",
    "other": "прочее",
}
STATUS_LABELS: dict[str, str] = {"new": "Новое", "in_work": "В работе", "closed": "Закрыто"}

WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS_NOM = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
              "сентябрь", "октябрь", "ноябрь", "декабрь"]


def kind_label(kind: str | None) -> str:
    """Подпись типа происшествия; неизвестный код — как есть, но не длиннее 40 символов."""
    return KIND_LABELS.get(kind or "", (clip_text(kind, 40) or "—").capitalize())


def kind_short(kind: str | None) -> str:
    return KIND_SHORT.get(kind or "", clip_text(kind, 30) or "—")


def status_label(status: str | None) -> str:
    return STATUS_LABELS.get(status or "", status or "—")


# ---------- время ----------

def now_dt() -> datetime:
    """Текущее время. Вынесено в функцию, чтобы тесты могли его подменить."""
    return datetime.now().replace(microsecond=0)


def to_date(value: str | date) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"Дата должна быть в формате ГГГГ-ММ-ДД, получено: {value!r}") from None


def sql_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class Period:
    """Период отчёта: [start, end), где end — полночь после date_to.

    effective_end — до какого момента данные уже могли появиться: min(end, now).
    Будущая часть периода (если date_to — сегодня или позже) в расчётах не участвует.
    """

    date_from: date
    date_to: date
    now: datetime

    @property
    def start(self) -> datetime:
        return datetime.combine(self.date_from, datetime.min.time())

    @property
    def end(self) -> datetime:
        return datetime.combine(self.date_to + timedelta(days=1), datetime.min.time())

    @property
    def effective_end(self) -> datetime:
        return max(self.start, min(self.end, self.now))

    @property
    def is_complete(self) -> bool:
        return self.now >= self.end

    @property
    def days(self) -> list[date]:
        n = (self.date_to - self.date_from).days + 1
        return [self.date_from + timedelta(days=i) for i in range(n)]

    @property
    def hours(self) -> float:
        return (self.end - self.start).total_seconds() / 3600

    @property
    def elapsed_hours(self) -> float:
        return (self.effective_end - self.start).total_seconds() / 3600

    @property
    def start_s(self) -> str:
        return sql_dt(self.start)

    @property
    def end_s(self) -> str:
        return sql_dt(self.end)


# Допустимые даты и длина периода. Вне диапазона — ValueError с понятным текстом, а не
# OverflowError (9999-12-31 + 1 день) и не отчёт на сотню лет, который строится минутами.
MIN_YEAR, MAX_YEAR = 1970, 2999
MAX_PERIOD_DAYS = 36890  # 101 год: весь диапазон, который допускает веб-панель (2000–2100)


def make_period(date_from: str | date, date_to: str | date, now: datetime | None = None) -> Period:
    d1, d2 = to_date(date_from), to_date(date_to)
    for d in (d1, d2):
        if not MIN_YEAR <= d.year <= MAX_YEAR:
            raise ValueError(f"Дата {d:%d.%m.%Y} вне допустимого диапазона "
                             f"({MIN_YEAR}–{MAX_YEAR} годы)")
    if d1 > d2:
        raise ValueError(f"Начало периода ({d1:%d.%m.%Y}) позже конца ({d2:%d.%m.%Y})")
    if (d2 - d1).days + 1 > MAX_PERIOD_DAYS:
        raise ValueError(f"Период слишком длинный: {(d2 - d1).days + 1} дней, "
                         f"можно не больше {MAX_PERIOD_DAYS}")
    return Period(d1, d2, now or now_dt())


# ---------- интервалы ----------

Interval = tuple[datetime, datetime]


def clip(a: datetime, b: datetime, lo: datetime, hi: datetime) -> Interval | None:
    s, e = max(a, lo), min(b, hi)
    return (s, e) if e > s else None


def merge_intervals(intervals: list[Interval]) -> list[Interval]:
    """Объединение интервалов: непересекающиеся отрезки по возрастанию."""
    out: list[list[datetime]] = []
    for s, e in sorted(intervals):
        if out and s <= out[-1][1]:
            if e > out[-1][1]:
                out[-1][1] = e
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def union_seconds(intervals: list[Interval]) -> float:
    """Длина объединения интервалов в секундах (пересечения не считаются дважды)."""
    return sum((e - s).total_seconds() for s, e in merge_intervals(intervals))


def seconds_by_day(intervals: list[Interval]) -> dict[date, float]:
    """Сколько секунд объединения интервалов приходится на каждые сутки (00:00–24:00).

    Ночная смена 22:00–06:00 даёт 2 ч первым суткам и 6 ч вторым.
    """
    out: dict[date, float] = {}
    for s, e in merge_intervals(intervals):
        cur = s
        while cur < e:
            nxt = min(e, datetime.combine(cur.date() + timedelta(days=1), datetime.min.time()))
            out[cur.date()] = out.get(cur.date(), 0.0) + (nxt - cur).total_seconds()
            cur = nxt
    return out


# ---------- числа ----------

def pct(part: float, whole: float) -> float | None:
    """Доля в процентах с одним знаком после запятой; None, если делить не на что.

    Неполная доля не округляется до 100% (2499 из 2500 — 99,9%, а не 100%), ненулевая —
    до 0% (1 из 5000 — 0,1%): в отчёте клиенту «100%» должно значить «все».
    """
    if not whole:
        return None
    value = round(100.0 * part / whole, 1)
    if value >= 100.0 and part < whole:
        return 99.9
    if value <= 0.0 and part > 0:
        return 0.1
    return value


def ceil_share(n: int, num: int = 4, den: int = 5) -> int:
    """ceil(n * num / den) в целых числах (по умолчанию 80%)."""
    return (n * num + den - 1) // den


def plural(n: int | float, one: str, few: str, many: str) -> str:
    """Русское склонение: plural(3, 'смена', 'смены', 'смен') -> 'смены'."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def num(n: int | float, decimals: int = 0) -> str:
    """1234.5 -> '1 234,5' (узкий неразрывный пробел между разрядами)."""
    if n is None:
        return "—"
    s = f"{n:,.{decimals}f}".replace(",", " ").replace(".", ",")
    return s


def fmt_pct(value: float | None, dash: str = "—") -> str:
    """94.4 -> '94%'. Не округляет до 100%, если на деле меньше (99.6 -> '99,6%',
    99.97 -> '99,9%'), и до 0%, если больше нуля (0.02 -> '0,1%')."""
    if value is None:
        return dash
    if 99.5 <= value < 100:
        return f"{math.floor(value * 10) / 10:.1f}".replace(".", ",") + "%"
    if 0 < value < 0.5:
        return f"{max(0.1, math.ceil(value * 10) / 10):.1f}".replace(".", ",") + "%"
    return f"{value:.0f}%"


def fmt_hours(h: float) -> str:
    if h >= 100 or abs(h - round(h)) < 0.05:
        return f"{num(round(h))} ч"
    return f"{num(h, 1)} ч"


def fmt_date(d: date | datetime | str | None) -> str:
    if d is None:
        return "—"
    if isinstance(d, str):
        d = datetime.strptime(d[:10], "%Y-%m-%d")
    return d.strftime("%d.%m.%Y")


def fmt_dt(dt: datetime | str | None) -> str:
    if dt is None:
        return "—"
    if isinstance(dt, str):
        dt = datetime.strptime(dt[:19], "%Y-%m-%d %H:%M:%S")
    return dt.strftime("%d.%m.%Y %H:%M")


def fmt_distance(m: float | None) -> str:
    if m is None:
        return "—"
    if m >= 1000:
        return f"{num(m / 1000, 1)} км"
    return f"{num(round(m))} м"


def short_name(full_name: str | None) -> str:
    """'Иванов Иван Петрович' -> 'Иванов И. П.'"""
    parts = (full_name or "").split()
    if len(parts) <= 1:
        return one_line(full_name) or "—"
    return parts[0] + " " + " ".join(p[0] + "." for p in parts[1:3])


def one_line(text: str | None) -> str:
    """Переводы строк, табуляции и повторные пробелы -> один пробел."""
    return " ".join(str(text or "").split())


def clip_text(text: str | None, limit: int) -> str:
    """Одна строка не длиннее limit символов; обрезанное заканчивается многоточием."""
    text = one_line(text)
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def offset_label(off: timedelta | None) -> str:
    """Смещение от UTC подписью: +5 ч -> 'UTC+5', +5:30 -> 'UTC+5:30', −3 ч -> 'UTC−3'."""
    if off is None:
        return ""
    minutes = int(off.total_seconds() // 60)
    sign = "+" if minutes >= 0 else "−"
    h, m = divmod(abs(minutes), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


def utc_offset_label(dt: datetime | None = None) -> str:
    """Смещение местного времени от UTC сейчас (или в момент dt): 'UTC+5'.

    Время в базе хранится местное (сервера), поэтому и в отчётах оно местное; подпись
    нужна, чтобы клиент в другом городе не гадал, в каком поясе указаны часы.
    """
    return offset_label((dt or datetime.now()).astimezone().utcoffset())


def time_note(tz_env: str, tz_honored: bool, offset: str) -> str:
    """'время местное (Asia/Almaty, UTC+5)'.

    Название пояса из TZ пишется, только если TZ действительно применяется (tz_honored:
    Linux, macOS). На Windows библиотека C не понимает имена вида Asia/Almaty, поэтому там —
    только смещение, которое реально получилось: подпись не должна обещать то, чего нет.
    """
    tz_env = (tz_env or "").strip()
    name = tz_env if "/" in tz_env and tz_honored else ""
    inner = ", ".join(x for x in (name, offset) if x)
    return "время местное" + (f" ({inner})" if inner else "")


def local_time_note(dt: datetime | None = None) -> str:
    """Подпись о часовом поясе для документов (см. time_note)."""
    return time_note(os.environ.get("TZ", ""), hasattr(time, "tzset"), utc_offset_label(dt))


def quoted(name: str | None) -> str:
    """Название в кавычках-«ёлочках», если своих кавычек в нём нет."""
    name = one_line(name) or "—"
    if any(ch in name for ch in "«»\"“”„"):
        return name
    return f"«{name}»"
