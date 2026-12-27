"""Data model for a standalone Komodo Docker Deployment."""

from __future__ import annotations

from typing import Any


class KomodoDeployment:
    """Wrapper for a Komodo Deployment list item."""

    id: str
    name: str
    server_id: str | None
    server_name: str | None
    image: str
    state: str | None
    update_available: bool
    installed_version: str
    latest_version: str | None
    container_id: str | None
    labels: dict[str, str]
    env: list[str]
    image_digests: list[str]
    update_info: Any | None

    def __init__(self, item: Any) -> None:
        self.id = str(getattr(item, "id", "") or "")
        self.name = str(getattr(item, "name", "") or self.id)
        info = getattr(item, "info", None)
        self.server_id = str(getattr(info, "server_id", "") or "") or None
        self.server_name = getattr(info, "server_name", None)
        self.image = str(getattr(info, "image", "") or "")
        raw_state = getattr(info, "state", None)
        self.state = getattr(raw_state, "name", None) or (str(raw_state) if raw_state else None)
        self.update_available = bool(getattr(info, "update_available", False))
        self.installed_version = "0"
        self.latest_version = None
        self.container_id = getattr(info, "container_id", None)
        self.labels = {}
        self.env = []
        self.image_digests = []
        self.update_info = None
