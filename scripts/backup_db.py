"""Резервная копия базы: python -m scripts.backup_db [--dir ПАПКА] [--keep N]

Копия делается штатным механизмом SQLite (backup API), поэтому её можно снимать на ходу,
пока работают бот и панель. Копия проверяется (integrity_check) и сжимается в .db.gz.
В папке остаются N последних копий (по умолчанию 14).

Восстановление: остановите бота и панель, распакуйте нужную копию на место файла базы
(DB_PATH в .env, по умолчанию data/oxrana.db) и запустите программу снова.
"""
from __future__ import annotations

import argparse
import gzip
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from shared.config import ROOT, settings

PREFIX = "oxrana-"
SUFFIX = ".db.gz"


def make_backup(db_path: Path, out_dir: Path) -> Path:
    if not db_path.is_file():
        raise SystemExit(f"База не найдена: {db_path}")
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw = out_dir / f"{PREFIX}{stamp}.db"
    n = 1
    while raw.with_suffix(SUFFIX).exists():   # две копии в одну секунду
        raw = out_dir / f"{PREFIX}{stamp}-{n}.db"
        n += 1
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    dst = sqlite3.connect(raw)
    try:
        src.backup(dst)
        result = dst.execute("pragma integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    if result != "ok":
        raw.unlink(missing_ok=True)
        raise SystemExit(f"Копия не прошла проверку целостности: {result}")
    packed = raw.with_suffix(SUFFIX)
    with open(raw, "rb") as f_in, gzip.open(packed, "wb", compresslevel=6) as f_out:
        shutil.copyfileobj(f_in, f_out)
    raw.unlink()
    return packed


def prune(out_dir: Path, keep: int) -> list[Path]:
    copies = sorted(out_dir.glob(f"{PREFIX}*{SUFFIX}"), key=lambda p: (p.stat().st_mtime, p.name))
    removed = copies[:-keep] if keep > 0 else []
    for old in removed:
        old.unlink()
    return removed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Резервная копия базы «Контроля охраны».")
    ap.add_argument("--dir", default=str(ROOT / "backups"), help="папка для копий (по умолчанию backups/)")
    ap.add_argument("--keep", type=int, default=14, help="сколько последних копий хранить (по умолчанию 14)")
    args = ap.parse_args(argv)
    out_dir = Path(args.dir)
    packed = make_backup(Path(settings.db_path), out_dir)
    removed = prune(out_dir, args.keep)
    size_kb = packed.stat().st_size // 1024
    print(f"Копия: {packed} ({size_kb} КБ). Удалено старых: {len(removed)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
