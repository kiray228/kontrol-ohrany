"""Вход и выход."""
from __future__ import annotations

import asyncio
import secrets

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from shared.config import settings

from ..common import auth_token, f_str, form_data, is_authenticated, render
from ..security import login_limiter, session_store

FAIL_DELAY_S = 0.6  # замедляем каждую неудачную попытку

router = APIRouter()


def _safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


@router.get("/login")
async def login_page(request: Request, next: str = "/"):
    if is_authenticated(request):
        return RedirectResponse(_safe_next(next), status_code=303)
    return render(request, "login.html", next=_safe_next(next), error="")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _blocked(request: Request, target: str, wait_s: int):
    minutes = max(1, (wait_s + 59) // 60)
    response = render(request, "login.html", status_code=429, next=target,
                      error=f"Слишком много неудачных попыток входа. Вход временно закрыт, "
                            f"попробуйте через {minutes} мин.")
    response.headers["Retry-After"] = str(wait_s)
    return response


@router.post("/login")
async def login_submit(request: Request):
    form = await form_data(request)
    target = _safe_next(f_str(form, "next", 500))
    ip = _client_ip(request)
    # Проверка, сравнение и учёт неудачи идут без await между ними: параллельные запросы
    # не проскочат лимит, пока первый «спит».
    wait = login_limiter.retry_after(ip)
    if wait:
        return _blocked(request, target, wait)
    password = form.get("password")
    password = password if isinstance(password, str) else ""
    if secrets.compare_digest(password.encode("utf-8"), settings.admin_password.encode("utf-8")):
        login_limiter.success(ip)
        request.session.clear()
        request.session["sid"] = session_store.create()
        request.session["auth"] = auth_token()
        return RedirectResponse(target, status_code=303)
    login_limiter.failure(ip)
    await asyncio.sleep(FAIL_DELAY_S)
    wait = login_limiter.retry_after(ip)
    if wait:
        return _blocked(request, target, wait)
    return render(request, "login.html", status_code=401, next=target, error="Неверный пароль")


@router.post("/logout")
async def logout(request: Request):
    session_store.revoke(request.session.get("sid"))  # старая копия cookie больше не пустит
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return RedirectResponse("/static/favicon.svg", status_code=301)
