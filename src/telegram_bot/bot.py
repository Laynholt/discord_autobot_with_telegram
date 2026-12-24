import asyncio
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import FSInputFile
from aiogram.utils.formatting import Bold, Italic, Text

from attachments import AttachmentStore, MAX_ATTACHMENTS_PER_MESSAGE
from auto_mark import AutoMarkScheduler
from delayed_queue import (
    DelayedAttachment,
    DelayedMessage,
    DelayedQueueService,
    parse_datetime_string,
)
from telegram_bot.callbacks import (
    AttachCb,
    AutoMarkCb,
    DelayedActionCb,
    DelayedListCb,
    MenuCb,
)
from telegram_bot.formatting import (
    copyable_block,
    copyable_inline,
    format_datetime_msk,
    send_text,
    status_badge,
    text_preview,
)
from telegram_bot.keyboards import (
    attachments_manage_keyboard,
    auto_mark_menu_keyboard,
    auto_mark_toggle_result_keyboard,
    back_keyboard,
    delayed_edit_keyboard,
    delayed_list_keyboard,
    delayed_menu_keyboard,
    draft_attach_keyboard,
    draft_cancel_keyboard,
    existing_attach_keyboard,
    main_menu_keyboard,
    message_settings_keyboard,
    wait_day_keyboard,
)
from telegram_bot.middleware import NavigationResetMiddleware, OwnerAuthMiddleware

__all__ = ["BotStates", "TelegramBotController"]

_log = logging.getLogger(__name__)

DELAYED_LIST_PAGE_SIZE = 15
ATTACHMENTS_PAGE_SIZE = 10


class BotStates(StatesGroup):
    waiting_message_text = State()
    waiting_day_number = State()
    waiting_next_auto_mark_time = State()
    waiting_delayed_message_text = State()
    waiting_delayed_message_datetime = State()
    waiting_delayed_message_attachments = State()
    editing_delayed_message_text = State()
    editing_delayed_message_datetime = State()
    adding_attachments_to_existing = State()


def _extract_media(message: types.Message) -> tuple[str, str] | None:
    """Return (file_id, file_name) for supported Telegram media attachments."""
    if message.document:
        return message.document.file_id, message.document.file_name or "document"
    if message.photo:
        photo = message.photo[-1]
        return photo.file_id, f"photo_{photo.file_id}.jpg"
    if message.video:
        return message.video.file_id, message.video.file_name or f"video_{message.video.file_id}.mp4"
    if message.audio:
        return message.audio.file_id, message.audio.file_name or f"audio_{message.audio.file_id}.mp3"
    if message.voice:
        return message.voice.file_id, f"voice_{message.voice.file_id}.ogg"
    if message.video_note:
        return message.video_note.file_id, f"video_note_{message.video_note.file_id}.mp4"
    return None


def _datetime_formats_hint() -> Text:
    return Text(
        Bold("Форматы (МСК):"),
        "\n• ",
        copyable_inline("ЧЧ:ММ"),
        " или ",
        copyable_inline("ЧЧ:ММ:СС"),
        " — сегодня или завтра\n• ",
        copyable_inline("ДД.ММ ЧЧ:ММ"),
        " или ",
        copyable_inline("ДД.ММ ЧЧ:ММ:СС"),
        " — текущий или следующий год\n• ",
        copyable_inline("ДД.ММ.ГГГГ ЧЧ:ММ"),
        " или ",
        copyable_inline("ДД.ММ.ГГГГ ЧЧ:ММ:СС"),
        " — полная дата",
    )


