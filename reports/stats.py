"""Расчёт показателей: статистика объекта, рейтинг охранников, данные для сводки.

Всё строится из одного «сбора» данных за период (функция ``collect``): смены, окна обходов,
отметки точек, проверки бодрствования, происшествия. Формулы описаны в docstring
``object_stats`` и ``guard_rating``.
"""
from __future__ import annotations

import bisect
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from shared.db import parse, row, rows

from .common import (
    Interval, Period, ceil_share, clip, kind_label, make_period, pct, seconds_by_day, sql_dt,
    status_label, union_seconds,
)

# Окно обхода выполнено, если в нём отмечено не меньше 4/5 (80%) активных точек объекта.
ROUND_SHARE_NUM, ROUND_SHARE_DEN = 4, 5
# Норматив выполнения обходов для выводов и графика, %.
ROUNDS_TARGET_PCT = 90.0
# Веса составляющих оценки (сумма 100).
WEIGHTS = {"rounds": 40, "awake": 25, "starts": 20, "geo": 15}
# Проверки бодрствования: при стольких пропусках на смену (и больше) — 0 баллов.
AWAKE_ZERO_MISSES_PER_SHIFT = 0.5
# Геолокация: при доле подтверждённых отметок не больше этой — 0 баллов.
GEO_ZERO_VERIFIED_SHARE = 0.5
# Если на смене (у объекта — под охраной) за период меньше стольких часов, оценку не ставим.
MIN_RATED_HOURS = 8.0
LEVEL_NO_DATA = "нет данных"      # смен не было
LEVEL_FEW_DATA = "мало данных"    # смены были, но меньше MIN_RATED_HOURS часов
WEIGHT_LABELS = {
    "rounds": "Выполнение обходов",
    "awake": "Проверки бодрствования",
    "starts": "Заступления на объекте",
    "geo": "Подтверждение геолокацией",
}
KIND_ORDER = ["sos", "intruder", "theft", "damage", "fire", "conflict", "tech", "other"]
STATUS_ORDER = ["new", "in_work", "closed"]


# ---------------------------------------------------------------- сбор данных

@dataclass
class ShiftInfo:
    id: int
    guard_id: int
    guard_name: str
    object_id: int
    object_name: str
    started: datetime
    ended: datetime | None
    end_eff: datetime            # ended_at, а для открытой смены — текущее время
    start_distance_m: float | None
    radius_m: int
    interval_min: int
    clipped: Interval | None     # часть смены внутри [начало периода, effective_end)

    @property
    def is_far(self) -> bool:
        return self.start_distance_m is not None and self.start_distance_m > self.radius_m

    @property
    def hours(self) -> float:
        if not self.clipped:
            return 0.0
        return (self.clipped[1] - self.clipped[0]).total_seconds() / 3600


@dataclass
class Window:
    """Окно обхода: отрезок смены длиной round_interval_min."""
    start: datetime
    end: datetime
    shift_id: int
    guard_id: int
    object_id: int
    scanned: int      # сколько разных точек объекта отмечено в окне
    required: int     # сколько нужно: 80% точек окна, с округлением вверх
    pool: int = 0     # сколько точек входило в окно (см. collect)

    @property
    def done(self) -> bool:
        return self.scanned >= self.required


@dataclass
class Collected:
    period: Period
    objects: dict[int, dict]
    active_cps: dict[int, set[int]]
    shifts: list[ShiftInfo] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)
    scans: list[dict] = field(default_factory=list)      # отметки внутри периода
    awake: list[dict] = field(default_factory=list)      # проверки, отправленные в периоде
    incidents: list[dict] = field(default_factory=list)  # происшествия, созданные в периоде

    def starts(self) -> list[ShiftInfo]:
        """Смены, начатые внутри периода (по ним считаются заступления)."""
        p = self.period
        return [s for s in self.shifts if p.start <= s.started < p.end]


def _load_objects(object_id: int | None) -> dict[int, dict]:
    sql = "SELECT * FROM objects"
    params: tuple = ()
    if object_id is not None:
        sql += " WHERE id = ?"
        params = (object_id,)
    return {o["id"]: o for o in rows(sql, params)}


