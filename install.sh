#!/usr/bin/env bash
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
if (( $# > 1 )) || [[ $# -eq 1 && "$1" != --enable-plugins && "$1" != --enable-sleep && "$1" != --preview ]]; then
    echo 'Использование: bash install.sh [--preview | --enable-plugins | --enable-sleep]' >&2
    exit 2
fi
preview=false
if [[ ${1:-} == --preview ]]; then preview=true; fi
if ! "$preview" && [[ "$(id -u)" != 0 ]]; then
    echo 'Запустите установку через sudo.' >&2
    exit 1
fi

cyan='' lilac='' dim='' reset='' width=0
if [[ -t 1 && ${TERM:-dumb} != dumb ]]; then
    width="$(tput cols 2>/dev/null || echo 0)"
    if [[ ! -v NO_COLOR ]]; then
        cyan=$'\033[1;96m' lilac=$'\033[1;95m' dim=$'\033[90m' reset=$'\033[0m'
    fi
fi
wide=false
if [[ "$width" =~ ^[0-9]+$ && "$width" -ge 60 && "$(locale charmap 2>/dev/null)" == UTF-8 ]]; then
    wide=true
fi
printf '\n'
if "$wide"; then
    printf '  %s%s   %s%s%s\n' "$cyan" '█▀▀▀             █▀▀▄           ' "$lilac" '█▀▀▄ ▀ █      ▄ ' "$reset"
    printf '  %s%s   %s%s%s\n' "$cyan" '█▄▄  █  █ █▀▀▄   █▄▄▀ ▄▀▀█ █  █ ' "$lilac" '█▄▄▀ █ █ ▄▀▀▄ █▀' "$reset"
    printf '  %s%s   %s%s%s\n' "$cyan" '█    █  █ █  █   █    █  █ █  █ ' "$lilac" '█    █ █ █  █ █ ' "$reset"
    printf '  %s%s   %s%s%s\n' "$cyan" '█    ▀▄▄█ █  █   █    ▀▄▄█ ▀▄▄█ ' "$lilac" '█    █ █ ▀▄▄▀ ▀▄' "$reset"
    printf '  %s                           ▄▄▄▀%s\n' "$cyan" "$reset"
else
    printf '  %sFunPay Pilot%s\n' "$cyan" "$reset"
fi
if "$preview"; then printf '\n  ДЕМО  ·  Без изменений системы\n'; fi
printf '\n  %s01/05%s  ' "$cyan" "$reset"
if "$wide"; then
    printf '%s━━%s────────%s  ' "$cyan" "$dim" "$reset"
fi
printf 'Система и зависимости\n'
project="$(cd -- "$(dirname -- "$0")" && pwd -P)"
local_checkout=false
# A single downloaded bootstrap must never run a neighbouring /tmp/deploy/manager.py.
if [[ ${0##*/} == install.sh && -f "$0" && -f "$project/deploy/manager.py" &&
      -f "$project/pilot/__init__.py" && -f "$project/requirements.lock" ]]; then
    local_checkout=true
fi
if "$preview"; then
    if "$local_checkout"; then
        python3 -I -B "$project/deploy/manager.py" preview
    else
        echo '  Полный просмотр доступен из каталога проекта.'
    fi
    exit 0
fi
[[ -r /etc/os-release && -d /run/systemd/system ]] || { echo 'Нужны Ubuntu 24.04 или Debian 13 с работающим systemd.'; exit 1; }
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
export DEBIAN_FRONTEND=noninteractive
packages=()
for package in python3 python3-venv git ca-certificates tzdata; do
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]]; then
        packages+=("$package")
    fi
done
if ((${#packages[@]})); then
    apt-get update -qq
    apt-get install -y --no-install-recommends --no-remove "${packages[@]}"
fi
python3 -I -c 'import sys; sys.exit(sys.version_info[:2] not in {(3,12),(3,13)})' || { echo 'Требуется Python 3.12 или 3.13.'; exit 1; }
if "$local_checkout"; then
    src="$project"
else
    src="$(mktemp -d)"
    trap 'rm -rf -- "$src"' EXIT
    git clone --quiet --single-branch --branch main --depth 1 https://github.com/wseinsshop-alt/-FunPay-Pilot.git "$src"
fi
python3 -I -B "$src/deploy/manager.py" install "$@"
