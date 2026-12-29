import argparse
import asyncio
import fcntl
import getpass
import logging
import os
import re
import signal
import sqlite3
import sys
from decimal import InvalidOperation
from pathlib import Path

from . import __version__, adapter, backup, branding, demo
from .bot import Bot
from .errors import InputError
from .funpay import PilotError
from .store import Store, load_key
from .telegram import Telegram, TelegramError, validate_admins
from .validation import amount_minor, delivery_text, event_payload, snapshot
from .workflows import Engine


def open_store():
    root = Path(os.environ.get("PILOT_DATA", "./data")).resolve()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "pilot.sqlite3"
    key_path = Path(os.environ.get("PILOT_KEY_FILE", root / "stock.key"))
    return Store(path, load_key(key_path, create=not path.exists())), root


async def start(store, root):
    admins = validate_admins(os.environ.get("PILOT_ADMINS", ""))
    api = Telegram(os.environ.get("PILOT_TOKEN", ""))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    with (root / "bot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise InputError("Бот уже запущен. Второй экземпляр остановлен.") from None
        await Bot(store, api, admins).run(stop)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    p = argparse.ArgumentParser(description="FunPay Pilot — локальная панель")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("check")
    imp = sub.add_parser("import-codes")
    imp.add_argument("warehouse", type=int)
    imp.add_argument("file", type=Path)
    stock = sub.add_parser("create-warehouse")
    stock.add_argument("name")
    bind = sub.add_parser("bind")
    bind.add_argument("lot")
    bind.add_argument("warehouse", type=int)
    reserve = sub.add_parser("reserve")
    reserve.add_argument("order")
    reserve.add_argument("lot")
    reserve.add_argument("qty", type=int)
    codes = sub.add_parser("reserved-codes")
    codes.add_argument("order")
    codes.add_argument("--message", action="store_true", help="Сформировать текст только в этом терминале.")
    delivery = sub.add_parser("record-delivery")
    delivery.add_argument("order")
    ev = sub.add_parser("event")
    ev.add_argument("id")
    ev.add_argument("kind")
    ev.add_argument("file", type=Path)
    snap = sub.add_parser("snapshot")
    snap.add_argument("file", type=Path)
    b = sub.add_parser("backup")
    b.add_argument("file", type=Path)
    sub.add_parser("key", help="Проверить и заменить ключ в защищённом терминале")
    sub.add_parser("disconnect")
    sub.add_parser("idle-check")
    sub.add_parser("check-telegram")
    sub.add_parser("check-avatar")
    sub.add_parser("migrate-key")
    sub.add_parser("version")
    preview = sub.add_parser("demo")
    preview.add_argument("--tour", action="store_true")
    state = sub.add_parser("reservation-state")
    state.add_argument("order")
    state.add_argument("state", choices=["unknown", "error", "cancelled", "retired"])
    restore = sub.add_parser("restore-copy")
    restore.add_argument("source", type=Path)
    restore.add_argument("destination", type=Path)
    args = p.parse_args()
    try:
        if args.cmd == "version":
            print(__version__)
            return 0
        if args.cmd == "demo":
            asyncio.run(demo.run(args.tour))
            return 0
        if args.cmd == "check-avatar":
            print("Проверено байтов JPEG:", len(branding.jpeg()))
            return 0
        if args.cmd == "check-telegram":
            validate_admins(os.environ.get("PILOT_ADMINS", ""))
            api = Telegram(os.environ.get("PILOT_TOKEN", ""))
            print(asyncio.run(api.verify())["username"])
            return 0
        s, root = open_store()
        if (
            args.cmd not in {"run", "check", "migrate-key", "idle-check"}
            and (root / "maintenance.lock").exists()
        ):
            raise ValueError("Установка обновления.")
        if args.cmd == "migrate-key":
            if s.get("funpay_key_cipher") is None and os.environ.get("PILOT_GOLDEN_KEY"):
                adapter.save_key(s, os.environ["PILOT_GOLDEN_KEY"])
            s.check()
            return 0
        if args.cmd == "key":
            if not adapter.permitted():
                print("Ввод закрыт. Разрешение на чтение аккаунта не подтверждено.", file=sys.stderr)
                return 1
            if not sys.stdin.isatty() or not sys.stderr.isatty():
                raise ValueError("Нужен локальный терминал.")
            generation = s.get("generation", 0)
            key = getpass.getpass("Новый ключ своего аккаунта (Enter — отмена): ")
            if not key:
                print("Отменено. Ключ не изменён.")
                return 0
            adapter.replace_key(s, key, generation)
            print("Подключение подтверждено. Ключ сохранён.")
            return 0
        if args.cmd == "disconnect":
            adapter.disconnect(s)
            print("Ключ отключён.")
            return 0
        if args.cmd == "idle-check":
            s.ensure_idle()
            return 0
        if args.cmd == "restore-copy":
            with args.source.open("rb") as stream:
                backup.restore(stream, args.destination, s.key)
            print("Копия проверена и восстановлена в отдельный файл.")
            return 0
        if args.cmd == "run":
            asyncio.run(start(s, root))
        elif args.cmd == "check":
            s.check()
            print("SQLite и ключ склада: OK. Сеть не проверялась.")
        elif args.cmd == "create-warehouse":
            print("ID склада:", s.warehouse(args.name))
        elif args.cmd == "import-codes":
            if args.file.stat().st_size > 1_000_000:
                raise ValueError("Файл слишком большой")
            print("Добавлено, дубликатов:", *s.import_codes(args.warehouse, args.file.read_bytes()))
        elif args.cmd == "bind":
            s.bind(args.lot, args.warehouse)
            print("Локальная привязка сохранена")
        elif args.cmd == "reserve":
            print(
                "Зарезервировано" if s.reserve(args.order, args.lot, args.qty) else "Резерв уже существует"
            )
        elif args.cmd == "reserved-codes":
            if not sys.stdout.isatty() or not sys.stdin.isatty():
                raise ValueError("Просмотр кодов разрешён только в локальном интерактивном терминале")
            if args.message:
                buyer = input("Имя покупателя для локального текста: ")
                lot = input("Название лота для локального текста: ")
            with s.tx():
                codes = s.get_reserved_codes(args.order)
                if not codes:
                    raise InputError("Нет открытого резерва для просмотра.")
                text = (
                    delivery_text(s.get("delivery_template") or "", codes, args.order, buyer, lot)
                    if args.message
                    else "\n".join(codes)
                )
                s.mark_reservation(args.order, "sending")
            print(text)
        elif args.cmd == "reservation-state":
            if args.state == "retired" and (
                not sys.stdin.isatty()
                or input("Навсегда списать коды без возврата в остаток? Введите СПИСАТЬ: ") != "СПИСАТЬ"
            ):
                raise InputError("Списание отменено.")
            s.mark_reservation(args.order, args.state)
            print("Состояние локального резерва обновлено.")
        elif args.cmd == "record-delivery":
            if not s.record_delivery(args.order):
                raise ValueError("Нет открытого резерва")
            print("Локальная отметка доставки сохранена")
        elif args.cmd == "event":
            if args.file.stat().st_size > 8192:
                raise ValueError("Файл слишком большой")
            if not re.fullmatch("[a-zA-Z0-9_-]{1,64}", args.id):
                raise ValueError("Неверный ID события.")
            print(
                "Принято"
                if s.put_event(
                    args.id, args.kind, event_payload(args.kind, args.file.read_text(encoding="utf-8"))
                )
                else "Дубликат"
            )
            Engine(s).tick()
        elif args.cmd == "snapshot":
            v = snapshot(args.file)
            old = s.get("snapshot", {})
            if old and (old.get("account") != v["account"] or old["observed_at"] > v["observed_at"]):
                raise ValueError("Другой аккаунт или устаревшие данные")
            with s.tx():
                live = s.get("funpay_live", {}).get("snapshot", {})
                if live and live.get("account") != v["account"]:
                    raise ValueError("Другой профиль.")
                s.set("snapshot", v)
                if "available" in v:
                    s.put_event(
                        "snapshot:" + v["observed_at"],
                        "balance",
                        {
                            "currency": v["currency"],
                            "amount_minor": amount_minor(v["available"], zero=True),
                        },
                    )
            Engine(s).tick()
            print("Локальный снимок сохранён")
        elif args.cmd == "backup":
            s.backup(args.file)
            print("Резервная копия создана (ключ хранится отдельно)")
        return 0
    except InputError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except TelegramError as exc:
        print(f"Ошибка Telegram. {exc}", file=sys.stderr)
        return 1
    except PilotError as exc:
        print(adapter.key_failure(exc) + " Прежний ключ не изменён.", file=sys.stderr)
        return 1
    except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error, InvalidOperation):
        # Never print arbitrary JSON, filesystem secrets, or Telegram URLs.
        print(
            "Ошибка выполнения. Проверьте конфигурацию, формат данных и доступность службы.",
            file=sys.stderr,
        )
        return 1
    except Exception:
        logging.error("Непредвиденная локальная ошибка; данные и ключи скрыты")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
