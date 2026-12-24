"""Tests for lightweight async OCI Distribution v2 registry probe."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.komodo.registry_probe import (
    RegistryProbeClient,
    parse_registry_image,
)


def test_parse_registry_image() -> None:
    ghcr = parse_registry_image("ghcr.io/faserf/antigravity-headless:latest")
    assert ghcr is not None
    assert ghcr.api_host == "ghcr.io"
    assert ghcr.repository == "faserf/antigravity-headless"
    assert ghcr.tag == "latest"

    official = parse_registry_image("redis:7-alpine")
    assert official is not None
    assert official.api_host == "registry-1.docker.io"
    assert official.repository == "library/redis"
    assert official.tag == "7-alpine"

    hub = parse_registry_image("tailscale/tailscale")
    assert hub is not None
    assert hub.api_host == "registry-1.docker.io"
    assert hub.repository == "tailscale/tailscale"
    assert hub.tag == "latest"

    assert parse_registry_image("sha256:abcdef") is None


def _mock_resp(status: int, *, body: bytes = b"", json_data=None, headers=None):
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    resp.read = AsyncMock(return_value=body)
    resp.json = AsyncMock(return_value=json_data)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


@pytest.mark.asyncio
async def test_fetch_image_info_multiarch_and_digest_differs() -> None:
    index_manifest = {
        "manifests": [
            {
                "digest": "sha256:amd64manifest",
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "platform": {"os": "linux", "architecture": "amd64"},
            }
        ]
    }
    platform_manifest = {"config": {"digest": "sha256:cfgblob"}}
    config_blob = {
        "config": {
            "Labels": {
                "org.opencontainers.image.version": "master",
                "org.opencontainers.image.revision": "068d2912b39b",
            },
            "Env": ["APP_VERSION=1.5.2", "PATH=/usr/bin"],
        }
    }

    session = MagicMock()
    session.get = MagicMock(
        side_effect=[
            # 1. initial unauthenticated manifest GET -> 401 with Bearer challenge
            _mock_resp(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:faserf/antigravity-headless:pull"'
                },
            ),
            # 2. token fetch
            _mock_resp(200, json_data={"token": "tok123", "expires_in": 300}),
            # 3. index manifest fetch
            _mock_resp(
                200,
                body=json.dumps(index_manifest).encode(),
                headers={"Docker-Content-Digest": "sha256:newindex"},
            ),
            # 4. platform manifest fetch
            _mock_resp(200, body=json.dumps(platform_manifest).encode()),
            # 5. config blob fetch
            _mock_resp(200, body=json.dumps(config_blob).encode()),
        ]
    )

    client = RegistryProbeClient(cache_ttl=3600)
    differs, info = await client.digest_differs(
        session,
        "ghcr.io/faserf/antigravity-headless:latest",
        ["ghcr.io/faserf/antigravity-headless@sha256:oldindex"],
    )
    assert differs is True
    assert info is not None
    assert info.index_digest == "sha256:newindex"
    assert info.platform_digest == "sha256:amd64manifest"
    assert info.env == ["APP_VERSION=1.5.2", "PATH=/usr/bin"]
    assert info.labels["org.opencontainers.image.revision"] == "068d2912b39b"

    # Matching local platform digest should NOT trigger false update
    differs_same, _ = await client.digest_differs(
        session,
        "ghcr.io/faserf/antigravity-headless:latest",
        ["ghcr.io/faserf/antigravity-headless@sha256:amd64manifest"],
    )
    assert differs_same is False
