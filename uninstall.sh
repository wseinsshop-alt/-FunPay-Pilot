#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Запустите sudo bash uninstall.sh'; exit 1; }
read -r -p 'Удалить только код и службу FunPay Pilot? Введите УДАЛИТЬ: ' answer
[[ $answer == УДАЛИТЬ ]] || exit 0
systemctl disable --now funpay-pilot-update.path || true
systemctl stop funpay-pilot-update.service || true
rm -f /etc/systemd/system/funpay-pilot-update.path /etc/systemd/system/funpay-pilot-update.service /usr/local/sbin/funpay-pilot-update
systemctl disable --now funpay-pilot.service || true
rm -f /etc/systemd/system/funpay-pilot.service
systemctl daemon-reload
rm -rf -- /opt/funpay-pilot
read -r -p 'Удалить также локальные данные, токен, ключ и копии? Введите УДАЛИТЬ ДАННЫЕ: ' answer
if [[ $answer == 'УДАЛИТЬ ДАННЫЕ' ]]; then
  rm -rf -- /etc/funpay-pilot /var/lib/funpay-pilot /var/backups/funpay-pilot
  getent passwd funpay-pilot >/dev/null && userdel funpay-pilot || true
fi
echo 'Локальное удаление завершено. Другие службы и FunPay не изменены.'
