"""Общие помощники веб-панели: шаблоны, форматирование дат по-русски, подписи, разбор форм, QR."""
from __future__ import annotations

import hmac
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import qrcode
import qrcode.image.svg
from fastapi import Request
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.convertors import Convertor, register_url_convertor
from qrcode.constants import ERROR_CORRECT_Q

from shared.alerts import KINDS as ALERT_KINDS
from shared.config import deep_link, settings
from shared.db import row

class IdConvertor(Convertor):
    """{name:id} в пути: целое 1..10^18. Слишком длинные числа не совпадают с маршрутом -> 404."""
    regex = "[0-9]{1,18}"

    def convert(self, value: str) -> int:
        return int(value)

    def to_string(self, value: int) -> str:
        return str(int(value))


register_url_convertor("id", IdConvertor())

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

# ---------- подписи ----------

INCIDENT_KINDS = {
    "sos": "SOS",
    "intruder": "Посторонние",
    "theft": "Кража",
    "damage": "Повреждение имущества",
    "fire": "Пожар / задымление",
    "conflict": "Конфликт",
    "tech": "Техническая неисправность",
    "other": "Другое",
}

INCIDENT_STATUS = {"new": "Новое", "in_work": "В работе", "closed": "Закрыто"}
INCIDENT_STATUS_TONE = {"new": "bad", "in_work": "warn", "closed": "ok"}

ROLES = {"guard": "Охранник", "senior": "Старший смены"}

SEVERITY_TONE = {"critical": "bad", "warning": "warn", "info": "info"}

AWAKE_STATUS = {"ok": "ответил", "missed": "нет ответа", "pending": "ожидает ответа",
                "cancelled": "отменена (смена сдана)"}

MEDIA_LABELS = {"photo": "Фото", "video": "Видео", "voice": "Голосовое"}


def alert_kind_label(kind: str | None) -> str:
    return ALERT_KINDS.get(kind or "", kind or "")


def incident_kind_label(kind: str | None) -> str:
    return INCIDENT_KINDS.get(kind or "", kind or "—")


# ---------- даты и время ----------

TIME_FMT = "%Y-%m-%d %H:%M:%S"


