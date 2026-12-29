"""Developer entrypoint; production installer is not available in stage one."""

import asyncio
import os
from pathlib import Path
from .bot import Bot
from .store import Store
from .telegram import Telegram, validate_admins


def main():
    directory = Path(os.environ["PILOT_DEV_DATA"])
    if directory.resolve() == Path("/var/lib/funpay-pilot"):
        raise SystemExit("Используйте отдельный каталог разработки, не производственную базу.")
    keyfile = Path(os.environ["PILOT_KEY_FILE"])
    if keyfile.is_symlink() or keyfile.stat().st_mode & 0o077:
        raise SystemExit("Ключ шифрования должен быть защищён.")
    store = Store(directory / "pilot-dev.sqlite3", keyfile.read_bytes().strip())
    asyncio.run(
        Bot(Telegram(os.environ["PILOT_TOKEN"]), store, validate_admins(os.environ["PILOT_ADMINS"])).run()
    )


if __name__ == "__main__":
    main()
