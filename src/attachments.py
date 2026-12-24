import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

__all__ = [
    "AttachmentStore",
    "IMAGE_EXTENSIONS",
    "MAX_ATTACHMENTS_PER_MESSAGE",
    "MAX_FILE_SIZE_BYTES",
]

_log = logging.getLogger(__name__)

MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 30
IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp"})


class AttachmentStore:
    """Manages local storage, validation, and cleanup of message attachments."""

    def __init__(self, attachments_dir: Path):
        self.attachments_dir = Path(attachments_dir)

    def ensure_dir(self) -> None:
        self.attachments_dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def is_image(file_name: str) -> bool:
        return Path(file_name).suffix.lower() in IMAGE_EXTENSIONS

    @staticmethod
    def _sanitize_name(file_name: str) -> str:
        safe = "".join(ch for ch in file_name if ch.isalnum() or ch in ".-_")
        return safe[:80] or "file"

    async def download_telegram_file(
        self,
        bot: Any,
        file_id: str,
        file_name: str,
        message_id: int,
    ) -> tuple[str, int, bool]:
        """Validate file size and download from Telegram in a single get_file round-trip."""
        file_info = await bot.get_file(file_id)
        file_size = getattr(file_info, "file_size", None)
        if file_size is None:
            raise ValueError("Невалидный размер файла.")
        if file_size > MAX_FILE_SIZE_BYTES:
            size_mb = file_size / (1024 * 1024)
            raise ValueError(f"Файл слишком большой: {size_mb:.1f} МБ (максимум 10 МБ).")

        self.ensure_dir()
        safe_name = self._sanitize_name(file_name)
        target_path = self.attachments_dir / f"{message_id}_{uuid4().hex}_{safe_name}"

        try:
            await bot.download_file(file_info.file_path, target_path)
        except BaseException:
            target_path.unlink(missing_ok=True)
            raise

        return str(target_path), int(file_size), self.is_image(file_name)

    def delete_paths(self, paths: Iterable[str | Path]) -> None:
        for raw_path in paths:
            path = Path(raw_path)
            try:
                if path.exists():
                    path.unlink()
                    _log.info("Удалён файл вложения: %s", path)
            except OSError as exc:
                _log.error("Ошибка при удалении файла %s: %s", path, exc)

    def prune_orphans(self, referenced_paths: Iterable[str | Path]) -> int:
        """Delete files in attachments_dir not referenced by any saved message."""
        if not self.attachments_dir.exists():
            return 0
        keep = {Path(p).resolve() for p in referenced_paths}
        removed = 0
        for entry in self.attachments_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.resolve() not in keep:
                try:
                    entry.unlink()
                    removed += 1
                except OSError as exc:
                    _log.error("Не удалось удалить осиротевший файл %s: %s", entry, exc)
        if removed:
            _log.info("Очищено осиротевших файлов вложений при старте: %d", removed)
        return removed
