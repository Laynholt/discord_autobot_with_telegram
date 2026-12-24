import asyncio
import logging
import os
import signal
import sys
from contextlib import contextmanager

from attachments import AttachmentStore
from auto_mark import AutoMarkScheduler
from config import load_config
from custom_logger import setup_logging
from delayed_queue import DelayedQueueService
from discord_bot import DiscordBot
from telegram_bot import TelegramBotController

_log = logging.getLogger("bot.main")


@contextmanager
def termination_handlers(stop: asyncio.Event):
    loop = asyncio.get_running_loop()
    installed = []
    stdin_fd = None

    def request_stop(reason):
        if not stop.is_set():
            _log.info("Получен запрос остановки: %s", reason)
            stop.set()

    def stdin_ready():
        try:
            if not os.read(stdin_fd, 4096):
                loop.remove_reader(stdin_fd)
                request_stop("EOF (Ctrl+D)")
        except OSError:
            loop.remove_reader(stdin_fd)
            request_stop("терминал закрыт")

    try:
        for name in ("SIGINT", "SIGTERM", "SIGTSTP", "SIGQUIT", "SIGHUP", "SIGBREAK"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            previous = signal.getsignal(sig)
            try:
                loop.add_signal_handler(sig, request_stop, name)
                installed.append((sig, previous, True))
            except NotImplementedError:
                signal.signal(
                    sig,
                    lambda number, frame: loop.call_soon_threadsafe(
                        request_stop, signal.Signals(number).name
                    ),
                )
                installed.append((sig, previous, False))
        if os.name == "posix" and sys.stdin.isatty():
            fd = sys.stdin.fileno()
            if os.tcgetpgrp(fd) == os.getpgrp():
                loop.add_reader(fd, stdin_ready)
                stdin_fd = fd
        yield
    finally:
        if stdin_fd is not None:
            loop.remove_reader(stdin_fd)
        for sig, previous, async_handler in installed:
            if async_handler:
                loop.remove_signal_handler(sig)
            signal.signal(sig, previous)


async def main() -> None:
    setup_logging()
    config = load_config()
    setup_logging(config.log_level)

    attachments = AttachmentStore(config.data_dir / "attachments")
    auto_mark: AutoMarkScheduler | None = None

    discord_bot = DiscordBot(
        chat_channel_id=config.discord_chat_channel_id,
        private_channel_id=config.discord_private_channel_id,
        on_ready_callback=lambda: auto_mark.start() if auto_mark is not None else None,
    )
    auto_mark = AutoMarkScheduler(
        sender=discord_bot.send_chat_message,
        settings_file=config.data_dir / "auto_mark.json",
    )
    delayed_queue = DelayedQueueService(
        data_file=config.data_dir / "delayed_messages.json",
        attachment_store=attachments,
        sender=discord_bot,
    )
    delayed_queue.load(prune_orphans=True)

    telegram_bot = TelegramBotController(
        auto_mark=auto_mark,
        delayed_queue=delayed_queue,
        attachments=attachments,
        bot_token=config.telegram_token,
        owner_id=config.owner_telegram_id,
        discord_is_connected=lambda: discord_bot.is_connected,
    )

    # Wire cross-component notifications at the composition root.
    auto_mark.on_failure = telegram_bot.notify_owner
    delayed_queue.on_delivery_result = telegram_bot.notify_delayed_result
    delayed_queue.start()

    tasks = [
        asyncio.create_task(
            discord_bot.start(config.discord_token), name="discord_bot"
        ),
        asyncio.create_task(telegram_bot.start_polling(), name="telegram_bot"),
    ]
    stop = asyncio.Event()
    stop_task = asyncio.create_task(stop.wait(), name="termination")

    with termination_handlers(stop):
        try:
            _log.info("Оба бота запущены. Ctrl+C / Ctrl+Z / Ctrl+D завершают процесс")
            done, _ = await asyncio.wait(
                [*tasks, stop_task], return_when=asyncio.FIRST_COMPLETED
            )
            if not stop.is_set():
                for task in done:
                    task.result()
                raise RuntimeError("Один из клиентов завершился; остановка обоих ботов")
        finally:
            for task in [*tasks, stop_task]:
                if not task.done():
                    task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, stop_task, return_exceptions=True),
                    timeout=10,
                )
            finally:
                auto_mark.on_failure = None
                delayed_queue.on_delivery_result = None
                await asyncio.wait_for(telegram_bot.stop(), timeout=5)
                await asyncio.wait_for(delayed_queue.stop(), timeout=5)
                await asyncio.wait_for(auto_mark.stop(), timeout=5)
                await asyncio.wait_for(discord_bot.close(), timeout=5)
            _log.info("Все боты остановлены")


if __name__ == "__main__":
    asyncio.run(main())
