"""Reproducible Linux smoke measurement of the actual bot polling loop, with a local transport."""

import asyncio
import json
import os
import resource
import sys
import tempfile
import time
from pathlib import Path

from cryptography.fernet import Fernet

from pilot import views as v
from pilot.bot import Bot
from pilot.catalog import PLUGINS
from pilot.demo import LocalTelegram, seed
from pilot.store import Store

from .offline import isolate


def size(path):
    return sum(
        f.stat().st_size
        for f in path.rglob("*")
        if f.is_file() and not f.is_symlink() and "__pycache__" not in f.parts
    )


def rss(field="VmRSS"):
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("Нужен Linux с procfs.")


class MeasurementAPI(LocalTelegram):
    def __init__(self, store, stop):
        super().__init__()
        self.stop = stop
        self.store = store
        self.query = 0
        self.measure = {}
        self.started = time.monotonic()

    async def verify(self):
        return {"id": 1, "username": "Preview"}

    def populate(self):
        s = self.store
        seed(s)
        for plugin in PLUGINS:
            s.toggle(plugin)
        s.set("delivery_template", "{product}")
        s.set("review:positive", "Спасибо за отзыв.")
        s.set("reminder_template", "Проверьте локальный статус.")
        s.set("support_interval", 120)
        s.set("reminder_interval", 60)
        s.set("payout_threshold", {"currency": "RUB", "minor": 2500})
        for i in range(3):
            w = s.warehouse(f"Склад {i + 1}")
            s.import_codes(w, "\n".join(f"DEMO-{i}-{n:04d}" for n in range(200)).encode())
            s.bind(str(100 + i), w)
        for n in range(30):
            order = f"DEMO{n}"
            s.reserve(order, str(100 + n % 3), 2)
            s.record_delivery(order)
            s.put_event(f"review{n}", "review", {"stars": 5})

    async def call(self, method, **kwargs):
        if method != "getUpdates":
            return await super().call(method, **kwargs)
        await asyncio.sleep(0)
        if kwargs["timeout"] == 1:
            return []
        if not self.query:
            self.measure["idle_rss_bytes"] = rss()
            self.started = time.monotonic()
            self.populate()
        if self.query >= 5:
            self.measure.update(
                loaded_rss_bytes=rss(),
                peak_rss_bytes=rss("VmHWM"),
                seconds=round(time.monotonic() - self.started, 3),
            )
            self.stop.set()
            return []
        steps = [
            "/start",
            v.MENU,
            v.ACCOUNT,
            PLUGINS["review"][0],
            v.BACK,
            v.BACK,
            v.SALES,
            PLUGINS["delivery"][0],
            v.STOCK,
            v.BACK,
            v.BACK,
            v.BACK,
        ]
        out = []
        for i, t in enumerate(steps):
            seq = self.query * len(steps) + i + 1
            out.append(
                {
                    "update_id": seq,
                    "message": {
                        "from": {"id": 1},
                        "chat": {"id": 1, "type": "private"},
                        "message_id": seq + 10,
                        "text": t,
                    },
                }
            )
        self.query += 1
        return out


async def run():
    isolate()
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    limit = min(n for n in (soft, hard, 2 * 1024**3) if n > 0)
    resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    with tempfile.TemporaryDirectory(prefix="pilot-profile-") as directory:
        root = Path(directory)
        store = Store(root / "test.sqlite3", Fernet.generate_key(), demo=True)
        stop = asyncio.Event()
        api = MeasurementAPI(store, stop)
        bot = Bot(store, api, {1, 2})
        await bot.run(stop)
        assert store.get("telegram_offset") == 61 and len(store.reservations()) == 30
        assert sum(w["available"] for w in store.warehouses()) == 540
        store.checkpoint()
        package = Path(v.__file__).parent
        print(
            json.dumps(
                {
                    **api.measure,
                    "sqlite_bytes": store.path.stat().st_size,
                    "app_bytes": size(package),
                    "local_plugin_sources_bytes": sum(
                        (package / name).stat().st_size
                        for name in ("catalog.py", "workflows.py", "inventory.py", "validation.py")
                    ),
                    "venv_bytes": size(Path(sys.prefix)) if sys.prefix != sys.base_prefix else None,
                    "cpu_affinity": len(os.sched_getaffinity(0)),
                    "address_space_limit": limit,
                    "python": sys.version.split()[0],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    asyncio.run(run())
