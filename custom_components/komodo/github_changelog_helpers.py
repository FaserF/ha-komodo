"""GitHub source parsing, version comparison, and markdown changelog extraction helpers."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from .utils import clean_image_name, is_generic_version, normalize_version

try:
    from awesomeversion import AwesomeVersion
except ImportError:  # pragma: no cover - fallback for minimal test envs
    AwesomeVersion = None  # type: ignore[assignment,misc]

_LOGGER = logging.getLogger(__name__)

_MAX_CHANGELOG_CHARS = 12000
_GITHUB_HOST_RE = re.compile(
    r"^(?:git\+)?(?:https?://github\.com/|git@github\.com:)"
    r"(?P<owner>[^/]+)/(?P<repo>[^/#?]+?)(?:\.git)?"
    r"(?:/(?P<kind>tree|blob)/(?P<ref>[^/#?]+)(?:/(?P<subpath>[^#?]*))?)?"
    r"(?:[#?].*)?$",
    re.IGNORECASE,
)
_HEADING_RE = re.compile(
    r"^#{2,3}\s+\[?(?:dev[_-])?v?(?P<ver>\d+(?:\.\d+)+(?:[-._][0-9A-Za-z._-]+)?)\]?(?:\s|$|\()",
    re.MULTILINE,
)
_UNRELEASED_HEADING_RE = re.compile(
    r"(?i)\b(unreleased|tbd|tba|wip|next|20\dx-xx-xx|xxxx-xx-xx|xx-xx)\b"
)
_RESERVED_GITHUB_OWNERS = frozenset(
    {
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
)
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)
_TAG_PREFIX_SPLIT_RE = re.compile(r"^(?:.+?[-_/])?v?(?P<ver>\d+(?:\.\d+)+(?:[-.][0-9A-Za-z.-]+)?)$")


@dataclass(slots=True, frozen=True)
class GitHubSource:
    """Parsed GitHub repository reference with optional monorepo subpath."""

    owner: str
    repo: str
    ref: str | None = None
    subpath: str | None = None

    @property
    def repo_url(self) -> str:
        """Canonical HTTPS repository URL."""
        return f"https://github.com/{self.owner}/{self.repo}"

    @property
    def full_name(self) -> str:
        """Return owner/repo identifier."""
        return f"{self.owner}/{self.repo}"

    @property
    def clean_subpath(self) -> str:
        """Return normalized monorepo subpath without leading/trailing slashes."""
        if not self.subpath:
            return ""
        parts = [p for p in self.subpath.strip("/").split("/") if p]
        if parts and parts[-1].lower() in ("readme.md", "changelog.md", "dockerfile"):
            parts = parts[:-1]
        return "/".join(parts)

    def changelog_candidates(self) -> list[tuple[str, str]]:
        """Return ordered (raw_url, html_url) candidates for CHANGELOG.md."""
        branches: list[str] = []
        if self.ref:
            branches.append(self.ref)
        for fallback in ("main", "master"):
            if fallback not in branches:
                branches.append(fallback)

        sub = self.clean_subpath
        rel_paths = [f"{sub}/CHANGELOG.md", "CHANGELOG.md"] if sub else ["CHANGELOG.md"]

        candidates: list[tuple[str, str]] = []
        for branch in branches:
            for rel in rel_paths:
                raw = f"https://raw.githubusercontent.com/{self.owner}/{self.repo}/{branch}/{rel}"
                html = f"{self.repo_url}/blob/{branch}/{rel}"
                candidates.append((raw, html))
        return candidates


@dataclass(slots=True)
class ChangelogResult:
    """Resolved changelog markdown and metadata."""

    markdown: str
    summary: str | None
    url: str | None
    source: str  # "changelog_md" | "github_releases" | "github_compare"


def parse_github_source(url: str | None) -> GitHubSource | None:
    """Parse a GitHub URL (including monorepo /tree/ or /blob/ paths)."""
    if not url:
        return None
    raw = url.strip()
    if "/pkgs/" in raw.lower():
        return None
    m = _GITHUB_HOST_RE.match(raw)
    if not m:
        return None
    owner = m.group("owner")
    repo = m.group("repo")
    if not owner or not repo or owner.lower() in _RESERVED_GITHUB_OWNERS:
        return None
    ref = m.group("ref")
    subpath = m.group("subpath")
    return GitHubSource(owner=owner, repo=repo, ref=ref, subpath=subpath)


def infer_github_source(
    image: str | None = None,
    labels: dict[str, str] | None = None,
    stack_repo_link: str | None = None,
) -> GitHubSource | None:
    """Best-effort GitHubSource from OCI labels or container registry image ref."""
    del stack_repo_link  # Stack GitOps repo is deployment config, not upstream image source.
    labels = labels or {}
    for key in (
        "org.opencontainers.image.source",
        "org.opencontainers.image.changelog",
        "org.label-schema.vcs-url",
        "org.opencontainers.image.documentation",
        "org.opencontainers.image.url",
    ):
        if val := labels.get(key):
            if src := parse_github_source(val):
                return src

    if image and not image.startswith("sha256:"):
        cleaned = clean_image_name(image).split("@")[0].split(":")[0]
        parts = cleaned.split("/")
        if parts and parts[0] in ("docker.io", "index.docker.io"):
            parts = parts[1:]
        if len(parts) >= 3 and parts[0] in ("ghcr.io", "docker.pkg.github.com"):
            return GitHubSource(owner=parts[1], repo=parts[2])
        if len(parts) >= 3 and parts[0] == "lscr.io" and parts[1] == "linuxserver":
            return GitHubSource(owner="linuxserver", repo=f"docker-{parts[2]}")
    return None


def github_blob_to_raw_url(url: str) -> str | None:
    """Convert a github.com/<owner>/<repo>/blob/<ref>/<path> URL to raw URL."""
    m = re.match(
        r"^https?://github\.com/([^/]+)/([^/]+)/blob/([^/]+)/(.+)$",
        url.strip(),
        re.IGNORECASE,
    )
    if not m:
        return None
    return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}/{m.group(4)}"


def _parse_ver_key(ver: str | None) -> Any:
    """Return comparable version object or None."""
    norm = normalize_version(ver)
    if not norm or is_generic_version(norm):
        return None
    if AwesomeVersion is not None:
        try:
            av = AwesomeVersion(norm)
            if av.valid:
                return av
        except Exception:
            _LOGGER.debug("AwesomeVersion failed to parse %r", norm)
    nums = re.findall(r"\d+", norm)
    if not nums:
        return None
    return tuple(int(n) for n in nums[:5])


def _ver_cmp(a: str, b: str) -> int | None:
    """Compare two versions: -1 if a < b, 0 if equal, 1 if a > b, None if incomparable."""
    ka = _parse_ver_key(a)
    kb = _parse_ver_key(b)
    if ka is None or kb is None:
        return None
    try:
        if ka == kb:
            return 0
        return -1 if ka < kb else 1
    except TypeError:
        return None


def _extract_summary(markdown: str | None, max_len: int = 200) -> str | None:
    """Extract first meaningful line/heading summary."""
    if not markdown:
        return None
    for raw_line in markdown.splitlines():
        line = raw_line.strip().lstrip("#>-* ").strip()
        if line and not line.startswith("http") and not line.startswith("---"):
            return line[: max_len - 3] + "..." if len(line) > max_len else line
    return None


def _truncate_markdown(markdown: str, full_url: str | None) -> str:
    """Cap rendered changelog size cleanly while preserving a link to the full doc."""
    if len(markdown) <= _MAX_CHANGELOG_CHARS:
        return markdown
    cutoff = markdown.rfind("\n", 0, _MAX_CHANGELOG_CHARS - 200)
    if cutoff <= 0:
        cutoff = _MAX_CHANGELOG_CHARS - 200
    footer = f"\n\n---\n\n[View full changelog]({full_url})" if full_url else ""
    return markdown[:cutoff].rstrip() + footer


def extract_changelog_between(
    markdown: str,
    current_version: str | None,
    latest_version: str | None,
    *,
    full_url: str | None = None,
) -> str | None:
    """Extract CHANGELOG.md sections for versions strictly in (current, latest]."""
    if not markdown or not markdown.strip():
        return None

    matches = list(_HEADING_RE.finditer(markdown))
    if not matches:
        return None

    cur_valid = _parse_ver_key(current_version) is not None
    lat_valid = _parse_ver_key(latest_version) is not None

    selected: list[str] = []
    for idx, match in enumerate(matches):
        ver = match.group("ver")
        line_end = markdown.find("\n", match.start())
        heading_line = markdown[match.start() : line_end if line_end != -1 else len(markdown)]
        if _UNRELEASED_HEADING_RE.search(heading_line) and not (
            lat_valid and _ver_cmp(ver, latest_version or "") == 0
        ):
            continue
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown)
        section = markdown[start:end].strip()

        if cur_valid:
            cmp_cur = _ver_cmp(ver, current_version or "")
            if cmp_cur is not None and cmp_cur <= 0:
                continue
        if lat_valid:
            cmp_lat = _ver_cmp(ver, latest_version or "")
            if cmp_lat is not None and cmp_lat > 0:
                continue

        selected.append(section)
        if not cur_valid:
            break

    if not selected and lat_valid:
        for idx, match in enumerate(matches):
            ver = match.group("ver")
            if _ver_cmp(ver, latest_version or "") == 0:
                start = match.start()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(markdown)
                selected.append(markdown[start:end].strip())
                break

    if not selected:
        return None

    combined = "\n\n---\n\n".join(selected)
    return _truncate_markdown(combined, full_url)


def _match_release_tag_version(tag: str, subpath_hint: str | None = None) -> str | None:
    """Extract version from standard or monorepo-prefixed release tag."""
    if not tag:
        return None
    cleaned = tag.strip()
    if subpath_hint:
        hint = subpath_hint.split("/")[-1].lower()
        low = cleaned.lower()
        if any(low.startswith(f"{hint}{sep}") for sep in ("-", "_", "/")):
            m = _TAG_PREFIX_SPLIT_RE.match(cleaned)
            return m.group("ver") if m else None
    m = re.match(r"^v?(\d+(?:\.\d+)+(?:[-.][0-9A-Za-z.-]+)?)$", cleaned)
    if m:
        return m.group(1)
    return None
