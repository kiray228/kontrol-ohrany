"""Тестовая БД для модуля отчётов: временный файл через DB_PATH и данные с заранее известными итогами.

Импортировать ДО ``shared``: модуль сам выставляет DB_PATH во временную папку.
"""
from __future__ import annotations

import atexit
import os
import shutil
import tempfile
from pathlib import Path

TMP_DIR = Path(tempfile.mkdtemp(prefix="oxrana_reports_test_"))
atexit.register(shutil.rmtree, TMP_DIR, ignore_errors=True)
DB_FILE = TMP_DIR / "test.db"
os.environ["DB_PATH"] = str(DB_FILE)
os.environ["MEDIA_DIR"] = str(TMP_DIR / "media")

from shared import config as _config  # noqa: E402
from shared import db as _db  # noqa: E402

# Если shared уже был импортирован другим тестом с другой БД — переключаем settings на свою.
_ORIG_DB = _config.settings.db_path
_ORIG_MEDIA = _config.settings.media_dir


def use_test_db() -> None:
    object.__setattr__(_config.settings, "db_path", DB_FILE)
    object.__setattr__(_config.settings, "media_dir", TMP_DIR / "media")


def restore_db() -> None:
    object.__setattr__(_config.settings, "db_path", _ORIG_DB)
    object.__setattr__(_config.settings, "media_dir", _ORIG_MEDIA)


def cleanup() -> None:
    restore_db()
    shutil.rmtree(TMP_DIR, ignore_errors=True)


def reset() -> None:
    """Пустая БД со схемой."""
    use_test_db()
    TMP_DIR.mkdir(parents=True, exist_ok=True)   # другой модуль тестов мог уже убрать папку
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(DB_FILE) + suffix)
        if p.exists():
            p.unlink()
    _db.init_db()


def ex(sql: str, params: tuple = ()) -> int:
    return _db.execute(sql, params)


def obj(name: str, *, radius: int = 300, interval: int = 120, client: str = "ООО «Клиент»",
        address: str = "г. Алматы, ул. Тестовая, 1", coords: bool = True) -> int:
    lat, lon = (43.2, 76.9) if coords else (None, None)
    return ex("INSERT INTO objects (name, address, client_name, client_contact, lat, lon, radius_m,"
              " round_interval_min) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
              (name, address, client, "+7 700 000 00 00", lat, lon, radius, interval))


def cp(object_id: int, name: str, active: int = 1) -> int:
    return ex("INSERT INTO checkpoints (object_id, name, code, active) VALUES (?, ?, ?, ?)",
              (object_id, name, _db.new_code(), active))


def guard(name: str, object_id: int | None = None) -> int:
    return ex("INSERT INTO guards (full_name, object_id) VALUES (?, ?)", (name, object_id))


def shift(guard_id: int, object_id: int, started: str, ended: str | None,
          distance: float | None = 10.0) -> int:
    return ex("INSERT INTO shifts (guard_id, object_id, started_at, ended_at, start_distance_m)"
              " VALUES (?, ?, ?, ?, ?)", (guard_id, object_id, started, ended, distance))


AUTO = object()


def scan(shift_id: int | None, guard_id: int, checkpoint_id: int, at: str, verified: int = 1, *,
         lat: float | None = 43.2, distance=AUTO) -> int:
    """Отметка точки. По умолчанию охранник прислал координаты и расстояние посчитано.

    lat=None — охранник не прислал координаты; distance=None при lat — «непроверяемая»
    отметка (нет координат ни у точки, ни у объекта).
    """
    if distance is AUTO:
        distance = (5.0 if verified else 250.0) if lat is not None else None
    return ex("INSERT INTO checkpoint_scans (shift_id, guard_id, checkpoint_id, scanned_at, lat, lon,"
              " distance_m, verified) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
              (shift_id, guard_id, checkpoint_id, at, lat, None if lat is None else 76.9,
               distance, verified))


def awake(shift_id: int, guard_id: int, sent: str, status: str, deadline: str | None = None) -> int:
    return ex("INSERT INTO awake_checks (shift_id, guard_id, sent_at, deadline_at, status)"
              " VALUES (?, ?, ?, ?, ?)", (shift_id, guard_id, sent, deadline or sent, status))


def incident(guard_id: int, object_id: int, at: str, kind: str, status: str = "new",
             text: str = "", shift_id: int | None = None, resolution: str | None = None) -> int:
    return ex("INSERT INTO incidents (shift_id, guard_id, object_id, created_at, kind, text, status,"
              " resolution, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
              (shift_id, guard_id, object_id, at, kind, text, status, resolution,
               at if status == "closed" else None))


