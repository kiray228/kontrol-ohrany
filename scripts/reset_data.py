"""Очистка рабочих данных перед началом настоящей работы: python -m scripts.reset_data --yes

Удаляет всё, что накопилось при тестах и показе демо: объекты и точки обхода, охранников,
смены, отметки, происшествия, проверки «на посту», тревоги, очередь сообщений диспетчеру,
незаконченные диалоги бота, а также фотографии (селфи и снимки происшествий).
Настройки в .env (токен, пароль панели, группа диспетчеров) не меняются.

Перед удалением сохраняются копия базы (.db.gz) и архив фотографий (.tar.gz) в папку --backup-dir,
поэтому очистку можно отменить: восстановление описано в scripts/backup_db.py.

Бот на время очистки нужно остановить:
  * на сервере:  sudo systemctl stop kontrol-ohrany-bot kontrol-ohrany-web
  * на Windows:  закройте окна «OXPAHA bot» и «OXPAHA web».
Без --yes команда только показывает, что будет удалено.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
import tarfile
from datetime import datetime
from pathlib import Path

from scripts.backup_db import make_backup
from shared.config import ROOT, settings
from shared.db import get_conn, init_db

# Порядок важен: сначала зависимые таблицы. Новую таблицу добавьте сюда — иначе команда
# откажется работать, чтобы не оставить в базе забытые тестовые данные.
TABLES = (
    "incident_events", "dispatch_outbox", "alerts", "awake_checks", "incidents",
    "checkpoint_scans", "shifts", "checkpoints", "guards", "objects", "fsm_state",
)


def user_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
    return {r[0] for r in rows}


def counts() -> dict[str, int]:
    with get_conn() as c:
        unknown = user_tables(c) - set(TABLES)
        if unknown:
            raise SystemExit("В базе есть таблицы, которых нет в списке очистки: "
                             + ", ".join(sorted(unknown)) + ". Добавьте их в TABLES в scripts/reset_data.py.")
        return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}


def media_files(media_dir: Path) -> list[Path]:
    if not media_dir.is_dir():
        return []
    return [p for p in media_dir.rglob("*") if p.is_file()]


def bot_is_running() -> bool:
    """Бот держит блокировку bot.lock рядом с базой, пока работает."""
    from bot.main import single_instance_lock
    try:
        lock = single_instance_lock()
    except SystemExit:
        return True
    lock.close()
    return False


def archive_media(files: list[Path], media_dir: Path, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"media-{datetime.now().strftime('%Y%m%d-%H%M%S')}.tar.gz"
    with tarfile.open(path, "w:gz") as tar:
        for f in files:
            tar.add(f, arcname=str(Path("media") / f.relative_to(media_dir)))
    return path


def wipe() -> None:
    with get_conn() as c:
        for table in TABLES:
            c.execute(f"DELETE FROM {table}")
        if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'").fetchone():
            c.execute("DELETE FROM sqlite_sequence")
    # Сжать файл базы. Если панель держит базу открытой, пропускаем — данные уже удалены.
    conn = sqlite3.connect(settings.db_path, timeout=5)
    try:
        conn.execute("VACUUM")
    except sqlite3.OperationalError as exc:
        print(f"Сжатие базы пропущено ({exc}). Данные удалены.")
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Очистка рабочих данных «Контроля охраны» (с резервной копией).")
    ap.add_argument("--yes", action="store_true", help="действительно удалить (без него — только показать)")
    ap.add_argument("--backup-dir", default=str(ROOT / "backups"),
                    help="куда сохранить копию перед удалением (по умолчанию backups/)")
    args = ap.parse_args(argv)

    db_path = Path(settings.db_path)
    media_dir = Path(settings.media_dir)
    if not db_path.is_file():
        print(f"База не найдена ({db_path}): очищать нечего.")
        return 0
    init_db()
    before = counts()
    files = media_files(media_dir)
    print("Будет удалено:")
    for table, n in before.items():
        print(f"  {table}: {n}")
    print(f"  фотографии: {len(files)}")
    if not args.yes:
        print("Ничего не удалено. Чтобы удалить, запустите с --yes.")
        return 1
    if bot_is_running():
        print("Бот запущен. Остановите его и повторите (см. python -m scripts.reset_data --help).")
        return 2

    out_dir = Path(args.backup_dir)
    db_copy = make_backup(db_path, out_dir)
    print(f"Копия базы: {db_copy}")
    if files:
        print(f"Копия фотографий: {archive_media(files, media_dir, out_dir)}")

    wipe()
    for f in files:
        f.unlink()
    after = counts()
    left = {t: n for t, n in after.items() if n}
    if left or media_files(media_dir):
        print(f"Не всё удалилось: {left}")
        return 3
    print("Готово: база пуста, фотографии удалены. Настройки .env не тронуты.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
