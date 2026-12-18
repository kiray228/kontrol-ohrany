"""Логика фонового контроля смен: запросы к БД, расчёты времени и тексты сообщений.

ВЛАДЕЛЕЦ: сессия «Контроль и проверки». См. CONTRACT.md.

Здесь нет обращений к Telegram, только БД и время. Текущее время всегда передаётся
параметром `now` (naive datetime, локальное время), поэтому всё проверяется в тестах
без ожидания. Цикл и обработчики бота живут в bot/watch.py.
"""
from __future__ import annotations

import json
import logging
import os
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from html import escape
from pathlib import Path

from shared.alerts import add_alert
from shared.config import settings
from shared.db import execute, fmt, get_conn, parse, row, rows

log = logging.getLogger(__name__)

LICENSE_WARN_DAYS = 30      # предупреждать, если до конца удостоверения осталось столько дней или меньше
LICENSE_REPEAT_DAYS = 7     # не повторять тревогу по одному охраннику чаще, чем раз в N дней
LICENSE_CHECK_HOUR = 9      # проверка удостоверений: первый тик после 09:00
TG_TEXT_LIMIT = 4000        # запас до лимита Telegram (4096 символов)
REMINDER_POINTS_MAX = 10    # сколько точек перечислять в напоминании об обходе (как в guard_texts)
REMINDER_NAME_MAX = 60      # и до скольких символов обрезать название точки

AWAKE_TIMEOUT_TEXT = "⌛ Время вышло, диспетчер уведомлён"

# Результаты ответа охранника на проверку (answer_check)
ANSWER_OK = "ok"                  # принято
ANSWER_LATE = "late"              # проверка ещё pending, но дедлайн прошёл
ANSWER_MISSED = "missed"          # уже отмечена как пропущенная
ANSWER_ALREADY_OK = "already_ok"  # уже подтверждена
ANSWER_NOT_OWNER = "not_owner"    # нажал не тот, кому адресована проверка
ANSWER_NOT_FOUND = "not_found"
ANSWER_CANCELLED = "cancelled"    # смену сдали до ответа (см. guard_service.end_shift)
AWAKE_CANCELLED_TEXT = "☑️ Смена сдана, проверка отменена."


# ---------- время ----------

def is_all_day(window: tuple[int, int]) -> bool:
    """Окно на все сутки: '0-24', '0-0', '22-22'."""
    start, end = window
    return start % 24 == end % 24


def in_window(now: datetime, window: tuple[int, int]) -> bool:
    """Попадает ли час `now` в окно (start, end). Окно может переходить через полночь: (22, 6)."""
    if is_all_day(window):
        return True
    start, end = window
    h = now.hour
    if start < end:
        return start <= h < end
    return h >= start or h < end


def window_start(now: datetime, window: tuple[int, int]) -> datetime | None:
    """Начало текущего окна, внутри которого находится `now`. None для круглосуточного окна."""
    if is_all_day(window):
        return None
    start, end = window
    start_dt = now.replace(hour=start % 24, minute=0, second=0, microsecond=0)
    if start < end or now.hour >= start:
        return start_dt
    return start_dt - timedelta(days=1)  # окно через полночь, сейчас уже после полуночи


def hm(dt: datetime, now: datetime | None = None) -> str:
    """'03:12', а если `dt` не сегодня — '16.12 23:40'."""
    if now is not None and dt.date() != now.date():
        return dt.strftime("%d.%m %H:%M")
    return dt.strftime("%H:%M")


def raise_alert(kind: str, text: str, at: datetime, **kwargs) -> int:
    """add_alert() со временем `at` вместо текущих часов.

    shared.alerts.add_alert() всегда ставит created_at = now(). Фоновые проверки считают
    идемпотентность по created_at относительно своего `now`, поэтому время выравниваем.
    """
    alert_id = add_alert(kind, text, **kwargs)
    execute("UPDATE alerts SET created_at = ? WHERE id = ?", (fmt(at), alert_id))
    return alert_id


# ФИО, объект и телефон обрезаются, чтобы одно событие всегда было коротким сообщением:
# резать по 4096 приходится только сводки, а они построчные (HTML-теги не рвутся).
NAME_MAX = 100
PHONE_MAX = 40


def _who(item: dict) -> str:
    return f"{clip(item['full_name'], NAME_MAX)} ({clip(item['object_name'], NAME_MAX)})"


