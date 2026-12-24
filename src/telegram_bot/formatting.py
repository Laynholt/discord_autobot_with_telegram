from datetime import datetime

from aiogram.utils.formatting import Code, Pre, Text

from delayed_queue import DelayedMessageStatus

__all__ = [
    "STATUS_LABELS",
    "copyable_block",
    "copyable_inline",
    "format_datetime_msk",
    "send_text",
    "status_badge",
    "text_preview",
]

STATUS_LABELS: dict[DelayedMessageStatus, str] = {
    DelayedMessageStatus.PENDING: "⏳ Ожидает",
    DelayedMessageStatus.SENDING: "📤 Отправляется",
    DelayedMessageStatus.FAILED: "❌ Ошибка",
    DelayedMessageStatus.MISSED: "⚠️ Пропущено",
    DelayedMessageStatus.SENT: "✅ Отправлено",
}


def status_badge(status: DelayedMessageStatus | str) -> str:
    try:
        key = DelayedMessageStatus(status)
    except ValueError:
        return str(status)
    return STATUS_LABELS.get(key, str(status))


def format_datetime_msk(dt: datetime) -> str:
    return dt.strftime("%d.%m.%Y %H:%M:%S")


def text_preview(text: str, limit: int = 4096) -> str:
    encoded = text.encode("utf-16-le")
    if len(encoded) <= limit * 2:
        return text
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


def copyable_block(text: str, limit: int = 1000) -> Pre:
    """Multi-line tap-to-copy code block safe against user markup symbols."""
    return Pre(text_preview(text, limit))


def copyable_inline(value: str, limit: int = 200) -> Code:
    """Inline tap-to-copy monospace value safe against user markup symbols."""
    return Code(text_preview(value, limit))


async def send_text(method, *args, **kwargs):
    """Bound previews at the Telegram API boundary; user text stays literal."""
    args = list(args)
    index = 1 if len(args) > 1 else 0
    if args:
        content = args[index]
        if isinstance(content, Text):
            raw_text, entities = content.render()
            preview = text_preview(raw_text)
            # Entity offsets use UTF-16; the added ellipsis stays unformatted.
            prefix = preview[:-1] if preview != raw_text else preview
            end = len(prefix.encode("utf-16-le")) // 2
            kwargs["entities"] = [
                entity.model_copy(
                    update={"length": min(entity.length, end - entity.offset)}
                )
                for entity in entities
                if entity.offset < end and entity.length > 0
            ]
            args[index] = preview
        else:
            args[index] = text_preview(str(content))
    kwargs["parse_mode"] = None
    return await method(*args, **kwargs)