def to_dt(value: Any) -> datetime | None:
    """Строка из БД ('YYYY-MM-DD HH:MM:SS' или 'YYYY-MM-DD'), date или datetime -> datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    s = str(value).strip().replace("T", " ")
    for fmt_, n in ((TIME_FMT, 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        if len(s) >= n:
            try:
                return datetime.strptime(s[:n], fmt_)
            except ValueError:
                continue
    return None


def fmt_dt(value: Any) -> str:
    d = to_dt(value)
    return d.strftime("%d.%m.%Y %H:%M") if d else "—"


def fmt_date(value: Any) -> str:
    d = to_dt(value)
    return d.strftime("%d.%m.%Y") if d else "—"


def fmt_time(value: Any) -> str:
    d = to_dt(value)
    return d.strftime("%H:%M") if d else "—"


def fmt_short(value: Any) -> str:
    """Сегодня — только время, вчера — «вчера 23:10», иначе полная дата."""
    d = to_dt(value)
    if not d:
        return "—"
    today = date.today()
    if d.date() == today:
        return d.strftime("%H:%M")
    if d.date() == today - timedelta(days=1):
        return "вчера " + d.strftime("%H:%M")
    return d.strftime("%d.%m.%Y %H:%M")


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def fmt_minutes(minutes: float | int | None) -> str:
    if minutes is None:
        return "—"
    m = max(0, int(round(minutes)))
    h, mm = divmod(m, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d} {plural(d, 'день', 'дня', 'дней')} {h} ч" if h else f"{d} {plural(d, 'день', 'дня', 'дней')}"
    if h and mm:
        return f"{h} ч {mm} мин"
    if h:
        return f"{h} ч"
    return f"{mm} мин"


def minutes_between(start: Any, end: Any = None) -> float | None:
    a = to_dt(start)
    b = to_dt(end) if end else datetime.now()
    if not a or not b:
        return None
    return (b - a).total_seconds() / 60


def fmt_duration(start: Any, end: Any = None) -> str:
    return fmt_minutes(minutes_between(start, end))


def fmt_ago(value: Any) -> str:
    d = to_dt(value)
    if not d:
        return "—"
    minutes = (datetime.now() - d).total_seconds() / 60
    if minutes < 1:
        return "только что"
    if minutes < 60 * 24:
        return fmt_minutes(minutes) + " назад"
    return fmt_dt(d)


def fmt_dist(meters: float | None) -> str:
    if meters is None:
        return "—"
    if meters < 1000:
        return f"{int(round(meters))} м"
    return f"{meters / 1000:.1f} км".replace(".", ",")


def days_left(value: Any) -> int | None:
    d = to_dt(value)
    if not d:
        return None
    return (d.date() - date.today()).days


def license_state(value: Any) -> tuple[str, str]:
    """(тон, подпись) для срока удостоверения: bad — просрочено, warn — меньше 30 дней."""
    left = days_left(value)
    if left is None:
        return "off", "не указан"
    if left < 0:
        return "bad", f"просрочено {fmt_date(value)}"
    if left < 30:
        return "warn", f"до {fmt_date(value)} · {left} {plural(left, 'день', 'дня', 'дней')}"
    return "ok", f"до {fmt_date(value)}"


def iso_date(value: date) -> str:
    return value.strftime("%Y-%m-%d")


MIN_YEAR, MAX_YEAR = 2000, 2100  # даты вне диапазона считаем мусором (и избегаем OverflowError)


def _sane_dt(value: Any) -> datetime | None:
    d = to_dt(value)
    return d if d and MIN_YEAR <= d.year <= MAX_YEAR else None


def parse_period(date_from: str | None, date_to: str | None, default_days: int = 7) -> tuple[str, str]:
    """Период из формы (YYYY-MM-DD). По умолчанию — последние default_days дней, включая сегодня."""
    today = date.today()
    d_to = _sane_dt(date_to)
    d_from = _sane_dt(date_from)
    end = d_to.date() if d_to else today
    start = d_from.date() if d_from else end - timedelta(days=default_days - 1)
    if start > end:
        start, end = end, start
    return iso_date(start), iso_date(end)


def next_day(day: str) -> str:
    d = _sane_dt(day) or datetime.now()
    return iso_date(d.date() + timedelta(days=1))


# ---------- формы ----------

# Управляющие символы (кроме \n и \t), C1 и bidi-override: в названиях они ломают вывод,
# а U+202E умеет «переворачивать» текст в журнале и отчётах.
_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def clean_text(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return _BAD_CHARS.sub("", value)


def f_str(form: Any, key: str, maxlen: int = 500) -> str:
    value = form.get(key)
    if value is None or not isinstance(value, str):
        return ""
    return clean_text(value).strip()[:maxlen]


def f_int(form: Any, key: str) -> int | None:
    s = f_str(form, key, 20).replace(" ", "")
    if not s:
        return None
    try:
        value = int(float(s.replace(",", ".")))
    except (ValueError, OverflowError):  # 'abc', 'inf', '1e400'
        return None
    return value if abs(value) <= MAX_SAFE_INT else None  # sqlite не примет больше int64


MAX_SAFE_INT = 2 ** 53 - 1


def f_float(form: Any, key: str) -> float | None:
    s = f_str(form, key, 40).replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        value = float(s)
    except ValueError:
        return None
    return value if math.isfinite(value) else None  # 'inf' и 'nan' — не координаты


def q_int(value: str | None) -> int | None:
    """Целое из query-параметра ('' и мусор -> None)."""
    if value is None:
        return None
    value = value.strip()
    return int(value) if re.fullmatch(r"\d{1,9}", value) else None


# ---------- QR ----------

def qr_svg(data: str, css_class: str = "qr") -> Markup:
    """QR-код как встроенный SVG (чёткий при печати). Коррекция ошибок Q — переживёт царапины."""
    q = qrcode.QRCode(error_correction=ERROR_CORRECT_Q, border=2,
                      image_factory=qrcode.image.svg.SvgPathImage)
    q.add_data(data)
    q.make(fit=True)
    svg = q.make_image().to_string(encoding="unicode")
    svg = re.sub(r'^<\?xml[^>]*>\s*', "", svg)
    svg = re.sub(r'\s(width|height)="[^"]*"', "", svg, count=2)
    svg = svg.replace("<svg ", f'<svg class="{css_class}" shape-rendering="crispEdges" role="img" '
                                f'aria-label="QR-код" ', 1)
    return Markup(svg)


# ---------- медиа ----------

def media_kind(path: str | None, media_type: str | None = None) -> str | None:
    """photo | video | audio | file — как показывать файл в браузере."""
    if not path:
        return None
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    if media_type == "voice" or ext in ("ogg", "oga", "opus", "mp3", "m4a", "wav"):
        return "audio"
    if media_type == "video" or ext in ("mp4", "mov", "webm", "m4v"):
        return "video"
    if media_type == "photo" or ext in ("jpg", "jpeg", "png", "webp", "gif"):
        return "photo"
    return "file"


def media_url(path: str | None) -> str:
    return "/media/" + path.lstrip("/") if path else ""


def thumb_url(path: str | None) -> str:
    return "/thumb/" + path.lstrip("/") if path else ""


_LONG_WORD = re.compile(r"\S{21,}")
SOFT_WRAP_EVERY = 12


def soft_wrap(value: Any) -> Markup | str:
    """Фильтр |wb: в словах длиннее 20 символов — точки переноса <wbr> через каждые 12.

    Так длинное слитное название не раздвигает колонки таблицы, а обычные слова не рвутся
    посреди (overflow-wrap: anywhere на ячейках рвал «Сейткалиев» в узком окне)."""
    if value is None:
        return ""
    text = str(value)
    if not _LONG_WORD.search(text):
        return text
    out, pos = [], 0
    for m in _LONG_WORD.finditer(text):
        out.append(escape(text[pos:m.start()]))
        word = m.group(0)
        out.append(Markup("<wbr>").join(escape(word[i:i + SOFT_WRAP_EVERY])
                                        for i in range(0, len(word), SOFT_WRAP_EVERY)))
        pos = m.end()
    out.append(escape(text[pos:]))
    return Markup("").join(out)


def map_link(lat: float | None, lon: float | None) -> str:
    if lat is None or lon is None:
        return ""
    return f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lon:.6f}#map=17/{lat:.6f}/{lon:.6f}"


# ---------- сессия: вход и сообщения ----------

def auth_token() -> str:
    """Отметка входа в сессии: HMAC пароля на SECRET_KEY.

    Cookie сессии подписана, но читаема, поэтому сам пароль (и его несолёный хеш) туда не кладём.
    После смены ADMIN_PASSWORD или SECRET_KEY старые входы перестают действовать.
    """
    return hmac.new(settings.secret_key.encode("utf-8"), settings.admin_password.encode("utf-8"),
                    "sha256").hexdigest()


def session_ok(session: Any) -> bool:
    """Вход действителен: отметка совпадает с текущим паролем/ключом и sid не отозван выходом."""
    if not isinstance(session, dict):
        return False
    from .security import session_store  # noqa: PLC0415 — security импортирует только shared
    return (hmac.compare_digest(str(session.get("auth", "")), auth_token())
            and session_store.valid(session.get("sid")))


def is_authenticated(request: Request) -> bool:
    try:
        return session_ok(request.session)
    except AssertionError:  # SessionMiddleware не подключён
        return False


def flash(request: Request, text: str, tone: str = "ok") -> None:
    items = list(request.session.get("flash", []))
    items.append([tone, text])
    request.session["flash"] = items[-5:]


def pop_flashes(request: Request) -> list[list[str]]:
    return request.session.pop("flash", []) or []


def unseen_important() -> int:
    r = row("SELECT COUNT(*) AS n FROM alerts WHERE seen = 0 AND severity IN ('warning', 'critical')")
    return int(r["n"]) if r else 0


# ---------- шаблоны ----------

templates = Jinja2Templates(directory=TEMPLATES_DIR)
_env = templates.env
_env.filters.update(
    dt=fmt_dt, date=fmt_date, time=fmt_time, short=fmt_short, ago=fmt_ago,
    dist=fmt_dist, minutes=fmt_minutes, media=media_url, thumb=thumb_url, wb=soft_wrap,
)
_env.globals.update(
    settings=settings, deep_link=deep_link, qr_svg=qr_svg, plural=plural,
    duration=fmt_duration, minutes_between=minutes_between, license_state=license_state,
    alert_kind_label=alert_kind_label, incident_kind_label=incident_kind_label,
    media_kind=media_kind, map_link=map_link,
    INCIDENT_KINDS=INCIDENT_KINDS, INCIDENT_STATUS=INCIDENT_STATUS,
    INCIDENT_STATUS_TONE=INCIDENT_STATUS_TONE, ROLES=ROLES, SEVERITY_TONE=SEVERITY_TONE,
    AWAKE_STATUS=AWAKE_STATUS, MEDIA_LABELS=MEDIA_LABELS,
)


def _check_form_encoding(body: bytes) -> None:
    """Браузер кодирует форму в UTF-8 через %XX. Неверный UTF-8 Starlette молча превращает в
    U+FFFD или latin-1-кашу — такие данные не сохраняем, а отвечаем 400."""
    from urllib.parse import unquote_to_bytes  # noqa: PLC0415

    try:
        unquote_to_bytes(body.replace(b"+", b" ")).decode("utf-8")
    except UnicodeDecodeError:
        from fastapi import HTTPException  # noqa: PLC0415
        raise HTTPException(400, "Форма пришла в неверной кодировке (ожидается UTF-8)") from None


async def form_data(request: Request):
    """Зависимость: разобранная форма. Сама асинхронная, поэтому обработчик может быть обычным `def`
    и FastAPI выполнит его в пуле потоков — синхронный sqlite не блокирует event loop."""
    if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        _check_form_encoding(await request.body())
    return await request.form()


def render(request: Request, name: str, *, status_code: int = 200, **ctx: Any):
    ctx.setdefault("active", "")
    ctx["flashes"] = pop_flashes(request)
    ctx["nav_unseen"] = unseen_important()
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def render_fragment(name: str, **ctx: Any) -> str:
    """Отрисовать частичный шаблон в строку (для JSON-эндпоинтов автообновления)."""
    return _env.get_template(name).render(**ctx)