def _who_html(item: dict) -> str:
    return (f"<b>{escape(clip(item['full_name'], NAME_MAX))}</b>"
            f" ({escape(clip(item['object_name'], NAME_MAX))})")


def _phone_line(item: dict) -> str:
    phone = clip(item.get("phone"), PHONE_MAX)
    return f"\n📞 {escape(phone)}" if phone else ""


# ---------- проверка бодрствования: кандидаты и план ----------

_CANDIDATES_SQL = """
SELECT s.id AS shift_id, s.guard_id, s.object_id, s.started_at,
       g.full_name, g.phone, g.tg_user_id, o.name AS object_name,
       (SELECT MAX(c.sent_at) FROM awake_checks c WHERE c.shift_id = s.id) AS last_check_at,
       EXISTS (SELECT 1 FROM awake_checks c
               WHERE c.shift_id = s.id AND c.status = 'pending') AS has_pending
  FROM shifts s
  JOIN guards g ON g.id = s.guard_id
  JOIN objects o ON o.id = s.object_id
 WHERE s.ended_at IS NULL AND g.tg_user_id IS NOT NULL AND g.active = 1
"""


def awake_candidates(guard_id: int | None = None) -> list[dict]:
    """Открытые смены охранников, привязанных к Telegram, с последней проверкой и флагом pending."""
    sql, params = _CANDIDATES_SQL, ()
    if guard_id is not None:
        sql += " AND s.guard_id = ?"
        params = (guard_id,)
    return rows(sql + " ORDER BY s.id", params)


@dataclass
class PlannedCheck:
    base: datetime   # от какого момента отсчитан интервал
    due: datetime    # когда отправить проверку


class AwakePlanner:
    """План следующей проверки для каждой смены. Хранится в памяти, после перезапуска
    пересчитывается из БД (последняя проверка смены, начало смены, начало окна)."""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self.plan: dict[int, PlannedCheck] = {}

    @staticmethod
    def base_time(candidate: dict, win_start: datetime | None) -> datetime:
        times = [parse(candidate["started_at"]), parse(candidate["last_check_at"]), win_start]
        return max(t for t in times if t is not None)

    def due(self, candidates: list[dict], now: datetime, window: tuple[int, int],
            min_interval_min: int, max_interval_min: int) -> list[dict]:
        """Обновляет план и возвращает смены, которым пора отправить проверку.

        Вызывать только когда `now` внутри окна. Смены с pending-проверкой пропускаются
        (их план пересчитается от этой проверки, когда на неё ответят или она истечёт).
        """
        lo, hi = sorted((max(0, min_interval_min), max(0, max_interval_min)))
        win_start = window_start(now, window)
        alive: set[int] = set()
        result: list[dict] = []
        for cand in candidates:
            sid = cand["shift_id"]
            alive.add(sid)
            if cand["has_pending"]:
                self.plan.pop(sid, None)
                continue
            base = self.base_time(cand, win_start)
            planned = self.plan.get(sid)
            if planned is None or planned.base != base:
                delay = timedelta(seconds=int(self.rng.uniform(lo * 60, hi * 60)))
                planned = PlannedCheck(base=base, due=base + delay)
                self.plan[sid] = planned
                log.debug("Смена %s: следующая проверка в %s", sid, fmt(planned.due))
            if now >= planned.due:
                result.append(cand)
        for sid in list(self.plan):
            if sid not in alive:
                del self.plan[sid]
        return result


# ---------- проверка бодрствования: записи ----------

_CHECK_SQL = """
SELECT c.*, g.full_name, g.phone, g.tg_user_id, s.object_id, o.name AS object_name
  FROM awake_checks c
  JOIN guards g ON g.id = c.guard_id
  JOIN shifts s ON s.id = c.shift_id
  JOIN objects o ON o.id = s.object_id
"""


def create_check(shift_id: int, guard_id: int, now: datetime, timeout_min: int) -> int | None:
    """Новая pending-проверка: sent_at = now, deadline_at = now + timeout.

    Вставка идёт одним запросом и только если смена ещё открыта и у неё нет другой
    pending-проверки. Список кандидатов фоновый цикл берёт заранее, и пока проверка уходит
    одному охраннику, другой может сдать смену; /awake_now может совпасть с плановой
    проверкой. В этих случаях проверка не создаётся и функция возвращает None.
    """
    with get_conn() as c:
        cur = c.execute(
            "INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status)"
            " SELECT ?, ?, ?, ?, 'pending'"
            " WHERE EXISTS (SELECT 1 FROM shifts WHERE id = ? AND ended_at IS NULL)"
            "   AND NOT EXISTS (SELECT 1 FROM awake_checks WHERE shift_id = ? AND status = 'pending')",
            (shift_id, guard_id, fmt(now), fmt(now + timedelta(minutes=timeout_min)), shift_id, shift_id),
        )
        # lastrowid при пустой вставке остаётся от прошлого INSERT, поэтому смотрим rowcount
        return cur.lastrowid if cur.rowcount == 1 else None


