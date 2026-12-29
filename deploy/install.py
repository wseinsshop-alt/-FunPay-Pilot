"""Initial install and the one-time system migration. Never called by the Telegram process."""

import asyncio
import base64
import getpass
import os
import pwd
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(SOURCE))

from deploy import maintenance as m  # noqa: E402
from pilot import release  # noqa: E402
from pilot.telegram import Telegram, TelegramError, validate_admins  # noqa: E402

ALLOWED = {
    "PILOT_ADMINS",
    "PILOT_TOKEN",
    "PILOT_GOLDEN_KEY",
    "PILOT_READ_ALLOWED",
    "PILOT_KEY_CHAT",
    "PILOT_BUYER_MESSAGES_ALLOWED",
    "PILOT_SUPPORT_TICKETS_ALLOWED",
    "PILOT_USER_AGENT",
}


def read_config(path):
    if path.exists():
        values = {}
        for raw in m.safe_read(path, 16_384).decode("utf-8").splitlines():
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            key, sep, value = raw.partition("=")
            if not sep or key not in ALLOWED or key in values or not value.isprintable():
                raise m.Failure(
                    "Неизвестный или повторяющийся параметр bot.env. Файл сохранён без изменений."
                )
            values[key] = value.strip()
    else:
        if not sys.stdin.isatty() or not sys.stderr.isatty():
            raise m.Failure("Для первой установки требуется интерактивный терминал.")
        values = {
            "PILOT_ADMINS": input("Telegram ID администраторов через запятую: "),
            "PILOT_TOKEN": getpass.getpass("Токен Telegram-бота (ввод скрыт): "),
            "PILOT_KEY_CHAT": "1",
        }
    try:
        values["PILOT_ADMINS"] = ",".join(map(str, validate_admins(values.get("PILOT_ADMINS", ""))))
        Telegram(values.get("PILOT_TOKEN", ""))
        if values.get("PILOT_GOLDEN_KEY") and not re.fullmatch(
            r"[a-zA-Z0-9_-]{16,128}", values["PILOT_GOLDEN_KEY"]
        ):
            raise ValueError
        for key in ("PILOT_READ_ALLOWED", "PILOT_KEY_CHAT", "PILOT_BUYER_MESSAGES_ALLOWED", "PILOT_SUPPORT_TICKETS_ALLOWED"):
            if values.setdefault(key, "0") not in {"0", "1"}:
                raise ValueError
        if not re.fullmatch(r"[A-Za-z0-9 ._()/:+-]{0,180}", values.get("PILOT_USER_AGENT", "")):
            raise ValueError
    except ValueError:
        raise m.Failure("Некорректная конфигурация. Проверьте ID и токен. Данные не выведены.") from None
    return values


def config_bytes(values):
    return "".join(
        f"{key}={value}\n" for key, value in values.items() if key != "PILOT_GOLDEN_KEY"
    ).encode()


def make_directory(path, mode, uid=0, gid=0):
    if path.is_symlink() or path.resolve() != path:
        raise m.Failure("Недопустимый путь установки.")
    path.mkdir(mode=mode, exist_ok=True)
    if not path.is_dir() or path.is_mount():
        raise m.Failure("Небезопасный каталог установки.")
    os.chown(path, uid, gid)
    path.chmod(mode)


def setup_user():
    created = False
    try:
        pwd.getpwnam(m.SERVICE)
    except KeyError:
        subprocess.run(
            [
                "/usr/sbin/useradd",
                "--system",
                "--user-group",
                "--home-dir",
                str(m.DATA),
                "--shell",
                "/usr/sbin/nologin",
                m.SERVICE,
            ],
            check=True,
        )
        created = True
    account = pwd.getpwnam(m.SERVICE)
    if (
        account.pw_uid == 0
        or account.pw_gid == 0
        or account.pw_dir != str(m.DATA)
        or not account.pw_shell.endswith("/nologin")
    ):
        raise m.Failure("Пользователь funpay-pilot уже используется в другой конфигурации.")
    make_directory(m.BASE, 0o755)
    make_directory(m.BASE / "releases", 0o755)
    make_directory(m.BASE / "admin", 0o755)
    make_directory(m.DATA, 0o700, account.pw_uid, account.pw_gid)
    make_directory(m.CONFIG, 0o750, 0, account.pw_gid)
    make_directory(m.BACKUPS, 0o700)
    if created:
        m.atomic(m.CONFIG / ".created-user", b"1\n")
    return account


