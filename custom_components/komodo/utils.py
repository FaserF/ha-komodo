import asyncio
import ipaddress
import re
from typing import TYPE_CHECKING

import aiohttp
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from komodo_api.lib import KomodoClient
from komodo_api.types import GetUpdate, Update, UpdateStatus

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import KomodoCoordinator
    from .data.action import KomodoAction
    from .data.build import KomodoBuild
    from .data.procedure import KomodoProcedure
    from .data.stack import KomodoStack

import logging

_LOGGER = logging.getLogger(__name__)

# DeviceInfo accepts via_device_id (replacing the deprecated via_device) since HA 2026.8.
_SUPPORTS_VIA_DEVICE_ID = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 8)


def create_komodo_main_device_info(
    entry_id: str,
    coordinator: "KomodoCoordinator",
) -> DeviceInfo:
    """Create device info for the central Komodo Core device."""
    return DeviceInfo(
        identifiers={(DOMAIN, entry_id)},
        name="Komodo",
        manufacturer="Komodo",
        model="Fleet Controller",
        sw_version=coordinator.komodo_version,
        configuration_url=coordinator.host_url,
    )


def create_stack_device_info(
    stack: "KomodoStack",
    server_device_ids: dict[str, str],
    base_url: str | None = None,
) -> DeviceInfo:
    """Create device info for a stack, linked to the device of its server if assigned."""
    config_url = f"{base_url.rstrip('/')}/stacks/{stack.id}" if base_url else None
    sw_ver = None
    if stack.deployed_hash:
        sw_ver = stack.deployed_hash[:8]
    elif stack.branch and stack.branch.lower() not in (
        "main",
        "master",
        "head",
        "trunk",
        "default",
    ):
        sw_ver = stack.branch
    via_kwargs: dict[str, str | tuple[str, str]] = {}
    if stack.server_id:
        if not _SUPPORTS_VIA_DEVICE_ID:
            via_kwargs["via_device"] = (DOMAIN, stack.server_id)
        elif (server_device_id := server_device_ids.get(stack.server_id)) is not None:
            via_kwargs["via_device_id"] = server_device_id
    return DeviceInfo(
        identifiers={(DOMAIN, stack.id)},
        name=stack.name,
        manufacturer="Komodo",
        sw_version=sw_ver,
        configuration_url=config_url,
        **via_kwargs,  # type: ignore[typeddict-item]
    )


def create_build_device_info(
    build: "KomodoBuild",
    base_url: str | None = None,
) -> DeviceInfo:
    """Create device info for a build pipeline."""
    config_url = f"{base_url.rstrip('/')}/builds/{build.id}" if base_url else None
    sw_ver = None
    if build.version and build.version.lower() not in (
        "main",
        "master",
        "head",
        "trunk",
        "default",
    ):
        sw_ver = build.version
    elif build.built_hash:
        sw_ver = build.built_hash[:8]
    return DeviceInfo(
        identifiers={(DOMAIN, f"build_{build.id}")},
        name=f"Build {build.name}",
        manufacturer="Komodo",
        model="CI/CD Build Pipeline",
        sw_version=sw_ver,
        configuration_url=config_url,
    )


def create_procedure_device_info(
    procedure: "KomodoProcedure",
    base_url: str | None = None,
) -> DeviceInfo:
    """Create device info for a procedure."""
    config_url = f"{base_url.rstrip('/')}/procedures/{procedure.id}" if base_url else None
    return DeviceInfo(
        identifiers={(DOMAIN, f"procedure_{procedure.id}")},
        name=f"Procedure {procedure.name}",
        manufacturer="Komodo",
        model="Procedure Runbook",
        configuration_url=config_url,
    )


def create_action_device_info(
    action: "KomodoAction",
    base_url: str | None = None,
) -> DeviceInfo:
    """Create device info for an action."""
    config_url = f"{base_url.rstrip('/')}/actions/{action.id}" if base_url else None
    return DeviceInfo(
        identifiers={(DOMAIN, f"action_{action.id}")},
        name=f"Action {action.name}",
        manufacturer="Komodo",
        model="Action Command",
        configuration_url=config_url,
    )


def fix_host(host: str) -> str:
    """Normalize the host by adding a protocol."""

    host = host.rstrip("/")

    # If already has a protocol scheme, return as-is
    if host.startswith(("http://", "https://")):
        return host

    try:
        ipaddress.ip_address(host)
        return f"http://{host}"
    except ValueError:
        return f"https://{host}"


async def wait_for_completion(client: KomodoClient, update: Update, title: str) -> Update:
    while update.status != UpdateStatus.COMPLETE:
        await asyncio.sleep(1)
        update = await client.read.getUpdate(GetUpdate(id=update.id.oid))

    if update.success:
        _LOGGER.info("%s successful", title)
    else:
        logs = "\n".join(f"[{log.stage}] {log.stderr} {log.stdout}".strip() for log in update.logs)
        _LOGGER.error("%s failed. Logs:\n%s", title, logs)
        raise HomeAssistantError(f"{title} failed:\n{logs}")
    return update


