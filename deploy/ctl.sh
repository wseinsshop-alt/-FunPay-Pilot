#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID -eq 0 ]] || { echo 'Запустите sudo funpay-pilot-ctl'; exit 1; }
case "${1:---help}" in
  --help|version|demo|check|check-avatar|key|disconnect|create-warehouse|import-codes|bind|reserve|reserved-codes|record-delivery|reservation-state|event|snapshot|backup|restore-copy) ;;
  *) echo 'Неизвестная локальная команда.'; exit 2 ;;
esac
base=/opt/funpay-pilot
data=/var/lib/funpay-pilot
allowed=0
if grep -qx 'PILOT_READ_ALLOWED=1' /etc/funpay-pilot/bot.env; then allowed=1; fi
cd -- "$base/current"
exec runuser -u funpay-pilot -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 HOME=/nonexistent \
  PILOT_DATA="$data" PILOT_KEY_FILE=/etc/funpay-pilot/stock.key PILOT_READ_ALLOWED="$allowed" \
  flock --shared --nonblock "$data/operator.lock" "$base/venv/bin/python" -B -m pilot "$@"
