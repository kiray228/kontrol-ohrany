"""HTML -> PDF через Google Chrome в headless-режиме.

Используется только Google Chrome (CHROME_PATH в .env или стандартные пути установки Chrome).
Microsoft Edge не используется ни основным, ни запасным вариантом.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from shared.config import settings

DEFAULT_TIMEOUT_SEC = 90


class PdfRenderError(RuntimeError):
    """Не удалось сформировать PDF."""


class ChromeNotFoundError(PdfRenderError, FileNotFoundError):
    """Google Chrome не найден."""


def _standard_chrome_paths() -> list[Path]:
    paths = []
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            paths.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")
    paths.append(Path("C:/Program Files/Google/Chrome/Application/chrome.exe"))
    if sys.platform != "win32":
        # Linux-сервер: Google Chrome, а на ARM, где его нет, — Chromium.
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
            found = shutil.which(name)
            if found:
                paths.append(Path(found))
    return paths


def _is_edge(path: Path) -> bool:
    low = str(path).lower().replace("\\", "/")
    return "msedge" in path.name.lower() or "/microsoft/edge" in low


def find_chrome(explicit: str | os.PathLike | None = None) -> Path:
    """Путь к chrome.exe: сначала explicit или CHROME_PATH, затем стандартные места установки."""
    configured = str(explicit) if explicit else settings.chrome_path
    tried: list[str] = []
    candidates: list[Path] = []
    if configured:
        p = Path(configured)
        if _is_edge(p):
            raise PdfRenderError(
                f"В CHROME_PATH указан Microsoft Edge ({p}). Для PDF используется только "
                "Google Chrome: укажите путь к chrome.exe.")
        candidates.append(p)
    candidates += _standard_chrome_paths()
    for p in candidates:
        if str(p) in tried:
            continue
        tried.append(str(p))
        if p.is_file() and not _is_edge(p):
            return p
    raise ChromeNotFoundError(
        "Google Chrome не найден. Установите Google Chrome или укажите путь к chrome.exe "
        "в переменной CHROME_PATH файла .env. Проверены пути:\n  " + "\n  ".join(tried))


def _kill_tree(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        proc.kill()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def html_to_pdf(html: str, out_path: str | os.PathLike, *, timeout: int = DEFAULT_TIMEOUT_SEC,
                chrome: str | os.PathLike | None = None) -> Path:
    chrome_exe = find_chrome(chrome)
    out = Path(out_path).expanduser().resolve()
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="oxrana_pdf_"))
    except OSError as exc:
        raise PdfRenderError(f"Не удалось подготовить папку для PDF ({out.parent}): {exc}") from exc
    try:
        src = tmp / "report.html"
        try:
            src.write_text(html, encoding="utf-8")
        except OSError as exc:
            raise PdfRenderError(f"Не удалось записать временный HTML: {exc}") from exc
        pdf_tmp = tmp / "report.pdf"
        log_path = tmp / "chrome.log"
        cmd = [
            str(chrome_exe),
            "--headless=new",
            "--disable-gpu",
            "--no-pdf-header-footer",
            f"--print-to-pdf={pdf_tmp}",
            f"--user-data-dir={tmp / 'profile'}",   # отдельный профиль: не мешаем открытому Chrome
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--disable-background-networking",
            "--disable-component-update",
            "--mute-audio",
            "--hide-scrollbars",
        ]
        if os.environ.get("CHROME_NO_SANDBOX") == "1":
            # Linux-сервер без пользовательских пространств имён (Ubuntu 24.04, контейнеры):
            # песочница Chrome там не запускается. Печатается только наш собственный отчёт.
            cmd.append("--no-sandbox")
        cmd.append(src.as_uri())
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            log = open(log_path, "wb")
        except OSError as exc:
            raise PdfRenderError(f"Не удалось создать временный файл: {exc}") from exc
        with log:
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
            except OSError as exc:
                raise PdfRenderError(f"Не удалось запустить Google Chrome ({chrome_exe}): {exc}") from exc
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill_tree(proc)
                raise PdfRenderError(
                    f"Google Chrome не сформировал PDF за {timeout} с. Закройте зависшие процессы "
                    "Chrome и попробуйте ещё раз.") from None

        ok = pdf_tmp.is_file() and pdf_tmp.stat().st_size > 0
        if ok:
            with open(pdf_tmp, "rb") as f:
                ok = f.read(5) == b"%PDF-"
        if not ok:
            log_tail = ""
            try:
                log_tail = log_path.read_text(encoding="utf-8", errors="replace").strip()[-800:]
            except OSError:
                pass
            raise PdfRenderError(
                f"Google Chrome завершился с кодом {code}, но PDF не создан."
                + (f"\nВывод Chrome:\n{log_tail}" if log_tail else ""))
        try:
            shutil.copyfile(pdf_tmp, out)
        except OSError as exc:
            raise PdfRenderError(f"Не удалось сохранить PDF в {out}: {exc}") from exc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return out
