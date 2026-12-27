"""Data model for a Komodo Update history entry."""

from __future__ import annotations

from typing import Any


class KomodoUpdateRecord:
    """Wrapper for a Komodo UpdateListItem returned by ListUpdates."""

    id: str
    operation: str
    status: str
    success: bool
    target_type: str | None
    target_id: str | None
    start_ts: int | None
    operator: str | None

    def __init__(self, item: Any) -> None:
        self.id = str(getattr(item, "id", "") or "")
        raw_op = getattr(item, "operation", "")
        self.operation = getattr(raw_op, "name", None) or str(raw_op or "")
        raw_status = getattr(item, "status", "")
        self.status = getattr(raw_status, "name", None) or str(raw_status or "")
        self.success = bool(getattr(item, "success", self.status.lower() == "complete"))
        target = getattr(item, "target", None)
        self.target_type = getattr(target, "type", None)
        self.target_id = getattr(target, "id", None)
        raw_ts = getattr(item, "start_ts", None)
        self.start_ts = int(raw_ts) if isinstance(raw_ts, (int, float)) else None
        self.operator = getattr(item, "operator", None)

    def as_dict(self) -> dict[str, Any]:
        """Return compact dict for sensor attributes."""
        return {
            "id": self.id,
            "operation": self.operation,
            "status": self.status,
            "success": self.success,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "start_ts": self.start_ts,
        }
