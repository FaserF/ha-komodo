"""Lightweight async OCI Distribution v2 registry probe.

Fetches manifest digests (index + platform manifest), OCI labels, and container
Config.Env (e.g. APP_VERSION, DOCKER_VERSION) from GHCR, Docker Hub, Quay,
LinuxServer (lscr.io), and compatible OCI registries.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

import aiohttp

from .utils import clean_image_name

_LOGGER = logging.getLogger(__name__)

_ACCEPT_MANIFEST = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json, "
    "application/vnd.docker.distribution.manifest.v2+json"
)
_WWW_AUTH_PARAM_RE = re.compile(r'([a-zA-Z]+)="([^"]*)"')
_DEFAULT_CACHE_TTL = 3600
_NEGATIVE_CACHE_TTL = 120


def normalize_arch(arch: str | None) -> str:
    """Normalize CPU architecture strings to OCI platform arch ('amd64'/'arm64')."""
    low = (arch or "").strip().lower()
    if low in ("aarch64", "arm64", "armv8", "armv8l"):
        return "arm64"
    if low in ("x86_64", "amd64", "x64"):
        return "amd64"
    if "arm" in low:
        return "arm64"
    return "amd64"


def short_digest(digest: str | None, length: int = 8) -> str | None:
    """Return compact 'sha256:<hex>' prefix for human-readable version comparison."""
    if not digest:
        return None
    raw = digest.strip()
    if "@sha256:" in raw:
        raw = raw.split("@sha256:", 1)[1]
    elif raw.startswith("sha256:"):
        raw = raw.split(":", 1)[1]
    hex_part = raw.strip().lower()
    if len(hex_part) >= 7 and all(c in "0123456789abcdef" for c in hex_part[:7]):
        return f"sha256:{hex_part[:length]}"
    return None


@dataclass(slots=True)
class RegistryImageRef:
    """Parsed OCI image reference."""

    registry: str
    api_host: str
    repository: str
    tag: str
    original: str


@dataclass(slots=True)
class RegistryImageInfo:
    """Remote OCI image metadata returned by a registry probe."""

    ref: RegistryImageRef
    index_digest: str | None = None
    platform_digest: str | None = None
    created: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    env: list[str] = field(default_factory=list)

    @property
    def digests(self) -> set[str]:
        """Return all known remote digests (index and platform manifest)."""
        return {d for d in (self.index_digest, self.platform_digest) if d}

    @property
    def best_short_digest(self) -> str | None:
        """Return preferred short digest ('sha256:xxxxxxxx')."""
        return short_digest(self.platform_digest or self.index_digest)


def parse_registry_image(image: str | None) -> RegistryImageRef | None:
    """Parse an image reference into registry host, API host, repo, and tag."""
    if not image:
        return None
    cleaned = clean_image_name(image).split("@")[0].strip()
    if not cleaned or cleaned.startswith("sha256:"):
        return None

    # Split tag carefully (registry may contain a port)
    last_slash = cleaned.rfind("/")
    last_colon = cleaned.rfind(":")
    if last_colon > last_slash:
        repo_part = cleaned[:last_colon]
        tag = cleaned[last_colon + 1 :].strip() or "latest"
    else:
        repo_part = cleaned
        tag = "latest"

    if "/" not in repo_part:
        registry = "docker.io"
        api_host = "registry-1.docker.io"
        repository = f"library/{repo_part}"
    else:
        first, rest = repo_part.split("/", 1)
        if "." in first or ":" in first or first == "localhost":
            registry = first.lower()
            api_host = "registry-1.docker.io" if registry == "docker.io" else registry
            repository = rest
        else:
            registry = "docker.io"
            api_host = "registry-1.docker.io"
            repository = repo_part

    if not repository:
        return None
    return RegistryImageRef(
        registry=registry,
        api_host=api_host,
        repository=repository,
        tag=tag,
        original=cleaned,
    )


def _extract_local_digest_hashes(digests: list[str] | None) -> set[str]:
    """Normalize local RepoDigests entries ('repo@sha256:...') to bare 'sha256:...'."""
    result: set[str] = set()
    for d in digests or []:
        if not d:
            continue
        if "@sha256:" in d:
            result.add("sha256:" + d.split("@sha256:", 1)[1].strip())
        elif d.startswith("sha256:"):
            result.add(d.strip())
    return result


class RegistryProbeClient:
    """Cached async OCI Distribution v2 client."""

    def __init__(
        self, cache_ttl: int = _DEFAULT_CACHE_TTL, negative_cache_ttl: int = _NEGATIVE_CACHE_TTL
    ) -> None:
        self.cache_ttl = cache_ttl
        self.negative_cache_ttl = negative_cache_ttl
        self._info_cache: dict[str, tuple[float, RegistryImageInfo | None]] = {}
        self._token_cache: dict[str, tuple[float, str]] = {}
        self._dockerhub_source_cache: dict[str, tuple[float, str | None]] = {}

    def _cache_key(self, ref: RegistryImageRef, arch: str) -> str:
        return f"{ref.api_host}/{ref.repository}:{ref.tag}:{arch}"

    def invalidate(self, image: str | None) -> None:
        """Drop cached entries matching an image reference."""
        ref = parse_registry_image(image)
        if not ref:
            return
        prefix = f"{ref.api_host}/{ref.repository}:{ref.tag}:"
        for k in list(self._info_cache):
            if k.startswith(prefix):
                self._info_cache.pop(k, None)

    async def _fetch_bearer_token(
        self, session: aiohttp.ClientSession, ref: RegistryImageRef, www_auth: str
    ) -> str | None:
        params = dict(_WWW_AUTH_PARAM_RE.findall(www_auth))
        realm = params.get("realm")
        if not realm:
            return None
        token_key = f"{realm}|{params.get('service', '')}|{ref.repository}"
        now = time.monotonic()
        cached = self._token_cache.get(token_key)
        if cached and now < cached[0]:
            return cached[1]

        query: dict[str, str] = {}
        if service := params.get("service"):
            query["service"] = service
        query["scope"] = params.get("scope") or f"repository:{ref.repository}:pull"

        try:
            async with session.get(
                realm,
                params=query,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    return None
                data: dict[str, Any] = await resp.json()
                token = data.get("token") or data.get("access_token")
                if not token:
                    return None
                expires_in = int(data.get("expires_in") or 300)
                self._token_cache[token_key] = (now + max(60, expires_in - 30), str(token))
                return str(token)
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.debug("Registry token fetch failed for %s: %s", ref.original, err)
            return None

    async def _get_with_auth(
        self,
        session: aiohttp.ClientSession,
        ref: RegistryImageRef,
        url: str,
        *,
        accept: str,
        token: str | None = None,
    ) -> tuple[aiohttp.ClientResponse | None, bytes, str | None]:
        """Issue GET with automatic anonymous OCI Bearer token negotiation."""
        headers = {"Accept": accept}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            async with session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 401 and not token:
                    www_auth = resp.headers.get("WWW-Authenticate", "")
                    if new_token := await self._fetch_bearer_token(session, ref, www_auth):
                        return await self._get_with_auth(
                            session, ref, url, accept=accept, token=new_token
                        )
                    return resp, b"", None
                body = await resp.read()
                return resp, body, token
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Registry GET failed for %s: %s", url, err)
            return None, b"", token

    async def _head_digest(
        self,
        session: aiohttp.ClientSession,
        ref: RegistryImageRef,
        *,
        token: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Return (digest, token) via lightweight manifest HEAD request."""
        url = f"https://{ref.api_host}/v2/{ref.repository}/manifests/{ref.tag}"
        headers = {"Accept": _ACCEPT_MANIFEST}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with session.head(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 401 and not token:
                    www_auth = resp.headers.get("WWW-Authenticate", "")
                    if new_token := await self._fetch_bearer_token(session, ref, www_auth):
                        return await self._head_digest(session, ref, token=new_token)
                    return None, None
                if resp.status != 200:
                    return None, token
                return resp.headers.get("Docker-Content-Digest"), token
        except (TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Registry HEAD failed for %s: %s", url, err)
            return None, token

    async def fetch_image_info(
        self,
        session: aiohttp.ClientSession,
        image: str | None,
        *,
        preferred_arch: str = "amd64",
        force: bool = False,
    ) -> RegistryImageInfo | None:
        """Fetch remote index/platform digests, OCI labels, and Config.Env."""
        ref = parse_registry_image(image)
        if not ref:
            return None

        key = self._cache_key(ref, normalize_arch(preferred_arch))
        now = time.monotonic()
        if not force and (cached := self._info_cache.get(key)):
            ttl = self.cache_ttl if cached[1] is not None else self.negative_cache_ttl
            if (now - cached[0]) < ttl:
                return cached[1]

        manifest_url = f"https://{ref.api_host}/v2/{ref.repository}/manifests/{ref.tag}"
        resp, raw, token = await self._get_with_auth(
            session, ref, manifest_url, accept=_ACCEPT_MANIFEST
        )
        if resp is None or resp.status != 200 or not raw:
            self._info_cache[key] = (now, None)
            return None

        import json

        try:
            manifest = json.loads(raw)
        except ValueError:
            self._info_cache[key] = (now, None)
            return None

        top_digest = resp.headers.get("Docker-Content-Digest")
        info = RegistryImageInfo(ref=ref, index_digest=top_digest)

        config_digest: str | None = None
        if isinstance(manifest.get("manifests"), list) and manifest["manifests"]:
            entries = manifest["manifests"]
            chosen = next(
                (
                    e
                    for e in entries
                    if (e.get("platform") or {}).get("os") == "linux"
                    and (e.get("platform") or {}).get("architecture")
                    == normalize_arch(preferred_arch)
                ),
                None,
            ) or next(
                (e for e in entries if (e.get("platform") or {}).get("os") == "linux"),
                entries[0],
            )
            info.platform_digest = chosen.get("digest")
            if info.platform_digest:
                pm_url = (
                    f"https://{ref.api_host}/v2/{ref.repository}/manifests/{info.platform_digest}"
                )
                pm_accept = chosen.get("mediaType") or "application/vnd.oci.image.manifest.v1+json"
                pm_resp, pm_raw, token = await self._get_with_auth(
                    session, ref, pm_url, accept=pm_accept, token=token
                )
                if pm_resp is not None and pm_resp.status == 200 and pm_raw:
                    try:
                        pm_data = json.loads(pm_raw)
                        config_digest = (pm_data.get("config") or {}).get("digest")
                    except ValueError:
                        config_digest = None
        else:
            info.platform_digest = top_digest
            config_digest = (manifest.get("config") or {}).get("digest")

        if config_digest:
            blob_url = f"https://{ref.api_host}/v2/{ref.repository}/blobs/{config_digest}"
            blob_resp, blob_raw, _ = await self._get_with_auth(
                session,
                ref,
                blob_url,
                accept="application/vnd.oci.image.config.v1+json",
                token=token,
            )
            if blob_resp is not None and blob_resp.status == 200 and blob_raw:
                try:
                    blob_json = json.loads(blob_raw)
                    if isinstance(blob_json.get("created"), str):
                        info.created = blob_json["created"]
                    cfg_data = blob_json.get("config") or {}
                    raw_labels = cfg_data.get("Labels")
                    if isinstance(raw_labels, dict):
                        info.labels = {str(k): str(v) for k, v in raw_labels.items()}
                    raw_env = cfg_data.get("Env")
                    if isinstance(raw_env, list):
                        info.env = [str(item) for item in raw_env]
                except ValueError:
                    _LOGGER.debug("Invalid config blob JSON for %s", ref.original)

        self._info_cache[key] = (now, info)
        return info

    async def fetch_dockerhub_source_url(
        self, session: aiohttp.ClientSession, image: str | None
    ) -> str | None:
        """Best-effort lookup of a GitHub repository URL from Docker Hub metadata."""
        ref = parse_registry_image(image)
        if not ref or ref.registry != "docker.io":
            return None
        now = time.monotonic()
        cached = self._dockerhub_source_cache.get(ref.repository)
        if cached and (now - cached[0]) < (
            self.cache_ttl if cached[1] else self.negative_cache_ttl
        ):
            return cached[1]

        url = f"https://hub.docker.com/v2/repositories/{ref.repository}/"
        found: str | None = None
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    blob = f"{data.get('description', '')}\n{data.get('full_description', '')}"
                    reserved = {
                        "orgs",
                        "users",
                        "sponsors",
                        "features",
                        "marketplace",
                        "topics",
                        "settings",
                        "user-attachments",
                        "about",
                        "security",
                        "explore",
                        "pricing",
                        "login",
                        "join",
                    }
                    for m in re.finditer(
                        r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", blob
                    ):
                        repo_slug = m.group(1).rstrip(").,;\"'").removesuffix(".git")
                        owner = repo_slug.split("/", 1)[0].lower()
                        if owner in reserved:
                            continue
                        found = f"https://github.com/{repo_slug}"
                        break
        except (TimeoutError, aiohttp.ClientError, ValueError) as err:
            _LOGGER.debug("Docker Hub source lookup failed for %s: %s", ref.repository, err)
        self._dockerhub_source_cache[ref.repository] = (now, found)
        return found

    async def digest_differs(
        self,
        session: aiohttp.ClientSession,
        image: str | None,
        local_digests: list[str] | None,
        *,
        preferred_arch: str = "amd64",
    ) -> tuple[bool, RegistryImageInfo | None]:
        """Return (has_update, remote_info) by comparing local RepoDigests vs remote."""
        local_hashes = _extract_local_digest_hashes(local_digests)
        if not local_hashes:
            return False, None

        ref = parse_registry_image(image)
        if not ref:
            return False, None

        info = await self.fetch_image_info(session, image, preferred_arch=preferred_arch)
        if info is None or not info.digests:
            return False, info

        if local_hashes & info.digests:
            return False, info
        return True, info
