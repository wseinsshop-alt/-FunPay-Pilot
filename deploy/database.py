"""Fixed service-user commands for the installer, independent of the schema in the next release."""

import os
import sys
from pathlib import Path


def main():
    if os.getuid() == 0 or len(sys.argv) != 2:
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import backup

    key = Path("/etc/funpay-pilot/stock.key").read_bytes().strip()
    db = Path("/var/lib/funpay-pilot/pilot.sqlite3")
    if sys.argv[1] == "save":
        backup.encrypt_database(db, sys.stdout.buffer, key)
    elif sys.argv[1] == "restore":
        backup.restore(sys.stdin.buffer, db, key, replace=True)
    else:
        return 2
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        raise SystemExit("Ошибка проверки зашифрованной копии.") from None
