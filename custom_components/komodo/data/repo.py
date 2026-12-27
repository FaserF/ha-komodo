"""Data model for a Komodo Git Repository resource."""

from __future__ import annotations

from typing import Any


class KomodoRepo:
    """Wrapper for a Komodo Repo list item."""

    id: str
    name: str
    server_id: str | None
    branch: str | None
    repo_link: str | None
    state: str | None
    latest_hash: str | None
    last_pulled_at: str | None

    def __init__(self, item: Any) -> None:
        self.id = str(getattr(item, "id", "") or "")
        self.name = str(getattr(item, "name", "") or self.id)
        info = getattr(item, "info", None)
        self.server_id = str(getattr(info, "server_id", "") or "") or None
        self.branch = getattr(info, "branch", None)
        self.repo_link = getattr(info, "repo_link", None) or getattr(info, "repo", None)
        raw_state = getattr(info, "state", None)
        self.state = getattr(raw_state, "name", None) or (str(raw_state) if raw_state else None)
        self.latest_hash = getattr(info, "latest_hash", None)
        self.last_pulled_at = getattr(info, "last_pulled_at", None)