def seed_known() -> dict:
    """Набор данных с заранее посчитанными итогами (см. test_stats.py).

    Объект A (id=a): радиус 300 м, интервал 120 мин, 5 активных точек + 1 отключённая
    (нужно 4 точки на окно). Период 2026-11-01..2026-11-02 (48 ч).
    """
    reset()
    a = obj("Склад «Альфа»")
    b = obj("Офис «Бета»")          # без точек обхода
    c = obj("Пустой объект")
    cps = [cp(a, f"Точка {i}") for i in range(1, 6)]
    cp_off = cp(a, "Старая точка", active=0)
    g1, g2, g3 = guard("Иванов Иван Иванович", a), guard("Петров Пётр Петрович", a), guard("Сидоров Семён", a)
    g4, g5 = guard("Алиев Арман", b), guard("Бекова Бибигуль", b)
    g6 = guard("Без смен Борис")                     # нет смен — не попадает в рейтинг
    g7 = guard("Вне периода Василий", a)              # смена только вне периода

    # s0: начата до периода, в период попадает 00:00–02:00 (1 окно 00–02, выполнено)
    s0 = shift(g3, a, "2026-10-31 22:00:00", "2026-11-01 02:00:00", 10)
    for k in range(4):
        scan(s0, g3, cps[k], f"2026-11-01 00:{30 + k}:00")
    scan(s0, g3, cps[0], "2026-10-31 23:00:00")  # до периода — не считается

    # s1: G1, 08:00–20:00, 6 окон: выполнено 1, 2, 5 -> 3 из 6
    s1 = shift(g1, a, "2026-11-01 08:00:00", "2026-11-01 20:00:00", 50)
    for k in range(5):                                         # окно 08–10: 5 точек
        scan(s1, g1, cps[k], f"2026-11-01 08:{10 + k}:00")
    for k in range(4):                                         # окно 10–12: 4 точки
        scan(s1, g1, cps[k], f"2026-11-01 10:{10 + k}:00")
    for k in range(3):                                         # окно 12–14: 3 точки (одна без гео)
        scan(s1, g1, cps[k], f"2026-11-01 12:{10 + k}:00", verified=0 if k == 2 else 1)
    for k in range(3):                                         # окно 14–16: 3 активные + отключённая
        scan(s1, g1, cps[k], f"2026-11-01 14:{10 + k}:00")
    scan(s1, g1, cp_off, "2026-11-01 14:20:00")
    for k, cid in enumerate([cps[0], cps[0], cps[1], cps[2], cps[3]]):  # окно 16–18: 4 разные
        scan(s1, g1, cid, f"2026-11-01 16:{10 + k}:00")
    # окно 18–20: пусто
    awake(s1, g1, "2026-11-01 19:00:00", "pending", "2026-11-01 19:05:00")  # просрочена -> пропуск

    # s2: G2, 20:00–08:00, далеко (500 м), 6 окон все выполнены, по одной отметке без гео
    s2 = shift(g2, a, "2026-11-01 20:00:00", "2026-11-02 08:00:00", 500)
    for w in range(6):
        hour = (20 + 2 * w) % 24
        day = "01" if 20 + 2 * w < 24 else "02"
        for k in range(4):
            scan(s2, g2, cps[k], f"2026-11-{day} {hour:02d}:{10 + k}:00", verified=0 if k == 0 else 1)
    for at in ("2026-11-01 23:00:00", "2026-11-02 01:00:00", "2026-11-02 03:00:00"):
        awake(s2, g2, at, "ok")
    awake(s2, g2, "2026-11-02 05:00:00", "missed")
    # срок ответа истекал после сдачи смены s1 (20:00) — такие проверки не учитываются
    awake(s1, g1, "2026-11-01 19:58:00", "missed", "2026-11-01 20:03:00")
    awake(s1, g1, "2026-11-01 19:59:00", "pending", "2026-11-01 20:04:00")

    # s3: G1, 08:00–13:00 без координат; 2 полных окна (хвост 12–13 не считается);
    # отметки без shift_id — привязываются по охраннику/объекту/времени
    s3 = shift(g1, a, "2026-11-02 08:00:00", "2026-11-02 13:00:00", None)
    for k in range(4):
        scan(None, g1, cps[k], f"2026-11-02 08:{10 + k}:00")
        scan(None, g1, cps[k], f"2026-11-02 10:{10 + k}:00")
    scan(None, g1, cps[4], "2026-11-02 12:30:00")

    # объект B: две одновременные смены 08–20 и 12–22 -> под охраной 14 ч, чел.-ч 22
    s4 = shift(g4, b, "2026-11-01 08:00:00", "2026-11-01 20:00:00", 20)
    s5 = shift(g5, b, "2026-11-01 12:00:00", "2026-11-01 22:00:00", 20)
    # вне периода
    shift(g7, a, "2026-11-05 08:00:00", "2026-11-05 20:00:00", 10)

    # происшествия объекта A: 3 в периоде (1 не закрыто), 1 после периода; 1 на объекте B
    incident(g1, a, "2026-11-01 15:00:00", "theft", "closed", "Пропала коробка <A&B>", s1,
             resolution="Найдена на складе")
    incident(g2, a, "2026-11-02 02:00:00", "sos", "in_work", "Нажата тревожная кнопка", s2)
    incident(g2, a, "2026-11-02 03:00:00", "damage", "closed", "Разбито стекло", s2)
    incident(g1, a, "2026-11-03 10:00:00", "fire", "new", "После периода")
    incident(g4, b, "2026-11-01 13:00:00", "tech", "new", "Не работает шлагбаум", s4)
    return dict(a=a, b=b, c=c, cps=cps, cp_off=cp_off, g1=g1, g2=g2, g3=g3, g4=g4, g5=g5,
                g6=g6, g7=g7, s0=s0, s1=s1, s2=s2, s3=s3, s4=s4, s5=s5)
