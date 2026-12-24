import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytz

__all__ = ["MOSCOW_TZ", "DeliveryProgress", "atomic_write_json"]

MOSCOW_TZ = pytz.timezone("Europe/Moscow")


@dataclass
class DeliveryProgress:
    """Tracks multi-part Discord delivery so retries skip confirmed chunks."""

    next_part: int = 0
    uncertain: bool = False

    def to_dict(self) -> dict[str, Any]:
        if self.next_part == 0 and not self.uncertain:
            return {}
        return {"next_part": self.next_part, "uncertain": self.uncertain}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "DeliveryProgress":
        if not data:
            return cls()
        return cls(
            next_part=int(data.get("next_part", 0)),
            uncertain=bool(data.get("uncertain", False)),
        )

    @property
    def has_started(self) -> bool:
        return self.next_part > 0 or self.uncertain

    def reset(self) -> None:
        self.next_part = 0
        self.uncertain = False


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace target file only after a complete flushed write in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.name + ".",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
