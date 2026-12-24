from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from delayed_queue import DelayedAttachment, DelayedMessage, DelayedMessageStatus
from telegram_bot.callbacks import (
    AttachCb,
    AutoMarkCb,
    DelayedActionCb,
    DelayedListCb,
    MenuCb,
)

__all__ = [
    "attachments_manage_keyboard",
    "auto_mark_menu_keyboard",
    "auto_mark_toggle_result_keyboard",
    "back_keyboard",
    "delayed_edit_keyboard",
    "delayed_list_keyboard",
    "delayed_menu_keyboard",
    "draft_attach_keyboard",
    "draft_cancel_keyboard",
    "existing_attach_keyboard",
    "main_menu_keyboard",
    "message_settings_keyboard",
    "wait_day_keyboard",
]


def _toggle_label(enabled: bool) -> str:
    return "🔴 Выключить" if enabled else "🟢 Включить"


def main_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="🔔 Ежедневная автоотметка",
            callback_data=MenuCb(section="auto_mark").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="💬 Текст автоотметки",
            callback_data=MenuCb(section="msg_settings").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📅 Отложить автоотметку до дня",
            callback_data=MenuCb(section="wait_day").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⏰ Отложенные сообщения",
            callback_data=MenuCb(section="delayed").pack(),
        )
    )
    return builder.as_markup()


def back_keyboard(callback_data: str | None = None) -> InlineKeyboardMarkup:
    target = callback_data or MenuCb(section="main").pack()
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="◀️ Назад", callback_data=target))
    return builder.as_markup()


def auto_mark_menu_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=_toggle_label(enabled),
            callback_data=AutoMarkCb(action="toggle").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🕒 Задать время вручную",
            callback_data=AutoMarkCb(action="set_time").pack(),
        )
    )
    if enabled:
        builder.row(
            InlineKeyboardButton(
                text="🎲 Перегенерировать время",
                callback_data=AutoMarkCb(action="regen").pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="main").pack()
        )
    )
    return builder.as_markup()


def auto_mark_toggle_result_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=_toggle_label(enabled),
            callback_data=AutoMarkCb(action="toggle").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="auto_mark").pack()
        )
    )
    return builder.as_markup()


def message_settings_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="✏️ Изменить текст",
            callback_data=AutoMarkCb(action="set_text").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="main").pack()
        )
    )
    return builder.as_markup()


def wait_day_keyboard(has_wait_day: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="📅 Установить день",
            callback_data=AutoMarkCb(action="set_wait").pack(),
        )
    )
    if has_wait_day:
        builder.row(
            InlineKeyboardButton(
                text="🗑 Очистить",
                callback_data=AutoMarkCb(action="clear_wait").pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="main").pack()
        )
    )
    return builder.as_markup()


def delayed_menu_keyboard(total_count: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="➕ Создать",
            callback_data=DelayedActionCb(action="create").pack(),
        )
    )
    if total_count > 0:
        builder.row(
            InlineKeyboardButton(
                text="📋 Просмотреть все",
                callback_data=DelayedListCb(page=0).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="main").pack()
        )
    )
    return builder.as_markup()


def delayed_list_keyboard(
    page_messages: list[DelayedMessage],
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for msg in page_messages:
        builder.row(
            InlineKeyboardButton(
                text=f"✏️ #{msg.id}",
                callback_data=DelayedActionCb(action="edit", msg_id=msg.id).pack(),
            ),
            InlineKeyboardButton(
                text=f"🗑 #{msg.id}",
                callback_data=DelayedActionCb(action="delete", msg_id=msg.id).pack(),
            ),
        )
    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Предыдущие",
                callback_data=DelayedListCb(page=page - 1).pack(),
            )
        )
    if has_next:
        nav_row.append(
            InlineKeyboardButton(
                text="Следующие ➡️",
                callback_data=DelayedListCb(page=page + 1).pack(),
            )
        )
    if nav_row:
        builder.row(*nav_row)
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=MenuCb(section="delayed").pack()
        )
    )
    return builder.as_markup()


def delayed_edit_keyboard(msg: DelayedMessage) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if msg.status in {DelayedMessageStatus.FAILED, DelayedMessageStatus.MISSED}:
        builder.row(
            InlineKeyboardButton(
                text="🔄 Повторить отправку",
                callback_data=DelayedActionCb(action="retry", msg_id=msg.id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="✏️ Изменить текст",
            callback_data=DelayedActionCb(action="edit_text", msg_id=msg.id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="⏰ Изменить время",
            callback_data=DelayedActionCb(action="edit_dt", msg_id=msg.id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="📎 Управление файлами",
            callback_data=AttachCb(action="manage", msg_id=msg.id, page=0).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="🗑 Удалить",
            callback_data=DelayedActionCb(action="delete", msg_id=msg.id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад", callback_data=DelayedListCb(page=0).pack()
        )
    )
    return builder.as_markup()


def attachments_manage_keyboard(
    message_id: int,
    page_attachments: list[DelayedAttachment],
    page: int,
    page_size: int,
    total: int,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for offset, att in enumerate(page_attachments):
        idx = page * page_size + offset
        att_type = "🖼" if att.is_image else "📁"
        short_name = (
            att.original_name[:20] + "..."
            if len(att.original_name) > 20
            else att.original_name
        )
        builder.row(
            InlineKeyboardButton(
                text=f"{att_type} {short_name}",
                callback_data=AttachCb(
                    action="view", msg_id=message_id, index=idx, page=page
                ).pack(),
            ),
            InlineKeyboardButton(
                text="🗑",
                callback_data=AttachCb(
                    action="delete", msg_id=message_id, index=idx, page=page
                ).pack(),
            ),
        )
    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Предыдущие",
                callback_data=AttachCb(
                    action="manage", msg_id=message_id, page=page - 1
                ).pack(),
            )
        )
    if (page + 1) * page_size < total:
        nav_row.append(
            InlineKeyboardButton(
                text="Следующие ➡️",
                callback_data=AttachCb(
                    action="manage", msg_id=message_id, page=page + 1
                ).pack(),
            )
        )
    if nav_row:
        builder.row(*nav_row)
    builder.row(
        InlineKeyboardButton(
            text="➕ Добавить файлы",
            callback_data=AttachCb(action="add", msg_id=message_id).pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="◀️ Назад",
            callback_data=DelayedActionCb(action="edit", msg_id=message_id).pack(),
        )
    )
    return builder.as_markup()


def draft_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="❌ Отменить создание",
            callback_data=DelayedActionCb(action="create_cancel").pack(),
        )
    )
    return builder.as_markup()


def draft_attach_keyboard(has_files: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    label = "✅ Создать сообщение" if has_files else "✅ Создать без файлов"
    builder.row(
        InlineKeyboardButton(
            text=label,
            callback_data=DelayedActionCb(action="create_commit").pack(),
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="❌ Отменить создание",
            callback_data=DelayedActionCb(action="create_cancel").pack(),
        )
    )
    return builder.as_markup()


def existing_attach_keyboard(message_id: int, can_save: bool) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if can_save:
        builder.row(
            InlineKeyboardButton(
                text="💾 Сохранить изменения",
                callback_data=AttachCb(action="save", msg_id=message_id).pack(),
            )
        )
    builder.row(
        InlineKeyboardButton(
            text="❌ Отменить",
            callback_data=AttachCb(action="manage", msg_id=message_id, page=0).pack(),
        )
    )
    return builder.as_markup()
