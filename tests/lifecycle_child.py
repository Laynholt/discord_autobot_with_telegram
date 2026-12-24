"""Subprocess boundary for real POSIX signal / terminal tests; no network."""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from config import AppConfig
import main


class FakeDiscord:
    def __init__(self, **kwargs):
        pass

    @property
    def is_connected(self):
        return True

    async def start(self, token):
        try:
            await asyncio.Event().wait()
        finally:
            print("DISCORD_STOPPED", flush=True)

    async def close(self):
        print("DISCORD_CLOSED", flush=True)

    async def send_chat_message(self, *args, **kwargs):
        return True

    async def send_private_message(self, *args, **kwargs):
        return True

    async def wait_until_ready(self):
        return None


class FakeTelegram:
    def __init__(self, **kwargs):
        pass

    async def start_polling(self):
        print("READY", flush=True)
        try:
            await asyncio.Event().wait()
        finally:
            print("TELEGRAM_STOPPED", flush=True)

    async def stop(self):
        pass

    async def notify_owner(self, text):
        pass

    async def notify_delayed_result(self, job, success):
        pass


config = AppConfig(
    discord_token="fake",
    discord_chat_channel_id=1,
    discord_private_channel_id=2,
    telegram_token="fake",
    owner_telegram_id=1,
    data_dir=Path("bot_data_test_unused"),
)


class FakeAutoMark:
    def __init__(self, **kwargs):
        self.on_failure = None

    def start(self):
        pass

    async def stop(self):
        pass


class FakeQueue:
    def __init__(self, **kwargs):
        self.on_delivery_result = None

    def load(self, **kwargs):
        pass

    def start(self):
        pass

    async def stop(self):
        pass


with patch.object(main, "load_config", return_value=config), \
     patch.object(main, "DiscordBot", FakeDiscord), \
     patch.object(main, "AutoMarkScheduler", FakeAutoMark), \
     patch.object(main, "DelayedQueueService", FakeQueue), \
     patch.object(main, "TelegramBotController", FakeTelegram):
    asyncio.run(main.main())
print("EXITED", flush=True)
