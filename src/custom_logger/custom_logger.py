import logging

from colorama import Fore, Style, init as colorama_init

__all__ = ["ColorFormatter", "setup_logging"]

LOG_COLORS = {
    logging.DEBUG: Fore.GREEN,
    logging.INFO: Fore.BLUE,
    logging.WARNING: Fore.YELLOW,
    logging.ERROR: Fore.RED,
    logging.CRITICAL: Fore.MAGENTA + Style.BRIGHT,
}


class ColorFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        color = LOG_COLORS.get(record.levelno, "")
        message = super().format(record)
        return f"{color}{message}{Style.RESET_ALL}"


def setup_logging(level: str | int = logging.INFO) -> logging.Logger:
    """Configure colored console logging idempotently."""
    colorama_init(autoreset=True)

    resolved_level = (
        getattr(logging, level.upper(), logging.INFO)
        if isinstance(level, str)
        else level
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(resolved_level)

    if not any(getattr(h, "_bot_console_handler", False) for h in root_logger.handlers):
        formatter = ColorFormatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler._bot_console_handler = True  # type: ignore[attr-defined]
        root_logger.addHandler(console_handler)

    # Keep verbose third-party transport loggers quiet unless explicitly raised.
    for noisy in ("discord.gateway", "discord.http", "aiohttp", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("discord.client").setLevel(logging.INFO)

    return logging.getLogger("bot")
