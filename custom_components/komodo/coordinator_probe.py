"""Container inspect, OCI/releaseprobe querying, and update-info finalization helpers."""

from __future__ import annotations

import asyncio
import logging
import time
from functools import partial
from typing import Any

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from komodo_api.exceptions import KomodoException
from komodo_api.types import InspectStackContainer
from releaseprobe import UnknownVersionError, check_for_update
from releaseprobe.imageref import parse
from releaseprobe.registry import fetch_labels

from .data.service import KomodoService, KomodoUpdateInfo
from .registry_probe import short_digest
from .update_base import version_is_newer as base_version_is_newer
from .utils import (
    extract_revision_from_labels,
    extract_version_from_env,
    extract_version_from_labels,
    is_generic_version,
    parse_vcs_url,
    versions_match,
)

_LOGGER = logging.getLogger(__name__)
_RELEASEPROBE_LOGGER = _LOGGER.getChild("releaseprobe")
_RELEASEPROBE_LOGGER.setLevel(logging.ERROR)


async def fetch_container_inspect(
    my_api: Any, stack_id: str, service_name: str
) -> dict[str, Any]:
    """Get full inspect data of a service's container."""
    try:
        async with asyncio.timeout(10):
            response = await my_api.read.inspectStackContainer(
                InspectStackContainer(stack=stack_id, service=service_name)
            )
    except KomodoException as e:
        _LOGGER.debug(
            "Failed to inspect service %s in stack %s: %s", service_name, stack_id, e.error
        )
        return {}
    except Exception as e:
        _LOGGER.debug("Failed to inspect service %s in stack %s: %s", service_name, stack_id, e)
        return {}

    config = response.config if response else None
    return {
        "labels": (config.labels if config else None) or {},
        "env": (config.env if config else None) or [],
        "config_image": (config.image if config else None) or "",
        "image_id": getattr(response, "image", None) or "",
        "created": getattr(response, "created", None) or "",
    }


