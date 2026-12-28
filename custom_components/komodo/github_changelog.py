"""GitHub source parsing, changelog extraction, release notes & commit compare."""

from __future__ import annotations

import logging
import time
from typing import Any

import aiohttp

from .github_changelog_helpers import (
    _HEX_SHA_RE,
    ChangelogResult,
    GitHubSource,
    _extract_summary,
    _match_release_tag_version,
    _parse_ver_key,
    _truncate_markdown,
    _ver_cmp,
    extract_changelog_between,
    github_blob_to_raw_url,
    infer_github_source,
    parse_github_source,
)
from .utils import is_generic_version

__all__ = [
    "ChangelogResult",
    "GitHubChangelogClient",
    "GitHubSource",
    "_extract_summary",
    "_match_release_tag_version",
    "_parse_ver_key",
    "_truncate_markdown",
    "_ver_cmp",
    "extract_changelog_between",
    "github_blob_to_raw_url",
    "infer_github_source",
    "parse_github_source",
]

_LOGGER = logging.getLogger(__name__)


class GitHubChangelogClient:
    """ETag-cached GitHub changelog, release notes, and commit-compare resolver."""

    def __init__(self, github_token: str | None = None, cache_ttl: int = 3600) -> None:
        self.github_token = github_token or None
        self.cache_ttl = cache_ttl
        self._text_cache: dict[str, tuple[float, str | None, str | None]] = {}
        self._json_cache: dict[str, tuple[float, Any, str | None]] = {}
        self._rate_limited_until: float = 0.0

    def _headers(self, *, api: bool, etag: str | None = None) -> dict[str, str]:
        headers = {"User-Agent": "HomeAssistant-Komodo-Integration"}
        if api:
            headers["Accept"] = "application/vnd.github+json"
            if self.github_token:
                headers["Authorization"] = f"Bearer {self.github_token}"
        if etag:
            headers["If-None-Match"] = etag
        return headers

    def _record_rate_limit(self, status: int, headers: Any) -> None:
        if status not in (403, 429):
            return
        remaining = headers.get("X-RateLimit-Remaining")
        if status == 403 and remaining not in (None, "0"):
            return
        reset_hdr = headers.get("X-RateLimit-Reset")
        wait_sec = 900.0
        if reset_hdr and str(reset_hdr).isdigit():
            wait_sec = max(60.0, float(int(reset_hdr) - int(time.time())))
        self._rate_limited_until = time.monotonic() + min(wait_sec, 3600.0)
        _LOGGER.debug("GitHub API rate limit reached (%s), backing off for %.0fs", status, wait_sec)

    async def _fetch_text(self, session: aiohttp.ClientSession, url: str) -> str | None:
        now = time.monotonic()
        cached = self._text_cache.get(url)
        if cached and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        etag = cached[2] if cached else None
        try:
            async with session.get(
                url,
                headers=self._headers(api=False, etag=etag),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 304 and cached:
                    self._text_cache[url] = (now, cached[1], cached[2])
                    return cached[1]
                if resp.status != 200:
                    self._text_cache[url] = (now, None, None)
                    return None
                text = await resp.text()
                new_etag = resp.headers.get("ETag")
                self._text_cache[url] = (now, text, new_etag)
                return text
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Error fetching changelog %s: %s", url, err)
            return cached[1] if cached else None

    async def _fetch_api_json(self, session: aiohttp.ClientSession, url: str) -> Any:
        now = time.monotonic()
        if now < self._rate_limited_until:
            cached = self._json_cache.get(url)
            return cached[1] if cached else None
        cached = self._json_cache.get(url)
        if cached and (now - cached[0]) < self.cache_ttl:
            return cached[1]
        etag = cached[2] if cached else None
        try:
            async with session.get(
                url,
                headers=self._headers(api=True, etag=etag),
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 304 and cached:
                    self._json_cache[url] = (now, cached[1], cached[2])
                    return cached[1]
                if resp.status in (403, 429):
                    self._record_rate_limit(resp.status, resp.headers)
                    return cached[1] if cached else None
                if resp.status != 200:
                    self._json_cache[url] = (now, None, None)
                    return None
                data = await resp.json()
                new_etag = resp.headers.get("ETag")
                self._json_cache[url] = (now, data, new_etag)
                return data
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Error fetching GitHub API %s: %s", url, err)
            return cached[1] if cached else None

    async def resolve_changelog(
        self,
        session: aiohttp.ClientSession,
        source: GitHubSource,
        *,
        current_version: str | None = None,
        latest_version: str | None = None,
        current_revision: str | None = None,
        latest_revision: str | None = None,
        explicit_changelog_url: str | None = None,
    ) -> ChangelogResult | None:
        """Resolve best changelog via CHANGELOG.md -> GitHub Releases -> Commit Compare."""
        # Tier 1: Direct / monorepo CHANGELOG.md (no GitHub API rate-limit cost)
        candidates: list[tuple[str, str]] = []
        if explicit_changelog_url:
            if raw := github_blob_to_raw_url(explicit_changelog_url):
                candidates.append((raw, explicit_changelog_url))
            elif "raw.githubusercontent.com" in explicit_changelog_url:
                candidates.append((explicit_changelog_url, explicit_changelog_url))
        for pair in source.changelog_candidates():
            if pair not in candidates:
                candidates.append(pair)

        # For monorepo subpaths, prioritize CHANGELOG.md before repo-wide Releases API
        prefer_changelog_md = bool(explicit_changelog_url or source.clean_subpath)
        if prefer_changelog_md:
            if res := await self._try_changelog_md(
                session, candidates, current_version, latest_version
            ):
                return res

        # Tier 2: GitHub Releases API (supports multi-version & monorepo-prefixed tags)
        if res := await self._try_github_releases(session, source, current_version, latest_version):
            return res

        # Tier 1 fallback for single-repo projects without GitHub Releases
        if not prefer_changelog_md:
            if res := await self._try_changelog_md(
                session, candidates, current_version, latest_version
            ):
                return res

        # Tier 3: GitHub Commit Compare when revision SHAs differ
        if (
            current_revision
            and latest_revision
            and _HEX_SHA_RE.match(current_revision)
            and _HEX_SHA_RE.match(latest_revision)
            and not latest_revision.lower().startswith(current_revision.lower()[:7])
            and not current_revision.lower().startswith(latest_revision.lower()[:7])
        ):
            if res := await self._try_github_compare(
                session, source, current_revision, latest_revision
            ):
                return res

        return await self._try_recent_commits(
            session,
            source,
            current_version=current_version,
            latest_version=latest_version,
        )

    async def _try_changelog_md(
        self,
        session: aiohttp.ClientSession,
        candidates: list[tuple[str, str]],
        current_version: str | None,
        latest_version: str | None,
    ) -> ChangelogResult | None:
        for raw_url, html_url in candidates:
            text = await self._fetch_text(session, raw_url)
            if not text:
                continue
            md = extract_changelog_between(text, current_version, latest_version, full_url=html_url)
            if md:
                summary = (
                    f"{latest_version}"
                    if latest_version and not is_generic_version(latest_version)
                    else _extract_summary(md)
                )
                return ChangelogResult(
                    markdown=md, summary=summary, url=html_url, source="changelog_md"
                )
        return None

    async def _try_github_releases(
        self,
        session: aiohttp.ClientSession,
        source: GitHubSource,
        current_version: str | None,
        latest_version: str | None,
    ) -> ChangelogResult | None:
        url = f"https://api.github.com/repos/{source.full_name}/releases?per_page=50"
        data = await self._fetch_api_json(session, url)
        if not isinstance(data, list) or not data:
            return None

        cur_valid = _parse_ver_key(current_version) is not None
        lat_valid = _parse_ver_key(latest_version) is not None
        sub = source.clean_subpath or None

        matched: list[dict[str, Any]] = []
        for rel in data:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "")
            ver = _match_release_tag_version(tag, subpath_hint=sub)
            if not ver:
                continue
            if cur_valid:
                cmp_cur = _ver_cmp(ver, current_version or "")
                if cmp_cur is not None and cmp_cur <= 0:
                    continue
            if lat_valid:
                cmp_lat = _ver_cmp(ver, latest_version or "")
                if cmp_lat is not None and cmp_lat > 0:
                    continue
            matched.append(rel)
            if not cur_valid:
                break

        if not matched:
            return None

        sections: list[str] = []
        for rel in matched:
            title = str(rel.get("name") or rel.get("tag_name") or "Release").strip()
            html_url = str(rel.get("html_url") or "")
            body = str(rel.get("body") or "").strip()
            header = f"## {title}\n{html_url}" if html_url else f"## {title}"
            sections.append(f"{header}\n\n{body}".strip())

        latest_rel = matched[0]
        latest_tag = str(latest_rel.get("tag_name") or "").strip()
        latest_rel_ver = _match_release_tag_version(latest_tag, subpath_hint=sub)
        skewed = bool(
            lat_valid
            and latest_rel_ver
            and _ver_cmp(latest_rel_ver, latest_version or "") == -1
        )
        if skewed:
            latest_url = f"{source.repo_url}/releases"
            summary = f"{latest_version} (newest GitHub release: {latest_tag})"
        else:
            latest_url = str(latest_rel.get("html_url") or f"{source.repo_url}/releases")
            summary = str(latest_rel.get("name") or latest_tag or "").strip() or None
        combined = _truncate_markdown("\n\n---\n\n".join(sections), latest_url)
        return ChangelogResult(
            markdown=combined, summary=summary, url=latest_url, source="github_releases"
        )

    async def _try_github_compare(
        self,
        session: aiohttp.ClientSession,
        source: GitHubSource,
        old_sha: str,
        new_sha: str,
    ) -> ChangelogResult | None:
        old_short = old_sha[:8]
        new_short = new_sha[:8]
        api_url = (
            f"https://api.github.com/repos/{source.full_name}/compare/{old_short}...{new_short}"
        )
        compare_url = f"{source.repo_url}/compare/{old_short}...{new_short}"
        data = await self._fetch_api_json(session, api_url)
        if not isinstance(data, dict):
            return None
        commits = data.get("commits")
        if not isinstance(commits, list) or not commits:
            return None

        lines = [f"### Changes `{old_short}` → `{new_short}`", ""]
        for commit in reversed(commits[-25:]):
            sha = str(commit.get("sha") or "")[:7]
            msg = str((commit.get("commit") or {}).get("message") or "").splitlines()[0].strip()
            c_url = str(commit.get("html_url") or "")
            if sha and msg:
                lines.append(f"- [`{sha}`]({c_url}) {msg}" if c_url else f"- `{sha}` {msg}")
        lines.extend(["", f"[Full compare on GitHub]({compare_url})"])
        md = "\n".join(lines)
        return ChangelogResult(
            markdown=md,
            summary=f"{len(commits)} commit(s): {old_short} → {new_short}",
            url=compare_url,
            source="github_compare",
        )

    async def _try_recent_commits(
        self,
        session: aiohttp.ClientSession,
        source: GitHubSource,
        *,
        current_version: str | None = None,
        latest_version: str | None = None,
    ) -> ChangelogResult | None:
        """Fallback to recent commits when CHANGELOG.md, Releases, and Compare are absent."""
        # Multi-version packaging repos (e.g. docker-library/python) mix unrelated version
        # branches on HEAD; avoid attributing e.g. 3.16-rc commits to a 3.15-alpine image.
        is_multi_ver_repo = source.owner.lower() == "docker-library" and not source.clean_subpath
        if is_multi_ver_repo:
            return None
        api_url = f"https://api.github.com/repos/{source.full_name}/commits?per_page=8"
        if source.clean_subpath:
            api_url += f"&path={source.clean_subpath}"
        data = await self._fetch_api_json(session, api_url)
        if not isinstance(data, list) or not data:
            return None

        del current_version, latest_version
        lines = [f"### Recent commits on `{source.full_name}`", ""]
        latest_sha = ""
        latest_msg = ""
        for commit in data[:8]:
            if not isinstance(commit, dict):
                continue
            sha = str(commit.get("sha") or "")[:7]
            msg = str((commit.get("commit") or {}).get("message") or "").splitlines()[0].strip()
            c_url = str(commit.get("html_url") or "")
            if sha and msg:
                if not latest_sha:
                    latest_sha, latest_msg = sha, msg
                lines.append(f"- [`{sha}`]({c_url}) {msg}" if c_url else f"- `{sha}` {msg}")
        if not latest_sha:
            return None
        commits_url = (
            f"{source.repo_url}/commits/{source.ref or 'HEAD'}/{source.clean_subpath}"
            if source.clean_subpath
            else f"{source.repo_url}/commits"
        )
        lines.extend(["", f"[View commits on GitHub]({commits_url})"])
        return ChangelogResult(
            markdown="\n".join(lines),
            summary=f"{latest_sha}: {latest_msg}"[:180],
            url=commits_url,
            source="github_commits",
        )
