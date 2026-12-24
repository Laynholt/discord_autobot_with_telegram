import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, TelegramObject

from telegram_bot.callbacks import AttachCb, DelayedActionCb
from telegram_bot.formatting import send_text, text_preview

__all__ = ["NavigationResetMiddleware", "OwnerAuthMiddleware"]

_log = logging.getLogger(__name__)

_KEEP_DRAFT_CALLBACK_PREFIXES = (
    f"{DelayedActionCb.__prefix__}:create_commit:",
    f"{DelayedActionCb.__prefix__}:create_cancel:",
    f"{AttachCb.__prefix__}:save:",
)


class OwnerAuthMiddleware(BaseMiddleware):
    """Fail-closed owner authorization gate for all incoming updates."""

    def __init__(self, owner_id: int):
        self.owner_id = owner_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        from_user = getattr(event, "from_user", None)
        user_id = getattr(from_user, "id", None)
        if user_id != self.owner_id:
            _log.warning("Попытка доступа от неавторизованного пользователя: %s", user_id)
            if isinstance(event, CallbackQuery):
                await event.answer("❌ Доступ запрещен")
            return None
        return await handler(event, data)


class NavigationResetMiddleware(BaseMiddleware):
    """Tracks active updates, discards abandoned FSM drafts, and guards error boundaries."""

    def __init__(
        self,
        cleanup_drafts: Callable[[Any], Awaitable[None]],
        active_tasks: set[asyncio.Task],
    ):
        self._cleanup_drafts = cleanup_drafts
        self._active_tasks = active_tasks

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        try:
            callback_data = getattr(event, "data", None)
            text = getattr(event, "text", None) or ""
            is_navigation = callback_data is not None and not callback_data.startswith(
                _KEEP_DRAFT_CALLBACK_PREFIXES
            )
            command = text.split(maxsplit=1)[0].split("@")[0] if text else ""
            state = data.get("state")
            if state is not None and (is_navigation or command in {"/start", "/menu"}):
                await self._cleanup_drafts(state)
                await state.clear()

            try:
                return await handler(event, data)
            except (ValueError, PermissionError) as error:
                _log.warning("Операция отклонена: %s", error)
                if callback_data is not None:
                    await event.answer(text_preview(f"❌ {error}", 200))
                else:
                    await send_text(event.answer, f"❌ {error}")
            except OSError:
                _log.exception("Ошибка сохранения изменений")
                generic = "❌ Не удалось сохранить изменения. Попробуйте позже."
                if callback_data is not None:
                    await event.answer(generic)
                else:
                    await send_text(event.answer, generic)
            return None
        finally:
            if task is not None:
                self._active_tasks.discard(task)
