"""VCS, changelog, and release URL derivation/validation helpers for Komodo."""

from __future__ import annotations

import asyncio
import re

import aiohttp


def _clean_image_name(img: str | None) -> str:
    """Normalize docker image name by resolving compose variable interpolations."""
    if not img:
        return ""

    def repl(match: re.Match) -> str:
        default_val = match.group(2)
        if default_val is not None:
            return default_val
        return ""

    return re.sub(r"\$\{([^}:]+)(?::-([^}]+))?\}", repl, img).strip()


def parse_vcs_url(url: str | None) -> str | None:
    """Clean and normalize a VCS/source URL into a browsable HTTP(S) repo URL.

    Handles SSH/HTTPS git URLs as well as monorepo /tree/<branch>/<subpath>,
    /blob/<branch>/<path>, and /releases/... URLs.
    """
    if not url:
        return None

    u = url.strip().removeprefix("git+")

    # SSH format: git@github.com:owner/repo(.git)
    ssh_match = re.search(r"git@([^:]+):([^/#?]+)/([^/#?]+?)(?:\.git)?(?:[#?].*)?$", u)
    if ssh_match:
        host, owner, repo = ssh_match.group(1), ssh_match.group(2), ssh_match.group(3)
        return f"https://{host}/{owner}/{repo}"

    # HTTP/HTTPS format: https://host/owner/repo(.git)(/tree/...|/blob/...|/releases/...|#ref)
    if "/pkgs/" in u.lower():
        return None
    http_match = re.search(
        r"https?://([^/#?]+)/([^/#?]+)/([^/#?]+?)(?:\.git)?(?:/(?:tree|blob|releases|commit|compare)/.*|[#?].*|/)?$",
        u,
    )
    if http_match:
        host, owner, repo = http_match.group(1), http_match.group(2), http_match.group(3)
        if host.lower() == "github.com" and owner.lower() in {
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
        }:
            return None
        return f"https://{host}/{owner}/{repo}"

    return None


async def _url_exists(session: aiohttp.ClientSession, url: str) -> bool:
    """Check whether a URL responds without a 4xx/5xx error."""
    try:
        async with asyncio.timeout(5):
            async with session.head(url, allow_redirects=True) as resp:
                if resp.status < 400:
                    return True
                if resp.status == 405:
                    async with session.get(url, allow_redirects=True) as get_resp:
                        return get_resp.status < 400
                return False
    except Exception:
        return False


async def resolve_valid_release_url(
    session: aiohttp.ClientSession,
    url: str | None,
    *,
    image: str | None = None,
    labels: dict[str, str] | None = None,
    stack_repo_link: str | None = None,
) -> str | None:
    """Validate a derived release URL and fall back if it returns 404."""
    if not url:
        return None

    # Only probe GitHub release tag URLs that may have been guessed with a 'v' prefix
    # or for repos that do not publish GitHub releases per tag (e.g. nginx/docker-nginx).
    tag_match = re.match(r"^(https://github\.com/[^/]+/[^/]+)/releases/tag/(.+)$", url)
    if not tag_match:
        return url

    if await _url_exists(session, url):
        return url

    repo_url, tag = tag_match.group(1), tag_match.group(2)
    if tag.startswith("v"):
        no_v_url = f"{repo_url}/releases/tag/{tag.removeprefix('v')}"
        if await _url_exists(session, no_v_url):
            return no_v_url

    # Fall back to explicit OCI project URL, registry tags page, or repository root.
    if labels:
        for key in ("org.opencontainers.image.changelog", "org.opencontainers.image.url"):
            if candidate := labels.get(key):
                candidate = candidate.strip()
                if candidate.startswith("http") and candidate != url:
                    return candidate

    if registry_url := derive_changelog_url(
        image=image, labels=None, stack_repo_link=stack_repo_link, version=None
    ):
        return registry_url

    return repo_url