def set_message_id(check_id: int, message_id: int) -> None:
    execute("UPDATE awake_checks SET tg_message_id = ? WHERE id = ?", (message_id, check_id))


def check_details(check_id: int) -> dict | None:
    """Проверка вместе с ФИО, телефоном, tg_user_id охранника и названием объекта."""
    return row(_CHECK_SQL + " WHERE c.id = ?", (check_id,))


def expired_checks(now: datetime) -> list[dict]:
    """Pending-проверки, у которых дедлайн уже прошёл.

    Проверки закрытой смены с дедлайном после ended_at сюда не попадают: охранник сдал смену
    раньше, чем истекло время на ответ, это не пропуск (их закрывает cancel_after_shift_end).
    Если же дедлайн истёк ещё во время смены, это настоящий пропуск, и проверка остаётся здесь.
    """
    return rows(_CHECK_SQL + " WHERE c.status = 'pending' AND c.deadline_at < ?"
                " AND NOT (s.ended_at IS NOT NULL AND c.deadline_at > s.ended_at)"
                " ORDER BY c.deadline_at", (fmt(now),))


def cancel_after_shift_end() -> int:
    """pending -> cancelled для проверок закрытых смен, у которых дедлайн позже ended_at.

    Обычно такие проверки отменяет guard_service.end_shift при сдаче смены. Это страховка
    на случай, если смену закрыли другим путём или проверка появилась уже после закрытия.
    Тревоги нет. Возвращает число отменённых проверок.
    """
    with get_conn() as c:
        cur = c.execute(
            "UPDATE awake_checks SET status = 'cancelled'"
            " WHERE status = 'pending' AND EXISTS ("
            "   SELECT 1 FROM shifts s WHERE s.id = awake_checks.shift_id"
            "    AND s.ended_at IS NOT NULL AND awake_checks.deadline_at > s.ended_at)"
        )
    return cur.rowcount


def discard_check(check_id: int) -> bool:
    """Удаляет pending-проверку, которую не удалось отправить из-за временной ошибки
    (таймаут, 429, 5xx). Тревоги нет; план не сдвигается, и следующий тик пробует снова."""
    with get_conn() as c:
        cur = c.execute("DELETE FROM awake_checks WHERE id = ? AND status = 'pending'", (check_id,))
    return cur.rowcount == 1


def check_status(check_id: int) -> str | None:
    r = row("SELECT status FROM awake_checks WHERE id = ?", (check_id,))
    return r["status"] if r else None


def mark_missed(check_id: int) -> bool:
    """pending -> missed. False, если проверку уже обработали (ответ или другой тик)."""
    with get_conn() as c:
        cur = c.execute("UPDATE awake_checks SET status = 'missed' WHERE id = ? AND status = 'pending'",
                        (check_id,))
    return cur.rowcount == 1


def answer_check(check_id: int, tg_user_id: int, now: datetime,
                 accept_expired_before: datetime | None = None) -> tuple[str, dict | None]:
    """Ответ охранника на кнопку «Я на посту». Возвращает (ANSWER_*, проверка).

    accept_expired_before: время старта бота, если ответ пришёл в первые секунды после
    старта. Тогда pending-проверка с дедлайном раньше старта принимается как ok: срок истёк,
    пока бот лежал, а нажатие ждало в очереди Telegram (время нажатия Telegram не сообщает).
    """
    chk = check_details(check_id)
    if chk is None:
        return ANSWER_NOT_FOUND, None
    if chk["tg_user_id"] != tg_user_id:
        return ANSWER_NOT_OWNER, chk
    if chk["status"] == "ok":
        return ANSWER_ALREADY_OK, chk
    if chk["status"] == "missed":
        return ANSWER_MISSED, chk
    if chk["status"] == "cancelled":
        return ANSWER_CANCELLED, chk
    with get_conn() as c:
        cur = c.execute(
            "UPDATE awake_checks SET status = 'ok', answered_at = ?"
            " WHERE id = ? AND status = 'pending' AND (deadline_at >= ? OR deadline_at < ?)",
            (fmt(now), check_id, fmt(now), fmt(accept_expired_before) if accept_expired_before else ""),
        )
    if cur.rowcount == 1:
        chk.update(status="ok", answered_at=fmt(now))
        return ANSWER_OK, chk
    fresh = check_details(check_id) or chk   # пока шёл ответ, проверку мог обработать фоновый цикл
    if fresh["status"] == "ok":
        return ANSWER_ALREADY_OK, fresh
    if fresh["status"] == "missed":
        return ANSWER_MISSED, fresh
    if fresh["status"] == "cancelled":
        return ANSWER_CANCELLED, fresh
    return ANSWER_LATE, fresh