_DOCKER_SIZE_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_DOCKER_SIZE_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([a-zA-Z]+)\s*$")


def parse_docker_size(text: str | None) -> float | None:
    """Parse a docker stats size like '12.5MiB' or '1.2kB' into bytes."""
    if not text:
        return None
    match = _DOCKER_SIZE_RE.match(text)
    if match is None:
        return None
    factor = _DOCKER_SIZE_UNITS.get(match.group(2).lower())
    if factor is None:
        return None
    return float(match.group(1)) * factor


def parse_docker_percent(text: str | None) -> float | None:
    """Parse a docker stats percentage like '1.23%' into a float."""
    if not text:
        return None
    try:
        return float(text.strip().rstrip("%"))
    except ValueError:
        return None


def split_docker_pair(text: str | None) -> tuple[str | None, str | None]:
    """Split a docker stats pair like '1.2kB / 3.4MB' into its two halves."""
    if not text:
        return None, None
    parts = text.split("/")
    if len(parts) != 2:
        return None, None
    return parts[0].strip(), parts[1].strip()


def clean_image_name(img: str | None) -> str:
    """Normalize docker image name by resolving compose variable interpolations."""
    if not img:
        return ""

    # Resolve compose variable patterns like ${VAR:-default} or ${VAR}
    def repl(match: re.Match) -> str:
        default_val = match.group(2)
        if default_val is not None:
            return default_val
        return ""

    cleaned = re.sub(r"\$\{([^}:]+)(?::-([^}]+))?\}", repl, img)
    return cleaned.strip()


_GENERIC_VERSION_TOKENS: frozenset[str] = frozenset(
    {
        "0",
        "update available",
        "unknown",
        "none",
        "null",
        "latest",
        "stable",
        "nightly",
        "edge",
        "dev",
        "snapshot",
        "canary",
        "master",
        "main",
        "head",
        "trunk",
        "default",
    }
)


def is_generic_version(version: str | None) -> bool:
    """Return True when a version string is missing, a placeholder, or a mutable branch tag."""
    if not version:
        return True
    v = version.strip().lower()
    if not v or v in _GENERIC_VERSION_TOKENS:
        return True
    return v.endswith(" (update available)")


def extract_revision_from_labels(labels: dict[str, str] | None) -> str | None:
    """Extract a short commit SHA from standard OCI revision labels."""
    if not labels:
        return None
    for key in ("org.opencontainers.image.revision", "org.label-schema.vcs-ref"):
        if val := labels.get(key):
            sha = val.strip()
            if re.match(r"^[0-9a-f]{7,40}$", sha, re.IGNORECASE):
                return sha[:8].lower()
    return None


def _extract_app_specific_label_version(labels: dict[str, str]) -> str | None:
    """Return app-prefixed '*.version' label values (e.g. 'c4ai.version') when present."""
    ignored_prefixes = (
        "org.opencontainers.",
        "org.label-schema.",
        "com.docker.",
        "io.buildah.",
        "io.containerd.",
        "org.python.",
        "org.node.",
    )
    for key, raw_val in labels.items():
        low = key.strip().lower()
        if not low.endswith(".version"):
            continue
        if any(low.startswith(prefix) for prefix in ignored_prefixes):
            continue
        if low in ("image.version", "io.hass.version"):
            continue
        val = str(raw_val or "").strip()
        if val and not is_generic_version(val) and re.search(r"\d", val):
            return val
    return None


def extract_version_from_labels(labels: dict[str, str] | None) -> str | None:
    """Extract a software version from standard container labels.

    Prefers OCI and app-specific '<app>.version' labels over generic 'version: 1.0'
    stubs, and ignores placeholder values and mutable branch tags.
    """
    if not labels:
        return None

    # Priority 1: standard OCI / HA addon version labels
    for key in (
        "org.opencontainers.image.version",
        "io.hass.version",
        "org.label-schema.version",
        "image.version",
    ):
        if val := labels.get(key):
            val = val.strip()
            if val and not is_generic_version(val):
                return val

    # Priority 2: app-specific '*.version' (e.g. 'c4ai.version=0.9.7' beats generic 'version=1.0')
    if app_ver := _extract_app_specific_label_version(labels):
        return app_ver

    # Priority 3: generic 'version' label
    if val := labels.get("version"):
        val = val.strip()
        if val and not is_generic_version(val):
            return val

    # Priority 4: LinuxServer.io build_version format
    if bv := labels.get("build_version"):
        m = re.search(r"version:-\s*([^\s]+)", bv, re.IGNORECASE)
        if m:
            val = m.group(1).strip()
            if val and not is_generic_version(val):
                return val

    return None


