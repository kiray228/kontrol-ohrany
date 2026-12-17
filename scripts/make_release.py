"""Сборка архива программы для передачи клиенту: python -m scripts.make_release

Кладёт в dist/kontrol-ohrany-<дата>.zip всё нужное для установки (setup.cmd → start.cmd),
но не секреты и не рабочие данные: без .env, базы, медиа, окружения Python, кэшей.
После сборки архив проверяется: в нём не должно быть ни одного запрещённого файла
и ни одного значения секретов из .env.
"""
from __future__ import annotations

import re
import sys
import zipfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

EXCLUDE_DIRS = {".venv", "venv", "data", "dist", "__pycache__", ".git", ".idea", ".vscode", ".claude"}
EXCLUDE_FILES = {".env"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo", ".db", ".db-wal", ".db-shm", ".lock", ".log"}
# Пакет для регистрации авторского права нужен автору, а не клиенту (там его ФИО, ИИН, подписи);
# сборщики документов требуют Word. В поставку идут справочник, руководство и реферат.
EXCLUDE_PATHS = {Path("docs") / "авторское_право", Path("docs") / "tools", Path("docs") / "zip"}


def wanted(rel: Path) -> bool:
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return False
    if any(rel == p or p in rel.parents for p in EXCLUDE_PATHS):
        return False
    if rel.name in EXCLUDE_FILES or rel.name.startswith("~$"):
        return False
    return rel.suffix.lower() not in EXCLUDE_SUFFIXES and not rel.name.endswith(".web-sessions.json")


def secret_values() -> list[str]:
    env = ROOT / ".env"
    if not env.exists():
        return []
    values = []
    for line in env.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(BOT_TOKEN|ADMIN_PASSWORD|SECRET_KEY)=(.+)$", line.strip())
        if m and len(m.group(2).strip()) >= 8:
            value = m.group(2).strip()
            values.append(value.split(":", 1)[1] if m.group(1) == "BOT_TOKEN" and ":" in value else value)
    return values


def main() -> int:
    DIST.mkdir(exist_ok=True)
    target = DIST / f"kontrol-ohrany-{date.today():%Y-%m-%d}.zip"
    files = sorted(p for p in ROOT.rglob("*") if p.is_file() and wanted(p.relative_to(ROOT)))
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for p in files:
            zf.write(p, Path("kontrol-ohrany") / p.relative_to(ROOT))

    # Проверка готового архива.
    secrets = [s.encode("utf-8") for s in secret_values()]
    problems = []
    with zipfile.ZipFile(target) as zf:
        for info in zf.infolist():
            rel = Path(*Path(info.filename).parts[1:])
            if not wanted(rel):
                problems.append(f"лишний файл: {info.filename}")
            data = zf.read(info)
            if any(s in data for s in secrets):
                problems.append(f"секрет из .env внутри: {info.filename}")
    if problems:
        target.unlink()
        print("Архив НЕ собран:", *problems, sep="\n  ")
        return 1
    size_mb = target.stat().st_size / 1024 / 1024
    print(f"Готово: {target} ({len(files)} файлов, {size_mb:.1f} МБ). Секретов и рабочих данных нет.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
