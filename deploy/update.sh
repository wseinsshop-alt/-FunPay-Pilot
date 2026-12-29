#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID -eq 0 && $# -eq 0 ]] || exit 2
exec /usr/bin/python3 -I -B /opt/funpay-pilot/admin/maintenance.py
