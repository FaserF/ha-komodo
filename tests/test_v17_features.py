"""Tests for Komodo v1.7.0 smart version resolution, models, and extended updates."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.komodo.data.deployment import KomodoDeployment
from custom_components.komodo.data.komodo_data import KomodoData
from custom_components.komodo.data.repo import KomodoRepo
from custom_components.komodo.data.update_record import KomodoUpdateRecord
from custom_components.komodo.registry_probe import (
    RegistryProbeClient,
    normalize_arch,
    short_digest,
)
from custom_components.komodo.utils import extract_version_from_labels


def test_extract_version_prefers_app_specific_over_generic_stub() -> None:
    """c4ai.version=0.9.7 must beat generic version=1.0."""
    labels = {"c4ai.version": "0.9.7", "version": "1.0"}
    assert extract_version_from_labels(labels) == "0.9.7"


def test_extract_version_prefers_oci_version_first() -> None:
    labels = {
        "org.opencontainers.image.version": "1.6.2",
        "c4ai.version": "0.9.7",
        "version": "1.0",
    }
    assert extract_version_from_labels(labels) == "1.6.2"


def test_normalize_arch_and_short_digest() -> None:
    assert normalize_arch("aarch64") == "arm64"
    assert normalize_arch("ARM64") == "arm64"
    assert normalize_arch("x86_64") == "amd64"
    assert normalize_arch(None) == "amd64"
    assert short_digest("repo@sha256:abcdef0123456789") == "sha256:abcdef01"
    assert short_digest("sha256:1234567890abcdef") == "sha256:12345678"
    assert short_digest("invalid") is None


def test_komodo_data_deployments_repos_and_updates() -> None:
    data = KomodoData()
    data.add_deployments(
        [
            SimpleNamespace(
                id="dep1",
                name="standalone-app",
                info=SimpleNamespace(
                    server_id="srv1",
                    server_name="oracle-vm",
                    image="ghcr.io/org/app:latest",
                    state=SimpleNamespace(name="Running"),
                    update_available=True,
                    container_id="abc123",
                ),
            )
        ]
    )
    data.add_repos(
        [
            SimpleNamespace(
                id="repo1",
                name="my-repo",
                info=SimpleNamespace(
                    server_id="srv1",
                    branch="main",
                    repo_link="https://github.com/org/repo",
                    state=SimpleNamespace(name="Ok"),
                    latest_hash="deadbeef",
                    last_pulled_at="2026-12-27T12:00:00Z",
                ),
            )
        ]
    )
    data.add_updates(
        SimpleNamespace(
            updates=[
                SimpleNamespace(
                    id="u1",
                    operation=SimpleNamespace(name="DeployStack"),
                    status=SimpleNamespace(name="Complete"),
                    success=True,
                    target=SimpleNamespace(type="Stack", id="s1"),
                    start_ts=1735300000,
                    operator="admin",
                ),
                SimpleNamespace(
                    id="u2",
                    operation=SimpleNamespace(name="PullStack"),
                    status=SimpleNamespace(name="Failed"),
                    success=False,
                    target=SimpleNamespace(type="Stack", id="s2"),
                    start_ts=1735300100,
                    operator="admin",
                ),
            ]
        )
    )
    assert isinstance(data.deployments["dep1"], KomodoDeployment)
    assert isinstance(data.repos["repo1"], KomodoRepo)
    assert isinstance(data.recent_updates[0], KomodoUpdateRecord)
    assert data.pending_updates_count == 1
    assert data.server_pending_updates_count("srv1") == 1
    assert data.failed_updates_count == 1


@pytest.mark.asyncio
async def test_registry_probe_negative_cache_ttl() -> None:
    """Transient registry failures must expire using short negative_cache_ttl."""
    client = RegistryProbeClient(cache_ttl=3600, negative_cache_ttl=120)
    assert client.negative_cache_ttl == 120
    resp = MagicMock(status=503, headers={})
    resp.read = AsyncMock(return_value=b"")
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock()
    session.get = MagicMock(return_value=cm)

    first = await client.fetch_image_info(
        session, "ghcr.io/org/missing:latest", preferred_arch="arm64"
    )
    assert first is None
    assert session.get.call_count == 1
