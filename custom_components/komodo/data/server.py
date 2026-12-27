from komodo_api.types import (
    MinimalSystemStats,
    ResourceListItem,
    ServerListItem,
    ServerState,
)


def _infer_architecture(item: ResourceListItem[ServerListItem]) -> str | None:
    """Infer CPU architecture ('arm64'/'amd64') from server info or host metadata."""
    info = getattr(item, "info", None)
    for attr in ("arch", "architecture"):
        raw = getattr(info, attr, None)
        if isinstance(raw, str) and raw.strip():
            low = raw.lower()
            return "arm64" if ("arm" in low or "aarch" in low) else "amd64"
    stats = getattr(info, "stats", None)
    raw_arch = getattr(stats, "architecture", None) or getattr(stats, "arch", None)
    if isinstance(raw_arch, str) and raw_arch.strip():
        low = raw_arch.lower()
        return "arm64" if ("arm" in low or "aarch" in low) else "amd64"
    name_low = (getattr(item, "name", "") or "").lower()
    if any(tok in name_low for tok in ("arm64", "aarch64", "oracle", "rpi", "raspberry")):
        return "arm64"
    return "amd64"


class KomodoServer:
    """Wrapper for a server list item returned from the API."""

    state: ServerState | None
    id: str
    name: str
    alerts: list[str]
    stack_count: int
    service_count: int
    periphery_version: str | None
    cpu_percent: float | None
    memory_used_gb: float | None
    memory_total_gb: float | None
    disk_used_gb: float | None
    disk_total_gb: float | None
    load_average_1m: float | None
    architecture: str | None

    is_unknown: bool

    def __init__(self, item: ResourceListItem[ServerListItem]):
        self.is_unknown = False
        self.state = item.info.state
        self.id = item.id
        self.name = item.name
        self.alerts = []
        self.stack_count = 0
        self.service_count = 0
        self.periphery_version = item.info.version
        self.architecture = _infer_architecture(item)
        self._reset_stats()
        if item.info.stats:
            self.set_stats(item.info.stats)

    def _reset_stats(self) -> None:
        self.cpu_percent = None
        self.memory_used_gb = None
        self.memory_total_gb = None
        self.disk_used_gb = None
        self.disk_total_gb = None
        self.load_average_1m = None

    def add_alert(self, alert) -> None:
        """Add an alert to this server."""
        self.alerts.append(alert.data.type)

    def add_stack(self) -> None:
        """Increment stack count for this server."""
        self.stack_count += 1

    def add_services(self, count: int) -> None:
        """Add services to this server."""
        self.service_count += count

    def set_stats(self, stats: MinimalSystemStats) -> None:
        """Update this server with the stats Komodo core caches per server."""
        self.cpu_percent = stats.cpu_perc
        self.memory_used_gb = stats.mem_used_gb
        self.memory_total_gb = stats.mem_total_gb
        self.disk_used_gb = stats.disk_used_gb
        self.disk_total_gb = stats.disk_total_gb
        if stats.load_average:
            self.load_average_1m = stats.load_average.one

    @property
    def memory_percent(self) -> float | None:
        """Return the memory usage percentage, matching the Komodo UI (used/total)."""
        if not self.memory_total_gb or self.memory_used_gb is None:
            return None
        return self.memory_used_gb / self.memory_total_gb * 100

    @property
    def memory_available_gb(self) -> float | None:
        """Return the memory available for new processes (total - used).

        This is the complement of memory_percent, i.e. it includes
        reclaimable disk cache/buffers, unlike the raw kernel 'free' value.
        """
        if self.memory_total_gb is None or self.memory_used_gb is None:
            return None
        return self.memory_total_gb - self.memory_used_gb

    @property
    def disk_percent(self) -> float | None:
        """Return the disk usage percentage."""
        if not self.disk_total_gb or self.disk_used_gb is None:
            return None
        return self.disk_used_gb / self.disk_total_gb * 100

    @property
    def disk_free_gb(self) -> float | None:
        """Return the free disk space in GB."""
        if self.disk_total_gb is None or self.disk_used_gb is None:
            return None
        return self.disk_total_gb - self.disk_used_gb

    @classmethod
    def unknown(cls, server_id: str, server_name: str | None = None) -> "KomodoServer":
        """Create unknown server."""
        self = cls.__new__(cls)
        self.is_unknown = True
        self.id = server_id
        if server_name:
            self.name = server_name
        elif server_id:
            self.name = f"Unknown Server {server_id}"
        else:
            self.name = "Unassigned Server"
        self.state = None
        self.alerts = []
        self.stack_count = 0
        self.service_count = 0
        self.periphery_version = None
        self.architecture = None
        self._reset_stats()
        return self
