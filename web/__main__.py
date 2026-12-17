"""Запуск веб-панели: python -m web"""
from __future__ import annotations

import sys

import uvicorn

from shared.config import settings

WEAK_PASSWORDS = {"admin", ""}
MIN_PASSWORD_LEN = 8
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def is_weak_password(password: str | None) -> bool:
    pw = password or ""
    return pw.strip().lower() in WEAK_PASSWORDS or len(pw) < MIN_PASSWORD_LEN


def is_local_host(host: str | None) -> bool:
    return (host or "").strip().strip("[]").lower() in LOCAL_HOSTS


def startup_check(password: str | None, host: str | None) -> tuple[bool, str | None]:
    """Можно ли запускать панель с таким паролем на таком адресе.

    Возвращает (можно_запускать, сообщение). Слабый пароль на локальном адресе —
    предупреждение; слабый пароль на внешнем адресе — отказ.
    """
    if not is_weak_password(password):
        return True, None
    why = (
        f"ADMIN_PASSWORD слабый: стандартный, пустой или короче {MIN_PASSWORD_LEN} символов."
    )
    if is_local_host(host):
        return True, (
            "!" * 70 + "\n"
            f"ВНИМАНИЕ: {why}\n"
            f"Панель слушает только {host}, поэтому запускаю. Перед открытием доступа\n"
            "из сети задайте в .env длинный ADMIN_PASSWORD.\n" + "!" * 70
        )
    return False, (
        "!" * 70 + "\n"
        f"ОТКАЗ ЗАПУСКА: {why}\n"
        f"WEB_HOST={host} открывает панель для сети. Задайте в .env длинный ADMIN_PASSWORD\n"
        "или WEB_HOST=127.0.0.1.\n" + "!" * 70
    )


def port_is_busy(host: str, port: int) -> bool:
    import socket
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        try:
            sock.bind((host, port))
        except OSError:
            return True
    return False


def main() -> None:
    if port_is_busy(settings.web_host, settings.web_port):
        print(f"Порт {settings.web_port} занят: веб-панель, скорее всего, уже запущена в другом окне.\n"
              f"Откройте http://{settings.web_host}:{settings.web_port} или закройте старое окно "
              "и запустите снова (другой порт — WEB_PORT в .env).", file=sys.stderr, flush=True)
        raise SystemExit(3)
    # За HTTPS-прокси (Caddy, nginx) панель открыта в интернет, хотя слушает 127.0.0.1:
    # слабый пароль там недопустим так же, как на внешнем адресе.
    from web.security import https_only
    exposed_host = "0.0.0.0" if https_only() else settings.web_host
    ok, message = startup_check(settings.admin_password, exposed_host)
    if message:
        print(message, file=sys.stderr, flush=True)
    if not ok:
        raise SystemExit(2)

    from shared.db import enable_connection_reuse, init_db
    from web.app import app

    enable_connection_reuse()
    init_db()
    print(f"Веб-панель: http://{settings.web_host}:{settings.web_port}  (Ctrl+C — остановить)")
    # proxy_headers: за прокси на этой же машине (127.0.0.1) берём настоящий IP клиента
    # и схему https из X-Forwarded-For / X-Forwarded-Proto — для лимита входов и CSRF.
    uvicorn.run(app, host=settings.web_host, port=settings.web_port,
                proxy_headers=True, forwarded_allow_ips="127.0.0.1")


if __name__ == "__main__":
    main()