def derive_changelog_url(
    image: str | None,
    labels: dict[str, str] | None = None,
    stack_repo_link: str | None = None,
    version: str | None = None,
) -> str | None:
    """Dynamically derive the best changelog or release URL for any container image or stack.

    Supports GitHub releases/tags, GitLab, Bitbucket, Docker Hub, LinuxServer.io, and Git providers.
    Never hardcoded to specific projects; dynamically works across registries and repositories.
    """
    labels = labels or {}

    # Candidate 1: Direct changelog/release label
    for key in (
        "org.opencontainers.image.changelog",
        "org.opencontainers.image.documentation",
        "org.opencontainers.image.url",
    ):
        val = labels.get(key)
        if val:
            val_clean = val.strip()
            if any(term in val_clean.lower() for term in ("release", "changelog", "tags")):
                return val_clean

    # Candidate 2: VCS source repository label (OCI standard or label-schema)
    del stack_repo_link  # Stack GitOps repo is deployment config, not upstream image source.
    source_candidate = labels.get("org.opencontainers.image.source") or labels.get(
        "org.label-schema.vcs-url"
    )
    if isinstance(source_candidate, str) and source_candidate.strip():
        tree_match = re.match(
            r"^(https?://github\.com/[^/]+/[^/]+)/tree/([^/#?]+)/([^#?]+?)/?$",
            source_candidate.strip(),
            re.IGNORECASE,
        )
        if tree_match:
            repo_root, branch, subpath = (
                tree_match.group(1),
                tree_match.group(2),
                tree_match.group(3).strip("/"),
            )
            return f"{repo_root}/blob/{branch}/{subpath}/CHANGELOG.md"
        clean_vcs = parse_vcs_url(source_candidate)
        if clean_vcs:
            if "github.com" in clean_vcs:
                if version:
                    v_clean = re.sub(r"\s*[\(\[].*?[\)\]]", "", version).strip()
                    if v_clean and v_clean.lower() not in (
                        "0",
                        "update available",
                        "unknown",
                        "none",
                        "null",
                        "main",
                        "master",
                    ):
                        if re.match(r"^[0-9a-f]{7,40}$", v_clean.lower()):
                            return f"{clean_vcs}/commit/{v_clean}"
                        tag_candidate = v_clean.removeprefix("v")
                        return f"{clean_vcs}/releases/tag/v{tag_candidate}"
                return f"{clean_vcs}/releases"
            if "gitlab.com" in clean_vcs:
                return f"{clean_vcs}/-/releases"
            return clean_vcs

    # Candidate 3: General project URL label
    if proj_url := labels.get("org.opencontainers.image.url"):
        clean_url = proj_url.strip()
        if clean_url.startswith("http"):
            return clean_url

    # Candidate 4: Registry-based repository link (Docker Hub, GHCR, LSCR, Quay)
    if image and not image.startswith("sha256:"):
        cleaned_img = _clean_image_name(image).split("@")[0].split(":")[0]
        if "/" in cleaned_img:
            parts = cleaned_img.split("/")
            if parts[0] in ("docker.io", "index.docker.io"):
                parts = parts[1:]
            if parts[0] == "ghcr.io" and len(parts) >= 3:
                owner, repo = parts[1], parts[2]
                return f"https://github.com/{owner}/{repo}/releases"
            if parts[0] == "lscr.io" and len(parts) >= 3 and parts[1] == "linuxserver":
                return f"https://github.com/linuxserver/docker-{parts[2]}/releases"
            if parts[0] == "quay.io" and len(parts) >= 3:
                return f"https://quay.io/repository/{parts[1]}/{parts[2]}"
            if parts[0] == "docker.pkg.github.com" and len(parts) >= 3:
                return f"https://github.com/{parts[1]}/{parts[2]}/releases"
            if len(parts) == 2 and "." not in parts[0] and ":" not in parts[0]:
                return f"https://hub.docker.com/r/{parts[0]}/{parts[1]}/tags"
            if len(parts) == 1:
                return f"https://hub.docker.com/_/{parts[0]}/tags"
        elif cleaned_img:
            return f"https://hub.docker.com/_/{cleaned_img}/tags"

    return None
