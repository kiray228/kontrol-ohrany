"""Доступ к БД SQLite и общие утилиты. Используется ботом, веб-панелью и отчётами."""
from __future__ import annotations

import math
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Iterator

from .config import settings

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
TIME_FMT = "%Y-%m-%d %H:%M:%S"
DATE_FMT = "%Y-%m-%d"


# ---------- время ----------

def now() -> str:
    """Текущее локальное время строкой 'YYYY-MM-DD HH:MM:SS' (формат всех дат в БД)."""
    return datetime.now().strftime(TIME_FMT)


def fmt(dt: datetime) -> str:
    return dt.strftime(TIME_FMT)


def parse(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.strptime(value[:19], TIME_FMT)


# ---------- соединение ----------
#
# Открытие соединения SQLite на Windows стоит несколько миллисекунд (антивирус, файловые блокировки),
# а на один апдейт бота приходится 10–17 запросов. Поэтому бот и веб-панель включают повторное
# использование: у каждого потока одно постоянное соединение. Вложенные `with get_conn()` идут
# в одной транзакции, коммит — при выходе из внешнего. В тестах по умолчанию соединение на запрос
# (временные базы удаляются после тестов); OXRANA_DB_REUSE=1 включает повторное использование и там.

_local = threading.local()
_reuse = os.getenv("OXRANA_DB_REUSE", "") == "1"
_all_conns: set[sqlite3.Connection] = set()
_all_lock = threading.Lock()
_dirs_ready: set[str] = set()


def enable_connection_reuse(enabled: bool = True) -> None:
    """Включить постоянное соединение на поток (вызывают bot.main и web.__main__)."""
    global _reuse
    _reuse = enabled


def connect(shared: bool = False) -> sqlite3.Connection:
    folder = str(settings.db_path.parent)
    if folder not in _dirs_ready:
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        _dirs_ready.add(folder)
    # shared=True — постоянное соединение потока; его можно закрыть из другого потока
    # (close_all_connections), поэтому без check_same_thread. Используется только своим потоком.
    conn = sqlite3.connect(settings.db_path, timeout=10, check_same_thread=not shared)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _thread_conn() -> sqlite3.Connection:
    path = str(settings.db_path)
    conn = getattr(_local, "conn", None)
    if conn is not None and (_local.path != path or conn not in _all_conns):
        # путь к базе сменился (тесты) или соединение закрыто close_all_connections()
        with _all_lock:
            _all_conns.discard(conn)
        conn.close()
        conn = None
    if conn is None:
        conn = connect(shared=True)
        _local.conn, _local.path, _local.depth = conn, path, 0
        with _all_lock:
            _all_conns.add(conn)
    return conn


def close_thread_conn() -> None:
    """Закрыть постоянное соединение текущего потока (например, перед удалением временной базы)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        with _all_lock:
            _all_conns.discard(conn)
        conn.close()
        _local.conn = None


def close_all_connections() -> None:
    """Закрыть постоянные соединения всех потоков (тесты: перед удалением временной базы)."""
    with _all_lock:
        conns = list(_all_conns)
        _all_conns.clear()
    for conn in conns:
        try:
            conn.close()
        except sqlite3.Error:
            pass


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    """with get_conn() as c: c.execute(...)  — коммит при выходе, откат при ошибке."""
    if not _reuse:
        conn = connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return

    conn = _thread_conn()
    outer = _local.depth == 0
    _local.depth += 1
    try:
        yield conn
        if outer:
            conn.commit()
    except BaseException:
        if outer:
            try:
                conn.rollback()
            except sqlite3.Error:
                close_thread_conn()  # соединение в непонятном состоянии — откроем новое
        raise
    finally:
        _local.depth -= 1


def init_db() -> None:
    """Создаёт таблицы (если их нет) и папки для медиа. Безопасно вызывать много раз."""
    with get_conn() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    settings.media_dir.mkdir(parents=True, exist_ok=True)
    for sub in ("selfies", "incidents"):
        (settings.media_dir / sub).mkdir(exist_ok=True)


def rows(sql: str, params: tuple | dict = ()) -> list[dict]:
    with get_conn() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def row(sql: str, params: tuple | dict = ()) -> dict | None:
    with get_conn() as c:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None


def execute(sql: str, params: tuple | dict = ()) -> int:
    """Выполняет INSERT/UPDATE/DELETE, возвращает lastrowid."""
    with get_conn() as c:
        cur = c.execute(sql, params)
        return cur.lastrowid


# ---------- прочее ----------

def new_code(nbytes: int = 4) -> str:
    """Случайный код для QR/приглашений: 8 hex-символов (подходит для /start-параметра)."""
    return secrets.token_hex(nbytes)


def distance_m(lat1: float | None, lon1: float | None,
               lat2: float | None, lon2: float | None) -> float | None:
    """Расстояние между точками в метрах (формула гаверсинусов). None, если координат нет."""
    if None in (lat1, lon1, lat2, lon2):
        return None
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
