"""Миниатюры фото (селфи, снимки происшествий). Сами файлы отдаются по /media/... (см. app.py)."""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from shared.config import settings

from ..security import unsafe_file_path

router = APIRouter()

THUMB_SIZE = 240


@lru_cache(maxsize=512)
def _thumb_bytes(path: str, mtime: float) -> bytes:  # mtime — часть ключа кэша
    from PIL import Image, ImageOps

    with Image.open(path) as im:
        im = ImageOps.exif_transpose(im)
        im.thumbnail((THUMB_SIZE, THUMB_SIZE))
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=80, optimize=True)
        return buf.getvalue()


@router.get("/thumb/{rel_path:path}")
def thumb(rel_path: str):
    if unsafe_file_path(rel_path):
        raise HTTPException(404, "Файл не найден")
    base = settings.media_dir.resolve()
    try:  # на Windows недопустимые имена (длинные, "<>, ::$DATA) бросают OSError прямо из is_file/stat
        path = (base / rel_path).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise HTTPException(404, "Файл не найден")
        mtime = path.stat().st_mtime
    except (OSError, ValueError):
        raise HTTPException(404, "Файл не найден") from None
    try:
        data = _thumb_bytes(str(path), mtime)
    except Exception:
        raise HTTPException(404, "Не удалось открыть изображение") from None
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


def exists(rel_path: str | None) -> bool:
    try:
        return bool(rel_path) and (Path(settings.media_dir) / rel_path).is_file()
    except (OSError, ValueError):
        return False
