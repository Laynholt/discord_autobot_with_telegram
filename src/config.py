import logging
import os
from dataclasses import dataclass
from pathlib import Path

__all__ = ["AppConfig", "load_config"]

_log = logging.getLogger(__name__)

REQUIRED_KEYS = (
    "DISCORD_TOKEN",
    "DISCORD_CHAT_CHANNEL_ID",
    "DISCORD_PRIVATE_CHANNEL_ID",
    "TELEGRAM_TOKEN",
    "YOUR_TELEGRAM_ID",
)
INT_KEYS = (
    "DISCORD_CHAT_CHANNEL_ID",
    "DISCORD_PRIVATE_CHANNEL_ID",
    "YOUR_TELEGRAM_ID",
)
DEFAULT_DATA_DIR = Path("bot_data")
DEFAULT_LOG_LEVEL = "INFO"


@dataclass(frozen=True)
class AppConfig:
    discord_token: str
    discord_chat_channel_id: int
    discord_private_channel_id: int
    telegram_token: str
    owner_telegram_id: int
    data_dir: Path = DEFAULT_DATA_DIR
    log_level: str = DEFAULT_LOG_LEVEL


def _parse_env_file(env_file: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        with env_file.open("r", encoding="utf-8") as stream:
            for line_num, raw_line in enumerate(stream, 1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    _log.warning("Строка %d в %s игнорирована (отсутствует '=')", line_num, env_file)
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip("\"'")
                if key and value:
                    values[key] = value
                else:
                    _log.warning(
                        "Строка %d в %s игнорирована (пустой ключ или значение%s)",
                        line_num,
                        env_file,
                        f" для {key}" if key else "",
                    )
    except OSError as exc:
        _log.error("Ошибка при чтении %s: %s", env_file, exc)
        raise IOError(f"Не удалось прочитать файл {env_file}: {exc}") from exc
    return values


def load_config(env_file: Path | str = ".env", environ: dict[str, str] | None = None) -> AppConfig:
    """Load configuration from process environment with .env fallback."""
    env_path = Path(env_file)
    source_env = os.environ if environ is None else environ
    merged: dict[str, str] = {}

    if env_path.exists():
        merged.update(_parse_env_file(env_path))

    # Process environment takes precedence over .env file values.
    for key in (*REQUIRED_KEYS, "DATA_DIR", "LOG_LEVEL"):
        val = source_env.get(key)
        if val is not None and val.strip():
            merged[key] = val.strip()

    missing = [key for key in REQUIRED_KEYS if not merged.get(key)]
    if missing:
        if not env_path.exists():
            _log.error(
                "Файл %s не найден и переменные окружения не заданы: %s",
                env_path,
                ", ".join(missing),
            )
            raise FileNotFoundError(
                f"Файл {env_path} не найден и отсутствуют переменные окружения: {', '.join(missing)}"
            )
        _log.error("Отсутствуют обязательные параметры конфигурации: %s", ", ".join(missing))
        raise ValueError(f"Отсутствуют обязательные параметры конфигурации: {', '.join(missing)}")

    parsed_ints: dict[str, int] = {}
    for key in INT_KEYS:
        try:
            parsed_ints[key] = int(merged[key])
        except ValueError as exc:
            raise ValueError(f"{key} должен быть числом, получено: {merged[key]}") from exc

    data_dir = Path(merged.get("DATA_DIR") or DEFAULT_DATA_DIR)
    log_level = (merged.get("LOG_LEVEL") or DEFAULT_LOG_LEVEL).upper()
    _log.info("Конфигурация успешно загружена (data_dir=%s)", data_dir)

    return AppConfig(
        discord_token=merged["DISCORD_TOKEN"],
        discord_chat_channel_id=parsed_ints["DISCORD_CHAT_CHANNEL_ID"],
        discord_private_channel_id=parsed_ints["DISCORD_PRIVATE_CHANNEL_ID"],
        telegram_token=merged["TELEGRAM_TOKEN"],
        owner_telegram_id=parsed_ints["YOUR_TELEGRAM_ID"],
        data_dir=data_dir,
        log_level=log_level,
    )
