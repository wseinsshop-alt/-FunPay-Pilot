#!/usr/bin/env bash
set -euo pipefail
[[ $(id -u) == 0 ]] || { echo "Запустите через sudo."; exit 1; }
BASE=/opt/funpay-pilot-dev
UNIT=funpay-pilot-dev.service
echo "Будет удалена только тестовая установка FunPay Pilot: $BASE"
echo "AutoReward, H1Reward и аккаунт FunPay не изменяются."
read -rp "Удалить код, настройки, ключ и базу? Введите УДАЛИТЬ: " confirm </dev/tty
[[ "$confirm" == УДАЛИТЬ ]] || { echo "Отмена."; exit 0; }
exec 9>/run/funpay-pilot-dev-install.lock
flock -n 9 || { echo "Установка выполняется."; exit 1; }
systemctl disable --now "$UNIT" 2>/dev/null || true
rm -f -- "/etc/systemd/system/$UNIT"
systemctl daemon-reload
rm -rf -- "$BASE"
echo "FunPay Pilot удалён."
