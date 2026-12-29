#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID -eq 0 && $# -eq 0 ]] || { echo 'Запустите sudo bash uninstall.sh'; exit 2; }
[[ -f /opt/funpay-pilot/admin/maintenance.py ]] || { echo 'Установка Pilot с этим исполнителем не найдена.'; exit 1; }
exec /usr/bin/python3 -I -B /opt/funpay-pilot/admin/maintenance.py --uninstall