def _load_active_cps(object_id: int | None) -> dict[int, set[int]]:
    sql = "SELECT id, object_id FROM checkpoints WHERE active = 1"
    params: tuple = ()
    if object_id is not None:
        sql += " AND object_id = ?"
        params = (object_id,)
    result: dict[int, set[int]] = defaultdict(set)
    for r in rows(sql, params):
        result[r["object_id"]].add(r["id"])
    return result


def _load_first_scans(object_id: int | None) -> tuple[dict[int, datetime], set[int]]:
    """Первая отметка каждой точки за всю историю (приближение даты появления точки)
    и объекты, на которых хоть раз отмечали хоть одну точку (в том числе отключённую)."""
    sql = """
        SELECT cs.checkpoint_id, c.object_id, MIN(cs.scanned_at) AS first_at
          FROM checkpoint_scans cs
          JOIN checkpoints c ON c.id = cs.checkpoint_id
    """
    params: tuple = ()
    if object_id is not None:
        sql += " WHERE c.object_id = ?"
        params = (object_id,)
    sql += " GROUP BY cs.checkpoint_id"
    first: dict[int, datetime] = {}
    with_history: set[int] = set()
    for r in rows(sql, params):
        first[r["checkpoint_id"]] = parse(r["first_at"])
        with_history.add(r["object_id"])
    return first, with_history


def _load_shifts(period: Period, object_id: int | None) -> list[ShiftInfo]:
    sql = """
        SELECT s.id, s.guard_id, s.object_id, s.started_at, s.ended_at, s.start_distance_m,
               g.full_name AS guard_name, o.name AS object_name, o.radius_m, o.round_interval_min
          FROM shifts s
          JOIN guards g ON g.id = s.guard_id
          JOIN objects o ON o.id = s.object_id
         WHERE s.started_at < ? AND (s.ended_at IS NULL OR s.ended_at > ?)
    """
    params: list = [period.end_s, period.start_s]
    if object_id is not None:
        sql += " AND s.object_id = ?"
        params.append(object_id)
    sql += " ORDER BY s.started_at, s.id"
    result = []
    for r in rows(sql, tuple(params)):
        started = parse(r["started_at"])
        if started is None or started > period.now:
            continue  # смена «из будущего» — ошибка данных, пропускаем
        ended = parse(r["ended_at"])
        end_eff = ended if ended is not None else max(started, period.now)
        if end_eff < started:
            end_eff = started
        result.append(ShiftInfo(
            id=r["id"], guard_id=r["guard_id"], guard_name=r["guard_name"],
            object_id=r["object_id"], object_name=r["object_name"],
            started=started, ended=ended, end_eff=end_eff,
            start_distance_m=r["start_distance_m"], radius_m=r["radius_m"] or 0,
            interval_min=max(1, int(r["round_interval_min"] or 120)),
            clipped=clip(started, end_eff, period.start, period.effective_end),
        ))
    return result


def _load_scans(period: Period, hi: datetime, object_id: int | None) -> list[dict]:
    sql = """
        SELECT cs.id, cs.shift_id, cs.guard_id, cs.checkpoint_id, cs.scanned_at, cs.verified,
               cs.lat, cs.distance_m, c.object_id, c.name AS checkpoint_name
          FROM checkpoint_scans cs
          JOIN checkpoints c ON c.id = cs.checkpoint_id
         WHERE cs.scanned_at >= ? AND cs.scanned_at < ?
    """
    params: list = [period.start_s, sql_dt(hi)]
    if object_id is not None:
        sql += " AND c.object_id = ?"
        params.append(object_id)
    sql += " ORDER BY cs.scanned_at, cs.id"
    out = []
    for r in rows(sql, tuple(params)):
        r["dt"] = parse(r["scanned_at"])
        # Охранник прислал координаты, но сравнить их не с чем (нет координат ни у точки,
        # ни у объекта): отметку проверить нельзя, в долю подтверждённых она не входит.
        r["no_coords"] = r["lat"] is not None and r["distance_m"] is None and not r["verified"]
        r["checkable"] = not r["no_coords"]
        r["no_location"] = r["lat"] is None   # координаты не прислал — не подтверждена
        out.append(r)
    return out


