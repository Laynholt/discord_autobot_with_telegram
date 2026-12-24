import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from attachments import AttachmentStore, MAX_ATTACHMENTS_PER_MESSAGE
from storage import MOSCOW_TZ, DeliveryProgress, atomic_write_json

__all__ = [
    "DelayedAttachment",
    "DelayedMessage",
    "DelayedMessageStatus",
    "DelayedQueueService",
    "PrivateDiscordSender",
    "parse_datetime_string",
]

_log = logging.getLogger(__name__)


class DelayedMessageStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    FAILED = "failed"
    MISSED = "missed"
    SENT = "sent"


@dataclass
class DelayedAttachment:
    file_path: str
    original_name: str
    file_size: int
    is_image: bool = False


@dataclass
class DelayedMessage:
    id: int
    text: str
    date_time: datetime
    created_at: datetime
    attachments: list[DelayedAttachment] = field(default_factory=list)
    status: DelayedMessageStatus = DelayedMessageStatus.PENDING
    delivery_progress: DeliveryProgress = field(default_factory=DeliveryProgress)

    @property
    def can_edit_payload(self) -> bool:
        return (
            self.status not in {DelayedMessageStatus.SENDING, DelayedMessageStatus.SENT}
            and not self.delivery_progress.has_started
        )


class PrivateDiscordSender(Protocol):
    async def wait_until_ready(self) -> None: ...

    async def send_private_message(
        self,
        message_content: str,
        file_paths: list[str] | tuple[str, ...] = (),
        *,
        progress: DeliveryProgress | None = None,
        on_progress: Callable[[], None] | None = None,
        context: str = "delayed",
    ) -> bool: ...


DeliveryNotifyFn = Callable[[DelayedMessage, bool], Awaitable[None]]


def parse_datetime_string(datetime_str: str, tz=MOSCOW_TZ) -> datetime:
    """Parse HH:MM[:SS], DD.MM HH:MM[:SS], or DD.MM.YYYY HH:MM[:SS] in MSK."""
    moscow_now = datetime.now(tz)

    if ":" in datetime_str and "." not in datetime_str:
        try:
            fmt = "%H:%M:%S" if datetime_str.count(":") == 2 else "%H:%M"
            time_obj = datetime.strptime(datetime_str, fmt).time()
            target_dt = moscow_now.replace(
                hour=time_obj.hour,
                minute=time_obj.minute,
                second=time_obj.second,
                microsecond=0,
            )
            if target_dt <= moscow_now:
                target_dt += timedelta(days=1)
            return target_dt
        except ValueError as exc:
            raise ValueError(
                "Неверный формат времени. Используйте ЧЧ:ММ или ЧЧ:ММ:СС"
            ) from exc

    if datetime_str.count(".") == 1:
        try:
            fmt = (
                "%d.%m %H:%M:%S.%Y"
                if datetime_str.count(":") == 2
                else "%d.%m %H:%M.%Y"
            )
            dt = datetime.strptime(f"{datetime_str}.{moscow_now.year}", fmt)
            target_dt = moscow_now.replace(
                year=dt.year,
                month=dt.month,
                day=dt.day,
                hour=dt.hour,
                minute=dt.minute,
                second=dt.second,
                microsecond=0,
            )
            if target_dt <= moscow_now:
                target_dt = target_dt.replace(year=moscow_now.year + 1)
            return target_dt
        except ValueError as exc:
            raise ValueError(
                "Неверный формат даты. Используйте ДД.ММ ЧЧ:ММ или ДД.ММ ЧЧ:ММ:СС"
            ) from exc

    if datetime_str.count(".") == 2:
        try:
            fmt = (
                "%d.%m.%Y %H:%M:%S"
                if datetime_str.count(":") == 2
                else "%d.%m.%Y %H:%M"
            )
            dt = datetime.strptime(datetime_str, fmt)
            target_dt = moscow_now.replace(
                year=dt.year,
                month=dt.month,
                day=dt.day,
                hour=dt.hour,
                minute=dt.minute,
                second=dt.second,
                microsecond=0,
            )
        except ValueError as exc:
            raise ValueError(
                "Неверный формат полной даты. Используйте ДД.ММ.ГГГГ ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ:СС"
            ) from exc
        if target_dt <= moscow_now:
            raise ValueError("Время отправки должно быть в будущем")
        return target_dt

    raise ValueError("Неизвестный формат даты/времени")


