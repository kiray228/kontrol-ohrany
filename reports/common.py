"""Общие помощники модуля отчётов: период, интервалы времени, подписи и форматирование."""
from __future__ import annotations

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
    return KIND_LABELS.get(kind or "", (kind or "—").capitalize())


def kind_short(kind: str | None) -> str:
    return KIND_SHORT.get(kind or "", kind or "—")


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


def make_period(date_from: str | date, date_to: str | date, now: datetime | None = None) -> Period:
    d1, d2 = to_date(date_from), to_date(date_to)
    if d1 > d2:
        raise ValueError(f"Начало периода ({d1:%d.%m.%Y}) позже конца ({d2:%d.%m.%Y})")
    return Period(d1, d2, now or now_dt())


# ---------- интервалы ----------

Interval = tuple[datetime, datetime]


def clip(a: datetime, b: datetime, lo: datetime, hi: datetime) -> Interval | None:
    s, e = max(a, lo), min(b, hi)
    return (s, e) if e > s else None


def union_seconds(intervals: list[Interval]) -> float:
    """Длина объединения интервалов в секундах (пересечения не считаются дважды)."""
    total = 0.0
    cur_s = cur_e = None
    for s, e in sorted(intervals):
        if cur_e is None or s > cur_e:
            if cur_e is not None:
                total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
        elif e > cur_e:
            cur_e = e
    if cur_e is not None:
        total += (cur_e - cur_s).total_seconds()
    return total


# ---------- числа ----------

def pct(part: float, whole: float) -> float | None:
    """Доля в процентах с одним знаком после запятой; None, если делить не на что."""
    if not whole:
        return None
    return round(100.0 * part / whole, 1)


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
    """94.4 -> '94%'. Не округляет до 100%, если на деле меньше (99.6 -> '99,6%')."""
    if value is None:
        return dash
    if 99.5 <= value < 100 or 0 < value < 0.5:
        return f"{value:.1f}".replace(".", ",") + "%"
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
        return full_name or "—"
    return parts[0] + " " + " ".join(p[0] + "." for p in parts[1:3])


def quoted(name: str | None) -> str:
    """Название в кавычках-«ёлочках», если своих кавычек в нём нет."""
    name = (name or "—").strip()
    if any(ch in name for ch in "«»\"“”„"):
        return name
    return f"«{name}»"
