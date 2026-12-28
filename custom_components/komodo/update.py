"""Update entities for Komodo."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from komodo_api.types import DeployStack, PullStack, Update

from .base import KomodoBase
from .const import DOMAIN
from .coordinator import KomodoCoordinator
from .data.service import KomodoService
from .self_update_base import async_setup_self_update
from .update_base import FaserFUpdateEntityMixin
from .update_base import version_is_newer as base_version_is_newer
from .utils import (
    create_stack_device_info,
    derive_changelog_url,
    is_generic_version,
    versions_match,
    wait_for_completion,
)

_LOGGER = logging.getLogger(__name__)
# Serialize pull+deploy operations per Komodo stack to prevent "Resource is busy" errors.
_STACK_LOCKS: dict[str, asyncio.Lock] = {}


class KomodoUpdateEntity(
    FaserFUpdateEntityMixin, CoordinatorEntity[KomodoCoordinator], UpdateEntity
):
    """Update entity for a service in a stack."""

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.RELEASE_NOTES
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.BACKUP
    )
    _attr_title: str | None = None
    _attr_installed_version: str | None = None
    _attr_latest_version: str | None = None

    def __init__(
        self,
        coordinator: KomodoCoordinator,
        item_id: str,
        stack_id: str,
        stack_name: str,
        service_name: str,
        device_info: DeviceInfo,
    ) -> None:
        """Initialize the update entity."""
        super().__init__(coordinator)
        self._stack_id = stack_id
        self._stack_name = stack_name
        self._service_name = service_name

        self._attr_unique_id = f"{item_id}_update"
        self._attr_device_info = device_info
        self._attr_name = service_name

        self._update_attrs()

    def _find_service(self) -> KomodoService | None:
        """Find the service in the coordinator data."""
        stack = self.coordinator.data.stacks.get(self._stack_id)
        if not stack:
            return None
        return stack.services.get(self._service_name)

    @property
    def available(self) -> bool:
        """Return True while coordinator is healthy and the service still exists."""
        return super().available and self._find_service() is not None

    @property
    def has_update(self) -> bool:
        """Return True if an update is available according to Komodo."""
        service = self._find_service()
        if not service:
            return False
        return bool(service.update_available)

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Return True if latest_version is newer than installed_version."""
        if not self.has_update:
            return False
        if versions_match(installed_version, latest_version):
            return True
        return base_version_is_newer(
            latest_version, installed_version, has_update_hint=self.has_update
        )

    def _update_attrs(self) -> None:
        """Update entity attributes from coordinator data."""
        service = self._find_service()
        stack = self.coordinator.data.stacks.get(self._stack_id) if self.coordinator.data else None
        raw_repo = getattr(stack, "repo_link", None) if stack else None
        stack_repo_link = raw_repo if isinstance(raw_repo, str) else None
        if service and service.update_info:
            current = service.update_info.current_version
            if not current or current == "0":
                current = service.installed_version
            latest = service.update_info.new_version
            if not latest or latest == "0":
                latest = (
                    f"{current} (update available)"
                    if current and not is_generic_version(current)
                    else "update available"
                )
            self._attr_installed_version = current
            self._attr_latest_version = latest
            self._attr_title = f"{self._service_name}"
            self._attr_release_summary = service.update_info.release_summary
            url_ver = (
                None
                if (
                    not latest
                    or is_generic_version(latest)
                    or latest.startswith("sha256:")
                    or "update available" in latest.lower()
                )
                else latest.split(" (", 1)[0]
            )
            self._attr_release_url = service.update_info.release_url or derive_changelog_url(
                image=service.effective_image or service.image,
                labels=service.labels,
                stack_repo_link=stack_repo_link,
                version=url_ver,
            )
        elif service:
            installed = service.installed_version
            self._attr_installed_version = installed
            self._attr_latest_version = installed
            self._attr_title = None
            self._attr_release_summary = None
            url_ver = (
                None
                if (
                    is_generic_version(installed)
                    or (service.container_id and installed == service.container_id[:8])
                    or (service.image.startswith("sha256:") and installed == service.image[7:15])
                )
                else installed
            )
            self._attr_release_url = derive_changelog_url(
                image=service.effective_image or service.image,
                labels=service.labels,
                stack_repo_link=stack_repo_link,
                version=url_ver,
            )
        else:
            self._attr_installed_version = None
            self._attr_latest_version = None
            self._attr_title = None
            self._attr_release_summary = None
            self._attr_release_url = None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose useful container & update metadata."""
        service = self._find_service()
        if not service:
            return {}
        info = service.update_info
        stack = self.coordinator.data.stacks.get(self._stack_id) if self.coordinator.data else None
        srv = (
            self.coordinator.data.servers.get(stack.server_id)
            if (self.coordinator.data and stack and stack.server_id)
            else None
        )
        return {
            "stack_name": self._stack_name,
            "service_name": self._service_name,
            "image": service.effective_image or service.image,
            "installed_revision": service.installed_revision,
            "latest_revision": info.latest_revision if info else None,
            "installed_digest": service.installed_digest,
            "latest_digest": info.latest_digest if info else None,
            "architecture": srv.architecture if srv else None,
            "created_at": info.latest_created_at if info else None,
            "source_url": (info.source_url if info and info.source_url else service.source_url),
            "changelog_source": info.changelog_source if info else None,
            "update_source": info.update_source if info else service.update_source,
        }

    def release_notes(self) -> str | None:
        """Return full release notes markdown for the pending update."""
        service = self._find_service()
        if not service:
            return None
        if service.update_info and service.update_info.release_notes:
            return service.update_info.release_notes

        # Dynamic fallback note with changelog / release link
        rel_url = self.release_url
        if rel_url:
            latest_display = self.latest_version
            if not latest_display or is_generic_version(latest_display):
                latest_display = "New image digest available"
            lines = [
                f"### Update available for {self._service_name}",
                f"- **Current version**: {self.installed_version}",
                f"- **Latest version**: {latest_display}",
                "",
                f"[View Changelog / Release Notes]({rel_url})",
            ]
            return "\n".join(lines)

        return None

    async def async_release_notes(self) -> str | None:
        """Return full release notes, triggering an on-demand probe if missing."""
        service = self._find_service()
        if (
            service
            and service.update_available
            and (not service.update_info or not service.update_info.release_notes)
            and hasattr(self.coordinator, "async_probe_service_now")
        ):
            await self.coordinator.async_probe_service_now(self._stack_id, self._service_name)
            self._update_attrs()
        return self.release_notes()

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Install an update with progress reporting and cache invalidation."""
        _LOGGER.info("Starting update for %s/%s", self._stack_name, self._service_name)
        service = self._find_service()
        effective_img = service.effective_image if service else None
        self._attr_in_progress = True
        self._attr_update_percentage = 15
        self.async_write_ha_state()

        try:
            stack_lock = _STACK_LOCKS.setdefault(self._stack_id, asyncio.Lock())
            async with stack_lock:
                # Pull latest image first so stacks without auto_pull still update.
                pull_update: Update = await asyncio.wait_for(
                    self.coordinator.my_api.execute.pullStack(
                        PullStack(stack=self._stack_id, services=[self._service_name])
                    ),
                    timeout=30.0,
                )
                await wait_for_completion(
                    self.coordinator.my_api,
                    pull_update,
                    f"Pull of {self._stack_name}/{self._service_name}",
                )

                self._attr_update_percentage = 55
                self.async_write_ha_state()

                # Deploy the updated service.
                update: Update = await asyncio.wait_for(
                    self.coordinator.my_api.execute.deployStack(
                        DeployStack(stack=self._stack_id, services=[self._service_name])
                    ),
                    timeout=30.0,
                )
                await wait_for_completion(
                    self.coordinator.my_api,
                    update,
                    f"Update of {self._stack_name}/{self._service_name}",
                )
            self._attr_update_percentage = 90
            self.async_write_ha_state()
            _LOGGER.info("Update complete for %s/%s", self._stack_name, self._service_name)
        except Exception as err:
            _LOGGER.error("Update failed for %s/%s: %s", self._stack_name, self._service_name, err)
            raise
        finally:
            if hasattr(self.coordinator, "invalidate_service_cache"):
                self.coordinator.invalidate_service_cache(
                    self._stack_id, self._service_name, image=effective_img
                )
            self._attr_in_progress = False
            self._attr_update_percentage = None
            await self.coordinator.async_refresh()
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        self._update_attrs()
        self.async_write_ha_state()


