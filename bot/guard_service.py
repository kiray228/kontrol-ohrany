"""Логика бота охранника без aiogram: привязка, смены, обходы, происшествия, SOS.

ВЛАДЕЛЕЦ: сессия «Бот охранника». Обработчики Telegram лежат в bot/guard.py,
тексты сообщений — в bot/guard_texts.py.

Все функции синхронные и работают с БД через shared.db. Параметр `now`
(datetime или строка 'YYYY-MM-DD HH:MM:SS') нужен тестам; по умолчанию —
текущее локальное время. Тревоги пишутся в БД здесь же (shared.alerts),
а отправку диспетчеру делает обработчик.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from shared.alerts import add_alert
from shared.config import settings
from shared.db import distance_m, execute, fmt, get_conn, parse, row, rows

# Повторный скан той же точки в пределах этого окна не создаёт новую запись.
SCAN_DUPLICATE_SEC = 120
# Повторный SOS в пределах этого окна не создаёт новое происшествие.
SOS_REPEAT_SEC = 60
# Геолокация без активного шага (например, после перезапуска бота) прикрепляется
# к SOS или отметке точки, если они без координат и моложе стольких минут.
PENDING_LOCATION_MIN = 10

INCIDENT_KINDS: dict[str, str] = {
    "intruder": "Посторонние",
    "theft": "Кража",
    "damage": "Повреждение",
    "fire": "Пожар/дым",
    "conflict": "Конфликт",
    "tech": "Неисправность",
    "other": "Другое",
}
KIND_TITLES: dict[str, str] = {"sos": "SOS", **INCIDENT_KINDS}
INCIDENT_STATUS: dict[str, str] = {"new": "новое", "in_work": "в работе", "closed": "закрыто"}


class GuardError(Exception):
    """Ошибка, текст которой можно показать охраннику как есть."""


# ---------- время ----------

def as_dt(now: datetime | str | None = None) -> datetime:
    if now is None:
        return datetime.now().replace(microsecond=0)
    if isinstance(now, str):
        return parse(now)  # type: ignore[return-value]
    return now.replace(microsecond=0)


def as_ts(now: datetime | str | None = None) -> str:
    return fmt(as_dt(now))


# ---------- охранники ----------

def guard_by_tg(tg_user_id: int) -> dict | None:
    """Активный охранник, привязанный к этому Telegram-аккаунту."""
    return row("SELECT * FROM guards WHERE tg_user_id = ? AND active = 1", (tg_user_id,))


def former_guard_by_tg(tg_user_id: int) -> dict | None:
    """Отключённый охранник, к которому ещё привязан этот Telegram-аккаунт."""
    return row("SELECT * FROM guards WHERE tg_user_id = ? AND active = 0 ORDER BY id DESC LIMIT 1",
               (tg_user_id,))


def retired_guard_with_shift(tg_user_id: int) -> dict | None:
    """Отключённый охранник с открытой сменой: ему можно сдать эту смену и подать SOS."""
    return row(
        "SELECT g.* FROM guards g JOIN shifts s ON s.guard_id = g.id AND s.ended_at IS NULL"
        " WHERE g.tg_user_id = ? AND g.active = 0 ORDER BY s.started_at DESC, s.id DESC LIMIT 1",
        (tg_user_id,),
    )


def get_guard(guard_id: int) -> dict | None:
    """Охранник вместе с названием основного объекта (object_name)."""
    return row(
        "SELECT g.*, o.name AS object_name, o.active AS object_active"
        " FROM guards g LEFT JOIN objects o ON o.id = g.object_id WHERE g.id = ?",
        (guard_id,),
    )


@dataclass
class BindResult:
    # ok — привязали; already — этот же аккаунт уже привязан к этому охраннику;
    # not_found — кода нет или охранник отключён; taken — код занят другим аккаунтом;
    # tg_taken — этот Telegram уже привязан к другому активному охраннику;
    # old_shift_open — аккаунт привязан к отключённому охраннику, у которого открыта смена
    # (other — этот охранник с полем open_shift_object): сначала нужно сдать её.
    status: str
    guard: dict | None = None
    other: dict | None = None


def bind_by_invite(code: str, tg_user_id: int, tg_username: str | None = None) -> BindResult:
    """Привязывает Telegram-аккаунт к охраннику по коду приглашения."""
    code = (code or "").strip()
    if not code:
        return BindResult("not_found")
    username = (tg_username or "").lstrip("@") or None
    with get_conn() as c:
        g = c.execute("SELECT * FROM guards WHERE invite_code = ? AND active = 1", (code,)).fetchone()
        if g is None:
            return BindResult("not_found")
        if g["tg_user_id"] == tg_user_id:
            c.execute("UPDATE guards SET tg_username = ? WHERE id = ?", (username, g["id"]))
            status = "already"
        elif g["tg_user_id"] is not None:
            return BindResult("taken", guard=dict(g))
        else:
            other = c.execute(
                "SELECT * FROM guards WHERE tg_user_id = ? AND id != ?", (tg_user_id, g["id"])
            ).fetchone()
            if other is not None:
                if other["active"]:
                    return BindResult("tg_taken", guard=dict(g), other=dict(other))
                old_shift = c.execute(
                    "SELECT o.name FROM shifts s JOIN objects o ON o.id = s.object_id"
                    " WHERE s.guard_id = ? AND s.ended_at IS NULL", (other["id"],)).fetchone()
                if old_shift is not None:
                    # Иначе смена старого профиля осталась бы открытой навсегда: сдать её некому.
                    return BindResult("old_shift_open", guard=dict(g),
                                      other={**dict(other), "open_shift_object": old_shift["name"]})
                # Аккаунт был привязан к отключённому охраннику: переносим привязку.
                c.execute("UPDATE guards SET tg_user_id = NULL WHERE id = ?", (other["id"],))
            c.execute(
                "UPDATE guards SET tg_user_id = ?, tg_username = ? WHERE id = ?",
                (tg_user_id, username, g["id"]),
            )
            status = "ok"
        guard_id = g["id"]
    return BindResult(status, guard=get_guard(guard_id))


def update_username(guard_id: int, tg_username: str | None) -> None:
    execute("UPDATE guards SET tg_username = ? WHERE id = ?",
            ((tg_username or "").lstrip("@") or None, guard_id))


# ---------- объекты ----------

def active_objects() -> list[dict]:
    return rows("SELECT * FROM objects WHERE active = 1 ORDER BY name, id")


def get_object(object_id: int) -> dict | None:
    return row("SELECT * FROM objects WHERE id = ?", (object_id,))


# ---------- смены ----------

_SHIFT_SQL = (
    "SELECT s.*, o.name AS object_name, o.address AS object_address,"
    "       o.lat AS object_lat, o.lon AS object_lon, o.radius_m AS object_radius_m,"
    "       o.round_interval_min AS object_round_interval_min,"
    "       g.full_name AS guard_name, g.phone AS guard_phone, g.tg_username AS guard_username"
    " FROM shifts s JOIN objects o ON o.id = s.object_id JOIN guards g ON g.id = s.guard_id"
)


def open_shift(guard_id: int) -> dict | None:
    """Открытая смена охранника с полями объекта (object_*) и охранника (guard_*)."""
    return row(_SHIFT_SQL + " WHERE s.guard_id = ? AND s.ended_at IS NULL"
               " ORDER BY s.started_at DESC, s.id DESC LIMIT 1", (guard_id,))


def get_shift(shift_id: int) -> dict | None:
    return row(_SHIFT_SQL + " WHERE s.id = ?", (shift_id,))


def start_shift(guard_id: int, object_id: int, *, lat: float | None, lon: float | None,
                selfie: str | None = None, now: datetime | str | None = None) -> dict:
    """Открывает смену. Пишет тревоги shift_started и, если далеко, far_from_object.

    Возвращает {"shift", "distance_m", "radius_m", "far", "alerts": {kind: id}}.
    GuardError — если уже есть открытая смена или объект отключён.
    """
    ts = as_ts(now)
    with get_conn() as c:
        if c.execute("SELECT 1 FROM shifts WHERE guard_id = ? AND ended_at IS NULL",
                     (guard_id,)).fetchone():
            raise GuardError("Вы уже на смене. Чтобы заступить заново, сначала сдайте текущую смену.")
        obj = c.execute("SELECT * FROM objects WHERE id = ?", (object_id,)).fetchone()
        if obj is None or not obj["active"]:
            raise GuardError("Объект не найден или отключён. Выберите другой объект.")
        dist = distance_m(lat, lon, obj["lat"], obj["lon"])
        shift_id = c.execute(
            "INSERT INTO shifts (guard_id, object_id, started_at, start_lat, start_lon,"
            " start_distance_m, start_selfie) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (guard_id, object_id, ts, lat, lon, dist, selfie),
        ).lastrowid
    radius = obj["radius_m"]
    far = dist is not None and dist > radius
    shift = get_shift(shift_id)
    assert shift is not None
    name = shift["guard_name"]
    alerts: dict[str, int] = {}
    if far:
        alerts["far_from_object"] = add_alert(
            "far_from_object",
            f"{name}: заступление на смену в {fmt_distance(dist)} от объекта «{obj['name']}»"
            f" (допустимо {radius} м)",
            object_id=object_id, guard_id=guard_id, shift_id=shift_id,
        )
    where = f", {fmt_distance(dist)} от объекта" if dist is not None else ", без координат объекта"
    alerts["shift_started"] = add_alert(
        "shift_started", f"{name}: заступление на смену, объект «{obj['name']}»{where}",
        object_id=object_id, guard_id=guard_id, shift_id=shift_id,
    )
    return {"shift": shift, "distance_m": dist, "radius_m": radius, "far": far, "alerts": alerts}


def end_shift(shift_id: int, *, lat: float | None = None, lon: float | None = None,
              note: str | None = None, now: datetime | str | None = None) -> dict:
    """Закрывает смену, пишет тревогу shift_ended и возвращает итог (см. shift_summary)."""
    ts = as_ts(now)
    note = (note or "").strip() or None
    with get_conn() as c:
        cur = c.execute(
            "UPDATE shifts SET ended_at = ?, end_lat = ?, end_lon = ?, end_note = ?"
            " WHERE id = ? AND ended_at IS NULL",
            (ts, lat, lon, note, shift_id),
        )
        if cur.rowcount == 0:
            raise GuardError("Смена уже закрыта.")
        # Проверка «Вы на посту?», на которую не успели ответить до сдачи смены,
        # не должна потом превратиться в ложную тревогу awake_missed.
        c.execute("UPDATE awake_checks SET status = 'cancelled'"
                  " WHERE shift_id = ? AND status = 'pending'", (shift_id,))
    summary = shift_summary(shift_id, now=ts)
    s = summary["shift"]
    add_alert(
        "shift_ended",
        f"{s['guard_name']}: смена сдана, объект «{s['object_name']}»,"
        f" {fmt_duration(summary['duration'])}, отметок точек: {summary['scans_total']},"
        f" происшествий: {len(summary['incidents'])}",
        object_id=s["object_id"], guard_id=s["guard_id"], shift_id=shift_id,
    )
    return summary


# ---------- обходы ----------

@dataclass
class ScanResult:
    # ok — новая отметка; duplicate — такая же отметка была меньше 2 минут назад и она
    # подтверждена или ещё ждёт геолокацию;
    # not_found — точки нет или она отключена; no_shift — нет открытой смены;
    # wrong_object — точка другого объекта.
    status: str
    scan: dict | None = None
    checkpoint: dict | None = None
    shift: dict | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("ok", "duplicate")

    @property
    def needs_location(self) -> bool:
        return self.ok and self.scan is not None and self.scan["lat"] is None


def get_checkpoint_by_code(code: str) -> dict | None:
    return row(
        "SELECT c.*, o.name AS object_name, o.active AS object_active"
        " FROM checkpoints c JOIN objects o ON o.id = c.object_id WHERE c.code = ?",
        ((code or "").strip(),),
    )


def get_scan(scan_id: int) -> dict | None:
    return row(
        "SELECT s.*, c.name AS checkpoint_name, c.lat AS checkpoint_lat, c.lon AS checkpoint_lon,"
        "       c.object_id AS object_id, o.name AS object_name, o.lat AS object_lat,"
        "       o.lon AS object_lon, o.radius_m AS object_radius_m, g.full_name AS guard_name"
        " FROM checkpoint_scans s JOIN checkpoints c ON c.id = s.checkpoint_id"
        " JOIN objects o ON o.id = c.object_id JOIN guards g ON g.id = s.guard_id"
        " WHERE s.id = ?",
        (scan_id,),
    )


def scan_checkpoint(guard_id: int, code: str, now: datetime | str | None = None) -> ScanResult:
    """Отметка точки по коду из QR/NFC. Сразу пишет скан с verified=0."""
    t = as_dt(now)
    cp = get_checkpoint_by_code(code)
    if cp is None or not cp["active"] or not cp["object_active"]:
        return ScanResult("not_found", checkpoint=cp)
    shift = open_shift(guard_id)
    if shift is None:
        return ScanResult("no_shift", checkpoint=cp)
    if shift["object_id"] != cp["object_id"]:
        return ScanResult("wrong_object", checkpoint=cp, shift=shift)
    dup = row(
        "SELECT id, lat, verified FROM checkpoint_scans WHERE shift_id = ? AND checkpoint_id = ?"
        " AND scanned_at >= ? AND scanned_at <= ? ORDER BY scanned_at DESC, id DESC LIMIT 1",
        (shift["id"], cp["id"], fmt(t - timedelta(seconds=SCAN_DUPLICATE_SEC)), fmt(t)),
    )
    # Повтор — только если прошлая отметка подтверждена или ещё ждёт геолокацию. Отметку,
    # не подтверждённую геолокацией (далеко, сбой GPS), можно сразу повторить: иначе подсказка
    # «отсканируйте метку ещё раз» две минуты вела бы в тупик «уже отмечена».
    if dup and (dup["lat"] is None or dup["verified"]):
        return ScanResult("duplicate", scan=get_scan(dup["id"]), checkpoint=cp, shift=shift)
    scan_id = execute(
        "INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, verified)"
        " VALUES (?, ?, ?, ?, 0)",
        (shift["id"], guard_id, cp["id"], fmt(t)),
    )
    return ScanResult("ok", scan=get_scan(scan_id), checkpoint=cp, shift=shift)


def confirm_scan_location(scan_id: int, lat: float, lon: float, *,
                          guard_id: int | None = None, now: datetime | str | None = None) -> dict:
    """Записывает геолокацию к отметке и решает, подтверждена ли она.

    Сравнение идёт с координатами точки и радиусом CHECKPOINT_RADIUS_M. Если у точки
    нет координат — с координатами объекта и его radius_m. Если координат нет вообще,
    отметка остаётся неподтверждённой без тревоги.
    Геолокация, пришедшая позже PENDING_LOCATION_MIN минут после отметки, не принимается
    (GuardError): иначе отметку можно подтвердить задним числом.
    Возвращает {"scan", "distance_m", "radius_m", "ref", "verified", "far", "alert_id"}.
    """
    scan = get_scan(scan_id)
    if scan is None or (guard_id is not None and scan["guard_id"] != guard_id):
        raise GuardError("Отметка не найдена. Отсканируйте метку ещё раз.")
    if scan["lat"] is not None:
        raise GuardError(f"Геолокация к отметке точки «{scan['checkpoint_name']}» уже получена.")
    if as_dt(now) - as_dt(scan["scanned_at"]) > timedelta(minutes=PENDING_LOCATION_MIN):
        raise GuardError(
            f"Геолокация пришла слишком поздно: с отметки точки «{scan['checkpoint_name']}»"
            f" прошло больше {PENDING_LOCATION_MIN} мин. Отметка осталась неподтверждённой —"
            " отсканируйте метку ещё раз и сразу отправьте геолокацию."
        )
    if scan["checkpoint_lat"] is not None and scan["checkpoint_lon"] is not None:
        ref, radius = "checkpoint", settings.checkpoint_radius_m
        dist = distance_m(lat, lon, scan["checkpoint_lat"], scan["checkpoint_lon"])
    elif scan["object_lat"] is not None and scan["object_lon"] is not None:
        ref, radius = "object", scan["object_radius_m"]
        dist = distance_m(lat, lon, scan["object_lat"], scan["object_lon"])
    else:
        ref, radius, dist = None, settings.checkpoint_radius_m, None
    verified = dist is not None and dist <= radius
    far = dist is not None and dist > radius
    execute(
        "UPDATE checkpoint_scans SET lat = ?, lon = ?, distance_m = ?, verified = ? WHERE id = ?",
        (lat, lon, dist, int(verified), scan_id),
    )
    alert_id = None
    if far:
        alert_id = add_alert(
            "checkpoint_far",
            f"{scan['guard_name']}: точка «{scan['checkpoint_name']}» (объект «{scan['object_name']}»)"
            f" отмечена в {fmt_distance(dist)} от места (допустимо {radius} м)",
            object_id=scan["object_id"], guard_id=scan["guard_id"], shift_id=scan["shift_id"],
            ref_id=scan_id,
        )
    return {"scan": get_scan(scan_id), "distance_m": dist, "radius_m": radius, "ref": ref,
            "verified": verified, "far": far, "alert_id": alert_id}


def round_progress(shift_id: int, now: datetime | str | None = None) -> dict:
    """Текущий обход смены за последние round_interval_min минут.

    Точка засчитана, только если в окне есть ПОДТВЕРЖДЁННАЯ отметка (verified = 1: геолокация
    получена и в радиусе) — то же правило, по которому watch шлёт «пропущен обход».
    Возвращает {"k", "n", "done", "unconfirmed", "left", "interval_min"}: done — засчитанные
    точки, unconfirmed — отмеченные в окне, но не подтверждённые геолокацией, left — без отметок.
    """
    shift = get_shift(shift_id)
    if shift is None:
        return {"k": 0, "n": 0, "done": [], "unconfirmed": [], "left": [], "interval_min": 0}
    t = as_dt(now)
    interval = int(shift["object_round_interval_min"] or 0)
    cps = rows("SELECT id, name, sort_order FROM checkpoints WHERE object_id = ? AND active = 1"
               " ORDER BY sort_order, id", (shift["object_id"],))
    scanned = {r["checkpoint_id"]: bool(r["verified"]) for r in rows(
        "SELECT checkpoint_id, MAX(verified) AS verified FROM checkpoint_scans"
        " WHERE shift_id = ? AND scanned_at >= ? AND scanned_at <= ? GROUP BY checkpoint_id",
        (shift_id, fmt(t - timedelta(minutes=interval)), fmt(t)),
    )}
    done = [c for c in cps if scanned.get(c["id"])]
    unconfirmed = [c for c in cps if scanned.get(c["id"]) is False]
    left = [c for c in cps if c["id"] not in scanned]
    return {"k": len(done), "n": len(cps), "done": done, "unconfirmed": unconfirmed, "left": left,
            "interval_min": interval}


# ---------- происшествия и SOS ----------

def get_incident(incident_id: int) -> dict | None:
    return row(
        "SELECT i.*, g.full_name AS guard_name, g.phone AS guard_phone,"
        "       g.tg_username AS guard_username, g.tg_user_id AS guard_tg_user_id,"
        "       o.name AS object_name, o.address AS object_address"
        " FROM incidents i JOIN guards g ON g.id = i.guard_id"
        " LEFT JOIN objects o ON o.id = i.object_id WHERE i.id = ?",
        (incident_id,),
    )


def create_incident(guard_id: int, kind: str, *, text: str | None = None,
                    media_path: str | None = None, media_type: str | None = None,
                    lat: float | None = None, lon: float | None = None,
                    now: datetime | str | None = None) -> dict:
    """Создаёт происшествие (или SOS) и тревогу incident / sos.

    Смена и объект берутся из открытой смены, без смены — основной объект охранника.
    """
    if kind not in KIND_TITLES:
        raise ValueError(f"Неизвестная категория происшествия: {kind}")
    if media_type not in (None, "photo", "video", "voice"):
        raise ValueError(f"Неизвестный тип медиа: {media_type}")
    guard = get_guard(guard_id)
    if guard is None:
        raise GuardError("Охранник не найден.")
    shift = open_shift(guard_id)
    shift_id = shift["id"] if shift else None
    object_id = shift["object_id"] if shift else guard["object_id"]
    text = (text or "").strip() or None
    inc_id = execute(
        "INSERT INTO incidents (shift_id, guard_id, object_id, created_at, kind, text,"
        " media_path, media_type, lat, lon, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new')",
        (shift_id, guard_id, object_id, as_ts(now), kind, text, media_path, media_type, lat, lon),
    )
    inc = get_incident(inc_id)
    assert inc is not None
    where = f", объект «{inc['object_name']}»" if inc["object_name"] else ""
    if kind == "sos":
        add_alert("sos", f"SOS от {guard['full_name']}{where}", object_id=object_id,
                  guard_id=guard_id, shift_id=shift_id, ref_id=inc_id)
    else:
        short = f": {text[:200]}" if text else ""
        add_alert("incident",
                  f"Происшествие №{inc_id} «{KIND_TITLES[kind]}» от {guard['full_name']}{where}{short}",
                  object_id=object_id, guard_id=guard_id, shift_id=shift_id, ref_id=inc_id)
    return inc


def sos(guard_id: int, now: datetime | str | None = None) -> tuple[dict, bool]:
    """Сигнал SOS. Возвращает (происшествие, создано_ли_новое).

    Если незакрытый SOS этого охранника был меньше минуты назад, новая запись не создаётся
    (закрытый диспетчером SOS не мешает новому).
    """
    t = as_dt(now)
    recent = row(
        "SELECT id FROM incidents WHERE guard_id = ? AND kind = 'sos' AND status != 'closed'"
        " AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (guard_id, fmt(t - timedelta(seconds=SOS_REPEAT_SEC)), fmt(t)),
    )
    if recent:
        inc = get_incident(recent["id"])
        assert inc is not None
        return inc, False
    return create_incident(guard_id, "sos", now=t), True


def set_incident_location(incident_id: int, lat: float, lon: float,
                          guard_id: int | None = None) -> dict:
    inc = get_incident(incident_id)
    if inc is None or (guard_id is not None and inc["guard_id"] != guard_id):
        raise GuardError("Происшествие не найдено.")
    execute("UPDATE incidents SET lat = ?, lon = ? WHERE id = ?", (lat, lon, incident_id))
    return get_incident(incident_id)  # type: ignore[return-value]


# Кто и когда нажал кнопки диспетчера. В incidents таких колонок нет, поэтому история —
# в отдельной таблице (создаётся при первом обращении, как fsm_state в bot/storage.py).
_EVENTS_DDL = (
    "CREATE TABLE IF NOT EXISTS incident_events ("
    " id INTEGER PRIMARY KEY,"
    " incident_id INTEGER NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,"
    " action TEXT NOT NULL,"           # work | close
    " by_name TEXT NOT NULL,"
    " by_tg_user_id INTEGER,"
    " created_at TEXT NOT NULL)"
)


def _ensure_events(c) -> None:
    c.execute(_EVENTS_DDL)


def incident_history(incident_id: int) -> list[dict]:
    """Нажатия кнопок диспетчера по происшествию: [{"action", "by_name", "created_at"}] по порядку."""
    with get_conn() as c:
        _ensure_events(c)
        return [dict(r) for r in c.execute(
            "SELECT action, by_name, by_tg_user_id, created_at FROM incident_events"
            " WHERE incident_id = ? ORDER BY created_at, id", (incident_id,))]


def set_incident_status(incident_id: int, action: str, by: str,
                        now: datetime | str | None = None,
                        by_tg_user_id: int | None = None) -> tuple[dict | None, str]:
    """Кнопки диспетчера. action: 'work' | 'close'.

    Смена статуса и запись в историю — одной транзакцией с условием на текущий статус,
    поэтому два диспетчера, нажавшие одновременно, не перетрут друг друга.
    Возвращает (происшествие, итог): итог 'ok' — статус изменён; 'same' — уже в этом
    статусе; 'closed' — уже закрыто, взять в работу нельзя; 'not_found'.
    """
    if action not in ("work", "close"):
        raise ValueError(f"Неизвестное действие: {action}")
    ts = as_ts(now)
    with get_conn() as c:
        _ensure_events(c)
        cur = c.execute("SELECT status FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if cur is None:
            return None, "not_found"
        if action == "work":
            changed = c.execute("UPDATE incidents SET status = 'in_work' WHERE id = ? AND status = 'new'",
                                (incident_id,)).rowcount
        else:
            changed = c.execute(
                "UPDATE incidents SET status = 'closed', resolved_at = ?,"
                " resolution = COALESCE(NULLIF(resolution, ''), ?) WHERE id = ? AND status != 'closed'",
                (ts, f"Закрыто в Telegram: {by}", incident_id),
            ).rowcount
        if changed:
            c.execute("INSERT INTO incident_events (incident_id, action, by_name, by_tg_user_id, created_at)"
                      " VALUES (?, ?, ?, ?, ?)", (incident_id, action, by, by_tg_user_id, ts))
    inc = get_incident(incident_id)
    if changed:
        return inc, "ok"
    if action == "work" and inc is not None and inc["status"] == "closed":
        return inc, "closed"
    return inc, "same"


def pending_location_target(guard_id: int, now: datetime | str | None = None) -> tuple[str, int] | None:
    """Куда прикрепить геолокацию, пришедшую вне сценария (например, шаг потерялся).

    ('sos', incident_id) — последний SOS охранника за PENDING_LOCATION_MIN минут, если он
    без координат и не закрыт; иначе ('scan', scan_id) — последняя отметка открытой смены
    за то же время, если она без координат. Более старые записи не берём: иначе вторая
    геолокация прилипает к давней отметке и даёт ложную тревогу. None, если ничего нет.
    """
    t = as_dt(now)
    since, until = fmt(t - timedelta(minutes=PENDING_LOCATION_MIN)), fmt(t)
    inc = row(
        "SELECT id, lat, status FROM incidents WHERE guard_id = ? AND kind = 'sos'"
        " AND created_at >= ? AND created_at <= ? ORDER BY created_at DESC, id DESC LIMIT 1",
        (guard_id, since, until),
    )
    if inc and inc["lat"] is None and inc["status"] != "closed":
        return "sos", inc["id"]
    scan = row(
        "SELECT s.id, s.lat FROM checkpoint_scans s JOIN shifts sh ON sh.id = s.shift_id"
        " WHERE s.guard_id = ? AND sh.ended_at IS NULL"
        " AND s.scanned_at >= ? AND s.scanned_at <= ? ORDER BY s.scanned_at DESC, s.id DESC LIMIT 1",
        (guard_id, since, until),
    )
    if scan and scan["lat"] is None:
        return "scan", scan["id"]
    return None


# ---------- итог смены ----------

def shift_summary(shift_id: int, now: datetime | str | None = None) -> dict:
    """Сводка по смене для «📋 Моя смена» и итога при сдаче.

    Ключи: shift, is_open, duration (timedelta), scans_total, scans_unique, scans_verified,
    scans_far, last_scan (dict|None), progress (dict|None, только для открытой смены),
    incidents (list), awake ({'ok', 'missed', 'pending'}), end_distance_m.
    """
    shift = get_shift(shift_id)
    if shift is None:
        raise GuardError("Смена не найдена.")
    t = as_dt(now)
    is_open = shift["ended_at"] is None
    end = t if is_open else parse(shift["ended_at"])
    duration = max(end - parse(shift["started_at"]), timedelta(0))  # type: ignore[operator]
    stats = row(
        "SELECT COUNT(*) AS total, COUNT(DISTINCT checkpoint_id) AS uniq,"
        "       COALESCE(SUM(verified), 0) AS verified,"
        "       COALESCE(SUM(CASE WHEN distance_m IS NOT NULL AND verified = 0 THEN 1 ELSE 0 END), 0) AS far"
        " FROM checkpoint_scans WHERE shift_id = ?",
        (shift_id,),
    ) or {}
    last_scan = row(
        "SELECT s.scanned_at, s.verified, c.name AS checkpoint_name FROM checkpoint_scans s"
        " JOIN checkpoints c ON c.id = s.checkpoint_id WHERE s.shift_id = ?"
        " ORDER BY s.scanned_at DESC, s.id DESC LIMIT 1",
        (shift_id,),
    )
    incidents = rows("SELECT id, kind, status, created_at FROM incidents WHERE shift_id = ?"
                     " ORDER BY created_at, id", (shift_id,))
    awake = {"ok": 0, "missed": 0, "pending": 0}
    for r in rows("SELECT status, COUNT(*) AS n FROM awake_checks WHERE shift_id = ? GROUP BY status",
                  (shift_id,)):
        awake[r["status"]] = r["n"]
    end_distance = None
    if not is_open:
        end_distance = distance_m(shift["end_lat"], shift["end_lon"],
                                  shift["object_lat"], shift["object_lon"])
    return {
        "shift": shift,
        "is_open": is_open,
        "duration": duration,
        "scans_total": stats.get("total", 0) or 0,
        "scans_unique": stats.get("uniq", 0) or 0,
        "scans_verified": stats.get("verified", 0) or 0,
        "scans_far": stats.get("far", 0) or 0,
        "last_scan": last_scan,
        "progress": round_progress(shift_id, now=t) if is_open else None,
        "incidents": incidents,
        "awake": awake,
        "end_distance_m": end_distance,
    }


# ---------- форматирование чисел (без HTML) ----------

def fmt_distance(d: float | None) -> str:
    if d is None:
        return "нет данных"
    if d < 1000:
        return f"{round(d)} м"
    return f"{d / 1000:.1f} км".replace(".", ",")


def fmt_duration(td: timedelta) -> str:
    minutes = int(td.total_seconds() // 60)
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h} ч {m} мин"
    if h:
        return f"{h} ч"
    return f"{m} мин"