def prepare_key(account):
    key_path = m.CONFIG / "stock.key"
    legacy = m.DATA / "stock.key"
    if key_path.exists():
        key = m.safe_read(key_path, 256).strip()
    elif legacy.exists():
        key = m.safe_read(legacy, 256).strip()
    elif (m.DATA / "pilot.sqlite3").exists():
        raise m.Failure("Ключ существующей базы не найден. Новый ключ не создан.")
    else:
        key = base64.urlsafe_b64encode(secrets.token_bytes(32))
    if not re.fullmatch(rb"[A-Za-z0-9_-]{43}=", key) or (
        legacy.exists() and m.safe_read(legacy, 256).strip() != key
    ):
        raise m.Failure("Ключи хранения не совпадают. Проверьте резервные копии.")
    m.atomic(key_path, key, 0o640)
    os.chown(key_path, 0, account.pw_gid)


def prepare_python(source):
    lock = source / "requirements.lock"
    name = f"python-{sys.version_info.minor}-{m.file_hash(lock)[:16]}"
    runtime = m.BASE / name
    if runtime.is_symlink():
        raise m.Failure("Недопустимая ссылка на окружение Python.")
    if not runtime.exists():
        previous = os.umask(0o022)
        try:
            subprocess.run(["/usr/bin/python3", "-I", "-m", "venv", str(runtime)], check=True)
            subprocess.run(
                [
                    str(runtime / "bin/python"),
                    "-I",
                    "-m",
                    "pip",
                    "--isolated",
                    "install",
                    "--no-cache-dir",
                    "--disable-pip-version-check",
                    "--require-hashes",
                    "--only-binary=:all:",
                    "-r",
                    str(lock),
                ],
                check=True,
                timeout=300,
            )
        except BaseException:
            if runtime.is_dir():
                shutil.rmtree(runtime)
            raise
        finally:
            os.umask(previous)
    subprocess.run([str(runtime / "bin/python"), "-I", "-m", "pip", "check"], check=True)
    link = m.BASE / ".venv-next"
    link.unlink(missing_ok=True)
    link.symlink_to(runtime)
    os.replace(link, m.BASE / "venv")


def trusted_source(directory):
    source = Path(directory)
    target = release.fetch_release(source, checkout=True)
    # Bootstrap scripts and the application version must match exactly the selected trusted main.
    for rel in (
        "install.sh",
        "uninstall.sh",
        "deploy/install.py",
        "deploy/maintenance.py",
        "deploy/protocol",
        "pilot/__init__.py",
        "pilot/release.py",
        "pilot/telegram.py",
        "requirements.lock",
    ):
        if m.file_hash(SOURCE / rel) != m.file_hash(source / rel):
            raise m.Failure(
                "Локальная версия отличается от main. Скачайте актуальный проверенный установщик."
            )
    return target


def resources():
    db = m.DATA / "pilot.sqlite3"
    required = (db.stat().st_size * 2 if db.is_file() else 0) + 32 * 1024**2
    for path in (m.DATA, m.BACKUPS, Path(tempfile.gettempdir())):
        if shutil.disk_usage(path).free < required:
            raise m.Failure("Недостаточно места для резервной копии и отката.")


def prepare_worker(source):
    for rel in (
        "pilot/backup.py",
        "pilot/release.py",
        "deploy/maintenance.py",
        "deploy/database.py",
        "deploy/protocol",
        "uninstall.sh",
        "requirements.lock",
    ):
        m.atomic(m.BASE / "admin" / Path(rel).name, m.safe_read(source / rel, 1_000_000), 0o644)
    for src, dest in (("deploy/update.sh", m.HELPER), ("deploy/ctl.sh", m.CONTROL)):
        m.atomic(dest, m.safe_read(source / src, 65_536), 0o755)
    avatar = SOURCE / "assets/avatar.jpg"
    if avatar.exists():
        if m.file_hash(avatar) != m.AVATAR_HASH:
            raise m.Failure("JPEG не совпадает с утверждённым оригиналом.")
        m.atomic(m.CONFIG / "avatar.jpg", m.safe_read(avatar, 100_000), 0o644)