def answer_current_check(tg_user_id: int, now: datetime) -> dict | None:
    """Охранник нажал старую кнопку «Я на посту» (та проверка уже обработана или удалена после
    сбоя отправки), а у него есть текущая проверка без ответа и срок ещё не вышел. Нажатие
    показывает, что он на посту, — засчитываем текущую, иначе она уйдёт ложной тревогой.
    Возвращает засчитанную проверку или None."""
    chk = row(_CHECK_SQL + " WHERE g.tg_user_id = ? AND c.status = 'pending' AND c.deadline_at >= ?"
                           " AND s.ended_at IS NULL ORDER BY c.sent_at DESC, c.id DESC LIMIT 1",
              (tg_user_id, fmt(now)))
    if chk is None:
        return None
    with get_conn() as c:
        cur = c.execute("UPDATE awake_checks SET status = 'ok', answered_at = ?"
                        " WHERE id = ? AND status = 'pending' AND deadline_at >= ?",
                        (fmt(now), chk["id"], fmt(now)))
    if cur.rowcount != 1:
        return None
    chk.update(status="ok", answered_at=fmt(now))
    return chk


def awake_question_text(timeout_min: int) -> str:
    return f"🔔 Проверка: подтвердите, что вы на посту\nНажмите кнопку в течение {timeout_min} мин."


def awake_ok_text(at: datetime) -> str:
    return f"✅ Принято в {at:%H:%M}"


def awake_missed_texts(chk: dict, now: datetime, *, undelivered: bool = False) -> tuple[str, str]:
    """(текст тревоги для БД, HTML-сообщение диспетчеру)."""
    sent = hm(parse(chk["sent_at"]), now)
    if undelivered:
        alert = f"{_who(chk)}: проверку в {sent} не удалось доставить (бот заблокирован или недоступен)"
        disp = (f"🚨 {_who_html(chk)}: проверку в {sent} не удалось доставить — "
                f"охранник заблокировал бота или недоступен")
    else:
        alert = f"{_who(chk)} не ответил на проверку в {sent}"
        disp = f"🚨 {_who_html(chk)} не ответил на проверку в {sent}"
    return alert, disp + _phone_line(chk)


# ---------- пропущенный обход ----------

# Обход засчитывается только по отметкам с verified = 1: охранник прислал геолокацию,
# и она в радиусе точки (или объекта, если у точки нет координат). Отметка без геолокации
# (фото QR-кода, открытое из дома) и отметка далеко от места обход не продлевают.
_ROUNDS_SQL = """
SELECT s.id AS shift_id, s.guard_id, s.object_id, s.started_at,
       g.full_name, g.phone, g.tg_user_id,
       o.name AS object_name, o.round_interval_min,
       (SELECT MAX(cs.scanned_at) FROM checkpoint_scans cs
         WHERE cs.shift_id = s.id AND cs.verified = 1) AS last_scan_at,
       (SELECT cs.id FROM checkpoint_scans cs WHERE cs.shift_id = s.id AND cs.verified = 1
         ORDER BY cs.scanned_at DESC, cs.id DESC LIMIT 1) AS last_scan_id
  FROM shifts s
  JOIN guards g ON g.id = s.guard_id
  JOIN objects o ON o.id = s.object_id
 WHERE s.ended_at IS NULL AND g.active = 1
 ORDER BY s.id
"""


def checkpoint_names(object_id: int) -> list[str]:
    return [r["name"] for r in rows(
        "SELECT name FROM checkpoints WHERE object_id = ? AND active = 1 ORDER BY sort_order, id",
        (object_id,))]


