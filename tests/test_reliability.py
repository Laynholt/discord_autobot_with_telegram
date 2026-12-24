"""Offline checks: uv run python -m unittest discover -s tests."""
import asyncio
import json
import logging
import sys
import tempfile
import unittest
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import auto_mark as auto_mark_module
import discord_bot.bot as discord_module
from attachments import AttachmentStore
from auto_mark import AutoMarkScheduler
from config import load_config
from custom_logger import setup_logging
from delayed_queue import (
    DelayedAttachment,
    DelayedMessage,
    DelayedMessageStatus,
    DelayedQueueService,
    parse_datetime_string,
)
from storage import MOSCOW_TZ, DeliveryProgress
from telegram_bot.callbacks import DelayedActionCb, MenuCb
from telegram_bot.formatting import send_text
from telegram_bot.middleware import NavigationResetMiddleware


class Clock(datetime):
    current = None

    @classmethod
    def now(cls, tz=None):
        return cls.current


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base_dir = Path(self.temp.name)
        self.attachments = AttachmentStore(self.base_dir / "attachments")
        self.attachments.ensure_dir()
        self.sender = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            send_private_message=AsyncMock(return_value=False),
        )
        self.queue = DelayedQueueService(
            data_file=self.base_dir / "delayed_messages.json",
            attachment_store=self.attachments,
            sender=self.sender,
        )

    def make_job(self, msg_id: int = 1, with_file: bool = False, offset_sec: int = -1):
        now = datetime.now(MOSCOW_TZ)
        attachments = []
        if with_file:
            path = self.attachments.attachments_dir / f"sample_{msg_id}.txt"
            path.write_text("sample", encoding="utf-8")
            attachments.append(DelayedAttachment(str(path), f"sample_{msg_id}.txt", 6))
        job = DelayedMessage(
            id=msg_id,
            text=f"text-{msg_id}",
            date_time=now + timedelta(seconds=offset_sec),
            created_at=now,
            attachments=attachments,
        )
        self.queue.messages[msg_id] = job
        self.queue.next_message_id = max(self.queue.next_message_id, msg_id + 1)
        return job

    # ── Config & logging safety ──────────────────────────────────────────

    async def test_config_reads_environ_and_never_logs_malformed_env_secret(self):
        env_path = self.base_dir / ".env"
        secret_line = "DISCORD_TOKEN_BROKEN_LINE_SUPER_SECRET_XYZ"
        env_path.write_text(
            f"{secret_line}\n"
            "DISCORD_TOKEN=from_file\n"
            "DISCORD_CHAT_CHANNEL_ID=11\n"
            "DISCORD_PRIVATE_CHANNEL_ID=22\n"
            "TELEGRAM_TOKEN=tg_file\n"
            "YOUR_TELEGRAM_ID=33\n",
            encoding="utf-8",
        )
        with self.assertLogs("config", level="WARNING") as logs:
            cfg = load_config(
                env_path,
                environ={"DISCORD_TOKEN": "from_env", "DATA_DIR": str(self.base_dir)},
            )
        self.assertEqual(cfg.discord_token, "from_env")
        self.assertEqual(cfg.data_dir, self.base_dir)
        self.assertFalse(any("SUPER_SECRET_XYZ" in line for line in logs.output))

    async def test_setup_logging_is_idempotent(self):
        root = logging.getLogger()
        setup_logging("INFO")
        count_first = sum(
            getattr(h, "_bot_console_handler", False) for h in root.handlers
        )
        setup_logging("INFO")
        count_second = sum(
            getattr(h, "_bot_console_handler", False) for h in root.handlers
        )
        self.assertEqual(count_first, 1)
        self.assertEqual(count_second, 1)

    # ── Delayed queue reliability & single-worker ordering ───────────────

    async def test_failed_send_keeps_job_and_files(self):
        job = self.make_job(with_file=True)
        await self.queue.deliver_job(job)
        self.assertIn(1, self.queue.messages)
        self.assertTrue(Path(job.attachments[0].file_path).exists())
        saved = json.loads(self.queue.data_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["messages"]["1"]["status"], "failed")

    async def test_atomic_save_and_corrupt_load(self):
        self.make_job(with_file=True, offset_sec=3600)
        self.queue.save()
        original = self.queue.data_file.read_bytes()
        with patch("storage.os.replace", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.queue.save()
        self.assertEqual(self.queue.data_file.read_bytes(), original)

        self.queue.data_file.write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.queue.load()
        self.assertEqual(self.queue.data_file.read_text(encoding="utf-8"), "{broken")

    async def test_creation_save_failure_rolls_back_state(self):
        future = datetime.now(MOSCOW_TZ) + timedelta(days=1)
        with patch.object(self.queue, "save", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.queue.create_message("draft", future)
        self.assertEqual(self.queue.messages, {})
        self.assertEqual(self.queue.next_message_id, 1)

    async def test_single_worker_delivers_same_time_messages_in_fifo_order(self):
        now = datetime.now(MOSCOW_TZ) - timedelta(seconds=1)
        delivered = []
        done = asyncio.Event()

        async def record_send(text, *args, **kwargs):
            delivered.append(text)
            if len(delivered) == 2:
                done.set()
            return True

        self.sender.send_private_message = AsyncMock(side_effect=record_send)
        self.queue.messages[1] = DelayedMessage(1, "first", now, now)
        self.queue.messages[2] = DelayedMessage(
            2, "second", now, now + timedelta(milliseconds=1)
        )
        self.queue.start()
        try:
            await asyncio.wait_for(done.wait(), timeout=2)
            self.assertEqual(delivered, ["first", "second"])
        finally:
            await self.queue.stop()

    async def test_delete_save_failure_preserves_files_and_job(self):
        job = self.make_job(with_file=True)
        with patch.object(self.queue, "save", side_effect=OSError("disk failure")):
            with self.assertRaises(OSError):
                self.queue.delete_message(1)
        self.assertIs(self.queue.messages[1], job)
        self.assertTrue(Path(job.attachments[0].file_path).exists())

    async def test_overdue_jobs_remain_available_without_auto_send(self):
        job = self.make_job(with_file=True, offset_sec=-60)
        self.queue.save()
        self.queue.messages.clear()
        self.queue.load()
        self.assertEqual(self.queue.messages[1].status, DelayedMessageStatus.MISSED)
        self.assertTrue(Path(job.attachments[0].file_path).exists())
        self.assertIsNone(self.queue._next_pending_job())

    async def test_orphan_attachments_pruned_on_load(self):
        kept = self.make_job(with_file=True, offset_sec=3600)
        orphan = self.attachments.attachments_dir / "abandoned_draft.bin"
        orphan.write_bytes(b"junk")
        self.queue.save()
        self.queue.load(prune_orphans=True)
        self.assertFalse(orphan.exists())
        self.assertTrue(Path(kept.attachments[0].file_path).exists())

    async def test_single_get_file_call_and_unique_attachment_names(self):
        bot = SimpleNamespace(
            get_file=AsyncMock(
                return_value=SimpleNamespace(file_path="remote", file_size=5)
            ),
            download_file=AsyncMock(),
        )

        async def write_file(remote, path):
            Path(path).write_text(str(bot.download_file.await_count), encoding="utf-8")

        bot.download_file.side_effect = write_file
        first_path, _, _ = await self.attachments.download_telegram_file(
            bot, "id1", "report.txt", 1
        )
        second_path, _, _ = await self.attachments.download_telegram_file(
            bot, "id2", "report.txt", 1
        )
        self.assertEqual(bot.get_file.await_count, 2)  # 1 per download, not 2
        self.assertNotEqual(first_path, second_path)
        self.assertEqual(Path(first_path).read_text(encoding="utf-8"), "1")
        self.assertEqual(Path(second_path).read_text(encoding="utf-8"), "2")

    async def test_restored_job_waits_for_discord_ready(self):
        ready = asyncio.Event()
        self.sender.wait_until_ready = ready.wait
        self.make_job(offset_sec=-1)
        self.queue.start()
        try:
            await asyncio.sleep(0.05)
            self.sender.send_private_message.assert_not_awaited()
            ready.set()
            for _ in range(50):
                if self.sender.send_private_message.await_count:
                    break
                await asyncio.sleep(0.02)
            self.sender.send_private_message.assert_awaited_once()
        finally:
            await self.queue.stop()

    async def test_past_explicit_date_and_expired_draft_rejected(self):
        now = datetime.now(MOSCOW_TZ)
        past = now - timedelta(days=1)
        with self.assertRaises(ValueError):
            parse_datetime_string(past.strftime("%d.%m.%Y %H:%M:%S"))
        self.assertGreater(parse_datetime_string(now.strftime("%H:%M")), now)
        with self.assertRaises(ValueError):
            self.queue.create_message("draft", past)
        self.assertEqual(self.queue.messages, {})

    async def test_active_sending_job_cannot_be_edited_or_deleted(self):
        job = self.make_job(with_file=True)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_send(*args, **kwargs):
            entered.set()
            await release.wait()
            return True

        self.sender.send_private_message = AsyncMock(side_effect=slow_send)
        task = asyncio.create_task(self.queue.deliver_job(job))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with self.assertRaises(PermissionError):
                self.queue.update_text(1, "changed")
            with self.assertRaises(PermissionError):
                self.queue.add_attachments(
                    1, [DelayedAttachment("draft", "draft", 1)]
                )
            with self.assertRaises(PermissionError):
                self.queue.update_datetime(1, job.date_time + timedelta(days=1))
            with self.assertRaises(PermissionError):
                self.queue.delete_message(1)
            self.assertEqual(job.text, "text-1")
            release.set()
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ── Auto-mark scheduler reliability ──────────────────────────────────

    async def test_random_time_at_end_of_window(self):
        scheduler = AutoMarkScheduler(sender=AsyncMock(return_value=True))
        for second in (58, 59):
            value = scheduler.get_random_time_in_range(time(11, 59, second), time(12))
            self.assertGreaterEqual(value, time(11, 59, second))
            self.assertLessEqual(value, time(12))

    async def test_auto_mark_rechecks_window_after_waking(self):
        sender = AsyncMock(return_value=True)
        scheduler = AutoMarkScheduler(sender=sender)
        scheduler._next_target_time = time(11)
        with patch.object(auto_mark_module, "datetime", Clock):
            for ts in (datetime(2026, 10, 9, 12, 1), datetime(2026, 10, 10, 11, 30)):
                Clock.current = MOSCOW_TZ.localize(ts)
                await scheduler._handle_workday_message_sending(
                    Clock.current.replace(hour=10, minute=30)
                )
            sender.assert_not_awaited()

    async def test_auto_settings_survive_restart(self):
        path = self.base_dir / "auto_mark.json"
        scheduler = AutoMarkScheduler(
            sender=AsyncMock(return_value=True), settings_file=path
        )
        scheduler.disable_sending_in_chat()
        scheduler.chat_channel_message = "custom"
        scheduler.wait_until_target_day = 15
        scheduler.set_next_target_time_once(time(11, 15))
        scheduler._last_mark_date = datetime.now(MOSCOW_TZ).date()
        scheduler._save_settings()
        before_restart = path.read_bytes()

        with patch.object(auto_mark_module.random, "randint") as random_time:
            with self.assertLogs("auto_mark", level="INFO") as logs:
                restored = AutoMarkScheduler(
                    sender=AsyncMock(return_value=True), settings_file=path
                )
            random_time.assert_not_called()

        self.assertEqual(path.read_bytes(), before_restart)
        self.assertTrue(
            any("восстановлены" in line and "11:15:00 МСК" in line for line in logs.output)
        )
        self.assertFalse(restored.should_send_mark_message)
        self.assertEqual(restored.chat_channel_message, "custom")
        self.assertEqual(restored.get_target_time_raw(), time(11, 15))
        self.assertEqual(restored._last_mark_date, scheduler._last_mark_date)

    async def test_first_start_generates_and_saves_time_once(self):
        path = self.base_dir / "auto_mark.json"
        with patch.object(
            auto_mark_module.random, "randint", return_value=11 * 3600 + 54 * 60 + 37
        ) as random_time:
            scheduler = AutoMarkScheduler(
                sender=AsyncMock(return_value=True), settings_file=path
            )
            random_time.assert_called_once()
        self.assertEqual(scheduler.get_target_time_raw(), time(11, 54, 37))
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8"))["next_time"], "11:54:37"
        )

    async def test_invalid_saved_settings_not_replaced(self):
        path = self.base_dir / "auto_mark.json"
        path.write_text("{broken", encoding="utf-8")
        with patch.object(auto_mark_module.random, "randint") as random_time:
            with self.assertRaises(ValueError):
                AutoMarkScheduler(sender=AsyncMock(return_value=True), settings_file=path)
            random_time.assert_not_called()
        self.assertEqual(path.read_text(encoding="utf-8"), "{broken")

    async def test_failed_auto_mark_retried_and_exhausted_notifies_once(self):
        sender = AsyncMock(side_effect=[False, False, True])
        notify = AsyncMock()
        scheduler = AutoMarkScheduler(sender=sender, on_failure=notify)
        with patch.object(auto_mark_module, "datetime", Clock):
            Clock.current = MOSCOW_TZ.localize(datetime(2026, 10, 9, 11))
            scheduler.wait_until_next_date = AsyncMock(return_value=True)
            await scheduler._send_scheduled_message()
        self.assertEqual(sender.await_count, 3)
        self.assertEqual(scheduler._last_mark_date, Clock.current.date())
        notify.assert_not_awaited()

        sender_fail = AsyncMock(return_value=False)
        notify_fail = AsyncMock()
        scheduler_fail = AutoMarkScheduler(sender=sender_fail, on_failure=notify_fail)
        with patch.object(auto_mark_module, "datetime", Clock):
            Clock.current = MOSCOW_TZ.localize(datetime(2026, 10, 9, 11))
            scheduler_fail.wait_until_next_date = AsyncMock(return_value=True)
            await scheduler_fail._send_scheduled_message()
            await scheduler_fail._send_scheduled_message()
        self.assertEqual(sender_fail.await_count, 3)
        self.assertIsNone(scheduler_fail._last_mark_date)
        notify_fail.assert_awaited_once()

    async def test_auto_attempt_keeps_original_payload_after_text_change(self):
        bot = discord_module.DiscordBot(1, 2)
        received = []
        first_attempt = True

        async def send(**kwargs):
            nonlocal first_attempt
            if received and first_attempt:
                first_attempt = False
                raise RuntimeError("second part rejected")
            received.append(kwargs["content"])

        bot.get_channel = lambda _: SimpleNamespace(send=send)
        scheduler = AutoMarkScheduler(sender=bot.send_chat_message)
        scheduler.chat_channel_message = "x" * 2100

        async def retry(target):
            scheduler.chat_channel_message = "NEW"
            return True

        scheduler.wait_until_next_date = retry
        with patch.object(auto_mark_module, "datetime", Clock), \
             patch.object(discord_module.asyncio, "sleep", new=AsyncMock()):
            Clock.current = MOSCOW_TZ.localize(datetime(2026, 10, 9, 11))
            await scheduler._send_scheduled_message()
        self.assertEqual(list(map(len, received)), [2000, 100])
        self.assertEqual(scheduler.chat_channel_message, "NEW")

    # ── Discord transport timeouts & partial progress ────────────────────

    async def test_missing_attachment_prevents_any_delivery(self):
        bot = discord_module.DiscordBot(1, 2)
        send = AsyncMock()
        bot.get_channel = lambda _: SimpleNamespace(send=send)
        missing = str(self.attachments.attachments_dir / "missing.txt")
        self.assertFalse(await bot.send_private_message("hello", [missing]))
        send.assert_not_awaited()

    async def test_partial_delivery_retry_skips_confirmed_parts(self):
        bot = discord_module.DiscordBot(1, 2)
        delivered = []
        failed_once = False

        async def send(*args, **kwargs):
            nonlocal failed_once
            text = kwargs.get("content", args[0] if args else "")
            if delivered and not failed_once:
                failed_once = True
                raise ConnectionResetError("second part")
            delivered.append(text)

        bot.get_channel = lambda _: SimpleNamespace(send=send)
        with patch.object(discord_module.asyncio, "sleep", new=AsyncMock()):
            self.assertTrue(await bot.send_chat_message("x" * 2100))
        self.assertEqual(list(map(len, delivered)), [2000, 100])

    async def test_send_timeout_marks_progress_uncertain(self):
        bot = discord_module.DiscordBot(1, 2, send_timeout=0.05)

        async def hung_send(**kwargs):
            await asyncio.Event().wait()

        bot.get_channel = lambda _: SimpleNamespace(send=hung_send)
        progress = DeliveryProgress()
        saved = []
        ok = await bot.send_private_message(
            "hello", progress=progress, on_progress=lambda: saved.append(progress.to_dict())
        )
        self.assertFalse(ok)
        self.assertTrue(progress.uncertain)
        self.assertTrue(saved and saved[-1]["uncertain"])

    async def test_fetch_channel_timeout_does_not_mark_uncertain(self):
        bot = discord_module.DiscordBot(1, 2, fetch_timeout=0.05)
        bot.wait_until_ready = AsyncMock()
        bot.get_channel = lambda _: None

        async def hung_fetch(channel_id):
            await asyncio.Event().wait()

        bot.fetch_channel = hung_fetch
        progress = DeliveryProgress()
        ok = await bot.send_private_message("hello", progress=progress)
        self.assertFalse(ok)
        self.assertFalse(progress.uncertain)

    async def test_file_progress_survives_manual_retry_and_reload(self):
        job = self.make_job(with_file=True)
        job.text = "x" * 2100
        bot = discord_module.DiscordBot(1, 2)
        paths = []
        for idx in range(11):
            p = self.attachments.attachments_dir / f"f_{idx}"
            p.write_text("file", encoding="utf-8")
            paths.append(str(p))
        received = []

        async def send(**kwargs):
            if len(received) == 1 and not job.delivery_progress.uncertain:
                raise ConnectionResetError("lost response")
            received.append(
                (len(kwargs.get("files", [])), len(kwargs.get("content") or ""))
            )

        bot.get_channel = lambda _: SimpleNamespace(send=send)
        with patch.object(discord_module.asyncio, "sleep", new=AsyncMock()):
            self.assertFalse(
                await bot.send_private_message(
                    job.text,
                    paths,
                    progress=job.delivery_progress,
                    on_progress=self.queue.save,
                )
            )
            self.queue.messages.clear()
            self.queue.load(prune_orphans=False)
            progress = self.queue.messages[1].delivery_progress
            self.assertEqual(progress.next_part, 1)
            self.assertTrue(progress.uncertain)
            self.assertTrue(
                await bot.send_private_message(
                    job.text, paths, progress=progress, on_progress=self.queue.save
                )
            )
        self.assertEqual(received, [(10, 2000), (1, 0), (0, 100)])

    async def test_channel_cache_miss_fetches_from_discord(self):
        bot = discord_module.DiscordBot(1, 2)
        bot.wait_until_ready = AsyncMock()
        bot.get_channel = lambda _: None
        send = AsyncMock()
        bot.fetch_channel = AsyncMock(return_value=SimpleNamespace(send=send))
        self.assertTrue(await bot.send_message_to_channel(42, "hello"))
        bot.fetch_channel.assert_awaited_once_with(42)
        send.assert_awaited_once()

    async def test_cancelled_delivery_keeps_uncertain_progress(self):
        bot = discord_module.DiscordBot(1, 2)
        entered = asyncio.Event()

        async def send(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        bot.get_channel = lambda _: SimpleNamespace(send=send)
        progress = DeliveryProgress()
        saved = []
        task = asyncio.create_task(
            bot.send_chat_message(
                "text",
                progress=progress,
                on_progress=lambda: saved.append(progress.to_dict()),
            )
        )
        await entered.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(progress.uncertain)
        self.assertTrue(saved[-1]["uncertain"])

    # ── Navigation middleware & error boundary ───────────────────────────

    async def test_navigation_discards_draft_and_masks_os_error(self):
        draft = self.attachments.attachments_dir / "draft.txt"
        draft.write_text("draft", encoding="utf-8")

        async def cleanup(state):
            data = await state.get_data()
            self.attachments.delete_paths(
                a.file_path for a in data.get("new_attachments", [])
            )

        mw = NavigationResetMiddleware(cleanup, set())
        state = SimpleNamespace(
            get_data=AsyncMock(
                return_value={"new_attachments": [DelayedAttachment(str(draft), "draft.txt", 5)]}
            ),
            clear=AsyncMock(),
        )
        event = SimpleNamespace(
            data=MenuCb(section="main").pack(),
            from_user=SimpleNamespace(id=1),
            answer=AsyncMock(),
        )
        handler = AsyncMock(side_effect=OSError("/secret/internal/path permission denied"))
        await mw(handler, event, {"state": state})
        self.assertFalse(draft.exists())
        state.clear.assert_awaited_once()
        reply = event.answer.await_args.args[0]
        self.assertNotIn("/secret/internal/path", reply)

    async def test_telegram_output_is_bounded_and_unparsed(self):
        output = AsyncMock()
        await send_text(output, "`[*_" + "😀" * 4096, parse_mode="Markdown")
        sent = output.await_args.args[0]
        self.assertLessEqual(len(sent.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(sent.startswith("`[*_"))
        self.assertIsNone(output.await_args.kwargs.get("parse_mode"))
