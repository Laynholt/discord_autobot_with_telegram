import asyncio
import calendar
import json
import logging
import random
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from pathlib import Path

from storage import MOSCOW_TZ, DeliveryProgress, atomic_write_json

__all__ = [
    "AutoMarkScheduler",
    "DEFAULT_CHAT_MESSAGE",
    "WORK_DAY_END_HOUR",
    "WORK_DAY_END_MINUTE",
    "WORK_DAY_START_HOUR",
    "WORK_DAY_START_MINUTE",
]

_log = logging.getLogger(__name__)

SECONDS_IN_HOUR = 3600
SECONDS_IN_MINUTE = 60
SCHEDULER_RESTART_DELAY_SECONDS = 300
AUTO_MARK_MAX_ATTEMPTS = 3
AUTO_MARK_RETRY_DELAY_SECONDS = 60

DEFAULT_CHAT_MESSAGE = "+"
WORK_DAY_START_HOUR = 10
WORK_DAY_START_MINUTE = 30
WORK_DAY_END_HOUR = 12
WORK_DAY_END_MINUTE = 0
WORK_DAY_END_SECOND_SHIFT = 3

WEEKDAY_NAMES = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

SendAutoMarkFn = Callable[..., Awaitable[bool]]
FailureNotifyFn = Callable[[str], Awaitable[None]]


