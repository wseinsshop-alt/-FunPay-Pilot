import asyncio
import fcntl
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from pilot import __version__, adapter, updater, views
from pilot.__main__ import start
from pilot.bot import Bot
from pilot.demo import LocalTelegram
from pilot.errors import InputError
from pilot.store import Store
from pilot.telegram import TelegramError


class PollingTelegram(LocalTelegram):
    def __init__(self, stop):
        super().__init__()
        self.stop = stop
        self.polls = []

    async def verify(self):
        return {"id": 35, "is_bot": True, "username": "Example"}

    async def call(self, method, **kwargs):
        if method != "getUpdates":
            return await super().call(method, **kwargs)
        self.polls.append(kwargs)
        await asyncio.sleep(0)
        if len(self.polls) == 1:
            return []
        if len(self.polls) == 2:
            return [
                {
                    "update_id": 10,
                    "message": {
                        "message_id": 50,
                        "from": {"id": 1},
                        "chat": {"type": "private", "id": 1},
                        "text": "/start",
                    },
                }
            ]
        self.stop.set()
        return []


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(
            os.environ,
            {
                "PILOT_DATA": tmp.name,
                "PILOT_ADMINS": "1,2",
                "PILOT_TOKEN": "1:dummy",
                "PILOT_READ_ALLOWED": "0",
                "PILOT_GOLDEN_KEY": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        status = patch.object(updater, "STATUS", self.root / "status")
        status.start()
        self.addCleanup(status.stop)
        self.store = Store(self.root / "db", Fernet.generate_key())
        self.stop = asyncio.Event()
        self.api = PollingTelegram(self.stop)
        self.bot = Bot(self.store, self.api, {1, 2})

    async def test_ready_after_poll_probe_and_offset(self):
        with patch.object(adapter, "reader") as reader:
            await self.bot.run(self.stop)
            reader.assert_not_called()
        ready = json.loads((self.root / "ready.json").read_text())
        self.assertEqual((ready["version"], ready["pid"]), (__version__, os.getpid()))
        self.assertNotIn("offset", self.api.polls[0])
        self.assertEqual(self.api.polls[-1]["offset"], 11)
        self.assertEqual(self.store.get("telegram_offset"), 11)
        self.assertEqual(self.api.screens[1][1], [[views.MENU, views.SETTINGS]])

    async def test_conflict_never_ready_or_silent(self):
        self.api.call = AsyncMock(side_effect=TelegramError(code=409))
        with self.assertRaises(TelegramError):
            await self.bot.run(self.stop)
        self.assertFalse((self.root / "ready.json").exists())
        with self.assertRaises(InputError):
            await self.bot._poll(self.stop, None)
        self.api.call = AsyncMock(side_effect=TelegramError(code=401))
        with self.assertRaises(InputError):
            await self.bot._poll(self.stop, None)

    async def test_two_instances_are_rejected(self):
        with (self.root / "bot.lock").open("a") as lock, patch.object(Bot, "run") as run:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(InputError):
                await start(self.store, self.root)
            run.assert_not_called()

    async def test_start_does_not_consume_during_update(self):
        (self.root / "maintenance.lock").touch()
        task = asyncio.create_task(self.bot.run(self.stop))
        for _ in range(10):
            if (self.root / "ready.json").is_file():
                break
            await asyncio.sleep(0)
        self.assertTrue((self.root / "ready.json").is_file())
        self.assertEqual(len(self.api.polls), 1)
        self.stop.set()
        await task
        self.assertIsNone(self.store.get("telegram_offset"))

    async def test_rate_limit_respects_retry_and_terminates(self):
        self.api.call = AsyncMock(side_effect=TelegramError(code=429, retry_after=80))

        async def stop_waiting(coro, **kwargs):
            self.assertEqual(kwargs["timeout"], 80)
            self.stop.set()
            await coro

        with (
            patch("asyncio.wait_for", side_effect=stop_waiting),
            self.assertLogs("pilot", level="WARNING") as logs,
        ):
            await self.bot._poll(self.stop, None)
        self.assertNotIn("dummy", str(logs.output))

    def test_notice_for_terminal_service_result_only(self):
        status = {
            "id": "b" * 32,
            "action": "update",
            "state": "running",
            "time": 2**31,
            "message": "started",
        }
        updater.STATUS.write_text(json.dumps(status))
        self.bot.update_notice()
        self.assertFalse(self.store.tasks())
        updater.STATUS.write_text(json.dumps({**status, "state": "rollback", "message": "previous"}))
        self.bot.update_notice()
        self.bot.update_notice()
        self.assertEqual(len(self.store.tasks()), 1)
        self.assertIn("previous", self.store.tasks()[0]["message"])
