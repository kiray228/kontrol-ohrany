#!/usr/bin/env bash
# Обновление с GitHub: если в репозитории появились новые коммиты — забрать их, поставить
# зависимости, прогнать тесты и перезапустить программу. Тесты упали — остаёмся на старой версии.
# Запускается таймером kontrol-ohrany-update.timer каждые 15 минут.
set -euo pipefail
APP_DIR="${APP_DIR:-/srv/kontrol-ohrany}"
APP_USER="ohrana"
SRC="$APP_DIR/app"
PY="$APP_DIR/venv/bin/python"
LOG="$APP_DIR/update.log"
as_app() { runuser -u "$APP_USER" -- "$@"; }

exec 9>"$APP_DIR/update.lock"
flock -n 9 || exit 0

as_app git -C "$SRC" fetch -q origin
OLD="$(as_app git -C "$SRC" rev-parse HEAD)"
NEW="$(as_app git -C "$SRC" rev-parse '@{u}')"
[ "$OLD" = "$NEW" ] && exit 0

echo "$(date -Is) обновление ${OLD:0:7} -> ${NEW:0:7}" >> "$LOG"
as_app git -C "$SRC" merge --ff-only -q "$NEW"
# Поменялись только документы, тесты или настройки GitHub — работающей программе это не нужно:
# не перезапускаем её, чтобы панель и бот не прерывались из-за правки текста.
# Список в переменной, а не через «|»: при pipefail ранний выход grep -q мог бы оборвать git (SIGPIPE).
CHANGED="$(as_app git -c core.quotePath=false -C "$SRC" diff --name-only "$OLD" "$NEW")"
if ! grep -qvE '^(docs/|tests/|\.github/|[^/]+\.md$|\.gitignore$|\.gitattributes$)' <<< "$CHANGED"; then
  echo "$(date -Is) готово: ${NEW:0:7} (только документы, без перезапуска)" >> "$LOG"
  exit 0
fi
if ! as_app git -C "$SRC" diff --quiet "$OLD" "$NEW" -- requirements.txt; then
  as_app "$PY" -m pip install -q -r "$SRC/requirements.txt" >> "$LOG" 2>&1
fi
if ! (cd "$SRC" && as_app "$PY" -m scripts.run_tests >> "$LOG" 2>&1); then
  echo "$(date -Is) тесты упали, откат на ${OLD:0:7}" >> "$LOG"
  as_app git -C "$SRC" reset -q --hard "$OLD"
  exit 1
fi
# Новые службы или таймеры из репозитория
for unit in "$SRC"/deploy/systemd/*; do
  sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@APP_USER@|$APP_USER|g" "$unit" > "/etc/systemd/system/$(basename "$unit")"
done
systemctl daemon-reload
systemctl restart kontrol-ohrany-web.service kontrol-ohrany-bot.service
echo "$(date -Is) готово: ${NEW:0:7}" >> "$LOG"
