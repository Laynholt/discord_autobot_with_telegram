from aiogram.filters.callback_data import CallbackData

__all__ = [
    "AttachCb",
    "AutoMarkCb",
    "DelayedActionCb",
    "DelayedListCb",
    "MenuCb",
]


class MenuCb(CallbackData, prefix="menu"):
    section: str


class AutoMarkCb(CallbackData, prefix="am"):
    action: str


class DelayedListCb(CallbackData, prefix="dl"):
    page: int = 0


class DelayedActionCb(CallbackData, prefix="da"):
    action: str
    msg_id: int = 0


class AttachCb(CallbackData, prefix="at"):
    action: str
    msg_id: int
    index: int = 0
    page: int = 0
