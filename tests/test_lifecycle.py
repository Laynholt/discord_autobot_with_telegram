import asyncio
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aiogram import Bot
from aiogram.methods import GetMe, GetUpdates
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import main as module
from attachments import AttachmentStore
from auto_mark import AutoMarkScheduler
from config import AppConfig
from delayed_queue import DelayedQueueService
from telegram_bot.bot import BotStates, TelegramBotController
from telegram_bot.callbacks import MenuCb


def _make_controller(temp_dir: Path):
    store = AttachmentStore(temp_dir / "attachments")
    sender = SimpleNamespace(
        wait_until_ready=AsyncMock(),
        send_chat_message=AsyncMock(return_value=True),
        send_private_message=AsyncMock(return_value=True),
    )
    auto_mark = AutoMarkScheduler(sender=sender.send_chat_message, settings_file=None)
    queue = DelayedQueueService(
        data_file=temp_dir / "delayed_messages.json",
        attachment_store=store,
        sender=sender,
    )
    bot = Bot("123456:offline-test-token")
    original_session = bot.session
    bot.session = AsyncMock()

    async def response(bot_instance, method, **kwargs):
        if isinstance(method, GetMe):
            return User(id=123456, is_bot=True, first_name="test")
        if isinstance(method, GetUpdates):
            await asyncio.Event().wait()
        return True

    bot.session.side_effect = response
    controller = TelegramBotController(
        auto_mark=auto_mark,
        delayed_queue=queue,
        attachments=store,
        bot_token="123456:offline-test-token",
        owner_id=1,
        bot=bot,
    )
    return controller, auto_mark, queue, original_session


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_dispatcher_back_clears_input_and_polling_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller, auto_mark, queue, original_session = _make_controller(Path(tmp))
            state = controller.dp.fsm.get_context(
                bot=controller.bot, chat_id=1, user_id=1
            )
            await state.set_state(BotStates.waiting_message_text)
            owner = User(id=1, is_bot=False, first_name="owner")
            message = Message(
                message_id=1,
                date=datetime.now(timezone.utc),
                chat=Chat(id=1, type="private"),
                from_user=owner,
                text="menu",
            )
            query = CallbackQuery(
                id="offline",
                from_user=owner,
                chat_instance="offline",
                message=message,
                data=MenuCb(section="main").pack(),
            )
            try:
                await controller.dp.feed_update(
                    controller.bot, Update(update_id=1, callback_query=query)
                )
                self.assertIsNone(await state.get_state())
                await controller.dp.feed_update(
                    controller.bot, Update(update_id=2, message=message)
                )
                self.assertEqual(auto_mark.chat_channel_message, "+")

                listener = asyncio.create_task(controller.start_polling())
                for _ in range(100):
                    if controller.dp._running_lock.locked():
                        break
                    await asyncio.sleep(0.01)
                await controller.stop()
                await listener
                self.assertFalse(controller.dp._running_lock.locked())
                self.assertFalse(controller._active_update_tasks)
            finally:
                await auto_mark.stop()
                await queue.stop()
                await original_session.close()

    async def test_owner_auth_middleware_blocks_stranger_and_anonymous(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller, auto_mark, queue, original_session = _make_controller(Path(tmp))
            stranger = User(id=999, is_bot=False, first_name="stranger")
            stranger_msg = Message(
                message_id=10,
                date=datetime.now(timezone.utc),
                chat=Chat(id=999, type="private"),
                from_user=stranger,
                text="/start",
            )
            anon_msg = Message(
                message_id=11,
                date=datetime.now(timezone.utc),
                chat=Chat(id=1, type="channel"),
                from_user=None,
                text="/start",
            )
            try:
                controller.bot.session.reset_mock()
                await controller.dp.feed_update(
                    controller.bot, Update(update_id=10, message=stranger_msg)
                )
                await controller.dp.feed_update(
                    controller.bot, Update(update_id=11, message=anon_msg)
                )
                controller.bot.session.assert_not_awaited()
            finally:
                await auto_mark.stop()
                await queue.stop()
                await original_session.close()

    async def test_client_cleanup_drains_owned_tasks_and_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            controller, auto_mark, queue, original_session = _make_controller(Path(tmp))
            try:
                auto_mark.start()
                queue.start()
                self.assertTrue(auto_mark.is_running)
                self.assertTrue(queue.is_running)

                stopped = asyncio.Event()
                controller._polling_task = asyncio.create_task(stopped.wait())

                async def stop_polling():
                    stopped.set()

                in_flight = asyncio.create_task(asyncio.Event().wait())
                controller._active_update_tasks.add(in_flight)
                controller.dp = SimpleNamespace(stop_polling=stop_polling)
                controller.bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))

                await controller.stop()
                await queue.stop()
                await auto_mark.stop()

                self.assertTrue(in_flight.done())
                self.assertTrue(controller._polling_task.done())
                self.assertFalse(auto_mark.is_running)
                self.assertFalse(queue.is_running)
                controller.bot.session.close.assert_awaited_once()
            finally:
                await original_session.close()

    async def test_either_client_ending_stops_sibling(self):
        for failed in ("discord", "telegram"):
            stopped = asyncio.Event()

            async def failure(*args, **kwargs):
                raise RuntimeError("client failed")

            async def companion(*args, **kwargs):
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

            discord_mock = SimpleNamespace(
                is_connected=True,
                start=AsyncMock(side_effect=failure if failed == "discord" else companion),
                close=AsyncMock(),
                send_chat_message=AsyncMock(return_value=True),
                send_private_message=AsyncMock(return_value=True),
                wait_until_ready=AsyncMock(),
            )
            telegram_mock = SimpleNamespace(
                start_polling=AsyncMock(
                    side_effect=failure if failed == "telegram" else companion
                ),
                stop=AsyncMock(),
                notify_owner=AsyncMock(),
                notify_delayed_result=AsyncMock(),
            )
            auto_mark_mock = SimpleNamespace(
                on_failure=None, start=lambda: None, stop=AsyncMock()
            )
            queue_mock = SimpleNamespace(
                on_delivery_result=None,
                load=lambda **kw: None,
                start=lambda: None,
                stop=AsyncMock(),
            )
            config = AppConfig(
                discord_token="fake",
                discord_chat_channel_id=1,
                discord_private_channel_id=2,
                telegram_token="fake",
                owner_telegram_id=1,
                data_dir=Path("bot_data_unused"),
            )
            with patch.object(module, "load_config", return_value=config), \
                 patch.object(module, "DiscordBot", return_value=discord_mock), \
                 patch.object(module, "AutoMarkScheduler", return_value=auto_mark_mock), \
                 patch.object(module, "DelayedQueueService", return_value=queue_mock), \
                 patch.object(module, "TelegramBotController", return_value=telegram_mock):
                main_task = asyncio.create_task(module.main())
                try:
                    await asyncio.wait_for(stopped.wait(), 0.5)
                    with self.assertRaises(RuntimeError):
                        await main_task
                    discord_mock.close.assert_awaited_once()
                    telegram_mock.stop.assert_awaited_once()
                    queue_mock.stop.assert_awaited_once()
                    auto_mark_mock.stop.assert_awaited_once()
                finally:
                    main_task.cancel()
                    await asyncio.gather(main_task, return_exceptions=True)

    async def test_terminal_eof_stops_only_an_interactive_process(self):
        loop = asyncio.get_running_loop()
        callbacks = {}
        stop = asyncio.Event()
        stdin = SimpleNamespace(isatty=lambda: True, fileno=lambda: 9)
        with patch.object(module.sys, "stdin", stdin), \
             patch.object(module.os, "name", "posix"), \
             patch.object(module.os, "tcgetpgrp", return_value=1, create=True), \
             patch.object(module.os, "getpgrp", return_value=1, create=True), \
             patch.object(module.os, "read", return_value=b""), \
             patch.object(loop, "add_reader", side_effect=lambda fd, cb: callbacks.update({fd: cb})), \
             patch.object(loop, "remove_reader"):
            with module.termination_handlers(stop):
                callbacks[9]()
                self.assertTrue(stop.is_set())
            callbacks.clear()
            stdin.isatty = lambda: False
            with module.termination_handlers(asyncio.Event()):
                self.assertEqual(callbacks, {})


