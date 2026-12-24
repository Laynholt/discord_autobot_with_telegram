import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

import discord

from storage import DeliveryProgress

__all__ = ["DiscordBot"]

_log = logging.getLogger(__name__)

DISCORD_MESSAGE_MAX_LENGTH = 2000
MAX_FILES_PER_MESSAGE = 10
SLEEP_DELAY_BETWEEN_MESSAGES = 0.5

DEFAULT_READY_TIMEOUT = 30.0
DEFAULT_FETCH_TIMEOUT = 15.0
DEFAULT_SEND_TIMEOUT = 60.0
DEFAULT_RECONNECT_TIMEOUT = 30.0


class DiscordBot(discord.Client):
    """Thin Discord transport client with chunking, timeouts, and progress tracking."""

    def __init__(
        self,
        chat_channel_id: int,
        private_channel_id: int,
        *args,
        on_ready_callback: Callable[[], None] | None = None,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
        send_timeout: float = DEFAULT_SEND_TIMEOUT,
        reconnect_timeout: float = DEFAULT_RECONNECT_TIMEOUT,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._chat_channel_id = chat_channel_id
        self._private_channel_id = private_channel_id
        self._on_ready_callback = on_ready_callback
        self._ready_timeout = ready_timeout
        self._fetch_timeout = fetch_timeout
        self._send_timeout = send_timeout
        self._reconnect_timeout = reconnect_timeout

    @property
    def is_connected(self) -> bool:
        return self.is_ready() and not self.is_closed()

    async def on_ready(self) -> None:
        _log.info("Discord бот успешно подключен как %s", self.user)
        if self._on_ready_callback is not None:
            self._on_ready_callback()

    async def on_error(self, event, *args, **kwargs) -> None:
        _log.exception("Ошибка в событии Discord: %s", event)

    async def on_disconnect(self) -> None:
        _log.warning("Discord бот отключен от сервера")

    async def on_connect(self) -> None:
        _log.info("Discord бот подключается к серверу...")

    async def _reconnect_if_needed(self) -> None:
        try:
            if self.is_closed():
                _log.info("Попытка переподключения к Discord...")
                await asyncio.wait_for(
                    self.connect(reconnect=True), timeout=self._reconnect_timeout
                )
        except Exception as exc:
            _log.error("Ошибка при переподключении к Discord: %s", exc)

    async def send_chat_message(
        self,
        message_content: str,
        *,
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        can_send: Callable[[], bool] | None = None,
        context: str = "auto_mark",
    ) -> bool:
        return await self.send_message_to_channel(
            self._chat_channel_id,
            message_content,
            progress=progress,
            on_progress=on_progress,
            can_send=can_send,
            context=context,
        )

    async def send_private_message(
        self,
        message_content: str,
        file_paths: list[str] | tuple[str, ...] = (),
        *,
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        context: str = "delayed",
    ) -> bool:
        paths = list(file_paths)
        if paths:
            return await self.send_message_with_files_to_channel(
                self._private_channel_id,
                message_content,
                paths,
                progress=progress,
                on_progress=on_progress,
                context=context,
            )
        return await self.send_message_to_channel(
            self._private_channel_id,
            message_content,
            progress=progress,
            on_progress=on_progress,
            context=context,
        )

    async def send_message_to_channel(
        self,
        channel_id: int,
        message_content: str,
        *,
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        can_send: Callable[[], bool] | None = None,
        context: str = "message",
    ) -> bool:
        parts = [(text, []) for text in self._split_long_text(message_content)]
        return await self._send_parts(
            channel_id, parts, progress, on_progress, can_send, context
        )

    async def send_message_with_files_to_channel(
        self,
        channel_id: int,
        message_content: str,
        file_paths: list[str],
        *,
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        context: str = "message",
    ) -> bool:
        if any(not Path(path).is_file() for path in file_paths):
            _log.error("[%s] Доставка отменена: отсутствует файл вложения", context)
            return False
        text_parts = self._split_long_text(message_content)
        groups = self._split_files(file_paths, MAX_FILES_PER_MESSAGE)
        parts = [(text_parts[0] if text_parts else "", groups[0] if groups else [])]
        parts.extend(("", group) for group in groups[1:])
        parts.extend((text, []) for text in text_parts[1:])
        return await self._send_parts(
            channel_id, parts, progress, on_progress, None, context
        )

    async def _resolve_channel(self, channel_id: int):
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel
        await asyncio.wait_for(self.wait_until_ready(), timeout=self._ready_timeout)
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel
        return await asyncio.wait_for(
            self.fetch_channel(channel_id), timeout=self._fetch_timeout
        )

    async def _send_parts(
        self,
        channel_id: int,
        parts: list[tuple[str, list[str]]],
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        can_send: Callable[[], bool] | None = None,
        context: str = "message",
    ) -> bool:
        managed_delivery = progress is not None
        active_progress = progress if progress is not None else DeliveryProgress()

        for attempt in range(3):
            try:
                if self.is_closed():
                    await self._reconnect_if_needed()
                    await asyncio.sleep(5)
                    continue
                try:
                    channel = await self._resolve_channel(channel_id)
                except TimeoutError as error:
                    _log.warning(
                        "[%s] Таймаут получения канала %s (попытка %d/3): %s",
                        context,
                        channel_id,
                        attempt + 1,
                        error,
                    )
                    if managed_delivery:
                        return False
                    if attempt < 2:
                        await asyncio.sleep(5)
                        continue
                    return False

                while active_progress.next_part < len(parts):
                    index = active_progress.next_part
                    text, paths = parts[index]
                    if index:
                        await asyncio.sleep(SLEEP_DELAY_BETWEEN_MESSAGES)
                    if can_send and not can_send():
                        return False
                    files = []
                    try:
                        for path in paths:
                            files.append(discord.File(path))
                        try:
                            await asyncio.wait_for(
                                channel.send(content=text or None, files=files),
                                timeout=self._send_timeout,
                            )
                        except asyncio.CancelledError:
                            active_progress.uncertain = True
                            if on_progress:
                                try:
                                    on_progress()
                                except OSError:
                                    _log.exception(
                                        "[%s] Не удалось сохранить отменённую отправку",
                                        context,
                                    )
                            raise
                    finally:
                        for file in files:
                            file.close()

                    active_progress.next_part = index + 1
                    active_progress.uncertain = False
                    # Persist each confirmed part before attempting the next one.
                    if on_progress:
                        try:
                            on_progress()
                        except OSError:
                            _log.exception(
                                "[%s] Не удалось сохранить прогресс доставки", context
                            )
                            return False
                return True
            except (
                discord.ConnectionClosed,
                ConnectionResetError,
                OSError,
                TimeoutError,
            ) as error:
                # A lost or timed-out response cannot prove the current part was not delivered.
                active_progress.uncertain = True
                if on_progress:
                    try:
                        on_progress()
                    except OSError:
                        _log.exception(
                            "[%s] Не удалось сохранить неопределённый результат доставки",
                            context,
                        )
                        return False
                _log.warning(
                    "[%s] Сбой доставки части %d (попытка %d/3); ответ мог потеряться: %s",
                    context,
                    active_progress.next_part + 1,
                    attempt + 1,
                    error,
                )
                if managed_delivery:
                    return False
                if attempt < 2:
                    await asyncio.sleep(5)
                else:
                    return self._handle_message_send_error(error, channel_id, context)
            except Exception as error:
                return self._handle_message_send_error(error, channel_id, context)
        return False

    def _handle_message_send_error(
        self, error: Exception, channel_id: int, context: str
    ) -> bool:
        if isinstance(error, discord.Forbidden):
            _log.error(
                "[%s] Отсутствуют права для отправки в канал %s", context, channel_id
            )
        elif isinstance(error, discord.NotFound):
            _log.error("[%s] Канал %s не найден", context, channel_id)
        elif isinstance(error, discord.HTTPException):
            _log.error(
                "[%s] HTTP ошибка при отправке в канал %s: %s",
                context,
                channel_id,
                error,
            )
        elif isinstance(
            error, (discord.ConnectionClosed, ConnectionResetError, OSError, TimeoutError)
        ):
            _log.error(
                "[%s] Ошибка подключения/таймаут при отправке в канал %s: %s",
                context,
                channel_id,
                error,
            )
        else:
            _log.exception(
                "[%s] Неожиданная ошибка при отправке в канал %s: %s",
                context,
                channel_id,
                error,
            )
        return False

    @staticmethod
    def _split_long_text(
        text: str, max_length: int = DISCORD_MESSAGE_MAX_LENGTH
    ) -> list[str]:
        if len(text) <= max_length:
            return [text]

        parts: list[str] = []
        current_part = ""

        def append_part(part: str) -> None:
            cleaned = part.rstrip()
            if cleaned:
                parts.append(cleaned)

        for line in text.split("\n"):
            if len(line) > max_length:
                if current_part:
                    append_part(current_part)
                    current_part = ""
                temp_line = ""
                for word in line.split(" "):
                    candidate = word + " "
                    if len(temp_line + candidate) > max_length and temp_line:
                        append_part(temp_line)
                        temp_line = ""
                    if len(candidate) <= max_length:
                        temp_line += candidate
                        continue
                    remaining = word
                    while len(remaining) > max_length:
                        parts.append(remaining[:max_length])
                        remaining = remaining[max_length:]
                    if remaining:
                        temp_line = remaining + " "
                if temp_line:
                    current_part = temp_line
            else:
                if len(current_part + line + "\n") <= max_length:
                    current_part += line + "\n"
                else:
                    if current_part:
                        append_part(current_part)
                    current_part = line + "\n"

        if current_part:
            append_part(current_part)
        return parts if parts else [text[:max_length]]

    @staticmethod
    def _split_files(
        file_paths: list[str], max_per_message: int = MAX_FILES_PER_MESSAGE
    ) -> list[list[str]]:
        if len(file_paths) <= max_per_message:
            return [file_paths] if file_paths else []
        return [
            file_paths[i : i + max_per_message]
            for i in range(0, len(file_paths), max_per_message)
        ]
