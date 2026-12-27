"""Fleet and per-server update summary and history sensors for Komodo."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo

from ..const import DOMAIN
from ..coordinator import KomodoCoordinator
from ..utils import create_komodo_main_device_info
from .common import KomodoSensor


class KomodoRecentUpdatesSensor(KomodoSensor):
    """Sensor exposing the most recent Komodo update operation and history attributes."""

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data
        records = getattr(data, "recent_updates", None) or []
        return {
            "failed_count": getattr(data, "failed_updates_count", 0),
            "recent_updates": [r.as_dict() for r in records[:10]],
        }


def create_update_summary_sensors(
    coordinator: KomodoCoordinator,
    entry_id: str,
) -> list[KomodoSensor]:
    """Create fleet-wide and per-server pending update summary sensors."""
    main_dev = create_komodo_main_device_info(entry_id, coordinator)
    sensors: list[KomodoSensor] = [
        KomodoSensor(
            coordinator=coordinator,
            item_id=f"{entry_id}_global",
            extractor=lambda data: getattr(data, "pending_updates_count", 0),
            key="pending_updates_count",
            device_info=main_dev,
        ),
        KomodoSensor(
            coordinator=coordinator,
            item_id=f"{entry_id}_global",
            extractor=lambda data: getattr(data, "failed_updates_count", 0),
            key="failed_updates_count",
            device_info=main_dev,
        ),
        KomodoRecentUpdatesSensor(
            coordinator=coordinator,
            item_id=f"{entry_id}_global",
            extractor=lambda data: (
                f"{data.recent_updates[0].operation}:{data.recent_updates[0].status}"
                if getattr(data, "recent_updates", None)
                else "none"
            ),
            key="recent_update_status",
            device_info=main_dev,
        ),
    ]

    for server in coordinator.data.servers.values():
        if not server.id or server.is_unknown:
            continue
        srv_dev = DeviceInfo(identifiers={(DOMAIN, server.id)}, name=server.name)
        sensors.append(
            KomodoSensor(
                coordinator=coordinator,
                item_id=f"{entry_id}_{server.id}",
                extractor=lambda data, sid=server.id: (
                    data.server_pending_updates_count(sid)
                    if hasattr(data, "server_pending_updates_count")
                    else 0
                ),
                key="pending_updates_count",
                device_info=srv_dev,
            )
        )
    return sensors