class AutoMarkScheduler:
    """Weekday auto-mark domain scheduler and persistent settings store."""

    def __init__(
        self,
        sender: SendAutoMarkFn,
        *,
        settings_file: Path | None = None,
        on_failure: FailureNotifyFn | None = None,
        tz=MOSCOW_TZ,
    ):
        self._sender = sender
        self._settings_file = Path(settings_file) if settings_file is not None else None
        self.on_failure = on_failure
        self.moscow_tz = tz

        self._task: asyncio.Task | None = None
        self._schedule_changed = asyncio.Event()

        self._last_mark_date: date | None = None
        self._auto_attempt_date: date | None = None
        self._auto_attempts: int = 0
        self._auto_failure_date: date | None = None
        self._auto_delivery_progress = DeliveryProgress()
        self._auto_message_text: str | None = None

        self._is_mark_enabled: bool = True
        self._wait_until_target_day: int | None = None
        self._wait_until_target_date: datetime | None = None
        self._chat_channel_message: str = DEFAULT_CHAT_MESSAGE

        self._start_time: time = time(WORK_DAY_START_HOUR, WORK_DAY_START_MINUTE, 0)
        self._end_time: time = time(WORK_DAY_END_HOUR, WORK_DAY_END_MINUTE, 0)
        self._next_target_time: time | None = None
        self._next_target_time_locked: time | None = None

        if self._settings_file is not None and self._settings_file.exists():
            self._load_settings()
            _log.info(
                "Настройки автоотметки восстановлены из %s; время: %s МСК; статус: %s",
                self._settings_file,
                self._next_target_time.strftime("%H:%M:%S"),
                "включена" if self._is_mark_enabled else "отключена",
            )
        else:
            self.regenerate_next_target_time()
            _log.info(
                "Создано расписание автоотметки; время: %s МСК",
                self._next_target_time.strftime("%H:%M:%S"),
            )

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if not self.is_running:
            self._task = asyncio.create_task(self.run(), name="auto_mark_scheduler")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _save_settings(self) -> None:
        if self._settings_file is not None:
            atomic_write_json(
                self._settings_file,
                {
                    "enabled": self._is_mark_enabled,
                    "text": self._chat_channel_message,
                    "wait_day": self._wait_until_target_day,
                    "wait_date": (
                        self._wait_until_target_date.isoformat()
                        if self._wait_until_target_date
                        else None
                    ),
                    "next_time": self._next_target_time.isoformat(),
                    "last_mark_date": (
                        self._last_mark_date.isoformat() if self._last_mark_date else None
                    ),
                    "auto_attempt_date": (
                        self._auto_attempt_date.isoformat() if self._auto_attempt_date else None
                    ),
                    "auto_attempts": self._auto_attempts,
                    "auto_failure_date": (
                        self._auto_failure_date.isoformat() if self._auto_failure_date else None
                    ),
                    "auto_delivery_progress": self._auto_delivery_progress.to_dict(),
                    "auto_message_text": self._auto_message_text,
                },
            )

    def _load_settings(self) -> None:
        data = json.loads(self._settings_file.read_text(encoding="utf-8"))
        next_time = time.fromisoformat(data["next_time"])
        wait_day = data.get("wait_day")
        wait_date = (
            datetime.fromisoformat(data["wait_date"]) if data.get("wait_date") else None
        )
        if (
            type(data["enabled"]) is not bool
            or not isinstance(data["text"], str)
            or not data["text"].strip()
            or not self._start_time <= next_time <= self._end_time
            or (wait_day is not None and (type(wait_day) is not int or not 1 <= wait_day <= 31))
            or ((wait_day is None) != (wait_date is None))
            or (wait_date is not None and wait_date.tzinfo is None)
        ):
            raise ValueError(f"Некорректные настройки автоотметки: {self._settings_file}")

        self._is_mark_enabled = data["enabled"]
        self._chat_channel_message = data["text"]
        self._next_target_time = next_time
        self._wait_until_target_day = wait_day
        self._wait_until_target_date = wait_date
        self._last_mark_date = (
            date.fromisoformat(data["last_mark_date"]) if data.get("last_mark_date") else None
        )
        self._auto_attempt_date = (
            date.fromisoformat(data["auto_attempt_date"])
            if data.get("auto_attempt_date")
            else None
        )
        self._auto_failure_date = (
            date.fromisoformat(data["auto_failure_date"])
            if data.get("auto_failure_date")
            else None
        )
        self._auto_attempts = int(data.get("auto_attempts", 0))
        self._auto_delivery_progress = DeliveryProgress.from_dict(
            data.get("auto_delivery_progress")
        )
        self._auto_message_text = data.get("auto_message_text")
        if self._auto_delivery_progress.has_started and self._auto_message_text is None:
            self._auto_delivery_progress.uncertain = True

    def _update_settings(self, **values) -> None:
        previous = {key: getattr(self, key) for key in values}
        try:
            for key, value in values.items():
                setattr(self, key, value)
            self._save_settings()
        except Exception:
            for key, value in previous.items():
                setattr(self, key, value)
            raise
        self._schedule_changed.set()

    @property
    def wait_until_target_day(self) -> int | None:
        return self._wait_until_target_day

    @wait_until_target_day.setter
    def wait_until_target_day(self, value: int | None) -> None:
        if value is not None and type(value) is not int:
            raise TypeError("День должен быть целым числом или None!")
        if value is not None and not 1 <= value <= 31:
            raise ValueError("День должен быть в диапазоне 1-31")
        target = (
            self._calculate_wait_until_target_date(datetime.now(self.moscow_tz), value)
            if value is not None
            else None
        )
        self._update_settings(_wait_until_target_day=value, _wait_until_target_date=target)

    @property
    def should_send_mark_message(self) -> bool:
        return self._is_mark_enabled

    def enable_sending_in_chat(self) -> None:
        self._update_settings(_is_mark_enabled=True)

    def disable_sending_in_chat(self) -> None:
        self._update_settings(_is_mark_enabled=False)

    @property
    def chat_channel_message(self) -> str:
        return self._chat_channel_message

    @chat_channel_message.setter
    def chat_channel_message(self, message: str) -> None:
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Текст автоотметки не может быть пустым")
        self._update_settings(_chat_channel_message=message)

    @property
    def next_target_time(self) -> str:
        moscow_now = datetime.now(self.moscow_tz)
        if not self._is_mark_enabled:
            return "Отключено"

        current_date = moscow_now.date()
        if self._wait_until_target_date is not None:
            current_date = max(current_date, self._wait_until_target_date.date())

        for days_ahead in range(8):
            check_date = current_date + timedelta(days=days_ahead)
            check_dt = self.moscow_tz.localize(datetime.combine(check_date, moscow_now.time()))
            if self.is_weekday(check_dt):
                if check_date == moscow_now.date():
                    if moscow_now.time() > self._end_time:
                        continue
                    if (
                        self._last_mark_date == check_date
                        or self._auto_failure_date == check_date
                    ):
                        continue
                next_dt = self.moscow_tz.localize(
                    datetime.combine(check_date, self._next_target_time)
                )
                next_dt = max(next_dt, moscow_now)
                return next_dt.strftime("%H:%M:%S - %d.%m.%Y")

        return "Не определено"

    def get_target_time_raw(self) -> time:
        return self._next_target_time

    def regenerate_next_target_time(self) -> None:
        current_dt = datetime.now(self.moscow_tz)
        start_dt, end_dt = self._create_time_range_for_date(current_dt)
        if self._next_target_time is None:
            window_start = current_dt if start_dt <= current_dt <= end_dt else start_dt
        else:
            locked = self._next_target_time_locked or self._next_target_time
            window_start = current_dt.replace(
                hour=locked.hour,
                minute=locked.minute,
                second=locked.second,
                microsecond=0,
            )
        self._update_settings(
            _next_target_time=self._initialize_next_target_time(window_start)
        )

    def set_next_target_time_once(self, next_time: time) -> None:
        if not isinstance(next_time, time):
            raise TypeError("next_time должен быть datetime.time")
        if not (self._start_time <= next_time <= self._end_time):
            raise ValueError(
                "Время должно быть в диапазоне "
                f"{self._start_time.strftime('%H:%M:%S')} - {self._end_time.strftime('%H:%M:%S')} МСК"
            )
        self._update_settings(_next_target_time=next_time)
        _log.info(
            "Следующее время автоотправки вручную установлено на %s",
            next_time.strftime("%H:%M:%S"),
        )

    def _create_time_range_for_date(self, dt: datetime) -> tuple[datetime, datetime]:
        start_dt = dt.replace(
            hour=self._start_time.hour,
            minute=self._start_time.minute,
            second=self._start_time.second,
            microsecond=0,
        )
        end_dt = dt.replace(
            hour=self._end_time.hour,
            minute=self._end_time.minute,
            second=self._end_time.second,
            microsecond=0,
        )
        return start_dt, end_dt

    def _initialize_next_target_time(self, start_dt: datetime) -> time:
        return self.get_random_time_in_range(
            start_time=time(start_dt.hour, start_dt.minute, start_dt.second),
            end_time=self._end_time,
        )

    def get_random_time_in_range(self, start_time: time, end_time: time) -> time:
        start_sec = (
            start_time.hour * SECONDS_IN_HOUR
            + start_time.minute * SECONDS_IN_MINUTE
            + start_time.second
        )
        end_sec = (
            end_time.hour * SECONDS_IN_HOUR
            + end_time.minute * SECONDS_IN_MINUTE
            + end_time.second
        )
        if start_sec >= end_sec:
            random_sec = end_sec
        else:
            random_sec = random.randint(
                min(start_sec + WORK_DAY_END_SECOND_SHIFT, end_sec),
                end_sec,
            )
        hours = random_sec // SECONDS_IN_HOUR
        minutes = (random_sec % SECONDS_IN_HOUR) // SECONDS_IN_MINUTE
        seconds = random_sec % SECONDS_IN_MINUTE
        generated = time(hours, minutes, seconds)
        _log.debug("Сгенерировано случайное время: %s", generated.strftime("%H:%M:%S"))
        return generated

    def _calculate_wait_until_target_date(
        self, moscow_now: datetime, target_day: int
    ) -> datetime:
        year, month = moscow_now.year, moscow_now.month
        while True:
            days_in_month = calendar.monthrange(year, month)[1]
            if target_day <= days_in_month:
                candidate = date(year, month, target_day)
                if candidate >= moscow_now.date():
                    return self.moscow_tz.localize(
                        datetime.combine(candidate, self._start_time)
                    )
            year += month // 12
            month = month % 12 + 1

    @staticmethod
    def is_weekday(dt: datetime) -> bool:
        return dt.weekday() < 5

    async def wait_until_next_date(self, next_datetime: datetime) -> bool:
        """Wait until target datetime; return False if settings changed."""
        current_dt = datetime.now(self.moscow_tz)
        if next_datetime.tzinfo is None:
            next_datetime = self.moscow_tz.localize(next_datetime)
        elif next_datetime.tzinfo != self.moscow_tz:
            next_datetime = next_datetime.astimezone(self.moscow_tz)

        wait_seconds = max(0.0, (next_datetime - current_dt).total_seconds())
        hours = int(wait_seconds // SECONDS_IN_HOUR)
        minutes = int((wait_seconds % SECONDS_IN_HOUR) // SECONDS_IN_MINUTE)
        seconds = int(wait_seconds % SECONDS_IN_MINUTE)
        _log.info("Время ожидания автоотметки: %dч %dм %dс", hours, minutes, seconds)

        try:
            await asyncio.wait_for(self._schedule_changed.wait(), timeout=wait_seconds)
            return False
        except TimeoutError:
            return not self._schedule_changed.is_set()

    async def run(self) -> None:
        _log.info(
            "Планировщик автоотметки запущен (пн-пт, %s-%s МСК)",
            self._start_time.strftime("%H:%M"),
            self._end_time.strftime("%H:%M"),
        )
        while True:
            try:
                self._schedule_changed.clear()
                moscow_now = datetime.now(self.moscow_tz)
                start_dt, end_dt = self._create_time_range_for_date(moscow_now)

                if self._wait_until_target_day is not None:
                    if await self.wait_until_next_date(self._wait_until_target_date):
                        self._update_settings(
                            _wait_until_target_day=None,
                            _wait_until_target_date=None,
                        )
                    continue

                await self._process_daily_schedule(moscow_now, start_dt, end_dt)
            except asyncio.CancelledError:
                _log.info("Планировщик автоотметки остановлен")
                break
            except Exception:
                _log.exception("Критическая ошибка в планировщике автоотметки")
                await asyncio.sleep(SCHEDULER_RESTART_DELAY_SECONDS)

    async def _process_daily_schedule(
        self, moscow_now: datetime, start_dt: datetime, end_dt: datetime
    ) -> None:
        self._next_target_time_locked = self._start_time
        if self.is_weekday(moscow_now):
            if (
                start_dt <= moscow_now <= end_dt
                and self._is_mark_enabled
                and self._last_mark_date != moscow_now.date()
            ):
                if not await self._handle_workday_message_sending(start_dt):
                    return
        else:
            _log.info(
                "Сегодня %s (выходной), автоотметка не отправляется",
                WEEKDAY_NAMES[moscow_now.weekday()],
            )

        await self._wait_until_next_working_day(datetime.now(self.moscow_tz))

    async def _handle_workday_message_sending(self, start_dt: datetime) -> bool:
        while True:
            current_dt = datetime.now(self.moscow_tz)
            target_dt = current_dt.replace(
                hour=self._next_target_time.hour,
                minute=self._next_target_time.minute,
                second=self._next_target_time.second,
                microsecond=0,
            )
            if target_dt <= current_dt:
                break
            self._next_target_time_locked = self._next_target_time
            _log.info(
                "Следующая автоотметка запланирована на %s МСК",
                target_dt.strftime("%d.%m.%Y в %H:%M:%S"),
            )
            if not await self.wait_until_next_date(target_dt):
                return False

        current_dt = datetime.now(self.moscow_tz)
        if current_dt.date() != start_dt.date() or not self._can_send_mark(current_dt):
            _log.info("Автоотметка пропущена: рабочее окно или настройки изменились")
            return True

        await self._send_scheduled_message()
        self._next_target_time = self._initialize_next_target_time(start_dt)
        self._save_settings()
        return True

    async def _send_scheduled_message(self) -> None:
        now = datetime.now(self.moscow_tz)
        if not self._can_send_mark(now):
            return
        day = now.date()
        if self._auto_attempt_date != day:
            self._auto_attempt_date = day
            self._auto_attempts = 0
            self._auto_delivery_progress = DeliveryProgress()
            self._auto_message_text = self._chat_channel_message

        while (
            self._auto_attempts < AUTO_MARK_MAX_ATTEMPTS
            and not self._auto_delivery_progress.uncertain
        ):
            if not self._can_send_mark(datetime.now(self.moscow_tz)):
                return
            self._auto_attempts += 1
            self._save_settings()
            success = await self._sender(
                self._auto_message_text,
                progress=self._auto_delivery_progress,
                on_progress=self._save_settings,
                can_send=lambda: self._can_send_mark(datetime.now(self.moscow_tz)),
                context=f"auto_mark#{self._auto_attempts}",
            )
            if success:
                self._last_mark_date = day
                self._save_settings()
                _log.info("Автоотметка успешно отправлена")
                return
            if self._auto_delivery_progress.uncertain:
                break
            if self._auto_attempts < AUTO_MARK_MAX_ATTEMPTS:
                retry_time = datetime.now(self.moscow_tz) + timedelta(
                    seconds=AUTO_MARK_RETRY_DELAY_SECONDS
                )
                if retry_time.time() > self._end_time:
                    break
                if not await self.wait_until_next_date(retry_time):
                    return

        self._auto_failure_date = day
        self._save_settings()
        _log.error("Автоотметка не доставлена; попытки на сегодня остановлены")
        if self.on_failure:
            try:
                await self.on_failure(
                    "⚠️ Автоотметка не доставлена. Попытки на сегодня остановлены. "
                    "Проверьте канал, права и логи. При потере ответа последняя часть могла доставиться."
                )
            except Exception:
                _log.exception("Не удалось уведомить владельца об автоотметке")

    def _can_send_mark(self, now: datetime) -> bool:
        return (
            self._is_mark_enabled
            and self.is_weekday(now)
            and self._start_time <= now.time() <= self._end_time
            and self._last_mark_date != now.date()
            and self._auto_failure_date != now.date()
            and (self._wait_until_target_date is None or now >= self._wait_until_target_date)
        )

    async def _wait_until_next_working_day(self, moscow_now: datetime) -> None:
        current_date = moscow_now.date()
        for days_ahead in range(8):
            check_date = current_date + timedelta(days=days_ahead)
            check_dt = self.moscow_tz.localize(
                datetime.combine(check_date, self._start_time)
            )
            if self.is_weekday(check_dt):
                if days_ahead == 0 and moscow_now.time() >= self._start_time:
                    continue
                _log.debug(
                    "Следующий рабочий день: %s",
                    check_dt.strftime("%Y-%m-%d %H:%M:%S"),
                )
                await self.wait_until_next_date(check_dt)
                return
