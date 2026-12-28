import asyncio
import ipaddress
import re
from typing import TYPE_CHECKING

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from komodo_api.lib import KomodoClient
from komodo_api.types import GetUpdate, Update, UpdateStatus

from .const import DOMAIN
from .utils_urls import (
    _url_exists,
    derive_changelog_url,
    parse_vcs_url,
    resolve_valid_release_url,
)

__all__ = [
    "_url_exists",
    "derive_changelog_url",
    "parse_vcs_url",
    "resolve_valid_release_url",
]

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


async def wait_for_completion(
    client: KomodoClient,
    update: Update,
    title: str,
    *,
    timeout: float = 600.0,
) -> Update:
    deadline = asyncio.get_running_loop().time() + timeout
    while update.status != UpdateStatus.COMPLETE:
        if asyncio.get_running_loop().time() >= deadline:
            raise HomeAssistantError(f"{title} timed out after {int(timeout)}s")
        await asyncio.sleep(1)
        update = await client.read.getUpdate(GetUpdate(id=update.id.oid))

    if update.success:
        _LOGGER.info("%s successful", title)
    else:
        raw_logs = "\n".join(
            f"[{log.stage}] {log.stderr} {log.stdout}".strip() for log in update.logs
        )
        clean_logs = re.sub(r"<[^>]+>", "", raw_logs).strip()
        _LOGGER.error("%s failed. Logs:\n%s", title, clean_logs)
        raise HomeAssistantError(f"{title} failed:\n{clean_logs}")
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


_IMAGE_VARIANT_RE = re.compile(
    r"-(?:alpine[\d.]*|slim|bookworm|bullseye|buster|trixie|jammy|noble|focal|dind|rootless|nonroot|distroless)(?:-[a-z0-9.]+)*$",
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
