"""Interactive preview of the same Bot and reply keyboards, no credentials or network."""

import asyncio
import html
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from cryptography.fernet import Fernet

from . import views as v
from .bot import Bot
from .store import Store


class LocalTelegram:
    def __init__(self):
        self.counter = 0
        self.screens = {}

    async def send(self, chat, text, rows=None):
        self.counter += 1
        if rows is not None:
            self.screens[chat] = (text, rows)
        return {"message_id": self.counter}

    async def call(self, method, **kwargs):
        if method == "editMessageText":
            uid = kwargs["chat_id"]
            self.screens[uid] = (kwargs["text"], self.screens[uid][1])
            return {"message_id": kwargs["message_id"]}
        if method == "deleteMessage":
            return True
        raise AssertionError("Сетевой метод недоступен в демо.")

    async def download_txt(self, document):
        return b"LICENSE-DEMO-001\nLICENSE-DEMO-002\nLICENSE-DEMO-002\n"


def seed(s):
    s.set(
        "snapshot",
        {
            "account": "Демо",
            "balance": 0,
            "available": "12.50",
            "currency": "RUB",
            "rating": "4.9",
            "active": 1,
            "completed": 2,
            "cancelled": 0,
            "total": 3,
            "observed_at": datetime.now(UTC).isoformat(),
        },
    )
    s.put_event("demo-balance", "balance", {"currency": "RUB", "amount_minor": 1250})
    s.put_event(
        "demo-slot",
        "raise_slot",
        {"section": "DEMO", "active": True, "available_at": datetime.now(UTC).isoformat()},
    )


def show_screen(api):
    text, rows = api.screens[1]
    print("\n" + html.unescape(re.sub("</?b>", "", text)))
    buttons = []
    for row in rows:
        printed = []
        for item in row:
            label = item[0] if isinstance(item, tuple) else item
            buttons.append(label)
            printed.append(f"[{len(buttons)}. {label}]")
        print("  ".join(printed))
    return buttons


async def run(tour=False):
    with tempfile.TemporaryDirectory(prefix="pilot-demo-") as root:
        s = Store(Path(root) / "demo.sqlite3", Fernet.generate_key(), demo=True)
        seed(s)
        api = LocalTelegram()
        bot = Bot(s, api, {1})
        bot.engine.tick()
        print(
            "Офлайн-демо. Только примеры. Не вводите реальные ключи и данные.\n"
            "Введите номер кнопки, текст, :txt для примера файла или /exit для выхода."
        )
        route = iter(
            [
                v.MENU,
                v.ACCOUNT,
                v.BACK,
                v.SALES,
                v.BACK,
                v.BACK,
                v.SETTINGS,
                v.GOLD,
                v.BACK,
                v.BRAND,
                v.BACK,
                v.UPDATE,
                v.BACK,
                v.NOTIFY,
                v.BACK,
                v.SLEEP,
                v.BACK,
                v.RESET,
                v.BACK,
                v.BACK,
            ]
        )
        current = "/start"
        while True:
            message = {"chat": {"type": "private", "id": 1}, "from": {"id": 1}, "text": current}
            if current == ":txt":
                message.pop("text")
                message["document"] = {"demo": True}
            await bot.handle({"message": message})
            options = show_screen(api)
            if tour:
                current = next(route, None)
                if current is None:
                    return
                if current not in options:
                    raise RuntimeError("Нарушена навигация демо.")
                continue
            try:
                current = await asyncio.to_thread(input, "> ")
            except EOFError:
                return
            if current == "/exit":
                return
            if (
                (not bot.pending.get(1) or len(options) > 1)
                and current.isdecimal()
                and len(current) < 3
                and 1 <= int(current) <= len(options)
            ):
                current = options[int(current) - 1]