def find_missed_rounds(now: datetime, grace_min: int) -> list[dict]:
    """Открытые смены, где обход просрочен и тревоги round_missed после последней отметки ещё нет.

    last = последняя ПОДТВЕРЖДЁННАЯ отметка этой смены (verified = 1, то есть геолокация
    получена и попала в радиус) или начало смены. Строгий вариант выбран сознательно:
    отметки без геолокации и отметки далеко от точки обход не засчитывают, иначе охранник
    закрывает обход, открывая cp_-ссылку с фото QR-кода из дома. Следствие: на объекте,
    у которого нет координат ни у точек, ни у самого объекта, подтверждённых отметок не
    бывает, и тревога будет каждый интервал. Координаты таким объектам нужно заполнить.

    Деактивированные охранники (g.active = 0) не проверяются. Объекты без активных точек
    пропускаются: охраннику нечего сканировать.
    """
    result = []
    for s in rows(_ROUNDS_SQL):
        interval = s["round_interval_min"] or 0
        last = parse(s["last_scan_at"]) or parse(s["started_at"])
        if interval <= 0 or last is None:
            continue
        if now - last <= timedelta(minutes=interval + grace_min):
            continue
        if row("SELECT 1 AS x FROM alerts WHERE kind = 'round_missed' AND shift_id = ?"
               " AND created_at >= ? LIMIT 1", (s["shift_id"], fmt(last))):
            continue
        cps = checkpoint_names(s["object_id"])
        if not cps:
            continue
        s.update(last_at=last, checkpoints=cps)
        result.append(s)
    return result


def round_texts(item: dict, now: datetime) -> tuple[str, str, str]:
    """(текст тревоги для БД, HTML диспетчеру, HTML-напоминание охраннику)."""
    interval = item["round_interval_min"]
    when = hm(item["last_at"], now)
    since = (f"последняя подтверждённая отметка в {when}" if item["last_scan_at"]
             else f"с начала смены в {when} ни одной подтверждённой отметки")
    alert = f"{_who(item)}: пропущен обход — {since}, обход нужен раз в {interval} мин."
    disp = (f"⚠️ {_who_html(item)} пропустил обход: {since}, обход нужен раз в {interval} мин."
            + _phone_line(item))
    names = item["checkpoints"]
    shown = names[:REMINDER_POINTS_MAX]
    points = "\n".join(f"{i}. {escape(clip(name, REMINDER_NAME_MAX))}" for i, name in enumerate(shown, 1))
    if len(names) > len(shown):
        points += f"\n… и ещё {len(names) - len(shown)}"
    guard = (f"📍 Пора сделать обход\nОтсканируйте метки на точках:\n{points}\n"
             "После каждой метки отправьте геолокацию, без неё отметка не засчитывается.")
    return alert, disp, guard


def record_round_missed(item: dict, now: datetime) -> int:
    alert, _, _ = round_texts(item, now)
    return raise_alert("round_missed", alert, now, object_id=item["object_id"],
                       guard_id=item["guard_id"], shift_id=item["shift_id"],
                       ref_id=item["last_scan_id"])


# ---------- удостоверения ----------

def parse_license_date(value: str | None) -> date | None:
    """'YYYY-MM-DD' (по схеме); на всякий случай понимает и 'ДД.ММ.ГГГГ'."""
    value = (value or "").strip()
    for f in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value[:10], f).date()
        except ValueError:
            continue
    return None


def find_expiring_licenses(now: datetime, warn_days: int = LICENSE_WARN_DAYS,
                           repeat_days: int = LICENSE_REPEAT_DAYS) -> list[dict]:
    """Активные охранники с удостоверением, истекающим в ближайшие `warn_days` дней или уже
    просроченным, по которым не было тревоги license_expiring последние `repeat_days` дней."""
    today = now.date()
    since = fmt(now - timedelta(days=repeat_days))
    result = []
    for g in rows("SELECT id AS guard_id, full_name, phone, object_id, license_until FROM guards"
                  " WHERE active = 1 AND license_until IS NOT NULL AND TRIM(license_until) <> ''"
                  " ORDER BY full_name"):
        until = parse_license_date(g["license_until"])
        if until is None:
            log.warning("Охранник %s: не разобрать срок удостоверения %r", g["guard_id"], g["license_until"])
            continue
        if (until - today).days > warn_days:
            continue
        if row("SELECT 1 AS x FROM alerts WHERE kind = 'license_expiring' AND guard_id = ?"
               " AND created_at >= ? LIMIT 1", (g["guard_id"], since)):
            continue
        g.update(until=until, days_left=(until - today).days)
        result.append(g)
    result.sort(key=lambda g: (g["until"], g["full_name"]))
    return result


