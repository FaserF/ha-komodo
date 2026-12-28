"""Coordinator to fetch Komodo fleet data, container metadata, and release/changelog info."""

import asyncio
import contextlib
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable  # type: ignore[attr-defined]
except ImportError:
    UpdateFailedUnreachable = UpdateFailed  # type: ignore[misc,assignment]
from komodo_api.lib import KomodoClient
from komodo_api.types import (
    ListActions,
    ListAlerts,
    ListAllStackServices,
    ListBuilds,
    ListProcedures,
    ListServers,
    ListStacks,
)

from .const import (
    CONF_GITHUB_TOKEN,
    CONF_REGISTRY_UPDATE_CHECK,
    CONTAINER_META_TTL_SECONDS,
    DEFAULT_REGISTRY_UPDATE_CHECK,
    REGISTRY_CHECK_INTERVAL_SECONDS,
)
from .coordinator_probe import (
    check_registry_update,
    fetch_container_inspect,
    finalize_update_versions,
    probe_release_info,
)
from .data.komodo_data import KomodoData
from .data.service import KomodoService, KomodoUpdateInfo
from .github_changelog import GitHubChangelogClient, infer_github_source, parse_github_source
from .registry_probe import RegistryProbeClient
from .utils import (
    derive_changelog_url,
    is_generic_version,
    resolve_valid_release_url,
)

_LOGGER = logging.getLogger(__name__)