def extract_version_from_env(env: list[str] | None, service_name: str | None = None) -> str | None:
    """Extract software version from container environment variables."""
    if not env:
        return None

    env_dict: dict[str, str] = {}
    for item in env:
        if "=" in item:
            k, v = item.split("=", 1)
            env_dict[k.strip()] = v.strip()

    norm_service = (service_name or "").upper().replace("-", "_")

    # Service-specific matches (e.g. DOCKER_VERSION for dind, REDIS_VERSION for redis)
    if norm_service in ("DIND", "DOCKER") and (ver := env_dict.get("DOCKER_VERSION")):
        return ver

    exact_keys = (
        "APP_VERSION",
        "APPLICATION_VERSION",
        f"{norm_service}_VERSION",
        "VERSION",
        "RELEASE",
        "IMAGE_VERSION",
    )
    for key in exact_keys:
        if ver := env_dict.get(key):
            ver = ver.strip()
            if ver and ver != "0":
                return ver

    # Fallback to any *_VERSION variable with a semver-like value
    ignored_tools = (
        "BUILDX",
        "COMPOSE",
        "INIT",
        "CLI",
        "WRAPPER",
        "ANTIGRAVITY",
        "TOKRIM",
        "NODE",
        "PYTHON",
        "NPM",
        "UV",
        "PIP",
        "GO",
        "RUST",
    )
    for k, v in env_dict.items():
        k_upper = k.upper()
        if k_upper.endswith("_VERSION") and not any(tool in k_upper for tool in ignored_tools):
            v_clean = v.strip()
            if v_clean and v_clean != "0" and re.search(r"^\d+(\.\d+)+", v_clean):
                return v_clean

    return None


def extract_version_from_image_tag(image: str | None) -> str | None:
    """Extract a version tag from an image reference if not a generic floating tag."""
    if not image or image.startswith("sha256:"):
        return None

    # Strip digest if present
    repo_and_tag = image.split("@")[0]
    if ":" not in repo_and_tag:
        return None

    tag = repo_and_tag.split(":")[-1].strip()
    if not tag or is_generic_version(tag):
        return None

    return tag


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
    http_match = re.search(
        r"https?://([^/#?]+)/([^/#?]+)/([^/#?]+?)(?:\.git)?(?:/(?:tree|blob|releases|commit|compare)/.*|[#?].*|/)?$",
        u,
    )
    if http_match:
        host, owner, repo = http_match.group(1), http_match.group(2), http_match.group(3)
        return f"https://{host}/{owner}/{repo}"

    return None


_IMAGE_VARIANT_RE = re.compile(
    r"-(?:alpine[\d.]*|slim|bookworm|bullseye|buster|trixie|jammy|noble|focal|dind|rootless|nonroot|distroless|ls\d+)(?:-[a-z0-9.]+)*$",
    re.IGNORECASE,
)


def normalize_version(version: str | None) -> str:
    """Normalize a version string for equivalence comparison."""
    if not version:
        return ""
    cleaned = re.sub(r"\s*[\(\[].*?[\)\]]", "", version).strip()
    cleaned = cleaned.lstrip("vV")
    return _IMAGE_VARIANT_RE.sub("", cleaned).lower()


def versions_match(v1: str | None, v2: str | None) -> bool:
    """Return True when two version strings represent the same base version."""
    n1 = normalize_version(v1)
    n2 = normalize_version(v2)
    return bool(n1 and n2 and n1 == n2)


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
            # If documentation/url points directly to a changelog or release
            if any(term in val_clean.lower() for term in ("release", "changelog", "tags")):
                return val_clean

    # Candidate 2: VCS source repository label (OCI standard or label-schema)
    source_candidate = (
        labels.get("org.opencontainers.image.source")
        or labels.get("org.label-schema.vcs-url")
        or stack_repo_link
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

    # Candidate 4: Registry-based repository link (Docker Hub, GHCR, Quay)
    if image and not image.startswith("sha256:"):
        cleaned_img = clean_image_name(image).split("@")[0].split(":")[0]
        if "/" in cleaned_img:
            parts = cleaned_img.split("/")
            # ghcr.io/owner/repo
            if parts[0] == "ghcr.io" and len(parts) >= 3:
                owner, repo = parts[1], parts[2]
                return f"https://github.com/{owner}/{repo}/releases"
            # quay.io/owner/repo
            if parts[0] == "quay.io" and len(parts) >= 3:
                return f"https://quay.io/repository/{parts[1]}/{parts[2]}"
            # gcr.io or docker.pkg.github.com
            if parts[0] == "docker.pkg.github.com" and len(parts) >= 3:
                return f"https://github.com/{parts[1]}/{parts[2]}/releases"
            # Docker Hub user/repo
            if len(parts) == 2 and "." not in parts[0] and ":" not in parts[0]:
                return f"https://hub.docker.com/r/{parts[0]}/{parts[1]}/tags"
        elif cleaned_img:
            # Official Docker Hub image (e.g. nginx, redis, docker)
            return f"https://hub.docker.com/_/{cleaned_img}/tags"

    return None
