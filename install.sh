#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ "$(id -u)" == 0 ]] || { printf 'Запустите установку через sudo.\n' >&2; exit 1; }
if [[ -t 1 && ${TERM:-dumb} != dumb && ! -v NO_COLOR ]]; then
    width="$(tput cols 2>/dev/null || echo 0)"
    if [[ "$width" =~ ^[0-9]+$ && "$width" -ge 72 && "$(locale charmap 2>/dev/null)" == UTF-8 ]]; then
        printf '\n'
        printf '   \033[1;96m%s    \033[1;95m%s\033[0m\n' \
          '█████ █   █ █   █ ████   ███  █   █' '████  █████ █      ███  █████' \
          '█     █   █ ██  █ █   █ █   █  █ █ ' '█   █   █   █     █   █   █  ' \
          '████  █   █ █ █ █ ████  █████   █  ' '████    █   █     █   █   █  ' \
          '█     █   █ █  ██ █     █   █   █  ' '█       █   █     █   █   █  ' \
          '█      ███  █   █ █     █   █   █  ' '█     █████ █████  ███    █  '
        printf '\n'
    else
        printf '\n   \033[1;96mFunPay \033[1;95mPilot\033[0m\n\n'
    fi
else
    printf '\n   FunPay Pilot\n\n'
fi
[[ -r /etc/os-release && -d /run/systemd/system ]] || { echo 'Нужны Ubuntu 24.04 и работающий systemd.'; exit 1; }
# shellcheck source=/dev/null
. /etc/os-release
case "$ID-$VERSION_ID" in
    ubuntu-24.04|debian-13) ;;
    *) echo 'Поддерживаются Ubuntu 24.04 и Debian 13.'; exit 1 ;;
esac
case "$(uname -m)" in
    x86_64|aarch64) ;;
    *) echo 'Для этой архитектуры нет проверенного набора зависимостей.'; exit 1 ;;
esac
if [[ -t 1 && ${TERM:-dumb} != dumb && ! -v NO_COLOR ]]; then
    printf '  \033[1;96m01/05\033[0m  Система и зависимости  \033[1;95m━━┄┄┄┄┄┄┄┄\033[0m\n'
else
    printf '  01/05  Система и зависимости\n'
fi
export DEBIAN_FRONTEND=noninteractive
packages=()
for package in python3 python3-venv git ca-certificates; do
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]]; then
        packages+=("$package")
    fi
done
if ((${#packages[@]})); then
    apt-get update -qq
    apt-get install -y --no-install-recommends --no-remove "${packages[@]}"
fi
python3 -I -c 'import sys; sys.exit(sys.version_info[:2] not in {(3,12),(3,13)})' || { echo 'Требуется Python 3.12 или 3.13.'; exit 1; }
if [[ -f "$0" && -f "$(dirname -- "$0")/deploy/manager.py" ]]; then
    src="$(cd -- "$(dirname -- "$0")" && pwd -P)"
else
    src="$(mktemp -d)"
    trap 'rm -rf -- "$src"' EXIT
    git clone --quiet --single-branch --branch main --depth 1 https://github.com/wseinsshop-alt/-FunPay-Pilot.git "$src"
fi
python3 -I -B "$src/deploy/manager.py" install