class DelayedQueueService:
    """Persistent delayed-message queue with a single deterministic delivery worker."""

    def __init__(
        self,
        data_file: Path,
        attachment_store: AttachmentStore,
        sender: PrivateDiscordSender,
        *,
        on_delivery_result: DeliveryNotifyFn | None = None,
        tz=MOSCOW_TZ,
    ):
        self.data_file = Path(data_file)
        self.attachments = attachment_store
        self._sender = sender
        self.on_delivery_result = on_delivery_result
        self.moscow_tz = tz

        self.messages: dict[int, DelayedMessage] = {}
        self.next_message_id: int = 1
        self._changed = asyncio.Event()
        self._worker_task: asyncio.Task | None = None

    @property
    def is_running(self) -> bool:
        return self._worker_task is not None and not self._worker_task.done()

    def start(self) -> None:
        if not self.is_running:
            self._worker_task = asyncio.create_task(
                self._run_worker(), name="delayed_queue_worker"
            )

    async def stop(self) -> None:
        if self._worker_task is not None:
            self._worker_task.cancel()
            await asyncio.gather(self._worker_task, return_exceptions=True)
            self._worker_task = None
        try:
            self.save()
        except OSError:
            _log.exception("Не удалось сохранить очередь при остановке")

    def save(self) -> None:
        try:
            data = {
                "next_message_id": self.next_message_id,
                "messages": {
                    str(msg_id): {
                        "id": msg.id,
                        "text": msg.text,
                        "date_time": msg.date_time.isoformat(),
                        "created_at": msg.created_at.isoformat(),
                        "status": str(msg.status),
                        "delivery_progress": msg.delivery_progress.to_dict(),
                        "attachments": [
                            {
                                "file_path": att.file_path,
                                "original_name": att.original_name,
                                "file_size": att.file_size,
                                "is_image": att.is_image,
                            }
                            for att in msg.attachments
                        ],
                    }
                    for msg_id, msg in self.messages.items()
                },
            }
            atomic_write_json(self.data_file, data)
            _log.info(
                "Сохранено %d отложенных сообщений в %s",
                len(self.messages),
                self.data_file,
            )
        except Exception as exc:
            _log.error("Ошибка при сохранении отложенных сообщений: %s", exc)
            raise

    @contextmanager
    def persist_changes(self):
        """Roll back synchronous queue mutations if disk persistence fails."""
        previous = dict(self.messages)
        snapshots = {
            key: {
                **vars(msg),
                "attachments": list(msg.attachments),
                "delivery_progress": DeliveryProgress(
                    next_part=msg.delivery_progress.next_part,
                    uncertain=msg.delivery_progress.uncertain,
                ),
            }
            for key, msg in previous.items()
        }
        previous_id = self.next_message_id
        try:
            yield
            self.save()
        except Exception:
            for key, msg in previous.items():
                vars(msg).update(snapshots[key])
            self.messages.clear()
            self.messages.update(previous)
            self.next_message_id = previous_id
            raise

    def load(self, *, prune_orphans: bool = True) -> None:
        if not self.data_file.exists():
            _log.info("Файл отложенных сообщений не найден, начинаем с пустой очереди")
            if prune_orphans:
                self.attachments.prune_orphans(())
            return

        try:
            with self.data_file.open("r", encoding="utf-8") as stream:
                data = json.load(stream)

            self.next_message_id = int(data.get("next_message_id", 1))
            messages_data = data.get("messages", {})
            current_time = datetime.now(self.moscow_tz)
            loaded: dict[int, DelayedMessage] = {}

            for msg_id_str, msg_data in messages_data.items():
                msg_id = int(msg_id_str)
                date_time = datetime.fromisoformat(msg_data["date_time"])
                created_at = datetime.fromisoformat(msg_data["created_at"])
                status = DelayedMessageStatus(msg_data.get("status", "pending"))
                progress = DeliveryProgress.from_dict(msg_data.get("delivery_progress"))

                if status == DelayedMessageStatus.SENDING:
                    status = DelayedMessageStatus.FAILED
                    progress.uncertain = True
                if date_time <= current_time and status == DelayedMessageStatus.PENDING:
                    status = DelayedMessageStatus.MISSED

                attachments = [
                    DelayedAttachment(
                        file_path=att["file_path"],
                        original_name=att["original_name"],
                        file_size=int(att["file_size"]),
                        is_image=bool(att.get("is_image", False)),
                    )
                    for att in msg_data.get("attachments", [])
                ]

                loaded[msg_id] = DelayedMessage(
                    id=msg_id,
                    text=msg_data["text"],
                    date_time=date_time,
                    created_at=created_at,
                    attachments=attachments,
                    status=status,
                    delivery_progress=progress,
                )

            self.messages.clear()
            self.messages.update(loaded)
            _log.info("Загружено %d отложенных сообщений", len(self.messages))
        except Exception as exc:
            _log.error("Ошибка при загрузке отложенных сообщений: %s", exc)
            raise ValueError(
                f"Не удалось восстановить очередь из {self.data_file}; файл сохранён"
            ) from exc

        if prune_orphans:
            referenced = [
                att.file_path
                for msg in self.messages.values()
                for att in msg.attachments
            ]
            self.attachments.prune_orphans(referenced)

    def get(self, message_id: int) -> DelayedMessage | None:
        return self.messages.get(message_id)

    def list_sorted(self) -> list[DelayedMessage]:
        return sorted(
            self.messages.values(),
            key=lambda m: (m.date_time, m.created_at, m.id),
        )

    def counts(self) -> tuple[int, int]:
        total = len(self.messages)
        attention = sum(
            m.status in {DelayedMessageStatus.FAILED, DelayedMessageStatus.MISSED}
            for m in self.messages.values()
        )
        return total, attention

    def reserve_draft_id(self) -> int:
        return self.next_message_id

    def create_message(
        self,
        text: str,
        date_time: datetime,
        attachments: list[DelayedAttachment] | None = None,
    ) -> DelayedMessage:
        if date_time <= datetime.now(self.moscow_tz):
            raise ValueError(
                "Время отправки уже прошло. Введите новую дату; загруженные файлы сохранены."
            )
        attachments_list = list(attachments or [])
        if len(attachments_list) > MAX_ATTACHMENTS_PER_MESSAGE:
            raise ValueError(
                f"Слишком много вложений (максимум {MAX_ATTACHMENTS_PER_MESSAGE})."
            )

        with self.persist_changes():
            message_id = self.next_message_id
            job = DelayedMessage(
                id=message_id,
                text=text,
                date_time=date_time,
                created_at=datetime.now(self.moscow_tz),
                attachments=attachments_list,
            )
            self.messages[message_id] = job
            self.next_message_id += 1

        self._changed.set()
        _log.info(
            "Создано отложенное сообщение #%d на %s (%d вложений)",
            job.id,
            job.date_time,
            len(job.attachments),
        )
        return job

    def update_text(self, message_id: int, new_text: str) -> DelayedMessage:
        job = self.messages.get(message_id)
        if job is None:
            raise KeyError(message_id)
        if not job.can_edit_payload:
            raise PermissionError(
                "Сообщение частично отправлено. Создайте новое для изменения текста."
            )
        with self.persist_changes():
            job.text = new_text
        _log.info("Текст отложенного сообщения #%d обновлён", message_id)
        return job

    def update_datetime(self, message_id: int, new_datetime: datetime) -> DelayedMessage:
        job = self.messages.get(message_id)
        if job is None:
            raise KeyError(message_id)
        if job.status == DelayedMessageStatus.SENDING:
            raise PermissionError("Отправка уже началась. Дождитесь её результата.")
        with self.persist_changes():
            job.date_time = new_datetime
            job.status = DelayedMessageStatus.PENDING
        self._changed.set()
        _log.info(
            "Время отложенного сообщения #%d изменено на %s", message_id, new_datetime
        )
        return job

    def retry_message(self, message_id: int) -> DelayedMessage:
        job = self.messages.get(message_id)
        if job is None or job.status not in {
            DelayedMessageStatus.FAILED,
            DelayedMessageStatus.MISSED,
        }:
            raise PermissionError("Сообщение уже отправляется или отсутствует")
        with self.persist_changes():
            job.status = DelayedMessageStatus.PENDING
            job.date_time = datetime.now(self.moscow_tz)
        self._changed.set()
        _log.info("Повторная отправка отложенного сообщения #%d поставлена в очередь", message_id)
        return job

    def add_attachments(
        self, message_id: int, new_attachments: list[DelayedAttachment]
    ) -> DelayedMessage:
        job = self.messages.get(message_id)
        if job is None:
            raise KeyError(message_id)
        if not job.can_edit_payload:
            raise PermissionError(
                "Нельзя менять файлы частично отправленного сообщения"
            )
        if len(job.attachments) + len(new_attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
            raise ValueError(
                f"Превышен лимит вложений ({MAX_ATTACHMENTS_PER_MESSAGE} на сообщение)."
            )
        with self.persist_changes():
            job.attachments.extend(new_attachments)
        _log.info(
            "Добавлено %d вложений к сообщению #%d", len(new_attachments), message_id
        )
        return job

    def delete_attachment(
        self, message_id: int, attachment_index: int
    ) -> DelayedAttachment:
        job = self.messages.get(message_id)
        if job is None:
            raise KeyError(message_id)
        if not job.can_edit_payload:
            raise PermissionError(
                "Нельзя менять файлы частично отправленного сообщения"
            )
        if not 0 <= attachment_index < len(job.attachments):
            raise IndexError(attachment_index)
        with self.persist_changes():
            removed = job.attachments.pop(attachment_index)
        self.attachments.delete_paths((removed.file_path,))
        _log.info(
            "Удалено вложение '%s' из сообщения #%d", removed.original_name, message_id
        )
        return removed

    def delete_message(self, message_id: int) -> DelayedMessage:
        job = self.messages.get(message_id)
        if job is None:
            raise KeyError(message_id)
        if job.status == DelayedMessageStatus.SENDING:
            raise PermissionError("Отправка уже началась. Дождитесь её результата.")
        with self.persist_changes():
            del self.messages[message_id]
        self._changed.set()
        self.attachments.delete_paths(att.file_path for att in job.attachments)
        _log.info("Отложенное сообщение #%d удалено", message_id)
        return job

    def _next_pending_job(self) -> DelayedMessage | None:
        pending = [
            msg
            for msg in self.messages.values()
            if msg.status == DelayedMessageStatus.PENDING
        ]
        if not pending:
            return None
        return min(pending, key=lambda m: (m.date_time, m.created_at, m.id))

    async def _run_worker(self) -> None:
        _log.info("Обработчик очереди отложенных сообщений запущен")
        while True:
            try:
                self._changed.clear()
                job = self._next_pending_job()
                if job is None:
                    await self._changed.wait()
                    continue

                wait_seconds = (job.date_time - datetime.now(self.moscow_tz)).total_seconds()
                if wait_seconds > 0:
                    _log.info(
                        "Ожидание отправки сообщения #%d (%d с)",
                        job.id,
                        int(wait_seconds),
                    )
                    try:
                        await asyncio.wait_for(
                            self._changed.wait(), timeout=wait_seconds
                        )
                        continue
                    except TimeoutError:
                        pass

                await self._sender.wait_until_ready()
                # Re-verify after awaiting readiness: job may have been deleted or rescheduled.
                current = self._next_pending_job()
                if current is None:
                    continue
                if current.date_time > datetime.now(self.moscow_tz):
                    continue

                await self.deliver_job(current)
            except asyncio.CancelledError:
                _log.info("Обработчик очереди отложенных сообщений остановлен")
                raise
            except Exception:
                _log.exception("Неожиданная ошибка в обработчике очереди")
                await asyncio.sleep(5)

    async def deliver_job(self, job: DelayedMessage) -> bool:
        """Deliver a single due delayed message safely with persistent progress."""
        if job.id not in self.messages or job.status != DelayedMessageStatus.PENDING:
            return False

        try:
            with self.persist_changes():
                job.status = DelayedMessageStatus.SENDING

            file_paths = [att.file_path for att in job.attachments]
            success = await self._sender.send_private_message(
                job.text,
                file_paths,
                progress=job.delivery_progress,
                on_progress=self.save,
                context=f"delayed#{job.id}",
            )

            if success:
                _log.info("Отложенное сообщение #%d успешно отправлено", job.id)
            else:
                _log.error("Не удалось отправить отложенное сообщение #%d", job.id)

            if self.on_delivery_result is not None:
                try:
                    await self.on_delivery_result(job, success)
                except Exception:
                    _log.exception(
                        "Не удалось отправить уведомление о доставке #%d", job.id
                    )

            try:
                with self.persist_changes():
                    if success:
                        del self.messages[job.id]
                    else:
                        job.status = DelayedMessageStatus.FAILED
            except OSError:
                # Keep a delivered job inert in memory until a later save succeeds.
                job.status = (
                    DelayedMessageStatus.SENT
                    if success
                    else DelayedMessageStatus.FAILED
                )
                raise

            if success:
                self.attachments.delete_paths(att.file_path for att in job.attachments)
            return success
        except asyncio.CancelledError:
            _log.info("Доставка отложенного сообщения #%d прервана", job.id)
            if job.status == DelayedMessageStatus.SENDING:
                job.status = DelayedMessageStatus.FAILED
                try:
                    self.save()
                except OSError:
                    _log.exception("Не удалось сохранить отменённую доставку")
            raise
        except Exception:
            _log.exception("Ошибка при доставке отложенного сообщения #%d", job.id)
            if (
                job.id in self.messages
                and job.status != DelayedMessageStatus.SENT
            ):
                job.status = DelayedMessageStatus.FAILED
            return False
