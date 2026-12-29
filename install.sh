#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $(id -u) == 0 ]] || { echo "Запустите через sudo."; exit 1; }
BASE=/opt/funpay-pilot-dev
USER_NAME=funpay-pilot-dev
UNIT=funpay-pilot-dev.service
REPO=https://github.com/wseinsshop-alt/-FunPay-Pilot.git
printf '\033[1;36m'
cat <<'LOGO'
  _____             ____              ____  _ _       _
 |  ___|   _ _ __  |  _ \ __ _ _   _ |  _ \(_) | ___ | |_
 | |_ | | | | '_ \ | |_) / _  | | | || |_) | | |/ _ \| __|
 |  _|| |_| | | | ||  __/ (_| | |_| ||  __/| | | (_) | |_
 |_|   \__,_|_| |_||_|   \__,_|\__, ||_|   |_|_|\___/ \__|
                               |___/
                   F U N P A Y   P I L O T
LOGO
printf '\033[0m\n'
echo "Тестовый установщик | Ubuntu | systemd"
exec 9>/run/funpay-pilot-dev-install.lock
flock -n 9 || { echo "Установка уже выполняется."; exit 1; }
step(){ printf '\033[1;34m[%s]\033[0m %s\n' "$1" "$2"; }
step 1 "Проверка зависимостей"
apt-get update
apt-get install -y git python3-venv ca-certificates
id "$USER_NAME" >/dev/null 2>&1 || useradd -r -U -s /usr/sbin/nologin "$USER_NAME"
install -d -m 755 "$BASE" "$BASE/releases"
install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "$BASE/data"
[[ ! -L "$BASE/data" && ! -L "$BASE/bot.env" ]] || { echo "Недопустимый путь данных."; exit 1; }
step 2 "Загрузка новой сборки"
release=$(mktemp -d "$BASE/releases/build.XXXXXXXX")
chmod 755 "$release"
trap 'echo "Установка прервана. Проверяйте вывод выше."' ERR
git clone --depth 1 --branch main --single-branch "$REPO" "$release/src"
chmod -R a+rX "$release/src"
python3 -m venv "$release/venv"
"$release/venv/bin/pip" install --require-hashes -r "$release/src/requirements.lock"
chmod -R a+rX "$release/venv"
step 3 "Офлайн-проверки"
(cd "$release/src"; "$release/venv/bin/python" -m unittest discover -s tests -v)
step 4 "Настройки и защищённое хранилище"
if [[ ! -f "$BASE/bot.env" ]]; then
    ADMINS="${PILOT_INSTALL_ADMINS:-}"
    if [[ -z "$ADMINS" ]]; then read -rp "Telegram ID: " ADMINS </dev/tty; fi
    [[ "$ADMINS" =~ ^[0-9]+(,[0-9]+)*$ ]] || { echo "Некорректный ID."; exit 1; }
    read -rsp "Токен Telegram-бота: " TOKEN </dev/tty
    echo
    [[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "Некорректный токен."; exit 1; }
    cat > "$BASE/bot.env" <<EOF
PILOT_TOKEN=$TOKEN
PILOT_ADMINS=$ADMINS
PILOT_READ_ALLOWED=0
PILOT_DEV_DATA=$BASE/data
PILOT_KEY_FILE=$BASE/data/stock.key
PILOT_AVATAR_FILE=$BASE/data/avatar.jpg
EOF
    unset TOKEN
    read -rp "Есть разрешение на чтение своего аккаунта FunPay? [y/N]: " YES </dev/tty
    if [[ "$YES" == y || "$YES" == Y ]]; then
        sed -i 's/^PILOT_READ_ALLOWED=0$/PILOT_READ_ALLOWED=1/' "$BASE/bot.env"
    fi
fi
chown root:root "$BASE/bot.env"
chmod 600 "$BASE/bot.env"
if [[ ! -f "$BASE/data/stock.key" ]]; then
    "$release/venv/bin/python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > "$BASE/data/stock.key"
fi
chown "$USER_NAME:$USER_NAME" "$BASE/data/stock.key"
chmod 600 "$BASE/data/stock.key"
if [[ -f /root/funpay-pilot-avatar.jpg ]]; then
    if echo "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be  /root/funpay-pilot-avatar.jpg" | sha256sum -c --status; then
        install -m 600 -o "$USER_NAME" -g "$USER_NAME" /root/funpay-pilot-avatar.jpg "$BASE/data/avatar.jpg"
    else
        echo "JPEG не совпадает с оригиналом; старое фото сохранено."
    fi
fi
step 5 "Резервная копия и переключение"
previous=$(readlink "$BASE/current" || true)
backup=$(mktemp -d "$BASE/backup.XXXXXXXX")
systemctl stop "$UNIT" 2>/dev/null || true
cp -a "$BASE/data" "$backup/data"
if [[ -f /etc/systemd/system/"$UNIT" ]]; then cp -a /etc/systemd/system/"$UNIT" "$backup/unit"; fi
ln -s "$release" "$BASE/.current.new.$$"
mv -Tf "$BASE/.current.new.$$" "$BASE/current"
cat > /etc/systemd/system/"$UNIT" <<EOF
[Unit]
Description=FunPay Pilot (development)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory=$BASE/current/src
EnvironmentFile=$BASE/bot.env
ExecStart=$BASE/current/venv/bin/python -B -m pilot
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$BASE/data

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
if systemctl enable --now "$UNIT"; then sleep 4; fi
if ! systemctl is-active --quiet "$UNIT"; then
    echo "Новая служба не подтвердила запуск."
    systemctl stop "$UNIT" || true
    if [[ -f "$backup/unit" ]]; then
        if [[ -n "$previous" && -d "$previous" ]]; then
            ln -s "$previous" "$BASE/.rollback.$"
            mv -Tf "$BASE/.rollback.$" "$BASE/current"
        else
            rm -f -- "$BASE/current"
        fi
        mv "$BASE/data" "$backup/failed-data"
        cp -a "$backup/data" "$BASE/data"
        cp -a "$backup/unit" /etc/systemd/system/"$UNIT"
        systemctl daemon-reload
        systemctl start "$UNIT" || true
        echo "Предыдущий код и данные возвращены; копия: $backup"
    else
        echo "Копия данных: $backup"
    fi
    exit 1
fi
printf '\033[1;32m[OK]\033[0m Служба запущена. Проверьте /start в Telegram.\n'
echo "Логи: journalctl -u $UNIT -f"
echo "Копия данных: $backup"
echo "Полное удаление: sudo bash $BASE/current/src/uninstall.sh"
echo "Офлайн-тесты не подтверждают внешние операции FunPay."