def _load_awake(period: Period, object_id: int | None) -> list[dict]:
    sql = """
        SELECT a.id, a.shift_id, a.guard_id, a.sent_at, a.deadline_at, a.answered_at, a.status,
               s.object_id, s.ended_at AS shift_ended_at, g.full_name AS guard_name
          FROM awake_checks a
          JOIN shifts s ON s.id = a.shift_id
          JOIN guards g ON g.id = a.guard_id
         WHERE a.sent_at >= ? AND a.sent_at < ?
    """
    params: list = [period.start_s, period.end_s]
    if object_id is not None:
        sql += " AND s.object_id = ?"
        params.append(object_id)
    out = []
    for r in rows(sql, tuple(params)):
        r["dt"] = parse(r["sent_at"])
        status = r["status"]
        deadline = parse(r["deadline_at"])
        shift_end = parse(r["shift_ended_at"])
        if (status in ("pending", "missed") and r["answered_at"] is None
                and shift_end is not None and deadline is not None and deadline > shift_end):
            # Срок ответа истекал уже после сдачи смены — проверка не должна была уходить.
            status = "cancelled"
        elif status == "pending":
            # Просроченная проверка без ответа считается пропущенной, даже если фоновая
            # задача ещё не успела поменять статус.
            if deadline is not None and deadline < period.now:
                status = "missed"
        r["eff_status"] = status
        out.append(r)
    return out


def _load_incidents(period: Period, object_id: int | None) -> list[dict]:
    sql = """
        SELECT i.id, i.shift_id, i.guard_id, i.created_at, i.kind, i.text, i.media_type,
               i.status, i.resolved_at, i.resolution,
               COALESCE(i.object_id, s.object_id) AS object_id,
               g.full_name AS guard_name, o.name AS object_name
          FROM incidents i
          LEFT JOIN shifts s ON s.id = i.shift_id
          LEFT JOIN guards g ON g.id = i.guard_id
          LEFT JOIN objects o ON o.id = COALESCE(i.object_id, s.object_id)
         WHERE i.created_at >= ? AND i.created_at < ?
    """
    params: list = [period.start_s, period.end_s]
    if object_id is not None:
        sql += " AND COALESCE(i.object_id, s.object_id) = ?"
        params.append(object_id)
    sql += " ORDER BY i.created_at, i.id"
    out = []
    for r in rows(sql, tuple(params)):
        r["dt"] = parse(r["created_at"])
        r["kind_label"] = kind_label(r["kind"])
        r["status_label"] = status_label(r["status"])
        out.append(r)
    return out


