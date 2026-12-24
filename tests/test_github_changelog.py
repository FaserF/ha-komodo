"""Tests for GitHub monorepo source parsing, CHANGELOG.md extraction, Releases & Compare."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.komodo.github_changelog import (
    GitHubChangelogClient,
    GitHubSource,
    extract_changelog_between,
    github_blob_to_raw_url,
    infer_github_source,
    parse_github_source,
)


def test_parse_github_source_monorepo_and_standard() -> None:
    mono = parse_github_source(
        "https://github.com/FaserF/hassio-addons/tree/master/antigravity-headless"
    )
    assert mono is not None
    assert mono.owner == "FaserF"
    assert mono.repo == "hassio-addons"
    assert mono.ref == "master"
    assert mono.clean_subpath == "antigravity-headless"
    cands = mono.changelog_candidates()
    assert cands[0] == (
        "https://raw.githubusercontent.com/FaserF/hassio-addons/master/antigravity-headless/CHANGELOG.md",
        "https://github.com/FaserF/hassio-addons/blob/master/antigravity-headless/CHANGELOG.md",
    )

    std = parse_github_source("git@github.com:owner/my-repo.git")
    assert std is not None
    assert std.full_name == "owner/my-repo"
    assert std.clean_subpath == ""

    blob = parse_github_source(
        "https://github.com/FaserF/hassio-addons/blob/master/antigravity-headless/README.md"
    )
    assert blob is not None
    assert blob.clean_subpath == "antigravity-headless"

    assert parse_github_source("https://gitlab.com/group/project") is None
    assert (
        github_blob_to_raw_url(
            "https://github.com/FaserF/hassio-addons/blob/master/antigravity-headless/CHANGELOG.md"
        )
        == "https://raw.githubusercontent.com/FaserF/hassio-addons/master/antigravity-headless/CHANGELOG.md"
    )


def test_infer_github_source_prefers_oci_source_over_url() -> None:
    labels = {
        "org.opencontainers.image.source": "https://github.com/FaserF/hassio-addons/tree/master/antigravity-headless",
        "org.opencontainers.image.url": "https://github.com/FaserF/ha-agy-headless",
    }
    src = infer_github_source(
        image="ghcr.io/faserf/antigravity-headless:latest",
        labels=labels,
    )
    assert src is not None
    assert src.full_name == "FaserF/hassio-addons"
    assert src.clean_subpath == "antigravity-headless"

    ghcr_only = infer_github_source(image="ghcr.io/faserf/shielddns:latest")
    assert ghcr_only is not None
    assert ghcr_only.full_name == "faserf/shielddns"


def test_extract_changelog_between_versions() -> None:
    md = """# Changelog

## 1.5.2 (2026-12-24)

### Features
- Added OCI version verification

## 1.5.1 (2026-12-23)

- Added A2A AgentCard

## 1.4.0 (2026-12-22)

- Earlier release
"""
    extracted = extract_changelog_between(md, current_version="1.4.0", latest_version="1.5.2")
    assert extracted is not None
    assert "## 1.5.2" in extracted
    assert "## 1.5.1" in extracted
    assert "## 1.4.0" not in extracted

    # Unknown current returns only newest matching release section
    single = extract_changelog_between(md, current_version="0", latest_version="1.5.2")
    assert single is not None
    assert "## 1.5.2" in single
    assert "## 1.5.1" not in single


def _mock_response(status: int, *, text: str = "", json_data=None, headers=None):
    resp = MagicMock()
    resp.status = status
    resp.headers = headers or {}
    resp.text = AsyncMock(return_value=text)
    resp.json = AsyncMock(return_value=json_data)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=resp)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


@pytest.mark.asyncio
async def test_resolve_changelog_monorepo_md_and_etag_cache() -> None:
    client = GitHubChangelogClient(cache_ttl=0)
    cl_md = "## 1.5.2 (2026-12-24)\n- Fix OCI labels\n\n## 1.4.0 (2026-12-22)\n- Old"
    session = MagicMock()
    session.get = MagicMock(
        side_effect=[
            _mock_response(200, text=cl_md, headers={"ETag": '"etag-1"'}),
            _mock_response(304, headers={}),
        ]
    )
    src = GitHubSource(
        owner="FaserF", repo="hassio-addons", ref="master", subpath="antigravity-headless"
    )
    res1 = await client.resolve_changelog(
        session, src, current_version="1.4.0", latest_version="1.5.2"
    )
    assert res1 is not None
    assert res1.source == "changelog_md"
    assert "Fix OCI labels" in res1.markdown
    assert "## 1.4.0" not in res1.markdown

    # Second call returns 304 and serves cached content cleanly
    res2 = await client.resolve_changelog(
        session, src, current_version="1.4.0", latest_version="1.5.2"
    )
    assert res2 is not None
    assert "Fix OCI labels" in res2.markdown


@pytest.mark.asyncio
async def test_resolve_changelog_releases_and_compare_fallback() -> None:
    client = GitHubChangelogClient(github_token="ghp_test", cache_ttl=3600)
    releases_payload = [
        {
            "tag_name": "v1.3.0",
            "name": "v1.3.0",
            "html_url": "https://github.com/org/app/releases/tag/v1.3.0",
            "body": "Major upgrade",
            "draft": False,
        },
        {
            "tag_name": "v1.2.1",
            "name": "v1.2.1",
            "html_url": "https://github.com/org/app/releases/tag/v1.2.1",
            "body": "Bugfix",
            "draft": False,
        },
        {
            "tag_name": "v1.2.0",
            "name": "v1.2.0",
            "html_url": "https://github.com/org/app/releases/tag/v1.2.0",
            "body": "Installed version",
            "draft": False,
        },
    ]
    session = MagicMock()
    session.get = MagicMock(return_value=_mock_response(200, json_data=releases_payload))
    src = GitHubSource(owner="org", repo="app")
    res = await client.resolve_changelog(
        session, src, current_version="1.2.0", latest_version="1.3.0"
    )
    assert res is not None
    assert res.source == "github_releases"
    assert "Major upgrade" in res.markdown
    assert "Bugfix" in res.markdown
    assert "Installed version" not in res.markdown

    # Compare fallback when releases + CHANGELOG.md are absent
    compare_payload = {
        "commits": [
            {
                "sha": "068d291234567890",
                "html_url": "https://github.com/org/app2/commit/068d291",
                "commit": {"message": "feat: improve registry probing\n\nDetails"},
            }
        ]
    }
    session2 = MagicMock()
    session2.get = MagicMock(
        side_effect=[
            _mock_response(404),  # releases
            _mock_response(404),  # main CHANGELOG.md
            _mock_response(404),  # master CHANGELOG.md
            _mock_response(200, json_data=compare_payload),  # compare
        ]
    )
    src2 = GitHubSource(owner="org", repo="app2")
    cmp_res = await client.resolve_changelog(
        session2,
        src2,
        current_version="0",
        latest_version="0",
        current_revision="d4e0a1ce",
        latest_revision="068d2912",
    )
    assert cmp_res is not None
    assert cmp_res.source == "github_compare"
    assert "improve registry probing" in cmp_res.markdown
    assert cmp_res.url == "https://github.com/org/app2/compare/d4e0a1ce...068d2912"