async def probe_release_info(
    coordinator: Any,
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
    if not image or image.startswith("sha256:"):
        return {}

    # Sanitize monorepo source URL so releaseprobe's strict URL regex can parse it.
    probe_labels_in = dict(labels)
    if src := probe_labels_in.get("org.opencontainers.image.source"):
        if clean_src := parse_vcs_url(src):
            probe_labels_in["org.opencontainers.image.source"] = clean_src

    check = None
    try:
        check = await coordinator.hass.async_add_executor_job(
            partial(
                check_for_update,
                image,
                current_labels=probe_labels_in,
                current_digests=digests or None,
                github_token=coordinator.github_token,
                logger=_RELEASEPROBE_LOGGER,
            )
        )
    except UnknownVersionError:
        _LOGGER.debug(
            "Cannot determine installed version of %s from tags list: floating tag", image
        )
    except Exception as e:
        _LOGGER.debug("Failed releaseprobe lookup for %s: %s", image, e)

    if check:
        update_info.apply_release_info(check)

    remote_labels: dict[str, str] = {}
    if (
        is_generic_version(update_info.new_version)
        or not update_info.release_url
        or not update_info.latest_revision
        or not update_info.latest_digest
    ):
        remote_info = prefetched_remote
        if remote_info is None:
            try:
                session = async_get_clientsession(coordinator.hass)
                remote_info = await coordinator._registry_probe.fetch_image_info(
                    session, image, preferred_arch=preferred_arch
                )
            except Exception as err:
                _LOGGER.debug("OCI registry config fetch failed for %s: %s", image, err)
        if remote_info is not None:
            remote_labels = remote_info.labels or {}
            update_info.apply_registry_labels(
                remote_labels,
                image=image,
                stack_repo_link=stack_repo_link,
                current_revision=extract_revision_from_labels(labels),
                env=remote_info.env,
                service_name=service_name,
                digest=remote_info.platform_digest or remote_info.index_digest,
                created=remote_info.created,
            )
        else:
            try:
                ref = parse(image)
                reg_labels = await coordinator.hass.async_add_executor_job(
                    partial(fetch_labels, ref, logger=_RELEASEPROBE_LOGGER)
                )
                if reg_labels:
                    remote_labels = dict(reg_labels)
                    update_info.apply_registry_labels(
                        remote_labels,
                        image=image,
                        stack_repo_link=stack_repo_link,
                        current_revision=extract_revision_from_labels(labels),
                    )
            except Exception as e:
                _LOGGER.debug("Failed to fetch registry labels for %s: %s", image, e)
    return remote_labels


def finalize_update_versions(
    service: KomodoService,
    update_info: KomodoUpdateInfo,
    labels: dict[str, str],
) -> None:
    """Normalize current/new version display strings with short digest fallback."""
    if is_generic_version(update_info.current_version):
        installed = service.installed_version
        if installed and not is_generic_version(installed):
            update_info.current_version = installed
        elif rev := extract_revision_from_labels(labels):
            update_info.current_version = rev

    if service.update_available and (
        is_generic_version(update_info.new_version)
        or update_info.new_version == update_info.current_version
        or versions_match(update_info.current_version, update_info.new_version)
    ):
        new_short = short_digest(update_info.latest_digest)
        old_short = short_digest(update_info.installed_digest)
        if new_short and new_short != old_short:
            new_base = (
                update_info.new_version.split(" (", 1)[0]
                if update_info.new_version and not is_generic_version(update_info.new_version)
                else ""
            )
            cur_base = (
                update_info.current_version.split(" (", 1)[0]
                if update_info.current_version
                and not is_generic_version(update_info.current_version)
                else ""
            )
            if cur_base or new_base:
                if old_short and cur_base:
                    update_info.current_version = f"{cur_base} ({old_short})"
                update_info.new_version = f"{new_base or cur_base} ({new_short})"
            else:
                update_info.new_version = new_short
                if old_short:
                    update_info.current_version = old_short
        elif (
            update_info.latest_revision
            and update_info.latest_revision != update_info.current_revision
        ):
            update_info.new_version = update_info.latest_revision
        elif update_info.current_version and not is_generic_version(
            update_info.current_version
        ):
            update_info.new_version = f"{update_info.current_version} (update available)"
        else:
            update_info.new_version = "update available"


async def check_registry_update(
    coordinator: Any, stack_id: str, service: KomodoService
) -> None:
    """Check remote OCI registry digest/version when Komodo reports up-to-date."""
    key = (stack_id, service.name)
    try:
        async with coordinator._probe_semaphore:
            if not service.labels and not service.env:
                info = await coordinator._fetch_container_inspect(stack_id, service.name)
                if info:
                    info["fetched_at"] = time.time()
                    info["container_id"] = service.container_id
                    coordinator._container_meta_cache[key] = info
                    service.labels = info.get("labels", {})
                    service.env = info.get("env", [])
                    if cfg_img := info.get("config_image"):
                        service.config_image = cfg_img

            effective_img = service.effective_image
            if not effective_img or effective_img.startswith("sha256:"):
                return
            if not service.image_digests:
                return

            session = async_get_clientsession(coordinator.hass)
            stack = coordinator.data.stacks.get(stack_id) if coordinator.data else None
            srv = (
                coordinator.data.servers.get(stack.server_id)
                if (coordinator.data and stack and stack.server_id)
                else None
            )
            pref_arch = srv.architecture if srv and srv.architecture else "amd64"
            differs, remote_info = await coordinator._registry_probe.digest_differs(
                session, effective_img, service.image_digests, preferred_arch=pref_arch
            )
            has_update = False
            if differs and remote_info:
                has_update = True
            elif remote_info:
                remote_ver = extract_version_from_labels(
                    remote_info.labels
                ) or extract_version_from_env(remote_info.env, service_name=service.name)
                installed_ver = service.installed_version
                if (
                    remote_ver
                    and installed_ver
                    and not is_generic_version(remote_ver)
                    and not is_generic_version(installed_ver)
                    and base_version_is_newer(remote_ver, installed_ver, has_update_hint=None)
                ):
                    has_update = True

            coordinator._registry_update_cache[key] = {
                "container_id": service.container_id,
                "checked_at": time.time(),
                "update_available": has_update,
            }
            if has_update:
                service.update_available = True
                service.update_source = "registry"
                update_info = KomodoUpdateInfo(
                    time.time(),
                    current_version=service.installed_version,
                    update_source="registry",
                )
                service.update_info = update_info
                await coordinator._async_probe_release_info(
                    update_info,
                    stack_id,
                    service,
                    prefetched_remote=remote_info,
                    _acquire_semaphore=False,
                )
    except Exception as err:
        _LOGGER.debug("Registry update check failed for %s: %s", service.name, err)
    finally:
        coordinator._registry_inflight.discard(key)
