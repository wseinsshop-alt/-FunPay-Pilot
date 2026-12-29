#!/usr/bin/env bash
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo 'Запустите sudo bash install.sh'; exit 1; }
cd -- "$(dirname -- "$0")"
[[ -f pilot/__main__.py && -f deploy/funpay-pilot.service ]] || { echo 'Неполный исходный код'; exit 1; }
command -v systemctl >/dev/null
command -v git >/dev/null || { apt-get update; apt-get install -y --no-install-recommends git; }
if systemctl is-active --quiet funpay-pulse.service; then echo 'Сначала остановите старую службу funpay-pulse; она не изменена.'; exit 1; fi
command -v python3 >/dev/null && python3 -c 'import cryptography' 2>/dev/null || { apt-get update; apt-get install -y --no-install-recommends python3 python3-cryptography; }
getent passwd funpay-pilot >/dev/null || useradd --system --user-group --home-dir /var/lib/funpay-pilot --shell /usr/sbin/nologin funpay-pilot
install -d -m 0755 /opt/funpay-pilot/releases
install -d -m 0700 -o funpay-pilot -g funpay-pilot /var/lib/funpay-pilot
install -d -m 0750 -o root -g funpay-pilot /etc/funpay-pilot
install -d -m 0700 /var/backups/funpay-pilot
umask 077
if [[ ! -f /etc/funpay-pilot/bot.env ]]; then
  read -r -p 'Telegram ID администраторов (через запятую): ' admins
  admins="${admins// /}"
  [[ $admins =~ ^[1-9][0-9]{0,15}(,[1-9][0-9]{0,15})*$ ]] || { echo 'Неверные ID'; exit 1; }
  read -r -s -p 'Токен Telegram BotFather: ' token; echo
  [[ $token =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo 'Неверный формат токена'; exit 1; }
  PILOT_TOKEN="$token" python3 - <<'PY'
import json, os, urllib.request
try:
    base='https://api.telegram.org/bot'+os.environ['PILOT_TOKEN']+'/'
    for method in ('getMe','getWebhookInfo'):
        with urllib.request.urlopen(base+method,timeout=15) as r: data=json.load(r)
        if not data['ok'] or (method=='getWebhookInfo' and data['result'].get('url')):raise RuntimeError()
except Exception:raise SystemExit('Проверка Telegram не пройдена: токен, сеть или активный webhook. Ничего не удалено.') from None
PY
  printf 'PILOT_ADMINS=%s\nPILOT_TOKEN=%s\n' "$admins" "$token" > /etc/funpay-pilot/bot.env
  unset token
  chmod 0600 /etc/funpay-pilot/bot.env
fi
if ! grep -q '^PILOT_GOLDEN_KEY=' /etc/funpay-pilot/bot.env && [[ -t 0 ]]; then
  read -r -s -p 'Новый Golden Key своего аккаунта (Enter — пропустить): ' key; echo
  if [[ -n $key ]]; then
    [[ $key =~ ^[A-Za-z0-9_-]{16,128}$ ]] || { echo 'Неверный формат ключа'; exit 1; }
    printf 'PILOT_GOLDEN_KEY=%s\n' "$key" >> /etc/funpay-pilot/bot.env
    unset key
  fi
fi
chmod 0600 /etc/funpay-pilot/bot.env
old="$(readlink /opt/funpay-pilot/current || true)"
release="$(mktemp -d /opt/funpay-pilot/releases/build.XXXXXXXX)"
cp -r pilot tests "$release/"
chmod -R a+rX "$release"
chmod 0755 "$release"
if [[ -f /var/lib/funpay-pilot/pilot.sqlite3 ]]; then
  python3 - /var/lib/funpay-pilot/pilot.sqlite3 "/var/backups/funpay-pilot/$(date +%s).sqlite3" <<'PY'
import sqlite3,sys
with sqlite3.connect(sys.argv[1]) as s,sqlite3.connect(sys.argv[2]) as d:s.backup(d)
PY
fi
(cd "$release" && runuser -u funpay-pilot -- env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q)
(cd "$release" && runuser -u funpay-pilot -- env PILOT_DATA=/var/lib/funpay-pilot python3 -m pilot check)
install -m 0644 deploy/funpay-pilot.service /etc/systemd/system/funpay-pilot.service
ln -sfn "$release" /opt/funpay-pilot/current
install -m 0755 deploy/update.sh /usr/local/sbin/funpay-pilot-update
install -m 0644 deploy/funpay-pilot-update.service /etc/systemd/system/funpay-pilot-update.service
install -m 0644 deploy/funpay-pilot-update.path /etc/systemd/system/funpay-pilot-update.path
systemctl daemon-reload
systemctl enable --now funpay-pilot-update.path
systemctl enable funpay-pilot.service
if ! systemctl restart funpay-pilot.service || ! (sleep 3; systemctl is-active --quiet funpay-pilot.service); then
  if [[ -n $old && -d $old ]]; then ln -sfn "$old" /opt/funpay-pilot/current; systemctl restart funpay-pilot.service || true; else systemctl stop funpay-pilot.service || true; fi
  echo 'Запуск не удался. Проверьте журнал службы.'; exit 1
fi
echo 'Служба запущена. Откройте своего Telegram-бота и отправьте /start. Статус FunPay смотрите в меню.'
