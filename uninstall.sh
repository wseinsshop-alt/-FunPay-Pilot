#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ "$(id -u)" == 0 ]] || { echo "Запустите через sudo."; exit 1; }
exec /usr/bin/python3 -I -B /opt/funpay-pilot-dev/admin/manager.py uninstall