def create_update_entities_for_services(
    coordinator: KomodoCoordinator,
    entry_id: str,
) -> list[KomodoUpdateEntity]:
    """Create update entities for each service in each stack."""
    entities: list[KomodoUpdateEntity] = []

    for stack in coordinator.data.stacks.values():
        device_info = create_stack_device_info(
            stack, coordinator.server_device_ids, base_url=coordinator.host_url
        )

        for service in stack.services.values():
            entity = KomodoUpdateEntity(
                coordinator=coordinator,
                item_id=f"{entry_id}_{stack.id}_{service.name}",
                stack_id=stack.id,
                stack_name=stack.name,
                service_name=service.name,
                device_info=device_info,
            )
            entities.append(entity)

    return entities


class KomodoDeploymentUpdateEntity(
    FaserFUpdateEntityMixin, CoordinatorEntity[KomodoCoordinator], UpdateEntity
):
    """Update entity for a standalone Komodo Docker deployment."""

    _attr_supported_features = (
        UpdateEntityFeature.INSTALL
        | UpdateEntityFeature.RELEASE_NOTES
        | UpdateEntityFeature.PROGRESS
        | UpdateEntityFeature.BACKUP
    )

    def __init__(
        self,
        coordinator: KomodoCoordinator,
        item_id: str,
        deployment_id: str,
        deployment_name: str,
        device_info: DeviceInfo,
    ) -> None:
        """Initialize the deployment update entity."""
        super().__init__(coordinator)
        self._deployment_id = deployment_id
        self._deployment_name = deployment_name
        self._attr_unique_id = f"{item_id}_deployment_update"
        self._attr_device_info = device_info
        self._attr_name = f"{deployment_name} Deployment"
        self._update_attrs()

    def _find_deployment(self):
        return (
            self.coordinator.data.deployments.get(self._deployment_id)
            if self.coordinator.data
            else None
        )

    @property
    def available(self) -> bool:
        """Return True while coordinator is healthy and the deployment still exists."""
        return super().available and self._find_deployment() is not None

    @property
    def has_update(self) -> bool:
        dep = self._find_deployment()
        return bool(dep and dep.update_available)

    def _update_attrs(self) -> None:
        dep = self._find_deployment()
        if not dep:
            self._attr_installed_version = None
            self._attr_latest_version = None
            self._attr_release_url = None
            return
        self._attr_installed_version = dep.installed_version or dep.image or "0"
        self._attr_latest_version = dep.latest_version or (
            "update available" if dep.update_available else self._attr_installed_version
        )
        url_ver = (
            None
            if (
                not self._attr_latest_version
                or is_generic_version(self._attr_latest_version)
                or self._attr_latest_version.startswith("sha256:")
                or "update available" in self._attr_latest_version.lower()
            )
            else self._attr_latest_version.split(" (", 1)[0]
        )
        self._attr_release_url = derive_changelog_url(
            image=dep.image, version=url_ver
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        dep = self._find_deployment()
        if not dep:
            return {}
        return {"deployment_id": dep.id, "image": dep.image, "state": dep.state}

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Pull and redeploy a standalone Komodo deployment."""
        import komodo_api.types as kt

        self._attr_in_progress = True
        self._attr_update_percentage = 20
        self.async_write_ha_state()
        try:
            pull_fn = getattr(self.coordinator.my_api.execute, "pullDeployment", None)
            pull_cls = getattr(kt, "PullDeployment", None)
            if callable(pull_fn) and pull_cls:
                upd = await pull_fn(pull_cls(deployment=self._deployment_id))
                await wait_for_completion(
                    self.coordinator.my_api, upd, f"Pull {self._deployment_name}"
                )
            self._attr_update_percentage = 60
            self.async_write_ha_state()
            deploy_fn = getattr(self.coordinator.my_api.execute, "deploy", None)
            deploy_cls = getattr(kt, "Deploy", None)
            if callable(deploy_fn) and deploy_cls:
                upd = await deploy_fn(deploy_cls(deployment=self._deployment_id))
                await wait_for_completion(
                    self.coordinator.my_api, upd, f"Deploy {self._deployment_name}"
                )
        finally:
            self._attr_in_progress = False
            self._attr_update_percentage = None
            await self.coordinator.async_refresh()
            self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._update_attrs()
        self.async_write_ha_state()


def create_update_entities_for_deployments(
    coordinator: KomodoCoordinator,
    entry_id: str,
) -> list[KomodoDeploymentUpdateEntity]:
    """Create update entities for standalone Komodo deployments."""
    from .utils import create_komodo_main_device_info

    entities: list[KomodoDeploymentUpdateEntity] = []
    if not coordinator.data or not coordinator.data.deployments:
        return entities
    main_dev = create_komodo_main_device_info(entry_id, coordinator)
    for dep in coordinator.data.deployments.values():
        entities.append(
            KomodoDeploymentUpdateEntity(
                coordinator=coordinator,
                item_id=f"{entry_id}_{dep.id}",
                deployment_id=dep.id,
                deployment_name=dep.name,
                device_info=main_dev,
            )
        )
    return entities


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Setup update platform."""
    komodo: KomodoBase = hass.data[DOMAIN][entry.entry_id]

    entities: list[UpdateEntity] = [
        *create_update_entities_for_services(komodo.coordinator, entry.entry_id),
        *create_update_entities_for_deployments(komodo.coordinator, entry.entry_id),
    ]
    async_add_entities(entities)
    await async_setup_self_update(hass, entry, async_add_entities)
