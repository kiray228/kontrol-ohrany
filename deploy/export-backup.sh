#!/usr/bin/env bash
# Архив для копии на другом компьютере (его забирает deploy/pull-backups.ps1):
# последняя ночная копия базы и фотографии, изменённые после SINCE.
#
#   sudo bash /srv/kontrol-ohrany/app/deploy/export-backup.sh SINCE
#
# SINCE — время Unix в секундах (0 — все фотографии). Печатает путь к архиву в /tmp;
# владелец архива — пользователь, вызвавший sudo, он скачивает архив и удаляет его.
# В архиве: oxrana-*.db.gz, media.tar и exported_at (время сервера до упаковки фото —
# его надо передать как SINCE в следующий раз).
set -euo pipefail
APP_DIR="${APP_DIR:-/srv/kontrol-ohrany}"
DATA="$APP_DIR/data"
SINCE="${1:-0}"
[[ "$SINCE" =~ ^[0-9]+$ ]] || { echo "SINCE должно быть числом секунд" >&2; exit 2; }
OWNER="${SUDO_USER:-root}"

latest="$(ls -1t "$APP_DIR"/backups/oxrana-*.db.gz 2>/dev/null | head -1 || true)"
[ -n "$latest" ] || { echo "Нет ночных копий в $APP_DIR/backups" >&2; exit 1; }

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "$latest" "$work/"
date +%s > "$work/exported_at"
tar -C "$DATA" -cf "$work/media.tar" --newer-mtime="@$SINCE" media

out="/tmp/kontrol-ohrany-export-$OWNER.tar"
rm -f "$out"
tar -C "$work" -cf "$out" .
chown "$OWNER" "$out"
chmod 600 "$out"
echo "$out"