class TelegramBotController:
    """Telegram presentation and FSM layer delegating domain work to services."""

    def __init__(
        self,
        auto_mark: AutoMarkScheduler,
        delayed_queue: DelayedQueueService,
        attachments: AttachmentStore,
        bot_token: str,
        owner_id: int,
        *,
        discord_is_connected: Callable[[], bool] | None = None,
        bot: Bot | None = None,
    ):
        self.auto_mark = auto_mark
        self.delayed_queue = delayed_queue
        self.attachments = attachments
        self.owner_id = int(owner_id)
        self._discord_is_connected = discord_is_connected

        self.bot = bot if bot is not None else Bot(token=bot_token)
        self.dp = Dispatcher(
            storage=MemoryStorage(),
            events_isolation=SimpleEventIsolation(),
        )
        self._active_update_tasks: set[asyncio.Task] = set()
        self._polling_task: asyncio.Task | None = None

        self._setup_middlewares_and_routers()

    async def cleanup_draft_files(self, state: FSMContext) -> None:
        try:
            data = await state.get_data()
            drafts = data.get("delayed_message_attachments", []) + data.get(
                "new_attachments", []
            )
            paths = [att.file_path for att in drafts if hasattr(att, "file_path")]
            if paths:
                self.attachments.delete_paths(paths)
        except Exception:
            _log.exception("Ошибка при очистке временных файлов черновика")

    def _setup_middlewares_and_routers(self) -> None:
        auth_mw = OwnerAuthMiddleware(self.owner_id)
        nav_mw = NavigationResetMiddleware(
            self.cleanup_draft_files, self._active_update_tasks
        )
        for observer in (self.dp.message, self.dp.callback_query):
            observer.outer_middleware(auth_mw)
            observer.outer_middleware(nav_mw)

        self.dp.include_router(self._build_menu_router())
        self.dp.include_router(self._build_auto_mark_router())
        self.dp.include_router(self._build_delayed_router())
        self.dp.include_router(self._build_fallback_router())

    # ── Menus & main screen ──────────────────────────────────────────────

    def _main_menu_text(self) -> Text:
        am_status = "✅ Вкл" if self.auto_mark.should_send_mark_message else "❌ Выкл"
        total, attention = self.delayed_queue.counts()
        lines = Text(
            "🏠 ",
            Bold("Управление Discord-ботом"),
            "\n\n🔔 Автоотметка: ",
            Italic(am_status),
            " (",
            copyable_inline(self.auto_mark.next_target_time),
            ")\n⏰ Отложенных: ",
            Bold(str(total)),
        )
        if attention:
            lines += Text(" (⚠️ требуют внимания: ", Bold(str(attention)), ")")
        if self._discord_is_connected is not None:
            dc_state = "🟢 Подключен" if self._discord_is_connected() else "🟡 Нет связи"
            lines += Text("\n📡 Discord: ", Italic(dc_state))
        return lines

    def _build_menu_router(self) -> Router:
        router = Router(name="menu")

        @router.message(Command("start"))
        async def start_command(message: types.Message):
            await send_text(
                message.answer,
                Text(
                    "👋 ",
                    Bold("Бот управления Discord готов к работе"),
                    "\n🤖 Ваш ID: ",
                    copyable_inline(str(message.from_user.id)),
                    "\n\n",
                    self._main_menu_text(),
                ),
                reply_markup=main_menu_keyboard(),
            )

        @router.message(Command("menu"))
        async def show_main_menu(message: types.Message):
            await send_text(
                message.answer,
                self._main_menu_text(),
                reply_markup=main_menu_keyboard(),
            )

        @router.callback_query(MenuCb.filter(F.section == "main"))
        async def main_menu_cb(callback: types.CallbackQuery):
            await send_text(
                callback.message.edit_text,
                self._main_menu_text(),
                reply_markup=main_menu_keyboard(),
            )
            await callback.answer()

        return router

    # ── Auto-mark screens & FSM ──────────────────────────────────────────

    def _auto_mark_summary_text(self, note: str | None = None) -> Text:
        status = (
            "✅ Включена"
            if self.auto_mark.should_send_mark_message
            else "❌ Отключена"
        )
        body = Text(
            "🔔 ",
            Bold("Ежедневная автоотметка"),
            "\nБудние дни (пн–пт) с 10:30 до 12:00 МСК\n\nСтатус: ",
            Italic(status),
            "\nСледующая отправка: ",
            copyable_inline(self.auto_mark.next_target_time),
        )
        if self.auto_mark.wait_until_target_day is not None:
            body += Text(
                "\nПауза до числа: ",
                copyable_inline(str(self.auto_mark.wait_until_target_day)),
            )
        body += Text(
            "\n\nТекст автоотметки:\n",
            copyable_block(self.auto_mark.chat_channel_message, 500),
        )
        if note:
            body += Text("\n\n", Bold(note))
        return body

    def _build_auto_mark_router(self) -> Router:
        router = Router(name="auto_mark")

        @router.callback_query(MenuCb.filter(F.section == "auto_mark"))
        async def auto_mark_menu(callback: types.CallbackQuery):
            await send_text(
                callback.message.edit_text,
                self._auto_mark_summary_text(),
                reply_markup=auto_mark_menu_keyboard(
                    self.auto_mark.should_send_mark_message
                ),
            )
            await callback.answer()

        @router.callback_query(AutoMarkCb.filter(F.action == "toggle"))
        async def toggle_auto_mark(callback: types.CallbackQuery):
            if self.auto_mark.should_send_mark_message:
                self.auto_mark.disable_sending_in_chat()
                status, action = "❌ Отключена", "отключена"
            else:
                self.auto_mark.enable_sending_in_chat()
                status, action = "✅ Включена", "включена"

            await send_text(
                callback.message.edit_text,
                Text(
                    "🔔 ",
                    Bold("Автоотметка ", action, "!"),
                    "\n\nТекущий статус: ",
                    Italic(status),
                    "\nСледующая отправка: ",
                    copyable_inline(self.auto_mark.next_target_time),
                ),
                reply_markup=auto_mark_toggle_result_keyboard(
                    self.auto_mark.should_send_mark_message
                ),
            )
            await callback.answer(f"Автоотметка {action}!")
            _log.info("Автоотметка %s пользователем %s", action, callback.from_user.id)

        @router.callback_query(AutoMarkCb.filter(F.action == "regen"))
        async def regenerate_time(callback: types.CallbackQuery):
            old_time = self.auto_mark.get_target_time_raw().strftime("%H:%M:%S")
            self.auto_mark.regenerate_next_target_time()
            next_send = self.auto_mark.next_target_time
            try:
                await send_text(
                    callback.message.edit_text,
                    self._auto_mark_summary_text("🎲 Время перегенерировано!"),
                    reply_markup=auto_mark_menu_keyboard(
                        self.auto_mark.should_send_mark_message
                    ),
                )
                await callback.answer("🎲 Время отправки перегенерировано!")
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc):
                    await callback.answer("🎲 Время перегенерировано")
                else:
                    raise
            _log.info("Время автоотметки перегенерировано: %s -> %s", old_time, next_send)

        @router.callback_query(AutoMarkCb.filter(F.action == "set_time"))
        async def set_next_time_start(callback: types.CallbackQuery, state: FSMContext):
            current_time = self.auto_mark.get_target_time_raw().strftime("%H:%M:%S")
            await send_text(
                callback.message.edit_text,
                Text(
                    "🕒 ",
                    Bold("Ручная установка времени автоотметки"),
                    "\n\nТекущее время (нажмите, чтобы скопировать): ",
                    copyable_inline(current_time),
                    "\nДопустимый диапазон: ",
                    copyable_inline("10:30:00"),
                    " – ",
                    copyable_inline("12:00:00"),
                    " МСК\n\nВведите время в формате ",
                    copyable_inline("ЧЧ:ММ"),
                    " или ",
                    copyable_inline("ЧЧ:ММ:СС"),
                    ":",
                ),
                reply_markup=back_keyboard(MenuCb(section="auto_mark").pack()),
            )
            await state.set_state(BotStates.waiting_next_auto_mark_time)
            await callback.answer()

        @router.message(BotStates.waiting_next_auto_mark_time)
        async def process_next_time(message: types.Message, state: FSMContext):
            raw_value = (message.text or "").strip()
            parsed_time = None
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    parsed_time = datetime.strptime(raw_value, fmt).time()
                    break
                except ValueError:
                    continue

            if parsed_time is None:
                await send_text(
                    message.answer,
                    "❌ Неверный формат времени. Используйте ЧЧ:ММ или ЧЧ:ММ:СС:",
                )
                return

            self.auto_mark.set_next_target_time_once(parsed_time)
            await state.clear()
            await send_text(
                message.answer,
                Text(
                    "✅ ",
                    Bold("Следующая автоотметка обновлена!"),
                    "\n\nОдноразово установлено время: ",
                    copyable_inline(parsed_time.strftime("%H:%M:%S")),
                    "\nДалее время снова будет генерироваться случайно.\n\nСледующая отправка: ",
                    copyable_inline(self.auto_mark.next_target_time),
                ),
                reply_markup=back_keyboard(MenuCb(section="auto_mark").pack()),
            )

        @router.callback_query(MenuCb.filter(F.section == "msg_settings"))
        async def message_settings_menu(callback: types.CallbackQuery):
            await send_text(
                callback.message.edit_text,
                Text(
                    "💬 ",
                    Bold("Текст ежедневной автоотметки"),
                    "\n\nТекущий текст (нажмите на блок, чтобы скопировать):\n",
                    copyable_block(self.auto_mark.chat_channel_message, 1500),
                ),
                reply_markup=message_settings_keyboard(),
            )
            await callback.answer()

        @router.callback_query(AutoMarkCb.filter(F.action == "set_text"))
        async def set_message_text_start(
            callback: types.CallbackQuery, state: FSMContext
        ):
            await send_text(
                callback.message.edit_text,
                Text(
                    "✏️ ",
                    Bold("Редактирование текста автоотметки"),
                    "\n\nТекущий текст (нажмите на блок, чтобы скопировать):\n",
                    copyable_block(self.auto_mark.chat_channel_message, 1500),
                    "\n\nОтправьте новый текст:",
                ),
                reply_markup=back_keyboard(MenuCb(section="msg_settings").pack()),
            )
            await state.set_state(BotStates.waiting_message_text)
            await callback.answer()

        @router.message(BotStates.waiting_message_text)
        async def process_message_text(message: types.Message, state: FSMContext):
            new_text = (message.text or "").strip()
            self.auto_mark.chat_channel_message = new_text
            await state.clear()
            await send_text(
                message.answer,
                Text(
                    "✅ ",
                    Bold("Текст автоотметки обновлён!"),
                    "\n\nНовый текст:\n",
                    copyable_block(new_text, 1000),
                    "\n\nПрименится к следующей ещё не начатой автоотметке.",
                ),
                reply_markup=back_keyboard(MenuCb(section="msg_settings").pack()),
            )
            _log.info("Текст автоотметки обновлён")

        @router.callback_query(MenuCb.filter(F.section == "wait_day"))
        async def wait_day_menu(callback: types.CallbackQuery):
            current_day = self.auto_mark.wait_until_target_day
            day_node = (
                copyable_inline(str(current_day))
                if current_day is not None
                else Italic("Не установлен")
            )
            await send_text(
                callback.message.edit_text,
                Text(
                    "📅 ",
                    Bold("Отложить автоотметку до дня"),
                    "\n\nПриостановить ежедневную автоотметку до указанного числа месяца.\n\nТекущий день ожидания: ",
                    day_node,
                ),
                reply_markup=wait_day_keyboard(current_day is not None),
            )
            await callback.answer()

        @router.callback_query(AutoMarkCb.filter(F.action == "set_wait"))
        async def set_wait_day_start(callback: types.CallbackQuery, state: FSMContext):
            await send_text(
                callback.message.edit_text,
                "📅 Введите номер дня месяца (1–31):",
                reply_markup=back_keyboard(MenuCb(section="wait_day").pack()),
            )
            await state.set_state(BotStates.waiting_day_number)
            await callback.answer()

        @router.message(BotStates.waiting_day_number)
        async def process_day_number(message: types.Message, state: FSMContext):
            try:
                day = int((message.text or "").strip())
            except ValueError:
                await send_text(
                    message.answer, "❌ Введите корректный номер дня (число от 1 до 31):"
                )
                return
            if not 1 <= day <= 31:
                await send_text(
                    message.answer,
                    "❌ Номер дня должен быть от 1 до 31. Попробуйте ещё раз:",
                )
                return
            self.auto_mark.wait_until_target_day = day
            await state.clear()
            await send_text(
                message.answer,
                Text(
                    "✅ ",
                    Bold("Автоотметка отложена!"),
                    "\n\nПриостановлена до ",
                    copyable_inline(str(day)),
                    " числа.\nСледующая отправка: ",
                    copyable_inline(self.auto_mark.next_target_time),
                ),
                reply_markup=back_keyboard(MenuCb(section="wait_day").pack()),
            )

        @router.callback_query(AutoMarkCb.filter(F.action == "clear_wait"))
        async def clear_wait_day(callback: types.CallbackQuery):
            self.auto_mark.wait_until_target_day = None
            await send_text(
                callback.message.edit_text,
                Text(
                    "✅ ",
                    Bold("Автоотметка возобновлена!"),
                    "\n\nСледующая отправка: ",
                    copyable_inline(self.auto_mark.next_target_time),
                ),
                reply_markup=back_keyboard(MenuCb(section="wait_day").pack()),
            )
            await callback.answer("Автоотметка возобновлена!")

        return router

    # ── Delayed messages & attachments ───────────────────────────────────

    async def _render_attachments_screen(
        self, callback: types.CallbackQuery, message_id: int, page: int = 0
    ) -> None:
        msg = self.delayed_queue.get(message_id)
        if msg is None:
            await callback.answer("❌ Сообщение не найдено")
            return
        max_page = max(0, (len(msg.attachments) - 1) // ATTACHMENTS_PAGE_SIZE)
        page = min(max(page, 0), max_page)
        slice_items = msg.attachments[
            page * ATTACHMENTS_PAGE_SIZE : (page + 1) * ATTACHMENTS_PAGE_SIZE
        ]

        text = Text("📎 ", Bold("Вложения сообщения #", str(message_id)), "\n\n")
        if msg.attachments:
            text += Text(
                Bold("Всего вложений: "),
                str(len(msg.attachments)),
                " / ",
                str(MAX_ATTACHMENTS_PER_MESSAGE),
                "\n",
                Italic("Нажмите на файл для просмотра, 🗑 для удаления."),
                "\n\n",
            )
            for idx, att in enumerate(slice_items, page * ATTACHMENTS_PAGE_SIZE + 1):
                icon = "🖼" if att.is_image else "📁"
                size_mb = att.file_size / (1024 * 1024)
                text += Text(
                    f"{idx}. {icon} ",
                    copyable_inline(att.original_name, 200),
                    f" ({size_mb:.2f} МБ)\n",
                )
        else:
            text += "У этого сообщения пока нет вложений."

        await send_text(
            callback.message.edit_text,
            text,
            reply_markup=attachments_manage_keyboard(
                message_id, slice_items, page, ATTACHMENTS_PAGE_SIZE, len(msg.attachments)
            ),
        )

    def _build_delayed_router(self) -> Router:
        router = Router(name="delayed")

        @router.callback_query(MenuCb.filter(F.section == "delayed"))
        async def delayed_menu(callback: types.CallbackQuery):
            total, attention = self.delayed_queue.counts()
            body = Text(
                "⏰ ",
                Bold("Отложенные сообщения"),
                "\n\nВсего в очереди: ",
                Bold(str(total)),
            )
            if attention:
                body += Text("\n⚠️ Требуют внимания (ошибки/пропуски): ", Bold(str(attention)))
            await send_text(
                callback.message.edit_text,
                body,
                reply_markup=delayed_menu_keyboard(total),
            )
            await callback.answer()

        @router.callback_query(DelayedListCb.filter())
        async def view_delayed_list(
            callback: types.CallbackQuery, callback_data: DelayedListCb
        ):
            sorted_msgs = self.delayed_queue.list_sorted()
            if not sorted_msgs:
                await send_text(
                    callback.message.edit_text,
                    "📋 Отложенных сообщений нет.",
                    reply_markup=back_keyboard(MenuCb(section="delayed").pack()),
                )
                await callback.answer()
                return

            max_page = (len(sorted_msgs) - 1) // DELAYED_LIST_PAGE_SIZE
            page = min(max(callback_data.page, 0), max_page)
            page_msgs = sorted_msgs[
                page * DELAYED_LIST_PAGE_SIZE : (page + 1) * DELAYED_LIST_PAGE_SIZE
            ]

            text = Text("📋 ", Bold("Отложенные сообщения:"), "\n\n")
            for msg in page_msgs:
                preview = msg.text[:35] + "…" if len(msg.text) > 35 else msg.text
                att_info = ""
                if msg.attachments:
                    images = sum(1 for a in msg.attachments if a.is_image)
                    files = len(msg.attachments) - images
                    parts = []
                    if files:
                        parts.append(f"📁{files}")
                    if images:
                        parts.append(f"🖼{images}")
                    att_info = " " + " ".join(parts)

                text += Text(
                    Bold("№", str(msg.id)),
                    " — ",
                    copyable_inline(msg.date_time.strftime("%d.%m %H:%M")),
                    att_info,
                    " • ",
                    status_badge(msg.status),
                    "\n",
                    copyable_inline(preview, 80),
                    "\n\n",
                )

            await send_text(
                callback.message.edit_text,
                text,
                reply_markup=delayed_list_keyboard(
                    page_msgs,
                    page,
                    has_next=(page + 1) * DELAYED_LIST_PAGE_SIZE < len(sorted_msgs),
                ),
            )
            await callback.answer()

        @router.callback_query(DelayedActionCb.filter(F.action == "create"))
        async def create_start(callback: types.CallbackQuery, state: FSMContext):
            await send_text(
                callback.message.edit_text,
                "✏️ Введите текст отложенного сообщения:",
                reply_markup=draft_cancel_keyboard(),
            )
            await state.set_state(BotStates.waiting_delayed_message_text)
            await callback.answer()

        @router.message(BotStates.waiting_delayed_message_text)
        async def process_draft_text(message: types.Message, state: FSMContext):
            text = (message.text or "").strip()
            await state.update_data(delayed_message_text=text)
            await send_text(
                message.answer,
                Text(
                    "📝 ",
                    Bold("Текст сохранён:"),
                    "\n",
                    copyable_block(text, 1000),
                    "\n\n⏰ Теперь введите дату и время отправки.\n\n",
                    _datetime_formats_hint(),
                    "\n\n",
                    Bold("Примеры:"),
                    "\n• ",
                    copyable_inline("15:30"),
                    "  • ",
                    copyable_inline("25.12 18:00"),
                    "  • ",
                    copyable_inline("01.01.2027 00:00"),
                ),
                reply_markup=draft_cancel_keyboard(),
            )
            await state.set_state(BotStates.waiting_delayed_message_datetime)

        @router.message(BotStates.waiting_delayed_message_datetime)
        async def process_draft_datetime(message: types.Message, state: FSMContext):
            datetime_str = (message.text or "").strip()
            target_dt = parse_datetime_string(datetime_str)
            data = await state.get_data()
            text = data["delayed_message_text"]
            attachments = data.get("delayed_message_attachments", [])
            await state.update_data(
                delayed_message_datetime=target_dt,
                delayed_message_id=data.get(
                    "delayed_message_id", self.delayed_queue.reserve_draft_id()
                ),
                delayed_message_attachments=attachments,
            )
            await send_text(
                message.answer,
                Text(
                    "📝 ",
                    Bold("Текст:"),
                    "\n",
                    copyable_block(text, 1000),
                    "\n⏰ ",
                    Bold("Время отправки: "),
                    copyable_inline(format_datetime_msk(target_dt)),
                    " МСК\n\n📎 ",
                    Bold("Вложения (опционально)"),
                    f"\nОтправьте файлы или изображения (до 10 МБ, максимум {MAX_ATTACHMENTS_PER_MESSAGE} шт.) "
                    "или нажмите кнопку создания ниже.",
                ),
                reply_markup=draft_attach_keyboard(has_files=bool(attachments)),
            )
            await state.set_state(BotStates.waiting_delayed_message_attachments)

        @router.message(BotStates.waiting_delayed_message_attachments)
        async def process_draft_attachment(message: types.Message, state: FSMContext):
            media = _extract_media(message)
            if media is None:
                await send_text(
                    message.answer,
                    "❌ Поддерживаются только файлы, изображения, видео и аудио.",
                )
                return
            file_id, file_name = media
            data = await state.get_data()
            attachments: list[DelayedAttachment] = list(
                data.get("delayed_message_attachments", [])
            )
            if len(attachments) >= MAX_ATTACHMENTS_PER_MESSAGE:
                await send_text(
                    message.answer,
                    f"❌ Достигнут лимит вложений ({MAX_ATTACHMENTS_PER_MESSAGE} на сообщение).",
                )
                return

            draft_id = data["delayed_message_id"]
            file_path, file_size, is_image = await self.attachments.download_telegram_file(
                self.bot, file_id, file_name, draft_id
            )
            attachments.append(
                DelayedAttachment(
                    file_path=file_path,
                    original_name=file_name,
                    file_size=file_size,
                    is_image=is_image,
                )
            )
            await state.update_data(delayed_message_attachments=attachments)
            file_type = "🖼 Изображение" if is_image else "📁 Файл"
            size_mb = file_size / (1024 * 1024)
            await send_text(
                message.answer,
                Text(
                    f"✅ {file_type} добавлен!\n\n📂 ",
                    copyable_inline(file_name, 200),
                    f"\n📏 Размер: {size_mb:.2f} МБ\n📊 Всего файлов: {len(attachments)} / {MAX_ATTACHMENTS_PER_MESSAGE}",
                ),
                reply_markup=draft_attach_keyboard(has_files=True),
            )

        @router.callback_query(DelayedActionCb.filter(F.action == "create_commit"))
        async def commit_draft(callback: types.CallbackQuery, state: FSMContext):
            data = await state.get_data()
            if "delayed_message_datetime" not in data:
                await callback.answer("❌ Черновик устарел. Начните создание заново.")
                return
            try:
                job = self.delayed_queue.create_message(
                    text=data["delayed_message_text"],
                    date_time=data["delayed_message_datetime"],
                    attachments=data.get("delayed_message_attachments", []),
                )
            except ValueError as exc:
                await state.set_state(BotStates.waiting_delayed_message_datetime)
                await send_text(
                    self.bot.send_message,
                    self.owner_id,
                    f"❌ {exc}",
                    reply_markup=draft_cancel_keyboard(),
                )
                await callback.answer("❌ Время отправки уже прошло")
                return

            await state.clear()
            att_summary = Text()
            if job.attachments:
                att_summary += Text("\n📎 ", Bold("Вложений: "), str(len(job.attachments)))
                for att in job.attachments[:3]:
                    icon = "🖼" if att.is_image else "📁"
                    att_summary += Text("\n", icon, " ", copyable_inline(att.original_name, 200))
                if len(job.attachments) > 3:
                    att_summary += f"\n… и ещё {len(job.attachments) - 3}"

            await send_text(
                self.bot.send_message,
                self.owner_id,
                Text(
                    "✅ ",
                    Bold(f"Отложенное сообщение #{job.id} создано!"),
                    "\n\n📝 ",
                    Bold("Текст:"),
                    "\n",
                    copyable_block(job.text, 1000),
                    "\n⏰ ",
                    Bold("Время отправки: "),
                    copyable_inline(format_datetime_msk(job.date_time)),
                    " МСК",
                    att_summary,
                ),
                reply_markup=back_keyboard(MenuCb(section="delayed").pack()),
            )
            await callback.answer("Сообщение создано!")

        @router.callback_query(DelayedActionCb.filter(F.action == "create_cancel"))
        async def cancel_draft(callback: types.CallbackQuery, state: FSMContext):
            await self.cleanup_draft_files(state)
            await state.clear()
            await send_text(
                callback.message.edit_text,
                "❌ Создание сообщения отменено. Временные файлы удалены.",
                reply_markup=back_keyboard(MenuCb(section="delayed").pack()),
            )
            await callback.answer("Создание отменено")

        @router.callback_query(DelayedActionCb.filter(F.action == "edit"))
        async def edit_card(
            callback: types.CallbackQuery, callback_data: DelayedActionCb
        ):
            msg = self.delayed_queue.get(callback_data.msg_id)
            if msg is None:
                await callback.answer("❌ Сообщение не найдено")
                return

            extra = Text()
            if msg.delivery_progress.uncertain:
                extra += "\n\n⚠️ Ответ Discord был потерян. Проверьте канал перед повтором: последняя часть могла доставиться."
            if msg.attachments:
                extra += Text("\n\n", Bold("Вложения: "), str(len(msg.attachments)))
                for att in msg.attachments[:3]:
                    icon = "🖼" if att.is_image else "📁"
                    size_mb = att.file_size / (1024 * 1024)
                    extra += Text(
                        f"\n{icon} ",
                        copyable_inline(att.original_name, 200),
                        f" ({size_mb:.2f} МБ)",
                    )
                if len(msg.attachments) > 3:
                    extra += f"\n… и ещё {len(msg.attachments) - 3}"

            await send_text(
                callback.message.edit_text,
                Text(
                    "📝 ",
                    Bold(f"Сообщение #{msg.id}"),
                    " • ",
                    status_badge(msg.status),
                    "\n\n",
                    Bold("Текст (нажмите на блок, чтобы скопировать):"),
                    "\n",
                    copyable_block(msg.text, 1000),
                    "\n",
                    Bold("Время отправки: "),
                    copyable_inline(format_datetime_msk(msg.date_time)),
                    " МСК\n",
                    Bold("Создано: "),
                    Italic(format_datetime_msk(msg.created_at), " МСК"),
                    extra,
                ),
                reply_markup=delayed_edit_keyboard(msg),
            )
            await callback.answer()

        @router.callback_query(DelayedActionCb.filter(F.action == "retry"))
        async def retry_delayed(
            callback: types.CallbackQuery, callback_data: DelayedActionCb
        ):
            self.delayed_queue.retry_message(callback_data.msg_id)
            await callback.answer("🔄 Повторная отправка поставлена в очередь")

        @router.callback_query(DelayedActionCb.filter(F.action == "edit_text"))
        async def edit_text_start(
            callback: types.CallbackQuery,
            callback_data: DelayedActionCb,
            state: FSMContext,
        ):
            msg = self.delayed_queue.get(callback_data.msg_id)
            if msg is None:
                await callback.answer("❌ Сообщение не найдено")
                return
            await state.update_data(editing_message_id=msg.id)
            await send_text(
                callback.message.edit_text,
                Text(
                    "✏️ ",
                    Bold(f"Редактирование текста сообщения #{msg.id}"),
                    "\n\nТекущий текст (нажмите на блок, чтобы скопировать):\n",
                    copyable_block(msg.text, 1000),
                    "\n\nОтправьте новый текст:",
                ),
                reply_markup=back_keyboard(
                    DelayedActionCb(action="edit", msg_id=msg.id).pack()
                ),
            )
            await state.set_state(BotStates.editing_delayed_message_text)
            await callback.answer()

        @router.message(BotStates.editing_delayed_message_text)
        async def process_edit_text(message: types.Message, state: FSMContext):
            data = await state.get_data()
            msg_id = data["editing_message_id"]
            new_text = (message.text or "").strip()
            try:
                self.delayed_queue.update_text(msg_id, new_text)
            except KeyError:
                await state.clear()
                await send_text(message.answer, "❌ Сообщение не найдено")
                return
            await state.clear()
            await send_text(
                message.answer,
                Text(
                    "✅ ",
                    Bold(f"Текст сообщения #{msg_id} обновлён!"),
                    "\n\nНовый текст:\n",
                    copyable_block(new_text, 1000),
                ),
                reply_markup=back_keyboard(DelayedListCb(page=0).pack()),
            )

        @router.callback_query(DelayedActionCb.filter(F.action == "edit_dt"))
        async def edit_dt_start(
            callback: types.CallbackQuery,
            callback_data: DelayedActionCb,
            state: FSMContext,
        ):
            msg = self.delayed_queue.get(callback_data.msg_id)
            if msg is None:
                await callback.answer("❌ Сообщение не найдено")
                return
            await state.update_data(editing_message_id=msg.id)
            await send_text(
                callback.message.edit_text,
                Text(
                    "⏰ ",
                    Bold(f"Редактирование времени сообщения #{msg.id}"),
                    "\n\nТекущее время (нажмите, чтобы скопировать): ",
                    copyable_inline(format_datetime_msk(msg.date_time)),
                    " МСК\n\nВведите новое время отправки:\n\n",
                    _datetime_formats_hint(),
                ),
                reply_markup=back_keyboard(
                    DelayedActionCb(action="edit", msg_id=msg.id).pack()
                ),
            )
            await state.set_state(BotStates.editing_delayed_message_datetime)
            await callback.answer()

        @router.message(BotStates.editing_delayed_message_datetime)
        async def process_edit_dt(message: types.Message, state: FSMContext):
            data = await state.get_data()
            msg_id = data["editing_message_id"]
            new_dt = parse_datetime_string((message.text or "").strip())
            try:
                self.delayed_queue.update_datetime(msg_id, new_dt)
            except KeyError:
                await state.clear()
                await send_text(message.answer, "❌ Сообщение не найдено")
                return
            await state.clear()
            await send_text(
                message.answer,
                Text(
                    "✅ ",
                    Bold(f"Время сообщения #{msg_id} обновлено!"),
                    "\n\nНовое время: ",
                    copyable_inline(format_datetime_msk(new_dt)),
                    " МСК",
                ),
                reply_markup=back_keyboard(DelayedListCb(page=0).pack()),
            )

        @router.callback_query(DelayedActionCb.filter(F.action == "delete"))
        async def delete_delayed(
            callback: types.CallbackQuery, callback_data: DelayedActionCb
        ):
            try:
                deleted = self.delayed_queue.delete_message(callback_data.msg_id)
            except KeyError:
                await callback.answer("❌ Сообщение не найдено")
                return
            await send_text(
                callback.message.edit_text,
                Text(
                    "✅ ",
                    Bold(f"Отложенное сообщение #{deleted.id} удалено!"),
                    "\n\nУдалённый текст:\n",
                    copyable_block(deleted.text, 1000),
                ),
                reply_markup=back_keyboard(DelayedListCb(page=0).pack()),
            )
            await callback.answer("Сообщение удалено!")

        @router.callback_query(AttachCb.filter(F.action == "manage"))
        async def manage_attachments(
            callback: types.CallbackQuery, callback_data: AttachCb
        ):
            await self._render_attachments_screen(
                callback, callback_data.msg_id, callback_data.page
            )
            await callback.answer()

        @router.callback_query(AttachCb.filter(F.action == "view"))
        async def view_attachment(
            callback: types.CallbackQuery, callback_data: AttachCb
        ):
            msg = self.delayed_queue.get(callback_data.msg_id)
            if msg is None or not 0 <= callback_data.index < len(msg.attachments):
                await callback.answer("❌ Вложение не найдено")
                return
            att = msg.attachments[callback_data.index]
            if not Path(att.file_path).is_file():
                await callback.answer("❌ Файл не найден на диске")
                return
            file_input = FSInputFile(att.file_path)
            await callback.answer("Открываю файл…")
            try:
                if att.is_image:
                    await callback.message.answer_photo(
                        photo=file_input,
                        caption=text_preview(f"🖼 {att.original_name}", 1024),
                    )
                else:
                    await callback.message.answer_document(
                        document=file_input,
                        caption=text_preview(f"📁 {att.original_name}", 1024),
                    )
            except Exception:
                _log.exception("Ошибка при отправке вложения '%s'", att.original_name)
                await callback.message.answer("❌ Не удалось отправить файл")

        @router.callback_query(AttachCb.filter(F.action == "delete"))
        async def delete_attachment(
            callback: types.CallbackQuery, callback_data: AttachCb
        ):
            try:
                removed = self.delayed_queue.delete_attachment(
                    callback_data.msg_id, callback_data.index
                )
            except (KeyError, IndexError):
                await callback.answer("❌ Вложение не найдено")
                return
            await self._render_attachments_screen(
                callback, callback_data.msg_id, callback_data.page
            )
            await callback.answer(
                text_preview(f"✅ Вложение '{removed.original_name}' удалено", 200)
            )

        @router.callback_query(AttachCb.filter(F.action == "add"))
        async def add_attachments_start(
            callback: types.CallbackQuery,
            callback_data: AttachCb,
            state: FSMContext,
        ):
            msg = self.delayed_queue.get(callback_data.msg_id)
            if msg is None:
                await callback.answer("❌ Сообщение не найдено")
                return
            if not msg.can_edit_payload:
                await callback.answer(
                    "❌ Нельзя менять файлы частично отправленного сообщения"
                )
                return
            await state.update_data(editing_message_id=msg.id, new_attachments=[])
            await state.set_state(BotStates.adding_attachments_to_existing)
            await send_text(
                callback.message.edit_text,
                Text(
                    "📎 ",
                    Bold(f"Добавление вложений к сообщению #{msg.id}"),
                    f"\n\nОтправьте файлы, изображения, видео или аудио (до 10 МБ, всего до {MAX_ATTACHMENTS_PER_MESSAGE} шт.).\n"
                    "После загрузки нажмите «💾 Сохранить изменения».",
                ),
                reply_markup=existing_attach_keyboard(msg.id, can_save=False),
            )
            await callback.answer()

        @router.message(BotStates.adding_attachments_to_existing)
        async def process_adding_attachment(message: types.Message, state: FSMContext):
            media = _extract_media(message)
            if media is None:
                await send_text(
                    message.answer,
                    "❌ Поддерживаются только файлы, изображения, видео и аудио.",
                )
                return
            file_id, file_name = media
            data = await state.get_data()
            msg_id = data.get("editing_message_id")
            msg = self.delayed_queue.get(msg_id) if msg_id is not None else None
            if msg is None:
                await send_text(message.answer, "❌ Сообщение не найдено")
                return
            if not msg.can_edit_payload:
                await send_text(message.answer, "❌ Отправка уже началась; файлы не изменены.")
                return

            draft: list[DelayedAttachment] = list(data.get("new_attachments", []))
            if len(msg.attachments) + len(draft) >= MAX_ATTACHMENTS_PER_MESSAGE:
                await send_text(
                    message.answer,
                    f"❌ Достигнут лимит вложений ({MAX_ATTACHMENTS_PER_MESSAGE} на сообщение).",
                )
                return

            file_path, file_size, is_image = await self.attachments.download_telegram_file(
                self.bot, file_id, file_name, msg_id
            )
            current_job = self.delayed_queue.get(msg_id)
            if current_job is None or not current_job.can_edit_payload:
                Path(file_path).unlink(missing_ok=True)
                await send_text(
                    message.answer,
                    "❌ Сообщение уже отправляется или удалено. Файл не добавлен.",
                )
                return

            draft.append(
                DelayedAttachment(
                    file_path=file_path,
                    original_name=file_name,
                    file_size=file_size,
                    is_image=is_image,
                )
            )
            await state.update_data(new_attachments=draft)
            file_type = "🖼 Изображение" if is_image else "📁 Файл"
            size_mb = file_size / (1024 * 1024)
            await send_text(
                message.answer,
                Text(
                    f"✅ {file_type} подготовлен!\n\n📂 ",
                    copyable_inline(file_name, 200),
                    f"\n📏 Размер: {size_mb:.2f} МБ\n📊 Всего файлов после сохранения: "
                    f"{len(current_job.attachments) + len(draft)} / {MAX_ATTACHMENTS_PER_MESSAGE}",
                ),
                reply_markup=existing_attach_keyboard(msg_id, can_save=True),
            )

        @router.callback_query(AttachCb.filter(F.action == "save"))
        async def save_attachments(
            callback: types.CallbackQuery,
            callback_data: AttachCb,
            state: FSMContext,
        ):
            msg_id = callback_data.msg_id
            data = await state.get_data()
            if data.get("editing_message_id") != msg_id:
                await callback.answer("❌ Это меню устарело. Откройте добавление снова.")
                return
            try:
                self.delayed_queue.add_attachments(msg_id, data.get("new_attachments", []))
            except KeyError:
                await self.cleanup_draft_files(state)
                await state.clear()
                await callback.answer("❌ Сообщение не найдено")
                return
            await state.clear()
            await self._render_attachments_screen(callback, msg_id, page=0)
            await callback.answer("✅ Изменения сохранены")

        return router

    def _build_fallback_router(self) -> Router:
        router = Router(name="fallback")

        @router.callback_query()
        async def stale_callback_fallback(callback: types.CallbackQuery):
            _log.info("Устаревшая кнопка (%s); обновляю главное меню", callback.data)
            try:
                await send_text(
                    callback.message.edit_text,
                    self._main_menu_text(),
                    reply_markup=main_menu_keyboard(),
                )
            except TelegramBadRequest:
                await send_text(
                    callback.message.answer,
                    self._main_menu_text(),
                    reply_markup=main_menu_keyboard(),
                )
            await callback.answer("🔄 Меню обновлено")

        return router

    # ── Outbound notifications & lifecycle ───────────────────────────────

    async def notify_owner(self, text: str | Text) -> None:
        await send_text(self.bot.send_message, self.owner_id, text)

    async def notify_delayed_result(self, job: DelayedMessage, success: bool) -> None:
        header = (
            Text("✅ ", Bold(f"Отложенное сообщение #{job.id} отправлено!"))
            if success
            else Text("❌ ", Bold(f"Ошибка отправки сообщения #{job.id}!"))
        )
        body = Text(
            header,
            "\n\n📝 ",
            Bold("Текст:"),
            "\n",
            copyable_block(job.text, 1000),
            "\n⏰ ",
            Bold("Время: "),
            copyable_inline(format_datetime_msk(job.date_time)),
            " МСК",
        )
        if not success and job.delivery_progress.uncertain:
            body += "\n\n⚠️ Ответ Discord потерян: проверьте канал перед повтором."
        await self.notify_owner(body)

    async def start_polling(self) -> None:
        _log.info("Запуск Telegram бота...")
        _, recovery_count = self.delayed_queue.counts()
        if recovery_count:
            try:
                await self.notify_owner(
                    f"⚠️ Сохранено сообщений, требующих внимания: {recovery_count}. "
                    "Откройте «Отложенные сообщения» для повтора, переноса или удаления."
                )
            except Exception:
                _log.exception("Не удалось уведомить о восстановленных сообщениях")

        self._polling_task = asyncio.create_task(
            self.dp.start_polling(
                self.bot, handle_signals=False, close_bot_session=False
            ),
            name="telegram_polling",
        )
        await asyncio.shield(self._polling_task)

    async def stop(self) -> None:
        polling = self._polling_task
        try:
            if polling is not None and not polling.done():
                try:
                    await asyncio.wait_for(self.dp.stop_polling(), timeout=3)
                except (RuntimeError, TimeoutError):
                    polling.cancel()
            if polling is not None:
                await asyncio.gather(polling, return_exceptions=True)

            active = list(self._active_update_tasks)
            for task in active:
                task.cancel()
            if active:
                await asyncio.gather(*active, return_exceptions=True)
            self._active_update_tasks.clear()
        finally:
            await self.bot.session.close()
        _log.info("Telegram бот остановлен")
