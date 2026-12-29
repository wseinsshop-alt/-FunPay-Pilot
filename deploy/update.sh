#!/usr/bin/env bash
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
base=/opt/funpay-pilot
state=/var/lib/funpay-pilot
exec 9>/run/funpay-pilot-update.lock
flock -n 9 || exit 0
rm -f -- "$state/update.request"
report() {
  printf '%s\n' "$1" > "$base/.update-status.tmp"
  chmod 0644 "$base/.update-status.tmp"
  mv -f "$base/.update-status.tmp" "$base/update-status"
}
report 'Скачивание и проверка новой версии…'
stage="$(mktemp -d "$base/.update.XXXXXXXX")"
release=''
old="$(readlink -f "$base/current")"
success=0
cleanup() {
  rc=$?
  if [[ $success != 1 ]]; then
    report 'Обновление не завершено. Проверьте журнал funpay-pilot-update.'
  fi
  rm -rf -- "$stage"
  exit "$rc"
}
trap cleanup EXIT
# Fixed source, no command or URL supplied by Telegram.
git -c core.hooksPath=/dev/null clone --quiet --depth=1 --branch main --single-branch https://github.com/wseinsshop-alt/-FunPay-Pilot.git "$stage/source"
src="$stage/source"
version() {
  sed -nE "s/^VERSION = __version__ = '([0-9]+\.[0-9]+\.[0-9]+)'$/\1/p" "$1/pilot/__init__.py"
}
current="$(version "$old")"
new="$(version "$src")"
[[ $current =~ ^[0-9]+\.[0-9]+\.[0-9]+$ && $new =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
if [[ $new == "$current" || "$(printf '%s\n' "$current" "$new" | sort -V | tail -n1)" != "$new" ]]; then
  report "Новая версия не требуется: $current"
  success=1
  exit 0
fi
# Never run repository scripts as root. Reject symlinks before copying.
[[ -d "$src/pilot" && -d "$src/tests" ]]
[[ -z "$(find "$src/pilot" "$src/tests" ! -type f ! -type d -print -quit)" ]]
release="$(mktemp -d "$base/releases/build.XXXXXXXX")"
cp -r "$src/pilot" "$src/tests" "$release/"
chmod -R a+rX "$release"
chmod 0755 "$release"
(cd "$release" && runuser -u funpay-pilot -- env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q)
if [[ -f "$state/pilot.sqlite3" ]]; then
  # The service user controls its database; run SQLite against it without root rights.
  tempbackup="$(mktemp "$base/.backup.XXXXXXXX")"
  chown funpay-pilot:funpay-pilot "$tempbackup"
  runuser -u funpay-pilot -- python3 - "$state/pilot.sqlite3" "$tempbackup" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as source, sqlite3.connect(sys.argv[2]) as dest:
    source.backup(dest)
PY
  chown root:root "$tempbackup"
  chmod 0600 "$tempbackup"
  mv -- "$tempbackup" "/var/backups/funpay-pilot/auto-$(date +%s).sqlite3"
fi
ln -sfn "$release" "$base/current"
if ! systemctl restart funpay-pilot.service || ! (sleep 5; systemctl is-active --quiet funpay-pilot.service); then
  ln -sfn "$old" "$base/current"
  systemctl restart funpay-pilot.service || true
  exit 1
fi
report "Установлена версия $new. Служба запущена."
success=1
