"""Service and offline database commands. Never put secrets in command arguments."""

import asyncio
import os
import sys
from pathlib import Path

from . import backup
from .bot import Bot
from .store import Store
from .telegram import Telegram, TelegramError, validate_admins


def main():
    os.umask(0o077)
    directory = Path(os.environ["PILOT_DEV_DATA"])
    keyfile = Path(os.environ["PILOT_KEY_FILE"])
    if (
        not directory.is_absolute()
        or directory.is_symlink()
        or keyfile.is_symlink()
        or not keyfile.is_file()
        or keyfile.stat().st_mode & 0o077
    ):
        raise SystemExit("Проверьте каталог данных и права ключа шифрования.")
    key = keyfile.read_bytes().strip()
    path = directory / "pilot-dev.sqlite3"
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "backup":
        backup.backup(path, Path(args[1]), key)
        return
    if len(args) == 3 and args[0] == "restore":
        with Path(args[1]).open("rb") as stream:
            backup.restore(stream, Path(args[2]), key)
        return
    store = Store(path, key)
    if args == ["prepare"]:
        store.check()
        return
    if args:
        raise SystemExit("Неизвестный режим Pilot.")
    api = Telegram(os.environ["PILOT_TOKEN"])
    admins = validate_admins(os.environ["PILOT_ADMINS"])
    asyncio.run(Bot(api, store, admins).run())


if __name__ == "__main__":
    try:
        main()
    except TelegramError as exc:
        raise SystemExit(f"Telegram не подтвердил готовность. Код {exc.code or 'сеть'}.") from None
    except Exception as exc:
        raise SystemExit(
            f"Ошибка Pilot ({type(exc).__name__}). Проверьте конфигурацию, ключ и базу."
        ) from None