def license_status(item: dict) -> str:
    until = item["until"].strftime("%d.%m.%Y")
    days = item["days_left"]
    if days < 0:
        return f"срок истёк {until}"
    if days == 0:
        return f"истекает сегодня ({until})"
    return f"истекает {until} (через {days} дн.)"


def record_license_alert(item: dict, now: datetime) -> int:
    text = f"Удостоверение охранника {clip(item['full_name'], NAME_MAX)}: {license_status(item)}"
    return raise_alert("license_expiring", text, now, object_id=item["object_id"],
                       guard_id=item["guard_id"])


def license_summary_text(items: list[dict]) -> str:
    lines = [f"• <b>{escape(clip(i['full_name'], NAME_MAX))}</b> — {license_status(i)}" for i in items]
    return "🪪 <b>Удостоверения охранников</b>\n" + "\n".join(lines)


# ---------- очередь сообщений диспетчеру (dispatch_outbox) ----------

OUTBOX_MAX_AGE = timedelta(days=1)  # дольше суток не повторяем: событие уже неактуально
OUTBOX_BATCH = 20                   # сколько отложенных сообщений отправлять за один тик
_ERROR_MAX = 500


def outbox_add(text: str, event_at: datetime, error: str, *, failed: bool = False) -> int:
    """Сообщение, которое не удалось отправить диспетчеру. failed=True — Telegram отверг сам
    текст, повторять бессмысленно (запись остаётся для разбора)."""
    return execute(
        "INSERT INTO dispatch_outbox (created_at, text, status, attempts, last_error) VALUES (?, ?, ?, 1, ?)",
        (fmt(event_at), text, "failed" if failed else "pending", error[:_ERROR_MAX]),
    )


def outbox_has_pending() -> bool:
    return row("SELECT 1 AS x FROM dispatch_outbox WHERE status = 'pending' LIMIT 1") is not None


def outbox_expire(now: datetime) -> int:
    """pending старше суток -> expired. Возвращает число таких сообщений."""
    with get_conn() as c:
        cur = c.execute("UPDATE dispatch_outbox SET status = 'expired'"
                        " WHERE status = 'pending' AND created_at < ?", (fmt(now - OUTBOX_MAX_AGE),))
    return cur.rowcount


def outbox_due(limit: int = OUTBOX_BATCH) -> list[dict]:
    """Отложенные сообщения в порядке появления."""
    return rows("SELECT * FROM dispatch_outbox WHERE status = 'pending' ORDER BY id LIMIT ?", (limit,))


def outbox_mark_sent(item_id: int, now: datetime) -> None:
    execute("UPDATE dispatch_outbox SET status = 'sent', sent_at = ?, attempts = attempts + 1 WHERE id = ?",
            (fmt(now), item_id))


def outbox_mark_error(item_id: int, error: str, *, failed: bool = False) -> None:
    execute("UPDATE dispatch_outbox SET attempts = attempts + 1, last_error = ?,"
            " status = CASE WHEN ? THEN 'failed' ELSE status END WHERE id = ?",
            (error[:_ERROR_MAX], int(failed), item_id))


def delayed_text(text: str, event_at: datetime, now: datetime) -> str:
    return f"{text}\n\n<i>(доставлено с задержкой, событие в {hm(event_at, now)})</i>"


# ---------- прочее ----------

def clip(value: str | None, limit: int) -> str:
    """Обрезает строку до limit символов с «…» на конце (без экранирования)."""
    value = (value or "").strip()
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def split_message(text: str, limit: int = TG_TEXT_LIMIT) -> list[str]:
    """Режет длинный текст на части по строкам, чтобы влезть в лимит Telegram."""
    if len(text) <= limit:
        return [text]
    parts, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            parts.append(current)
            current = line
        else:
            current = candidate
    if current:
        parts.append(current)
    return parts


def default_state_path() -> Path:
    return settings.db_path.with_name("watch_state.json")


class DailyState:
    """Маленький JSON-файл рядом с БД: что уже сделано сегодня (например, утренняя сводка),
    чтобы перезапуск бота не дублировал сообщения диспетчеру."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else default_state_path()
        try:
            self.data: dict = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(self.data, dict):
                self.data = {}
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value) -> None:
        self.data[key] = value
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            log.warning("Не удалось сохранить %s", self.path, exc_info=True)