@unittest.skipUnless(os.name == "posix", "real terminal checks require POSIX")
class PosixLifecycleTests(unittest.TestCase):
    def test_signals_and_ctrl_keys_stop_both_clients(self):
        import pty

        child = str(Path(__file__).with_name("lifecycle_child.py"))
        for trigger in (
            signal.SIGINT,
            signal.SIGTERM,
            signal.SIGTSTP,
            signal.SIGHUP,
            b"\x03",
            b"\x1a",
            b"\x04",
        ):
            with self.subTest(trigger=trigger):
                pid, fd = pty.fork()
                if pid == 0:
                    os.execv(sys.executable, [sys.executable, child])
                output = b""
                exited = False
                try:
                    for _ in range(100):
                        if select.select([fd], [], [], 0.1)[0]:
                            output += os.read(fd, 65536)
                        if b"READY" in output:
                            break
                    self.assertIn(b"READY", output)
                    if isinstance(trigger, bytes):
                        os.write(fd, trigger)
                    else:
                        os.kill(pid, trigger)
                    pty_open = True
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline:
                        if pty_open and select.select([fd], [], [], 0.05)[0]:
                            try:
                                chunk = os.read(fd, 65536)
                                if chunk:
                                    output += chunk
                                else:
                                    pty_open = False
                            except OSError:
                                pty_open = False
                        elif not pty_open:
                            time.sleep(0.02)
                        result, status = os.waitpid(pid, os.WNOHANG)
                        if result:
                            exited = True
                            self.assertEqual(
                                os.waitstatus_to_exitcode(status), 0, output.decode()
                            )
                            break
                    self.assertTrue(exited, output.decode())
                    for marker in (
                        b"DISCORD_STOPPED",
                        b"TELEGRAM_STOPPED",
                        b"DISCORD_CLOSED",
                        b"EXITED",
                    ):
                        self.assertIn(marker, output)
                finally:
                    if not exited:
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                    os.close(fd)

    def test_closed_noninteractive_stdin_keeps_service_running(self):
        child = str(Path(__file__).with_name("lifecycle_child.py"))
        process = subprocess.Popen(
            [sys.executable, child],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            output = b""
            while b"READY" not in output:
                self.assertTrue(select.select([process.stdout], [], [], 10)[0])
                output += os.read(process.stdout.fileno(), 65536)
            self.assertIsNone(process.poll())
            process.send_signal(signal.SIGTERM)
            remaining, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, remaining.decode())
            self.assertIn(b"EXITED", remaining)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