def install(source, target, values):
    if (m.BASE / "recovery.json").exists():
        raise m.Failure("Сначала завершите начатое восстановление.")
    previous = m.current()
    if previous:
        version = release.parse_version(m.safe_read(previous / "pilot/__init__.py", 4096))
        if release.version_tuple(version) > release.version_tuple(target.version):
            raise m.Failure("Понижение версии запрещено.")
    account = setup_user()
    resources()
    prepare_key(account)
    prepare_python(source)
    prepare_worker(source)
    path = m.build(source, target.commit)
    print("[4/6] Проверка зависимостей, сборки и офлайн-тестов", flush=True)
    m.test_release(path)
    config = m.CONFIG / "bot.env"
    previous_files = {
        p: m.safe_read(p, 65536) if p.exists() else None
        for p in (config, *(m.UNIT_DIR / u for u in m.UNITS))
    }

    def provision(new):
        m.app(new, "migrate-key", env={"PILOT_GOLDEN_KEY": values.get("PILOT_GOLDEN_KEY", "")})
        m.atomic(config, config_bytes(values))
        for unit in m.UNITS:
            m.atomic(m.UNIT_DIR / unit, m.safe_read(source / "deploy" / unit, 65536), 0o644)
        m.systemctl("daemon-reload")
        m.systemctl("enable", m.UNIT)
        m.systemctl("enable", "--now", m.WATCH)

    def rollback():
        if previous is None:
            m.systemctl("disable", "--now", m.WATCH, check=False)
            m.systemctl("disable", m.UNIT, check=False)
        for file, data in previous_files.items():
            if data is None:
                file.unlink(missing_ok=True)
            else:
                m.atomic(file, data, 0o600 if file == config else 0o644)
        m.systemctl("daemon-reload")

    print("[5/6] Миграция SQLite, запуск и проверка polling", flush=True)
    request = {
        "action": "update",
        "id": secrets.token_hex(16),
        "version": target.version,
        "commit": target.commit,
    }
    username = m.activate(path, target, request, provision=provision, undo=rollback)
    if (m.DATA / "stock.key").exists():
        (m.DATA / "stock.key").unlink()
    return username, (path / "assets/avatar.jpg").exists()


def main():
    if os.geteuid() != 0 or len(sys.argv) != 1:
        return 2
    try:
        with m.file_lock(m.LOCK), tempfile.TemporaryDirectory(prefix="pilot-install-") as directory:
            print("[3/6] Проверка источника main и подключения Telegram", flush=True)
            target = trusted_source(directory)
            values = read_config(m.CONFIG / "bot.env")
            info = asyncio.run(Telegram(values["PILOT_TOKEN"]).verify())
            username, has_avatar = install(Path(directory), target, values)
            if info["username"] != username:
                raise m.Failure("Не совпало имя Telegram-бота. Проверьте конфигурацию.")
            print(
                "\n[6/6] Установка завершена\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "  FunPay • Pilot\n"
                f"  Версия: {target.version}\n"
                f"  Telegram: @{username}\n"
                "  Служба: запущена · автозапуск включён\n"
                "  Офлайн-тесты: пройдены\n"
                f"  Ввод Golden Key в Telegram: {'доступен' if values['PILOT_KEY_CHAT'] == '1' else 'отключён'}\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"  Откройте @{username} → /start → Настройки → Golden Key\n"
                "  Локальный ввод через VPS: sudo funpay-pilot-ctl key"
            )
            if not has_avatar:
                print(
                    "Локальный JPEG не найден. Перед применением оформления добавьте разрешённый оригинал."
                )
            return 0
    except (m.Failure, release.ReleaseError, TelegramError) as exc:
        print(str(exc), file=sys.stderr)
    except (KeyboardInterrupt, EOFError):
        print("Установка прервана. Проверьте состояние службы.", file=sys.stderr)
    except Exception:
        print("Установка не завершена. Проверьте зависимости, каталог и журнал systemd.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
