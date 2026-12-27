"""Unit tests for KomodoCoordinator and coordinator_probe helpers."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.komodo.const import (
    CONF_GITHUB_TOKEN,
    CONF_REGISTRY_UPDATE_CHECK,
)
from custom_components.komodo.coordinator import KomodoCoordinator
from custom_components.komodo.coordinator_probe import (
    check_registry_update,
    fetch_container_inspect,
    finalize_update_versions,
    probe_release_info,
)
from custom_components.komodo.data.komodo_data import KomodoData
from custom_components.komodo.data.service import KomodoService, KomodoUpdateInfo
from custom_components.komodo.github_changelog import ChangelogResult
from custom_components.komodo.registry_probe import RegistryImageInfo, RegistryImageRef


def _make_hass() -> MagicMock:
    hass = MagicMock()
    hass.loop = asyncio.get_event_loop()
    tasks: list[asyncio.Task[None]] = []

    def _create_bg(coro, name=None):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    hass.async_create_background_task = MagicMock(side_effect=_create_bg)
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
    hass._bg_tasks = tasks
    return hass


def _make_service(
    name: str = "app",
    *,
    image: str = "ghcr.io/org/app:latest",
    container_id: str = "cid-1",
    update_available: bool = False,
    digests: list[str] | None = None,
) -> KomodoService:
    svc = KomodoService(
        SimpleNamespace(
            service=name,
            image=image,
            latest_image=image,
            update_available=update_available,
        )
    )
    svc.state = "running"
    svc.container_id = container_id
    svc.image_digests = (
        digests if digests is not None else ["ghcr.io/org/app@sha256:11111111aaaa"]
    )
    svc.labels = {}
    svc.env = []
    return svc


def _make_coord(hass: MagicMock | None = None, *, options: dict | None = None) -> KomodoCoordinator:
    hass = hass or _make_hass()
    api = MagicMock()
    api.read = MagicMock()
    entry = MagicMock()
    entry.options = options if options is not None else {CONF_REGISTRY_UPDATE_CHECK: True}
    entry.data = {}
    coord = KomodoCoordinator(hass, api, config_entry=entry)
    coord.async_update_listeners = MagicMock()
    coord.data = KomodoData()
    return coord


@pytest.mark.asyncio
async def test_fetch_container_inspect_success_and_errors() -> None:
    api = MagicMock()
    api.read.inspectStackContainer = AsyncMock(
        return_value=SimpleNamespace(
            config=SimpleNamespace(
                labels={"org.opencontainers.image.version": "1.2.3"},
                env=["FOO=bar"],
                image="ghcr.io/org/app:1.2.3",
            ),
            image="sha256:deadbeef",
            created="2026-12-27T00:00:00Z",
        )
    )
    info = await fetch_container_inspect(api, "stk1", "app")
    assert info["labels"]["org.opencontainers.image.version"] == "1.2.3"
    assert info["config_image"] == "ghcr.io/org/app:1.2.3"
    assert info["image_id"] == "sha256:deadbeef"

    api.read.inspectStackContainer = AsyncMock(side_effect=RuntimeError("boom"))
    assert await fetch_container_inspect(api, "stk1", "app") == {}


@pytest.mark.asyncio
async def test_probe_release_info_skips_raw_sha() -> None:
    coord = _make_coord()
    uinfo = KomodoUpdateInfo(100.0, current_version="1.0.0")
    assert await probe_release_info(coord, uinfo, "sha256:abc", {}) == {}


@pytest.mark.asyncio
async def test_probe_release_info_uses_releaseprobe_and_remote_info() -> None:
    coord = _make_coord()
    uinfo = KomodoUpdateInfo(100.0, current_version="1.0.0")
    fake_check = SimpleNamespace(
        current_version="1.0.0",
        current_info=None,
        latest_version="1.1.0",
        latest_info=None,
        release_notes=[
            SimpleNamespace(
                name="v1.1.0",
                version="1.1.0",
                url="https://github.com/org/app/releases/tag/v1.1.0",
                body="Bug fixes",
            )
        ],
    )
    remote = RegistryImageInfo(
        ref=RegistryImageRef(
            registry="ghcr.io",
            api_host="ghcr.io",
            repository="org/app",
            tag="latest",
            original="ghcr.io/org/app:latest",
        ),
        labels={
            "org.opencontainers.image.version": "1.1.0",
            "org.opencontainers.image.revision": "abcdef123456",
            "org.opencontainers.image.source": "https://github.com/org/app",
        },
        env=["APP_VERSION=1.1.0"],
        platform_digest="sha256:22222222bbbb",
        created="2026-12-27T01:00:00Z",
    )
    with (
        patch("custom_components.komodo.coordinator_probe.check_for_update", return_value=fake_check),
        patch(
            "custom_components.komodo.coordinator_probe.async_get_clientsession",
            return_value=MagicMock(),
        ),
    ):
        labels = await probe_release_info(
            coord,
            uinfo,
            "ghcr.io/org/app:latest",
            {"org.opencontainers.image.source": "https://github.com/org/app"},
            prefetched_remote=remote,
            preferred_arch="arm64",
        )
    assert labels["org.opencontainers.image.revision"] == "abcdef123456"
    assert uinfo.latest_digest == "sha256:22222222bbbb"


@pytest.mark.asyncio
async def test_probe_release_info_fallback_fetch_labels() -> None:
    coord = _make_coord()
    coord._registry_probe.fetch_image_info = AsyncMock(return_value=None)
    uinfo = KomodoUpdateInfo(100.0, current_version="1.0.0")
    with (
        patch(
            "custom_components.komodo.coordinator_probe.check_for_update",
            side_effect=RuntimeError("rp fail"),
        ),
        patch(
            "custom_components.komodo.coordinator_probe.async_get_clientsession",
            return_value=MagicMock(),
        ),
        patch("custom_components.komodo.coordinator_probe.parse", return_value=MagicMock()),
        patch(
            "custom_components.komodo.coordinator_probe.fetch_labels",
            return_value={"org.opencontainers.image.version": "2.0.0"},
        ),
    ):
        labels = await probe_release_info(
            coord, uinfo, "ghcr.io/org/app:latest", {}, preferred_arch="amd64"
        )
    assert labels == {"org.opencontainers.image.version": "2.0.0"}


def test_finalize_update_versions_digest_and_revision_fallbacks() -> None:
    svc = _make_service(update_available=True)
    svc.labels = {"org.opencontainers.image.version": "1.2.3"}
    uinfo = KomodoUpdateInfo(100.0, current_version="latest", new_version="latest")
    uinfo.installed_digest = "sha256:11111111aaaa"
    uinfo.latest_digest = "sha256:22222222bbbb"
    finalize_update_versions(svc, uinfo, {"org.opencontainers.image.version": "1.2.3"})
    assert "sha256:22222222" in uinfo.new_version

    # Same digest, revision changed
    uinfo2 = KomodoUpdateInfo(100.0, current_version="1.2.3", new_version="1.2.3")
    uinfo2.installed_digest = "sha256:11111111aaaa"
    uinfo2.latest_digest = "sha256:11111111aaaa"
    uinfo2.current_revision = "aaaa1111"
    uinfo2.latest_revision = "bbbb2222"
    finalize_update_versions(svc, uinfo2, {})
    assert uinfo2.new_version == "bbbb2222"

    # Generic fallback with no digest/revision diff
    uinfo3 = KomodoUpdateInfo(100.0, current_version="1.2.3", new_version="1.2.3")
    finalize_update_versions(svc, uinfo3, {})
    assert uinfo3.new_version == "1.2.3 (update available)"


@pytest.mark.asyncio
async def test_check_registry_update_no_reentrant_semaphore_deadlock() -> None:
    """Regression: 6 concurrent registry checks on a 4-slot semaphore must not deadlock."""
    coord = _make_coord()
    coord._probe_semaphore = asyncio.Semaphore(4)
    stack = SimpleNamespace(id="stk1", name="jarvis", server_id="srv1", repo_link=None, services={})
    coord.data.stacks["stk1"] = stack
    coord.data.servers["srv1"] = SimpleNamespace(architecture="arm64")

    remote = RegistryImageInfo(
        ref=RegistryImageRef(
            registry="ghcr.io",
            api_host="ghcr.io",
            repository="org/app",
            tag="latest",
            original="ghcr.io/org/app:latest",
        ),
        labels={"org.opencontainers.image.version": "2.0.0"},
        env=[],
        platform_digest="sha256:99999999dddd",
        created="2026-12-27T00:00:00Z",
    )
    coord._registry_probe.digest_differs = AsyncMock(return_value=(True, remote))
    coord._registry_probe.fetch_dockerhub_source_url = AsyncMock(return_value=None)
    coord._fetch_container_inspect = AsyncMock(
        return_value={
            "labels": {"org.opencontainers.image.version": "1.0.0"},
            "env": [],
            "config_image": "ghcr.io/org/app:latest",
        }
    )
    coord._probe_release_info = AsyncMock(return_value={"org.opencontainers.image.version": "2.0.0"})
    coord._github_changelog.resolve_changelog = AsyncMock(return_value=None)

    services = [_make_service(f"svc{i}") for i in range(6)]
    for s in services:
        stack.services[s.name] = s
        coord._registry_inflight.add(("stk1", s.name))

    with (
        patch("custom_components.komodo.coordinator_probe.async_get_clientsession", return_value=MagicMock()),
        patch("custom_components.komodo.coordinator.async_get_clientsession", return_value=MagicMock()),
        patch("custom_components.komodo.coordinator.resolve_valid_release_url", AsyncMock(return_value=None)),
    ):
        await asyncio.wait_for(
            asyncio.gather(*(check_registry_update(coord, "stk1", s) for s in services)),
            timeout=5.0,
        )

    assert len(coord._registry_inflight) == 0
    assert all(s.update_available and s.update_source == "registry" for s in services)


@pytest.mark.asyncio
async def test_coordinator_update_data_and_timeout() -> None:
    hass = _make_hass()
    coord = _make_coord(hass, options={CONF_GITHUB_TOKEN: "ghp_test", CONF_REGISTRY_UPDATE_CHECK: True})
    assert coord.github_token == "ghp_test"
    assert coord.registry_update_check_enabled is True

    coord.my_api.read.listServers = AsyncMock(return_value=[])
    coord.my_api.read.listStacks = AsyncMock(return_value=[])
    coord.my_api.read.listAlerts = AsyncMock(
        return_value=SimpleNamespace(alerts=[], next_page=None)
    )
    coord.my_api.read.listAllStackServices = AsyncMock(return_value=[])
    coord.my_api.read.listBuilds = AsyncMock(return_value=[])
    coord.my_api.read.listProcedures = AsyncMock(return_value=[])
    coord.my_api.read.listActions = AsyncMock(return_value=[])
    coord.my_api.read.listDeployments = None
    coord.my_api.read.listRepos = None
    coord.my_api.read.listUpdates = None

    data = await coord._async_update_data()
    assert isinstance(data, KomodoData)

    # Individual API errors are logged and skipped without aborting refresh.
    coord.my_api.read.listServers = AsyncMock(side_effect=RuntimeError("srv err"))
    partial = await coord._async_update_data()
    assert isinstance(partial, KomodoData)

    # Outer timeout raises UpdateFailed / UpdateFailedUnreachable.
    async def _timeout_gather(*coros, **_kw):
        for coro in coros:
            if asyncio.iscoroutine(coro):
                coro.close()
        raise TimeoutError("timed out")

    with patch("custom_components.komodo.coordinator.asyncio.gather", _timeout_gather):
        with pytest.raises(UpdateFailed):
            await coord._async_update_data()


@pytest.mark.asyncio
async def test_coordinator_cache_compute_and_probe_now() -> None:
    hass = _make_hass()
    coord = _make_coord(hass)
    svc = _make_service("web", update_available=True)
    prev_info = KomodoUpdateInfo(
        time.time() - 9999,
        current_version="1.0.0",
        new_version="1.1.0",
    )
    prev_info.release_summary = "old summary"
    svc.update_info = prev_info
    stack = SimpleNamespace(id="stk1", name="jarvis", server_id="srv1", repo_link=None, services={"web": svc})
    coord.data.stacks["stk1"] = stack
    coord.data.servers["srv1"] = SimpleNamespace(architecture="amd64")

    # Apply fresh cached meta
    coord._container_meta_cache[("stk1", "web")] = {
        "container_id": "cid-1",
        "fetched_at": time.time(),
        "labels": {"a": "b"},
        "env": ["K=V"],
        "config_image": "ghcr.io/org/web:1.0.0",
        "repo_digests": ["ghcr.io/org/web@sha256:9999"],
    }
    assert coord._apply_cached_meta(("stk1", "web"), svc) is True
    assert svc.labels == {"a": "b"}

    # Expired TTL preserves previous metadata and schedules probe
    coord._schedule_release_probe = MagicMock()
    new_data = KomodoData()
    new_svc = _make_service("web", update_available=True)
    new_data.stacks["stk1"] = SimpleNamespace(
        id="stk1", name="jarvis", server_id="srv1", repo_link=None, services={"web": new_svc}
    )
    coord._compute_update_info(new_data)
    assert new_svc.update_info is prev_info
    coord._schedule_release_probe.assert_called_once()

    # Registry cache hit promotes service to update_available
    up_svc = _make_service("db", update_available=False)
    coord._registry_update_cache[("stk1", "db")] = {
        "container_id": "cid-1",
        "checked_at": time.time(),
        "update_available": True,
    }
    data2 = KomodoData()
    data2.stacks["stk1"] = SimpleNamespace(
        id="stk1", name="jarvis", server_id="srv1", repo_link=None, services={"db": up_svc}
    )
    coord._compute_update_info(data2)
    assert up_svc.update_available is True
    assert up_svc.update_source == "registry"

    # Invalidate cache clears both caches
    coord.invalidate_service_cache("stk1", "web", "ghcr.io/org/web:1.0.0")
    assert ("stk1", "web") not in coord._container_meta_cache

    # async_probe_service_now resolves changelog and release url
    coord._fetch_container_inspect = AsyncMock(return_value={"labels": {}, "env": []})
    coord._probe_release_info = AsyncMock(
        return_value={"org.opencontainers.image.source": "https://github.com/org/web"}
    )
    coord._github_changelog.resolve_changelog = AsyncMock(
        return_value=ChangelogResult(
            markdown="## v1.1.0\nChanges",
            source="github_releases",
            url="https://github.com/org/web/releases/tag/v1.1.0",
            summary="v1.1.0 summary",
        )
    )
    with (
        patch("custom_components.komodo.coordinator.async_get_clientsession", return_value=MagicMock()),
        patch(
            "custom_components.komodo.coordinator.resolve_valid_release_url",
            AsyncMock(return_value="https://github.com/org/web/releases/tag/v1.1.0"),
        ),
    ):
        await coord.async_probe_service_now("stk1", "web")
    assert svc.update_info.release_notes == "## v1.1.0\nChanges"
    assert svc.update_info.changelog_source == "github_releases"