def _window_bounds(sh: ShiftInfo, period: Period) -> list[tuple[datetime, datetime]]:
    """Полные окна смены, начинающиеся внутри периода.

    Смена режется на окна длиной round_interval_min от момента заступления. Неполное
    последнее окно (хвост смены короче интервала) не учитывается: охранник мог сдать смену
    до наступления срока следующего обхода.
    """
    step = sh.interval_min * 60
    total = int((min(sh.end_eff, period.now) - sh.started).total_seconds())
    n_full = total // step
    k_from = max(0, -(-int((period.start - sh.started).total_seconds()) // step))
    k_to = min(n_full, -(-int((period.end - sh.started).total_seconds()) // step))
    delta = timedelta(seconds=step)
    return [(sh.started + k * delta, sh.started + (k + 1) * delta) for k in range(k_from, k_to)]


def collect(period: Period, object_id: int | None = None) -> Collected:
    """Загружает и связывает все данные периода (по одному объекту или по всем)."""
    objects = _load_objects(object_id)
    active = _load_active_cps(object_id)
    data = Collected(period=period, objects=objects, active_cps=active)
    data.shifts = _load_shifts(period, object_id)

    max_interval = max([s.interval_min for s in data.shifts], default=0)
    hi = max(period.end + timedelta(minutes=max_interval), period.end)
    all_scans = _load_scans(period, hi, object_id)
    data.scans = [s for s in all_scans if s["dt"] < period.end]

    # Привязка отметок к сменам: по shift_id, а если он пуст — по охраннику, объекту и времени.
    by_shift: dict[int, list[tuple[datetime, int, int]]] = defaultdict(list)
    shifts_by_id = {s.id: s for s in data.shifts}
    shifts_by_guard: dict[int, list[ShiftInfo]] = defaultdict(list)
    for s in data.shifts:
        shifts_by_guard[s.guard_id].append(s)
    for sc in all_scans:
        sid = sc["shift_id"]
        if sid is None or sid not in shifts_by_id:
            sid = None
            for s in shifts_by_guard.get(sc["guard_id"], []):
                if s.object_id == sc["object_id"] and s.started <= sc["dt"] <= s.end_eff:
                    sid = s.id
                    break
        if sid is not None:
            by_shift[sid].append((sc["dt"], sc["checkpoint_id"], sc["object_id"]))

    # Набор точек окна. Даты создания точки в схеме нет, поэтому приближение: точка входит
    # в окно, если она активна сейчас и впервые отмечена (за всю историю) не позже конца
    # окна, либо если её отметили в этом окне. Так добавленная сегодня точка не портит
    # отчёты за прошлые периоды.
    #
    # Исключение — объект, где ни одну точку (даже отключённую) ни разу не отмечали: истории
    # нет, и без исключения такие окна пропускались бы, а «Обходы» получали бы полный балл за
    # то, что обходов не было вовсе. Фоновый контроль (bot/watch) на таком объекте считает обход
    # обязательным и шлёт тревоги, поэтому и здесь в окно входят все активные точки.
    first, with_history = _load_first_scans(object_id)
    history: dict[int, list[tuple[datetime, int]]] = {}
    for oid, cps in active.items():
        if oid in with_history:
            history[oid] = sorted((first[cp], cp) for cp in cps if first.get(cp) is not None)
        else:
            history[oid] = [(datetime.min, cp) for cp in sorted(cps)]
    for sh in data.shifts:
        hist = history.get(sh.object_id, [])
        scans = sorted(by_shift.get(sh.id, []))
        times = [t for t, _, _ in scans]
        for ws, we in _window_bounds(sh, period):
            i = bisect.bisect_left(times, ws)
            j = bisect.bisect_left(times, we)
            got = {cp for _, cp, oid in scans[i:j] if oid == sh.object_id}
            pool = {cp for f, cp in hist if f <= we} | got
            if not pool:
                continue  # контролировать нечего: точек нет или их ещё ни разу не отмечали
            required = ceil_share(len(pool), ROUND_SHARE_NUM, ROUND_SHARE_DEN)
            data.windows.append(Window(ws, we, sh.id, sh.guard_id, sh.object_id, len(got),
                                       required, len(pool)))

    data.awake = _load_awake(period, object_id)
    data.incidents = _load_incidents(period, object_id)
    return data


# ---------------------------------------------------------------- оценка

def quality_score(*, windows_done: int, windows_total: int, shifts: int, awake_missed: int,
                  starts: int, far_starts: int, scans: int, scans_verified: int) -> tuple[float, dict]:
    """Оценка 0–100 и баллы по составляющим (см. guard_rating).

    Проверки бодрствования оцениваются по числу пропусков на смену, а не по доле ответов:
    иначе один пропуск у охранника с единственной проверкой отнимал бы все баллы, а десяток
    пропусков у ночного охранника с сотнями проверок почти не влиял бы на оценку.

    Геолокация: 15 × max(0, 2 × доля подтверждённых − 1). 100% — 15 баллов, 75% — 7,5,
    50% и ниже — 0: половина отметок не у точки — это уже не «отлично» (максимум 85).
    """
    missed_per_shift = awake_missed / max(shifts, 1)
    rates = {
        "rounds": windows_done / windows_total if windows_total else None,
        "awake": max(0.0, 1 - missed_per_shift / AWAKE_ZERO_MISSES_PER_SHIFT),
        "starts": 1 - far_starts / starts if starts else None,
        "geo": (max(0.0, (scans_verified / scans - GEO_ZERO_VERIFIED_SHARE)
                    / (1 - GEO_ZERO_VERIFIED_SHARE)) if scans else None),
    }
    points = {k: WEIGHTS[k] * (1.0 if r is None else r) for k, r in rates.items()}
    score = round(sum(points.values()), 1)
    return score, {k: round(v, 1) for k, v in points.items()}


def score_level(score: float | None) -> str:
    if score is None:
        return LEVEL_NO_DATA
    if score >= 90:
        return "отлично"
    if score >= 75:
        return "хорошо"
    if score >= 60:
        return "удовлетворительно"
    return "неудовлетворительно"


def object_level(score: float | None) -> str:
    if score is None:
        return LEVEL_NO_DATA
    if score >= 90:
        return "высокий"
    if score >= 75:
        return "хороший"
    if score >= 60:
        return "удовлетворительный"
    return "требует внимания"


# ---------------------------------------------------------------- статистика объекта

def compute_object_stats(object_id: int, date_from, date_to, now: datetime | None = None) -> dict:
    try:
        object_id = int(object_id)
    except (TypeError, ValueError):
        raise ValueError(f"Неверный id объекта: {object_id!r}") from None
    period = make_period(date_from, date_to, now)
    obj = row("SELECT * FROM objects WHERE id = ?", (object_id,))
    if obj is None:
        raise LookupError(f"Объект с id={object_id} не найден")
    data = collect(period, object_id)
    cps = rows("SELECT id, name, active, sort_order FROM checkpoints WHERE object_id = ?"
               " ORDER BY sort_order, id", (object_id,))
    active_cps = data.active_cps.get(object_id, set())

    shifts = data.shifts
    intervals = [s.clipped for s in shifts if s.clipped]
    covered_h = union_seconds(intervals) / 3600
    guard_h = sum(s.hours for s in shifts)
    starts = data.starts()
    far = [s for s in starts if s.is_far]
    no_geo_starts = [s for s in starts if s.start_distance_m is None]

    windows = data.windows
    w_done = sum(1 for w in windows if w.done)
    scans = data.scans
    checkable = sum(1 for s in scans if s["checkable"])
    verified = sum(1 for s in scans if s["verified"])
    awake_ok = sum(1 for a in data.awake if a["eff_status"] == "ok")
    awake_missed = sum(1 for a in data.awake if a["eff_status"] == "missed")
    awake_pending = sum(1 for a in data.awake if a["eff_status"] == "pending")
    awake_cancelled = sum(1 for a in data.awake if a["eff_status"] == "cancelled")

    incidents = data.incidents
    by_kind = Counter(i["kind"] for i in incidents)
    by_status = Counter(i["status"] for i in incidents)
    kinds_sorted = sorted(by_kind, key=lambda k: (-by_kind[k], KIND_ORDER.index(k) if k in KIND_ORDER else 99))

    if not shifts:
        score, points, level = None, None, LEVEL_NO_DATA      # оценивать нечего
    elif covered_h < MIN_RATED_HOURS:
        score, points, level = None, None, LEVEL_FEW_DATA     # слишком мало для оценки
    else:
        score, points = quality_score(
            windows_done=w_done, windows_total=len(windows), shifts=len(shifts),
            awake_missed=awake_missed, starts=len(starts), far_starts=len(far),
            scans=checkable, scans_verified=verified,
        )
        level = object_level(score)

    # --- по охранникам
    g: dict[int, dict] = {}

    def gget(gid: int, name: str) -> dict:
        if gid not in g:
            g[gid] = dict(guard_id=gid, full_name=name, shifts=0, hours=0.0, windows_total=0,
                          windows_done=0, rounds_pct=None, scans=0, scans_checkable=0,
                          scans_verified=0, verified_pct=None, awake_ok=0, awake_missed=0, far_starts=0,
                          incidents=0)
        return g[gid]

    for s in shifts:
        e = gget(s.guard_id, s.guard_name)
        e["shifts"] += 1
        e["hours"] += s.hours
    for s in far:
        gget(s.guard_id, s.guard_name)["far_starts"] += 1
    shift_guard = {s.id: s for s in shifts}
    for w in windows:
        sh = shift_guard[w.shift_id]
        e = gget(sh.guard_id, sh.guard_name)
        e["windows_total"] += 1
        e["windows_done"] += 1 if w.done else 0
    names = {s.guard_id: s.guard_name for s in shifts}
    extra_ids = ({sc["guard_id"] for sc in scans} | {a["guard_id"] for a in data.awake}
                 | {i["guard_id"] for i in incidents}) - set(names)
    if extra_ids:
        marks = ",".join("?" * len(extra_ids))
        for r in rows(f"SELECT id, full_name FROM guards WHERE id IN ({marks})", tuple(extra_ids)):
            names[r["id"]] = r["full_name"]
    for sc in scans:
        e = gget(sc["guard_id"], names.get(sc["guard_id"], "—"))
        e["scans"] += 1
        e["scans_checkable"] += 1 if sc["checkable"] else 0
        e["scans_verified"] += 1 if sc["verified"] else 0
    for a in data.awake:
        if a["eff_status"] not in ("ok", "missed"):
            continue
        e = gget(a["guard_id"], a["guard_name"])
        if a["eff_status"] == "ok":
            e["awake_ok"] += 1
        elif a["eff_status"] == "missed":
            e["awake_missed"] += 1
    for i in incidents:
        if i["guard_id"] is not None:
            gget(i["guard_id"], i["guard_name"] or names.get(i["guard_id"], "—"))["incidents"] += 1
    by_guard = []
    for e in g.values():
        e["hours"] = round(e["hours"], 1)
        e["rounds_pct"] = pct(e["windows_done"], e["windows_total"])
        e["verified_pct"] = pct(e["scans_verified"], e["scans_checkable"])
        by_guard.append(e)
    by_guard.sort(key=lambda e: (-e["hours"], e["full_name"]))

    # --- по дням (группировка за один проход: длинный период не должен строиться минутами)
    def by_day(items, key) -> dict:
        out: dict = defaultdict(list)
        for it in items:
            out[key(it).date()].append(it)
        return out

    day_secs = seconds_by_day(intervals)
    day_windows = by_day(windows, lambda w: w.start)
    day_scans = by_day(scans, lambda sc: sc["dt"])
    day_awake = by_day(data.awake, lambda a: a["dt"])
    day_inc = by_day(incidents, lambda i: i["dt"])
    day_started = Counter(s.started.date() for s in shifts)
    day_far = Counter(s.started.date() for s in far)
    daily = []
    for d in period.days:
        lo = datetime.combine(d, datetime.min.time())
        hi_eff = min(lo + timedelta(days=1), period.effective_end)
        future = lo >= period.effective_end
        dw = day_windows.get(d, [])
        dwd = sum(1 for w in dw if w.done)
        ds = day_scans.get(d, [])
        da = day_awake.get(d, [])
        h_day = day_secs.get(d, 0.0) / 3600
        daily.append(dict(
            date=d.isoformat(),
            future=future,
            shifts=day_started.get(d, 0),
            hours=round(h_day, 2) if not future else 0.0,
            coverage_pct=pct(h_day, (hi_eff - lo).total_seconds() / 3600) if not future else None,
            windows_total=len(dw),
            windows_done=dwd,
            rounds_pct=pct(dwd, len(dw)),
            scans=len(ds),
            scans_checkable=sum(1 for s in ds if s["checkable"]),
            scans_verified=sum(1 for s in ds if s["verified"]),
            incidents=len(day_inc.get(d, [])),
            awake_ok=sum(1 for a in da if a["eff_status"] == "ok"),
            awake_missed=sum(1 for a in da if a["eff_status"] == "missed"),
            far_starts=day_far.get(d, 0),
        ))

    # --- по точкам обхода
    cp_scans: dict[int, list[dict]] = defaultdict(list)
    for sc in scans:
        cp_scans[sc["checkpoint_id"]].append(sc)
    by_checkpoint = []
    for cp in cps:
        lst = cp_scans.get(cp["id"], [])
        if not cp["active"] and not lst:
            continue
        ver = sum(1 for s in lst if s["verified"])
        chk = sum(1 for s in lst if s["checkable"])
        by_checkpoint.append(dict(
            checkpoint_id=cp["id"], name=cp["name"], active=bool(cp["active"]),
            scans=len(lst), scans_checkable=chk, scans_verified=ver, no_coords=len(lst) - chk,
            verified_pct=pct(ver, chk),
            last_scan=lst[-1]["scanned_at"] if lst else None,
        ))

    missed_windows = [
        dict(start=sql_dt(w.start), end=sql_dt(w.end), guard_id=w.guard_id,
             full_name=shift_guard[w.shift_id].guard_name, scanned=w.scanned, required=w.required,
             pool=w.pool)
        for w in windows if not w.done
    ]

    return {
        "object": {
            "id": obj["id"], "name": obj["name"], "address": obj["address"],
            "client_name": obj["client_name"], "client_contact": obj["client_contact"],
            "radius_m": obj["radius_m"], "round_interval_min": obj["round_interval_min"],
            "checkpoints_active": len(active_cps),
        },
        "period": {
            "date_from": period.date_from.isoformat(), "date_to": period.date_to.isoformat(),
            "days": len(period.days), "hours": round(period.hours, 1),
            "elapsed_hours": round(period.elapsed_hours, 1), "complete": period.is_complete,
            "as_of": sql_dt(period.effective_end),
        },
        "generated_at": sql_dt(period.now),
        "shifts": {
            "count": len(shifts),
            "started_in_period": len(starts),
            "guards": len({s.guard_id for s in shifts}),
            "covered_hours": round(covered_h, 1),
            "guard_hours": round(guard_h, 1),
            "coverage_pct": pct(covered_h, period.elapsed_hours),
            "open_now": sum(1 for s in shifts if s.ended is None),
        },
        "rounds": {
            "interval_min": obj["round_interval_min"],
            "checkpoints_active": len(active_cps),
            "required_per_window": ceil_share(len(active_cps), ROUND_SHARE_NUM, ROUND_SHARE_DEN),
            "windows_total": len(windows),
            "windows_done": w_done,
            "windows_missed": len(windows) - w_done,
            "pct": pct(w_done, len(windows)),
            "target_pct": ROUNDS_TARGET_PCT,
            "missed_windows": missed_windows[:200],
            "never_scanned": [c["name"] for c in by_checkpoint if c["active"] and not c["scans"]],
        },
        "scans": {
            "total": len(scans), "checkable": checkable, "verified": verified,
            "unverified": checkable - verified,
            "no_coords": len(scans) - checkable,
            "no_location": sum(1 for s in scans if s["no_location"]),
            "verified_pct": pct(verified, checkable),
        },
        "awake": {
            "total": awake_ok + awake_missed + awake_pending, "ok": awake_ok,
            "missed": awake_missed, "pending": awake_pending, "cancelled": awake_cancelled,
            "ok_pct": pct(awake_ok, awake_ok + awake_missed),
        },
        "incidents": {
            "total": len(incidents),
            "open": sum(1 for i in incidents if i["status"] != "closed"),
            "closed": by_status.get("closed", 0),
            "by_kind": {k: by_kind[k] for k in kinds_sorted},
            "by_status": {s: by_status.get(s, 0) for s in STATUS_ORDER if by_status.get(s)},
            "items": [
                {k: i[k] for k in ("id", "created_at", "kind", "kind_label", "text", "status",
                                   "status_label", "resolved_at", "resolution", "guard_id",
                                   "guard_name", "media_type")}
                for i in incidents
            ],
        },
        "far_starts": {
            "count": len(far),
            "no_geo": len(no_geo_starts),
            "starts": len(starts),
            "items": [
                dict(shift_id=s.id, started_at=sql_dt(s.started), guard_id=s.guard_id,
                     full_name=s.guard_name, distance_m=round(s.start_distance_m),
                     radius_m=s.radius_m)
                for s in far
            ],
        },
        "quality": {"score": score, "level": level, "points": points,
                    "min_hours": MIN_RATED_HOURS},
        "by_guard": by_guard,
        "by_checkpoint": by_checkpoint,
        "daily": daily,
    }


# ---------------------------------------------------------------- рейтинг охранников

def compute_guard_rating(date_from, date_to, now: datetime | None = None) -> list[dict]:
    period = make_period(date_from, date_to, now)
    data = collect(period)
    if not data.shifts:
        return []
    starts = {s.id for s in data.starts()}
    acc: dict[int, dict] = {}
    for s in data.shifts:
        e = acc.setdefault(s.guard_id, dict(
            guard_id=s.guard_id, full_name=s.guard_name, shifts=0, hours=0.0, objects=[],
            windows_total=0, windows_done=0, awake_ok=0, awake_missed=0, starts=0,
            far_starts=0, starts_no_geo=0, scans=0, scans_checkable=0, scans_verified=0,
            incidents=0,
        ))
        e["shifts"] += 1
        e["hours"] += s.hours
        if s.object_name not in e["objects"]:
            e["objects"].append(s.object_name)
        if s.id in starts:
            e["starts"] += 1
            e["far_starts"] += 1 if s.is_far else 0
            e["starts_no_geo"] += 1 if s.start_distance_m is None else 0
    for w in data.windows:
        e = acc[w.guard_id]
        e["windows_total"] += 1
        e["windows_done"] += 1 if w.done else 0
    for sc in data.scans:
        if sc["guard_id"] in acc:
            acc[sc["guard_id"]]["scans"] += 1
            acc[sc["guard_id"]]["scans_checkable"] += 1 if sc["checkable"] else 0
            acc[sc["guard_id"]]["scans_verified"] += 1 if sc["verified"] else 0
    for a in data.awake:
        if a["guard_id"] in acc:
            if a["eff_status"] == "ok":
                acc[a["guard_id"]]["awake_ok"] += 1
            elif a["eff_status"] == "missed":
                acc[a["guard_id"]]["awake_missed"] += 1
    for i in data.incidents:
        if i["guard_id"] in acc:
            acc[i["guard_id"]]["incidents"] += 1

    result = []
    for e in acc.values():
        if e["hours"] >= MIN_RATED_HOURS:
            score, points = quality_score(
                windows_done=e["windows_done"], windows_total=e["windows_total"],
                shifts=e["shifts"], awake_missed=e["awake_missed"], starts=e["starts"],
                far_starts=e["far_starts"], scans=e["scans_checkable"],
                scans_verified=e["scans_verified"],
            )
            level = score_level(score)
        else:
            # пара коротких смен — не повод для «отлично»: оценку не ставим
            score, points, level = None, None, LEVEL_FEW_DATA
        awake_total = e["awake_ok"] + e["awake_missed"]
        # Сверху — только оценка и главные составляющие (веб-панель выводит скалярные ключи
        # колонками), подробности — во вложенном details.
        result.append({
            "guard_id": e["guard_id"],
            "full_name": e["full_name"],
            "score": score,
            "shifts": e["shifts"],
            "hours": round(e["hours"], 1),
            "rounds_pct": pct(e["windows_done"], e["windows_total"]),
            "awake_missed": e["awake_missed"],
            "far_starts": e["far_starts"],
            "scans_unverified": e["scans_checkable"] - e["scans_verified"],
            "verified_pct": pct(e["scans_verified"], e["scans_checkable"]),
            "level": level,
            "points": points,
            "objects": e["objects"],
            "details": {
                "windows_total": e["windows_total"],
                "windows_done": e["windows_done"],
                "awake_total": awake_total,
                "awake_ok": e["awake_ok"],
                "awake_ok_pct": pct(e["awake_ok"], awake_total),
                "awake_missed_per_shift": round(e["awake_missed"] / e["shifts"], 2),
                "starts": e["starts"],
                "starts_no_geo": e["starts_no_geo"],
                "scans": e["scans"],
                "scans_checkable": e["scans_checkable"],
                "scans_no_coords": e["scans"] - e["scans_checkable"],
                "scans_verified": e["scans_verified"],
                "incidents": e["incidents"],
            },
        })
    # сначала охранники с оценкой (по убыванию), в конце — «мало данных»
    result.sort(key=lambda e: (e["score"] is None, -(e["score"] or 0), -e["shifts"], -e["hours"],
                               e["full_name"]))
    return result
