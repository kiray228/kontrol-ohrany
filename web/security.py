"""Защита входа: ограничение перебора пароля и список действующих сессий (выход отзывает cookie)."""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from collections import deque
from pathlib import Path

from shared.config import settings

SESSION_MAX_AGE = 12 * 3600  # вход действует 12 часов

# Символы, недопустимые в именах файлов Windows. «:» ещё и открывает альтернативные потоки NTFS
# (file.jpg::$DATA, file:Zone.Identifier) — такие пути к файлам панели не нужны вовсе.
_BAD_PATH_CHARS = set(':<>"|?*') | {chr(c) for c in range(32)}


def unsafe_file_path(path: str) -> bool:
    return any(ch in _BAD_PATH_CHARS for ch in path)


# ---------- перебор пароля ----------

class LoginLimiter:
    """Неудачные входы: по IP и общий счётчик за скользящее окно.

    5 неудач с одного IP за 5 минут — этот IP блокируется на 5 минут.
    30 неудач со всех адресов за 5 минут — вход закрыт для всех на 5 минут (распределённый перебор).
    Успешный вход сбрасывает счётчик своего IP.
    Хранится в памяти процесса: после перезапуска панели счётчики обнуляются.
    """

    def __init__(self, per_ip: int = 5, total: int = 30, window_s: int = 300, block_s: int = 300,
                 clock=time.monotonic):
        self.per_ip, self.total, self.window_s, self.block_s = per_ip, total, window_s, block_s
        self.clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._fails: dict[str, deque] = {}
            self._all: deque = deque()
            self._blocked: dict[str, float] = {}
            self._blocked_all = 0.0

    def _trim(self, q: deque, now: float) -> None:
        while q and q[0] <= now - self.window_s:
            q.popleft()

    def retry_after(self, ip: str) -> int:
        """Сколько секунд ещё ждать (0 — можно пробовать)."""
        with self._lock:
            now = self.clock()
            until = max(self._blocked.get(ip, 0.0), self._blocked_all)
            return max(0, int(until - now + 0.999))

    def failure(self, ip: str) -> None:
        with self._lock:
            now = self.clock()
            q = self._fails.setdefault(ip, deque())
            q.append(now)
            self._all.append(now)
            self._trim(q, now)
            self._trim(self._all, now)
            if len(q) >= self.per_ip:
                self._blocked[ip] = now + self.block_s
                q.clear()
            if len(self._all) >= self.total:
                self._blocked_all = now + self.block_s
                self._all.clear()
            if len(self._fails) > 10000:  # не копим память на случай перебора с тысяч адресов
                self._fails = {k: v for k, v in self._fails.items() if v}

    def success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._blocked.pop(ip, None)


login_limiter = LoginLimiter()


# ---------- действующие сессии ----------

class SessionStore:
    """Идентификаторы действующих входов с временем истечения, в JSON-файле рядом с БД.

    Cookie подписана, но её копия жила бы до 12 часов и после «Выйти». Теперь в cookie лежит sid,
    а выход удаляет его отсюда — старая cookie сразу перестаёт работать. Файл переживает перезапуск
    панели; если его удалить, все входы сбрасываются (безопасная сторона).
    """

    def __init__(self, path_fn=None):
        self._path_fn = path_fn or (lambda: Path(str(settings.db_path) + ".web-sessions.json"))
        self._lock = threading.Lock()
        self._cache: tuple[str, float, dict[str, float]] | None = None  # (путь, mtime, данные)

    def _path(self) -> Path:
        return self._path_fn()

    def _read(self) -> dict[str, float]:
        path = self._path()
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return {}
        if self._cache and self._cache[0] == str(path) and self._cache[1] == mtime:
            return self._cache[2]
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = {str(k): float(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except (OSError, ValueError, TypeError, AttributeError):
            data = {}
        self._cache = (str(path), mtime, data)
        return data

    def _write(self, data: dict[str, float]) -> None:
        path = self._path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
        self._cache = None

    def create(self) -> str:
        sid = secrets.token_urlsafe(24)
        with self._lock:
            now = time.time()
            data = {k: v for k, v in self._read().items() if v > now}
            data[sid] = now + SESSION_MAX_AGE
            self._write(data)
        return sid

    def valid(self, sid: object) -> bool:
        if not isinstance(sid, str) or not sid:
            return False
        with self._lock:
            exp = self._read().get(sid)
        return bool(exp and exp > time.time())

    def revoke(self, sid: object) -> None:
        if not isinstance(sid, str):
            return
        with self._lock:
            data = dict(self._read())
            if data.pop(sid, None) is not None:
                self._write(data)

    def revoke_all(self) -> None:
        with self._lock:
            self._write({})


session_store = SessionStore()


def https_only() -> bool:
    """WEB_HTTPS=1 в .env — панель работает за HTTPS, cookie ставится с флагом Secure."""
    return os.environ.get("WEB_HTTPS", "").strip().lower() in ("1", "true", "yes", "on")
