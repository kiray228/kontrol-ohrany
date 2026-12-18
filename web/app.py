"""FastAPI-приложение веб-панели. Запуск: python -m web (см. web/__main__.py)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from shared.config import settings
from shared.db import init_db

from .common import STATIC_DIR, is_authenticated, render, session_ok
from .pages import auth, guards, health, incidents, media, now, objects, reports, shifts
from .security import SESSION_MAX_AGE, https_only, unsafe_file_path

PUBLIC_PATHS = ("/login", "/favicon.ico", "/health")  # /health — для внешней проверки доступности
PUBLIC_PREFIXES = ("/static/",)
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
FRAMEABLE_PATHS = ("/reports/view",)  # отчёт показывается во iframe на /reports той же панели


def _header(scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            return value.decode("latin-1")
    return ""


def same_origin(scope) -> bool:
    """CSRF-защита: Origin (или Referer, если Origin нет) должен совпадать со scheme://host запроса.

    SameSite=Lax не спасает: другой порт того же хоста браузер считает same-site.
    """
    expected = f"{scope.get('scheme', 'http')}://{_header(scope, b'host')}".lower()
    origin = _header(scope, b"origin")
    if origin:
        return origin.lower() == expected
    referer = _header(scope, b"referer")
    if referer:
        parts = urlsplit(referer)
        return f"{parts.scheme}://{parts.netloc}".lower() == expected
    return False


class LoginRequired:
    """Всё, кроме /login и /static, — только после входа. API отвечает 401, страницы — редиректом.

    Любой запрос, меняющий данные (не GET/HEAD/OPTIONS), должен прийти со страницы самой панели.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if scope.get("method", "GET") not in SAFE_METHODS and not same_origin(scope):
            if path.startswith("/api/"):
                response = JSONResponse({"error": "Запрос отклонён: чужой источник"}, status_code=403)
            else:
                response = PlainTextResponse("Запрос отклонён: чужой источник (защита от CSRF).", status_code=403)
            return await response(scope, receive, send)
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
            return await self.app(scope, receive, send)
        if session_ok(scope.get("session") or {}):
            return await self.app(scope, receive, send)
        if path.startswith("/api/"):
            response = JSONResponse({"error": "Требуется вход"}, status_code=401)
        else:
            target = path
            qs = scope.get("query_string", b"").decode("latin-1")
            if qs:
                target += "?" + qs
            url = "/login" if target in ("/", "") else "/login?next=" + quote(target, safe="")
            response = RedirectResponse(url, status_code=303)
        await response(scope, receive, send)


class SecurityHeaders:
    """Заголовки безопасности на всех ответах: без чужих iframe, без угадывания MIME, без утечки адресов."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        frameable = scope.get("path", "") in FRAMEABLE_PATHS
        extra = [
            (b"x-frame-options", b"SAMEORIGIN" if frameable else b"DENY"),
            (b"content-security-policy", b"frame-ancestors 'self'" if frameable else b"frame-ancestors 'none'"),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"same-origin"),
        ]

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                present = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [h for h in extra if h[0] not in present]
            await send(message)

        await self.app(scope, receive, send_with_headers)


class HeadAsGet:
    """HEAD работает на любом GET-маршруте (мониторинг): запрос идёт как GET, тело ответа отбрасывается."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "HEAD":
            return await self.app(scope, receive, send)
        scope = dict(scope, method="GET")

        async def send_headers_only(message):
            if message["type"] == "http.response.body":
                message = {**message, "body": b""}
            await send(message)

        await self.app(scope, receive, send_headers_only)


class SafeStaticFiles(StaticFiles):
    """StaticFiles, который на недопустимые для ОС пути (слишком длинное имя, `"<>`, `::$DATA`)
    отвечает 404, а не 500 с трейсбеком; для /media добавляет Cache-Control: private."""

    def __init__(self, *args, cache_control: str | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.cache_control = cache_control

    async def get_response(self, path, scope):
        if unsafe_file_path(path):
            raise StarletteHTTPException(404)
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 401:  # PermissionError внутри StaticFiles — для нас просто «нет файла»
                raise StarletteHTTPException(404) from None
            raise
        except (OSError, ValueError):
            raise StarletteHTTPException(404) from None
        if self.cache_control and response.status_code < 400:
            response.headers["Cache-Control"] = self.cache_control
        return response


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Контроль охраны", docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)

# Порядок важен: последний добавленный middleware — внешний. Сессия должна быть снаружи проверки входа,
# заголовки безопасности — на всех ответах (и на отказах входа), HEAD превращается в GET раньше всех.
app.add_middleware(LoginRequired)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, session_cookie="oxrana_session",
                   max_age=SESSION_MAX_AGE, same_site="lax", https_only=https_only())
app.add_middleware(SecurityHeaders)
app.add_middleware(HeadAsGet)

app.mount("/static", SafeStaticFiles(directory=STATIC_DIR), name="static")
settings.media_dir.mkdir(parents=True, exist_ok=True)
app.mount("/media", SafeStaticFiles(directory=settings.media_dir, check_dir=False,
                                    cache_control="private, max-age=3600"), name="media")

for module in (auth, now, objects, guards, shifts, incidents, reports, media, health):
    app.include_router(module.router)


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    headers = getattr(exc, "headers", None)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=headers)
    if exc.status_code not in (404, 400, 403) or not is_authenticated(request):
        # Без входа (например, 404 под /static/) — простой ответ без навигации и запросов к БД.
        texts = {404: "Не найдено", 400: "Неверный запрос", 403: "Доступ запрещён", 405: "Метод не разрешён"}
        return PlainTextResponse(texts.get(exc.status_code, "Ошибка"), status_code=exc.status_code,
                                 headers=headers)
    titles = {404: "Страница не найдена", 400: "Неверный запрос", 403: "Доступ запрещён"}
    return render(request, "error.html", status_code=exc.status_code, code=exc.status_code,
                  title=titles.get(exc.status_code, "Ошибка"),
                  message=exc.detail if isinstance(exc.detail, str) and exc.detail not in
                  ("Not Found", "Bad Request", "Forbidden") else "")
