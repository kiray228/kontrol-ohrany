#!/usr/bin/env bash
# Поменять настройку на сервере и перезапустить программу. Значение читается со стандартного
# ввода, поэтому не остаётся в истории команд:
#
#   sudo /srv/kontrol-ohrany/app/deploy/set-env.sh BOT_TOKEN          (ввести и нажать Enter)
#   echo 'Охрана 24/7' | sudo /srv/kontrol-ohrany/app/deploy/set-env.sh AGENCY_NAME
#
# С компьютера Windows токен бота удобнее менять скриптом deploy/set-bot-token.ps1.
set -euo pipefail
APP_DIR="${APP_DIR:-/srv/kontrol-ohrany}"
KEY="${1:-}"
case "$KEY" in
  BOT_TOKEN|BOT_USERNAME|DISPATCHER_CHAT_ID|ADMIN_PASSWORD|AGENCY_NAME|ALLOW_DEMO_COMMANDS|\
  AWAKE_ENABLED|AWAKE_HOURS|AWAKE_MIN_INTERVAL_MIN|AWAKE_MAX_INTERVAL_MIN|AWAKE_TIMEOUT_MIN|\
  CHECKPOINT_RADIUS_M|ROUND_GRACE_MIN|DIGEST_HOUR) ;;
  *) echo "Использование: sudo $0 КЛЮЧ  (например BOT_TOKEN), значение — со стандартного ввода" >&2; exit 2 ;;
esac
if [ "$(id -u)" -ne 0 ]; then echo "Запустите через sudo." >&2; exit 1; fi
if [ -t 0 ]; then printf 'Значение %s: ' "$KEY" >&2; fi
IFS= read -rs VALUE || true
[ -t 0 ] && echo >&2
if [ -z "$VALUE" ]; then echo "Пустое значение, ничего не меняю." >&2; exit 1; fi
printf '%s\n' "$VALUE" | python3 "$(dirname "$0")/set_env.py" "$APP_DIR/app/.env" "$KEY" -
systemctl restart kontrol-ohrany-bot.service kontrol-ohrany-web.service
echo "$KEY обновлён, программа перезапущена."
