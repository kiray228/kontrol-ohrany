#!/usr/bin/env bash
# Установка «Контроля охраны» на сервер Ubuntu 22.04 / 24.04 (x86_64 или ARM).
#
#   sudo DOMAIN=ohrana.example.kz bash setup.sh
#
# Повторный запуск безопасен: обновляет код, зависимости и службы, .env и базу не трогает
# (только дописывает серверные настройки, если их нет).
#
# Переменные:
#   DOMAIN    адрес панели для HTTPS через Caddy (без него панель доступна только с сервера)
#   REPO_URL  откуда брать код (по умолчанию — origin уже скачанной копии)
#   APP_DIR   куда ставить (по умолчанию /srv/kontrol-ohrany)
#   WEB_PORT  локальный порт панели за Caddy (по умолчанию 8010)
set -euo pipefail

APP_DIR="${APP_DIR:-/srv/kontrol-ohrany}"
APP_USER="ohrana"
WEB_PORT="${WEB_PORT:-8010}"
SRC_DIR="$APP_DIR/app"
VENV="$APP_DIR/venv"
DATA="$APP_DIR/data"
BROWSERS="$APP_DIR/browsers"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "Запустите через sudo." >&2; exit 1
fi
if [ -z "${REPO_URL:-}" ]; then
  REPO_URL="$(git -C "$HERE/.." remote get-url origin 2>/dev/null || true)"
fi
if [ -z "$REPO_URL" ] && [ ! -d "$SRC_DIR/.git" ]; then
  echo "Укажите REPO_URL=https://github.com/<владелец>/<репозиторий>.git" >&2; exit 1
fi

echo "== Пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip git sqlite3 ca-certificates >/dev/null

echo "== Пользователь $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi
install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$APP_DIR" "$DATA" "$DATA/media" "$APP_DIR/backups" "$BROWSERS"

echo "== Код"
if [ -d "$SRC_DIR/.git" ]; then
  runuser -u "$APP_USER" -- git -C "$SRC_DIR" pull --ff-only -q
else
  runuser -u "$APP_USER" -- git clone -q "$REPO_URL" "$SRC_DIR"
fi

echo "== Python-окружение"
if [ ! -x "$VENV/bin/python" ]; then
  runuser -u "$APP_USER" -- python3 -m venv "$VENV"
fi
runuser -u "$APP_USER" -- "$VENV/bin/python" -m pip install -q --upgrade pip
runuser -u "$APP_USER" -- "$VENV/bin/python" -m pip install -q -r "$SRC_DIR/requirements.txt" playwright

echo "== Chromium для PDF-отчётов"
# Google Chrome для Linux на ARM не выпускается, поэтому берём Chromium из Playwright.
"$VENV/bin/python" -m playwright install-deps chromium >/dev/null
runuser -u "$APP_USER" -- env PLAYWRIGHT_BROWSERS_PATH="$BROWSERS" "$VENV/bin/python" -m playwright install chromium >/dev/null
CHROME_BIN="$(find "$BROWSERS" -type f -name chrome -perm -u+x 2>/dev/null | grep -v headless | head -n1 || true)"
if [ -z "$CHROME_BIN" ]; then
  CHROME_BIN="$(find "$BROWSERS" -type f \( -name chrome-headless-shell -o -name headless_shell \) -perm -u+x 2>/dev/null | head -n1 || true)"
fi
echo "   $CHROME_BIN"

echo "== Настройки (.env)"
ENV_FILE="$SRC_DIR/.env"
if [ ! -f "$ENV_FILE" ]; then
  cp "$SRC_DIR/.env.example" "$ENV_FILE"
  NEW_PASSWORD="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
  python3 "$HERE/set_env.py" "$ENV_FILE" ADMIN_PASSWORD "$NEW_PASSWORD"
  python3 "$HERE/set_env.py" "$ENV_FILE" SECRET_KEY "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
  echo "   Создан новый .env. Пароль панели: $NEW_PASSWORD  (запишите; он хранится в $ENV_FILE)"
  echo "   Впишите BOT_TOKEN и BOT_USERNAME: sudo $HERE/set-env.sh BOT_TOKEN  (значение — с клавиатуры)"
fi
python3 "$HERE/set_env.py" "$ENV_FILE" WEB_HOST 127.0.0.1
python3 "$HERE/set_env.py" "$ENV_FILE" WEB_PORT "$WEB_PORT"
python3 "$HERE/set_env.py" "$ENV_FILE" DB_PATH "$DATA/oxrana.db"
python3 "$HERE/set_env.py" "$ENV_FILE" MEDIA_DIR "$DATA/media"
python3 "$HERE/set_env.py" "$ENV_FILE" TZ "${TZ_NAME:-Asia/Almaty}"
python3 "$HERE/set_env.py" "$ENV_FILE" CHROME_NO_SANDBOX 1
[ -n "$CHROME_BIN" ] && python3 "$HERE/set_env.py" "$ENV_FILE" CHROME_PATH "$CHROME_BIN"
[ -n "${DOMAIN:-}" ] && python3 "$HERE/set_env.py" "$ENV_FILE" WEB_HTTPS 1
chown "$APP_USER:$APP_USER" "$ENV_FILE"
chmod 600 "$ENV_FILE"

echo "== Службы systemd"
for unit in "$HERE"/systemd/*; do
  sed -e "s|@APP_DIR@|$APP_DIR|g" -e "s|@APP_USER@|$APP_USER|g" "$unit" > "/etc/systemd/system/$(basename "$unit")"
done
systemctl daemon-reload
systemctl enable --now kontrol-ohrany-web.service kontrol-ohrany-bot.service \
  kontrol-ohrany-update.timer kontrol-ohrany-backup.timer >/dev/null
systemctl restart kontrol-ohrany-web.service kontrol-ohrany-bot.service

if [ -n "${DOMAIN:-}" ]; then
  echo "== Caddy (HTTPS для $DOMAIN)"
  if ! command -v caddy >/dev/null 2>&1; then
    apt-get install -y -q caddy >/dev/null
  fi
  install -d /etc/caddy/sites
  cat > /etc/caddy/sites/kontrol-ohrany.caddy <<EOF
$DOMAIN {
	encode gzip
	# Пока панель перезапускается после обновления (несколько секунд), Caddy ждёт её,
	# а не показывает «502 Bad Gateway».
	reverse_proxy 127.0.0.1:$WEB_PORT {
		lb_try_duration 30s
		lb_try_interval 250ms
	}
}
EOF
  if ! grep -qE '^import /etc/caddy/sites/\*\.caddy' /etc/caddy/Caddyfile 2>/dev/null; then
    printf '\nimport /etc/caddy/sites/*.caddy\n' >> /etc/caddy/Caddyfile
  fi
  caddy adapt --config /etc/caddy/Caddyfile >/dev/null
  systemctl reload caddy || systemctl restart caddy
  echo "   Панель: https://$DOMAIN"
fi

sleep 3
systemctl --no-pager --lines=0 status kontrol-ohrany-web.service kontrol-ohrany-bot.service | grep -E '●|Active:'
echo "Готово."
