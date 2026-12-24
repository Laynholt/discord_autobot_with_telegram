"""Telegram formatting stays explicit; copyable blocks and QoL entities stay safe."""
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.methods import EditMessageText
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from aiogram.utils.formatting import Bold, Code, Text

from attachments import AttachmentStore
from auto_mark import AutoMarkScheduler
from delayed_queue import DelayedAttachment, DelayedMessage, DelayedQueueService
from storage import MOSCOW_TZ
from telegram_bot.bot import TelegramBotController
from telegram_bot.callbacks import AttachCb, AutoMarkCb, DelayedActionCb, DelayedListCb, MenuCb
from telegram_bot.formatting import send_text


class TelegramFormattingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.store = AttachmentStore(base / "attachments")
        self.sender = SimpleNamespace(
            wait_until_ready=AsyncMock(),
            send_chat_message=AsyncMock(return_value=True),
            send_private_message=AsyncMock(return_value=True),
        )
        self.auto_mark = AutoMarkScheduler(sender=self.sender.send_chat_message)
        self.queue = DelayedQueueService(
            data_file=base / "delayed.json",
            attachment_store=self.store,
            sender=self.sender,
        )
        self.bot = Bot("123456:offline-test-token")
        self._orig_session = self.bot.session
        self.requests = []

        async def capture(bot_instance, method, **kwargs):
            self.requests.append(method)
            return True

        self.bot.session = AsyncMock(side_effect=capture)
        self.controller = TelegramBotController(
            auto_mark=self.auto_mark,
            delayed_queue=self.queue,
            attachments=self.store,
            bot_token="123456:offline-test-token",
            owner_id=1,
            discord_is_connected=lambda: True,
            bot=self.bot,
        )

    async def asyncTearDown(self):
        await self._orig_session.close()

    async def _press(self, callback_data: str):
        self.requests.clear()
        owner = User(id=1, is_bot=False, first_name="owner")
        msg = Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=1, type="private"),
            from_user=owner,
            text="menu",
        )
        cb = CallbackQuery(
            id="cb1",
            from_user=owner,
            chat_instance="ci1",
            message=msg,
            data=callback_data,
        )
        await self.controller.dp.feed_update(
            self.bot, Update(update_id=1, callback_query=cb)
        )
        edits = [r for r in self.requests if isinstance(r, EditMessageText)]
        self.assertTrue(edits, f"No EditMessageText sent: {self.requests}")
        req = edits[-1]
        self.assertIsNone(req.parse_mode)
        encoded = req.text.encode("utf-16-le")
        entities = []
        for entity in req.entities or []:
            self.assertGreater(entity.length, 0)
            self.assertLessEqual((entity.offset + entity.length) * 2, len(encoded))
            part = encoded[
                entity.offset * 2 : (entity.offset + entity.length) * 2
            ].decode("utf-16-le")
            entities.append((entity.type, part))
        return req.text, entities, req.reply_markup

    async def test_auto_mark_menu_shows_copyable_time_and_text_block(self):
        self.auto_mark.chat_channel_message = "строка 1\n`[*_ <b>literal</b>"
        text, entities, _ = await self._press(MenuCb(section="auto_mark").pack())
        self.assertIn(("bold", "Ежедневная автоотметка"), entities)
        self.assertIn(("italic", "✅ Включена"), entities)
        self.assertTrue(any(kind == "pre" and "`[*_ <b>literal</b>" in part for kind, part in entities))
        self.assertTrue(any(kind == "code" for kind, _ in entities))
        self.assertIn("`[*_ <b>literal</b>", text)

    async def test_edit_auto_mark_text_and_time_show_copyable_current_values(self):
        self.auto_mark.chat_channel_message = "мой текущий текст"
        text, entities, _ = await self._press(AutoMarkCb(action="set_text").pack())
        self.assertIn(("pre", "мой текущий текст"), entities)
        self.assertIn("скопировать", text)

        time_text, time_entities, _ = await self._press(AutoMarkCb(action="set_time").pack())
        expected_time = self.auto_mark.get_target_time_raw().strftime("%H:%M:%S")
        self.assertIn(("code", expected_time), time_entities)
        self.assertIn("скопировать", time_text)

    async def test_settings_preserve_user_markup_and_clip_long_emoji_text(self):
        value = "`[*_ <b>literal</b> & " + "😀" * 4096
        self.auto_mark.chat_channel_message = value
        text, entities, _ = await self._press(MenuCb(section="msg_settings").pack())
        self.assertIn("`[*_ <b>literal</b> & ", text)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(any(kind == "pre" and part.startswith("`[*_") for kind, part in entities))

    async def test_formatted_output_clips_entities_at_utf16_boundary(self):
        output = AsyncMock()
        await send_text(output, 1, Text("😀 ", Bold("😀" * 4096), Code("unseen")))
        sent = output.await_args
        text = sent.args[-1]
        self.assertEqual(sent.args[0], 1)
        self.assertTrue(text.endswith("…"))
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        encoded = text.encode("utf-16-le")
        rendered = [
            (
                e.type,
                encoded[e.offset * 2 : (e.offset + e.length) * 2].decode("utf-16-le"),
            )
            for e in sent.kwargs["entities"]
        ]
        self.assertEqual(rendered, [("bold", "😀" * 2046)])

    async def test_delayed_edit_screens_expose_copyable_text_and_datetime(self):
        now = datetime.now(MOSCOW_TZ)
        name = "report_`[*<b>&.txt"
        self.queue.messages[1] = DelayedMessage(
            1,
            "body_`[*<b>&\nline2",
            now,
            now,
            [DelayedAttachment("unused", name, 10)],
        )
        # Card view
        text, entities, _ = await self._press(
            DelayedActionCb(action="edit", msg_id=1).pack()
        )
        self.assertIn("⏳ Ожидает", text)
        self.assertIn(("pre", "body_`[*<b>&\nline2"), entities)
        self.assertIn(("code", name), entities)
        self.assertIn(("code", now.strftime("%d.%m.%Y %H:%M:%S")), entities)

        # Edit text screen (tap-to-copy block)
        _, edit_entities, _ = await self._press(
            DelayedActionCb(action="edit_text", msg_id=1).pack()
        )
        self.assertIn(("pre", "body_`[*<b>&\nline2"), edit_entities)

        # Edit datetime screen (tap-to-copy date)
        _, dt_entities, _ = await self._press(
            DelayedActionCb(action="edit_dt", msg_id=1).pack()
        )
        self.assertIn(("code", now.strftime("%d.%m.%Y %H:%M:%S")), dt_entities)

        # Attachments screen
        _, att_entities, _ = await self._press(
            AttachCb(action="manage", msg_id=1, page=0).pack()
        )
        self.assertIn(("code", name), att_entities)

    async def test_queue_list_uses_russian_status_badges_and_pagination(self):
        now = datetime.now(MOSCOW_TZ)
        for i in range(1, 35):
            self.queue.messages[i] = DelayedMessage(i, f"body_{i}_`[*", now, now)
        text, entities, markup = await self._press(DelayedListCb(page=0).pack())
        self.assertIn("⏳ Ожидает", text)
        self.assertIn(("code", "body_1_`[*"), entities)
        buttons = [b for row in markup.inline_keyboard for b in row]
        self.assertLessEqual(len(buttons), 34)
        self.assertTrue(
            any(b.callback_data == DelayedListCb(page=1).pack() for b in buttons)
        )

    async def test_stale_legacy_callback_refreshes_main_menu(self):
        text, entities, markup = await self._press("auto_mark_menu")
        self.assertIn(("bold", "Управление Discord-ботом"), entities)
        self.assertIn("Автоотметка", text)
        buttons = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn(MenuCb(section="auto_mark").pack(), buttons)

    async def test_aiogram_request_uses_entities_without_default_parse_mode(self):
        bot = Bot(
            "123456:offline-test-token",
            default=DefaultBotProperties(parse_mode="MarkdownV2"),
        )
        orig = bot.session
        bot.session = AsyncMock(return_value=True)
        try:
            await send_text(
                bot.send_message,
                1,
                Text("😀 ", Bold("Title"), "\n", Code("`[*_ <b>literal</b> &")),
            )
            request = bot.session.await_args.args[1]
            self.assertEqual(request.text, "😀 Title\n`[*_ <b>literal</b> &")
            self.assertIsNone(request.parse_mode)
            self.assertEqual(
                [(e.type, e.offset, e.length) for e in request.entities],
                [("bold", 3, 5), ("code", 9, 21)],
            )
        finally:
            await orig.close()