class KomodoCoordinator(DataUpdateCoordinator[KomodoData]):
    """Komodo coordinator with background container metadata and OCI/GitHub enrichment."""

    def __init__(
        self,
        hass: HomeAssistant,
        my_api: KomodoClient,
        config_entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the Komodo coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="KomodoData",
            update_interval=timedelta(minutes=1),
            config_entry=config_entry,
        )
        self.my_api = my_api
        self.config_entry = config_entry
        self.host_url: str | None = None
        self.komodo_version: str | None = None
        # Komodo server id -> device registry id, filled in during entry setup.
        self.server_device_ids: dict[str, str] = {}
        self._container_meta_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._registry_update_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._meta_inflight: set[tuple[str, str]] = set()
        self._registry_inflight: set[tuple[str, str]] = set()
        self._probe_semaphore = asyncio.Semaphore(4)
        self._github_changelog = GitHubChangelogClient(github_token=self.github_token)
        self._registry_probe = RegistryProbeClient(cache_ttl=REGISTRY_CHECK_INTERVAL_SECONDS)

    @property
    def github_token(self) -> str | None:
        """Return optional GitHub PAT from options or entry data."""
        if not self.config_entry:
            return None
        tok = self.config_entry.options.get(CONF_GITHUB_TOKEN) or self.config_entry.data.get(
            CONF_GITHUB_TOKEN
        )
        return str(tok).strip() if tok else None

    @property
    def registry_update_check_enabled(self) -> bool:
        """Return True when supplementary OCI registry update probing is enabled."""
        if not self.config_entry:
            return DEFAULT_REGISTRY_UPDATE_CHECK
        return bool(
            self.config_entry.options.get(CONF_REGISTRY_UPDATE_CHECK, DEFAULT_REGISTRY_UPDATE_CHECK)
        )

    def invalidate_service_cache(
        self, stack_id: str, service_name: str, image: str | None = None
    ) -> None:
        """Invalidate cached container metadata and registry state after an install."""
        key = (stack_id, service_name)
        self._container_meta_cache.pop(key, None)
        self._registry_update_cache.pop(key, None)
        if image:
            self._registry_probe.invalidate(image)

    async def _async_update_data(self):
        """Fetch fleet data from Komodo Core API."""
        try:
            async with asyncio.timeout(20):
                tasks = [
                    self.my_api.read.listServers(ListServers(limit=0)),
                    self.my_api.read.listStacks(ListStacks(limit=0)),
                    self.my_api.read.listAlerts(ListAlerts(query={"resolved": False})),
                    self.my_api.read.listAllStackServices(ListAllStackServices(limit=0)),
                    self.my_api.read.listBuilds(ListBuilds(limit=0)),
                    self.my_api.read.listProcedures(ListProcedures(limit=0)),
                    self.my_api.read.listActions(ListActions(limit=0)),
                ]
                extra_calls: list[tuple[str, Any]] = []
                for label, method_name, type_name, kw in (
                    ("deployments", "listDeployments", "ListDeployments", {"limit": 0}),
                    ("repos", "listRepos", "ListRepos", {"limit": 0}),
                    ("updates", "listUpdates", "ListUpdates", {}),
                ):
                    fn = getattr(self.my_api.read, method_name, None)
                    if callable(fn):
                        try:
                            import komodo_api.types as _kt

                            req_cls = getattr(_kt, type_name, None)
                            tasks.append(fn(req_cls(**kw)) if req_cls else fn())
                            extra_calls.append((label, len(tasks) - 1))
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("Skipping optional Komodo %s fetch: %s", label, err)
                responses = await asyncio.gather(*tasks, return_exceptions=True)
                data = KomodoData()

                if isinstance(responses[0], Exception):
                    _LOGGER.error("Error fetching servers", exc_info=responses[0])
                else:
                    data.add_servers(responses[0])
                if isinstance(responses[1], Exception):
                    _LOGGER.error("Error fetching stacks", exc_info=responses[1])
                else:
                    data.add_stacks(responses[1])
                if isinstance(responses[2], Exception):
                    _LOGGER.error("Error fetching alerts", exc_info=responses[2])
                else:
                    data.add_alerts(responses[2])
                if isinstance(responses[3], Exception):
                    _LOGGER.error("Error fetching stack services", exc_info=responses[3])
                else:
                    data.add_stack_services(responses[3])
                for idx, adder, label in (
                    (4, data.add_builds, "builds"),
                    (5, data.add_procedures, "procedures"),
                    (6, data.add_actions, "actions"),
                ):
                    if len(responses) > idx:
                        if isinstance(responses[idx], Exception):
                            _LOGGER.debug("Error fetching %s: %s", label, responses[idx])
                        else:
                            adder(responses[idx])
                extra_adders = {
                    "deployments": data.add_deployments,
                    "repos": data.add_repos,
                    "updates": data.add_updates,
                }
                for label, idx in extra_calls:
                    if len(responses) > idx:
                        if isinstance(responses[idx], Exception):
                            _LOGGER.debug("Error fetching %s: %s", label, responses[idx])
                        else:
                            extra_adders[label](responses[idx])
        except TimeoutError as err:
            raise UpdateFailedUnreachable("Timeout communicating with Komodo API") from err

        self._github_changelog.github_token = self.github_token
        self._compute_update_info(data)
        return data

    def _apply_cached_meta(self, key: tuple[str, str], service: KomodoService) -> bool:
        """Apply cached container labels/env/config_image; return True if fresh."""
        cached = self._container_meta_cache.get(key)
        if not cached:
            return False
        if cached.get("container_id") and service.container_id:
            if cached["container_id"] != service.container_id:
                return False
        service.labels = cached.get("labels") or {}
        service.env = cached.get("env") or []
        if cfg_img := cached.get("config_image"):
            service.config_image = cfg_img
        if digests := cached.get("repo_digests"):
            merged = list(service.image_digests)
            for d in digests:
                if d not in merged:
                    merged.append(d)
            service.image_digests = merged
        return (time.time() - float(cached.get("fetched_at", 0))) < CONTAINER_META_TTL_SECONDS

    def _compute_update_info(self, new_data: KomodoData) -> None:
        """Hydrate metadata, apply registry checks, and schedule release probes."""
        now = time.time()
        reg_enabled = self.registry_update_check_enabled

        for stack_id, stack in new_data.stacks.items():
            previous_stack = self.data.stacks.get(stack_id) if self.data else None
            for service_id, service in stack.services.items():
                key = (stack_id, service_id)
                previous_service = (
                    previous_stack.services.get(service_id) if previous_stack else None
                )
                previous_update_info = previous_service.update_info if previous_service else None

                # Hydrate cached labels/env for EVERY container (including up-to-date ones)
                if service.has_container:
                    meta_fresh = self._apply_cached_meta(key, service)
                    if not meta_fresh and not service.update_available:
                        self._schedule_container_meta_fetch(stack_id, service)

                # Supplementary OCI registry update detection when Komodo reports false
                if reg_enabled and service.has_container and not service.update_available:
                    reg_cached = self._registry_update_cache.get(key)
                    if (
                        reg_cached
                        and reg_cached.get("container_id") == service.container_id
                        and (now - float(reg_cached.get("checked_at", 0)))
                        < REGISTRY_CHECK_INTERVAL_SECONDS
                    ):
                        if reg_cached.get("update_available"):
                            service.update_available = True
                            service.update_source = "registry"
                    elif key not in self._registry_inflight:
                        self._schedule_registry_update_check(stack_id, service)

                if not service.update_available:
                    continue

                cache_ttl = (
                    120
                    if previous_update_info
                    and (
                        is_generic_version(previous_update_info.new_version)
                        or not previous_update_info.release_summary
                        or not previous_update_info.latest_digest
                    )
                    else 7200
                )
                if (
                    previous_update_info
                    and (now - previous_update_info.info_updated_at) < cache_ttl
                ):
                    service.update_info = previous_update_info
                elif service.has_container:
                    # Preserve previous metadata during refresh to avoid UI flicker.
                    if previous_update_info is not None:
                        previous_update_info.info_updated_at = now
                        update_info = previous_update_info
                    else:
                        update_info = KomodoUpdateInfo(
                            now,
                            current_version=service.installed_version,
                            update_source=service.update_source,
                        )
                    service.update_info = update_info
                    self._schedule_release_probe(update_info, stack_id, service)
                else:
                    service.update_info = previous_update_info

    def _schedule_container_meta_fetch(self, stack_id: str, service: KomodoService) -> None:
        key = (stack_id, service.name)
        if key in self._meta_inflight:
            return
        self._meta_inflight.add(key)
        self.hass.async_create_background_task(
            self._async_fetch_container_meta(stack_id, service),
            name=f"komodo_meta_{service.name}",
        )

    async def _async_fetch_container_meta(self, stack_id: str, service: KomodoService) -> None:
        key = (stack_id, service.name)
        try:
            async with self._probe_semaphore:
                info = await self._fetch_container_inspect(stack_id, service.name)
                if not info:
                    return
                info["fetched_at"] = time.time()
                info["container_id"] = service.container_id
                self._container_meta_cache[key] = info
                service.labels = info.get("labels", {})
                service.env = info.get("env", [])
                if cfg_img := info.get("config_image"):
                    service.config_image = cfg_img
                self.async_update_listeners()
        finally:
            self._meta_inflight.discard(key)

    def _schedule_registry_update_check(self, stack_id: str, service: KomodoService) -> None:
        key = (stack_id, service.name)
        if key in self._registry_inflight:
            return
        self._registry_inflight.add(key)
        self.hass.async_create_background_task(
            self._async_check_registry_update(stack_id, service),
            name=f"komodo_registry_check_{service.name}",
        )

    async def _async_check_registry_update(self, stack_id: str, service: KomodoService) -> None:
        await check_registry_update(self, stack_id, service)

    def _schedule_release_probe(
        self, update_info: KomodoUpdateInfo, stack_id: str, service: KomodoService
    ) -> None:
        """Kick off container inspect + release/changelog probe in background."""
        self.hass.async_create_background_task(
            self._async_probe_release_info(update_info, stack_id, service),
            name=f"komodo_release_probe_{service.name}",
        )

    async def async_probe_service_now(self, stack_id: str, service_name: str) -> None:
        """Run an immediate on-demand release & changelog probe for a service."""
        stack = self.data.stacks.get(stack_id) if self.data else None
        service = stack.services.get(service_name) if stack else None
        if not service or not service.update_available:
            return
        if not service.update_info:
            service.update_info = KomodoUpdateInfo(
                time.time(),
                current_version=service.installed_version,
                update_source=service.update_source,
            )
        await self._async_probe_release_info(service.update_info, stack_id, service)

    async def _async_probe_release_info(
        self,
        update_info: KomodoUpdateInfo,
        stack_id: str,
        service: KomodoService,
        *,
        prefetched_remote: Any = None,
        _acquire_semaphore: bool = True,
    ) -> None:
        """Inspect container, query releaseprobe + OCI registry, and resolve changelog."""
        guard = self._probe_semaphore if _acquire_semaphore else contextlib.nullcontext()
        async with guard:
            key = (stack_id, service.name)
            info = await self._fetch_container_inspect(stack_id, service.name)
            if info:
                info["fetched_at"] = time.time()
                info["container_id"] = service.container_id
                self._container_meta_cache[key] = info
            labels = info.get("labels") or service.labels or {}
            env = info.get("env") or service.env or []
            config_image = info.get("config_image")

            service.labels = labels
            service.env = env
            if config_image:
                service.config_image = config_image

            update_info.apply_labels(labels)
            update_info.apply_env(env, service_name=service.name)
            self.async_update_listeners()

            stack = self.data.stacks.get(stack_id) if self.data else None
            stack_repo_link = getattr(stack, "repo_link", None) if stack else None
            srv = (
                self.data.servers.get(stack.server_id)
                if (self.data and stack and stack.server_id)
                else None
            )
            pref_arch = srv.architecture if srv and srv.architecture else "amd64"
            update_info.installed_digest = service.installed_digest
            effective_img = service.effective_image
            session = async_get_clientsession(self.hass)
            remote_labels: dict[str, str] = {}
            if effective_img and not effective_img.startswith("sha256:"):
                remote_labels = await self._probe_release_info(
                    update_info,
                    effective_img,
                    labels,
                    digests=service.image_digests,
                    stack_repo_link=stack_repo_link,
                    service_name=service.name,
                    prefetched_remote=prefetched_remote,
                    preferred_arch=pref_arch,
                )

            merged_labels = {**labels, **remote_labels}
            prev_ver = service.update_info.new_version if service.update_info else None
            if update_info.new_version and prev_ver and update_info.new_version != prev_ver and not is_generic_version(update_info.new_version):
                update_info.release_notes = update_info.release_summary = update_info.release_url = update_info.changelog_source = None

            # Resolve rich changelog markdown (CHANGELOG.md -> GitHub Releases -> Compare -> Commits)
            if not update_info.release_notes:
                gh_src = infer_github_source(
                    image=effective_img or service.image,
                    labels=merged_labels,
                )
                if gh_src is None and effective_img:
                    if dh_url := await self._registry_probe.fetch_dockerhub_source_url(
                        session, effective_img
                    ):
                        if not update_info.source_url:
                            update_info.source_url = dh_url
                        gh_src = parse_github_source(dh_url)
                if gh_src:
                    cl_res = await self._github_changelog.resolve_changelog(
                        session,
                        gh_src,
                        current_version=update_info.current_version,
                        latest_version=(
                            None
                            if is_generic_version(update_info.new_version)
                            else update_info.new_version
                        ),
                        current_revision=update_info.current_revision,
                        latest_revision=update_info.latest_revision,
                        explicit_changelog_url=merged_labels.get(
                            "org.opencontainers.image.changelog"
                        ),
                    )
                    if cl_res:
                        update_info.release_notes = cl_res.markdown
                        update_info.changelog_source = cl_res.source
                        if cl_res.summary:
                            update_info.release_summary = cl_res.summary
                        if cl_res.url:
                            update_info.release_url = cl_res.url

            if not update_info.release_url:
                update_info.release_url = derive_changelog_url(
                    image=effective_img or service.image,
                    labels=merged_labels,
                    version=update_info.new_version or update_info.current_version,
                )

            if update_info.release_url:
                update_info.release_url = await resolve_valid_release_url(
                    session,
                    update_info.release_url,
                    image=effective_img or service.image,
                    labels=merged_labels,
                )

            finalize_update_versions(service, update_info, labels)
            if service.update_available and not update_info.release_summary:
                cur_v = update_info.current_version or "current"
                new_v = update_info.new_version or "latest"
                if update_info.latest_created_at:
                    date_str = str(update_info.latest_created_at).split("T", 1)[0]
                    update_info.release_summary = f"{cur_v} → {new_v} (built {date_str})"
                else:
                    update_info.release_summary = f"{cur_v} → {new_v}"
            self.async_update_listeners()

    async def _fetch_container_inspect(self, stack_id: str, service_name: str) -> dict[str, Any]:
        """Get full inspect data of a service's container."""
        return await fetch_container_inspect(self.my_api, stack_id, service_name)

    async def _probe_release_info(
        self,
        update_info: KomodoUpdateInfo,
        image: str,
        labels: dict[str, str],
        digests: list[str] | None = None,
        stack_repo_link: str | None = None,
        service_name: str | None = None,
        prefetched_remote: Any = None,
        preferred_arch: str = "amd64",
    ) -> dict[str, str]:
        """Query releaseprobe and OCI registry config (labels + env + digest)."""
        return await probe_release_info(
            self,
            update_info,
            image,
            labels,
            digests=digests,
            stack_repo_link=stack_repo_link,
            service_name=service_name,
            prefetched_remote=prefetched_remote,
            preferred_arch=preferred_arch,
        )
