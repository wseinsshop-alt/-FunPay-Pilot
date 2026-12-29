#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $EUID -eq 0 && $# -eq 0 ]] || { echo 'Запустите sudo bash install.sh'; exit 2; }
cd -- "$(dirname -- "$0")"
[[ -f pilot/__main__.py && -f deploy/funpay-pilot.service && -f deploy/install.py ]] || { echo 'Неполный исходный код'; exit 1; }
printf '\n'
if [[ -t 1 && ${TERM:-dumb} != dumb ]]; then
    printf '\033[1;36m'
fi
printf '%s\n' '━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━' '         FUNPAY • PILOT' '         Установка / обновление' '━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━'
if [[ -t 1 && ${TERM:-dumb} != dumb ]]; then printf '\033[0m'; fi
printf '\n'
echo 'Авторы исходных проектов и идей плагинов:'
echo '  Auto Ticket — @kewanmov (MIT)'
echo '  OrdersDashboard — yungspiderq (MIT)'
echo '  Advanced Profile Stat — @sidor0912 (идея статистики, независимая реализация)'
echo '  Полные лицензии: deploy/THIRD_PARTY_NOTICES.txt'
printf '\n'
echo '[1/6] Проверка ОС, ресурсов и служб'
# shellcheck source=/dev/null
. /etc/os-release
case "$ID:$VERSION_ID" in
  ubuntu:24.04|debian:13) ;;
  *) echo 'Требуется Ubuntu 24.04 LTS или Debian 13.'; exit 1 ;;
esac
case "$(uname -m)" in
  x86_64|aarch64) ;;
  *) echo 'Нет проверенного комплекта зависимостей для этой архитектуры.'; exit 1 ;;
esac
if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null; then
    echo 'Требуется systemd.'; exit 1
fi
if systemctl is-active --quiet funpay-pulse.service || systemctl is-enabled --quiet funpay-pulse.service 2>/dev/null; then
    echo 'Обнаружена активная или включённая служба funpay-pulse. Остановите её отдельно по инструкции миграции. Она не изменена.'
    exit 1
fi
[[ $(df -Pk /opt | awk 'END {print $4}') -ge 524288 ]] || { echo 'Нужно минимум 512 МиБ на /opt.'; exit 1; }
echo '[2/6] Системные зависимости'
missing=()
for pkg in ca-certificates git python3 python3-venv util-linux passwd; do
    if [[ "$(dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null || true)" != "install ok installed" ]]; then missing+=("$pkg"); fi
done
if ((${#missing[@]})); then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --no-remove "${missing[@]}"
fi
umask 077
exec /usr/bin/python3 -I -B deploy/install.py
