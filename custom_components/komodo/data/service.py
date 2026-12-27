from typing import Any

from komodo_api.types import (
    ContainerListItem,
    ContainerStateStatusEnum,
    ContainerStats,
    StackServiceWithUpdate,
)
from releaseprobe import UpdateCheck
from releaseprobe.changelog import ReleaseNote

from ..utils import (
    clean_image_name,
    derive_changelog_url,
    extract_revision_from_labels,
    extract_version_from_env,
    extract_version_from_image_tag,
    extract_version_from_labels,
    is_generic_version,
    parse_docker_percent,
    parse_docker_size,
    split_docker_pair,
)


def _format_release_notes(notes: list[ReleaseNote]) -> str:
    """Render pending release notes as markdown, newest first."""
    sections = []
    for note in reversed(notes):
        header = f"## {note.name or note.version}"
        if note.url:
            header += f"\n{note.url}"
        sections.append(f"{header}\n\n{note.body or ''}".strip())
    return "\n\n---\n\n".join(sections)


class KomodoUpdateInfo:
    """Update information for a service."""

    current_version: str
    new_version: str
    info_updated_at: float
    release_summary: str | None
    release_url: str | None
    release_notes: str | None
    current_revision: str | None
    latest_revision: str | None
    source_url: str | None
    latest_digest: str | None
    installed_digest: str | None
    latest_created_at: str | None
    changelog_source: str | None
    update_source: str

    def __init__(
        self,
        updated_at: float,
        current_version: str = "0",
        new_version: str = "update available",
        *,
        update_source: str = "komodo",
    ):
        self.current_version = current_version
        self.new_version = new_version
        self.info_updated_at = updated_at
        self.release_summary = None
        self.release_url = None
        self.release_notes = None
        self.current_revision = None
        self.latest_revision = None
        self.source_url = None
        self.latest_digest = None
        self.installed_digest = None
        self.latest_created_at = None
        self.changelog_source = None
        self.update_source = update_source

    def apply_labels(self, labels: dict[str, str]) -> None:
        """Extract current version, revision, and source URL from container labels."""
        version = extract_version_from_labels(labels)
        self.current_version = version or "0"
        if rev := extract_revision_from_labels(labels):
            self.current_revision = rev
        for key in (
            "org.opencontainers.image.source",
            "org.label-schema.vcs-url",
            "org.opencontainers.image.url",
        ):
            if val := labels.get(key):
                if val.strip().startswith(("http://", "https://", "git@")):
                    self.source_url = val.strip()
                    break

    def apply_env(self, env: list[str], service_name: str | None = None) -> None:
        """Extract the current version from container environment variables."""
        version = extract_version_from_env(env, service_name=service_name)
        if version and not is_generic_version(version) and is_generic_version(self.current_version):
            self.current_version = version

    def apply_release_info(self, check: UpdateCheck) -> None:
        """Apply the result of a releaseprobe update check."""
        if (
            check.current_version
            and not is_generic_version(check.current_version)
            and is_generic_version(self.current_version)
        ):
            self.current_version = check.current_version
        elif (
            check.current_info
            and check.current_info.version
            and not is_generic_version(check.current_info.version)
            and is_generic_version(self.current_version)
        ):
            self.current_version = check.current_info.version

        if check.latest_version and not is_generic_version(check.latest_version):
            self.new_version = check.latest_version
        elif (
            check.latest_info
            and check.latest_info.version
            and not is_generic_version(check.latest_info.version)
        ):
            self.new_version = check.latest_info.version

        if check.release_notes:
            latest_note = check.release_notes[-1]
            self.release_summary = latest_note.name or latest_note.version
            self.release_notes = _format_release_notes(check.release_notes)
            # Prefer the specific release page over the generic repo URL.
            self.release_url = latest_note.url
        if self.release_url is None and check.latest_info:
            self.release_url = check.latest_info.release_notes_url()

    def apply_registry_labels(
        self,
        labels: dict[str, str],
        image: str | None = None,
        stack_repo_link: str | None = None,
        current_revision: str | None = None,
        env: list[str] | None = None,
        service_name: str | None = None,
        digest: str | None = None,
        created: str | None = None,
    ) -> None:
        """Extract latest version, revision, and changelog URL from registry config."""
        if digest:
            self.latest_digest = digest
        if created:
            self.latest_created_at = created
        elif lbl_created := labels.get("org.opencontainers.image.created"):
            self.latest_created_at = lbl_created.strip()
        if rev := extract_revision_from_labels(labels):
            self.latest_revision = rev
        if not self.source_url:
            for key in (
                "org.opencontainers.image.source",
                "org.label-schema.vcs-url",
                "org.opencontainers.image.url",
            ):
                if val := labels.get(key):
                    if val.strip().startswith(("http://", "https://", "git@")):
                        self.source_url = val.strip()
                        break

        version = extract_version_from_labels(labels)
        if not version and env:
            env_ver = extract_version_from_env(env, service_name=service_name)
            if env_ver and not is_generic_version(env_ver):
                version = env_ver

        if version and is_generic_version(self.new_version):
            self.new_version = version
        elif is_generic_version(self.new_version):
            reg_rev = extract_revision_from_labels(labels)
            if reg_rev and reg_rev != current_revision:
                self.new_version = reg_rev

        if not self.release_url:
            url_ver = self.new_version if not is_generic_version(self.new_version) else version
            self.release_url = derive_changelog_url(
                image=image,
                labels=labels,
                stack_repo_link=stack_repo_link,
                version=url_ver,
            )


class KomodoService:
    """Wrapper for a stack service (container)."""

    name: str
    image: str
    latest_image: str | None
    config_image: str | None
    image_digests: list[str]
    update_available: bool
    state: ContainerStateStatusEnum | None
    container_id: str | None
    stats: ContainerStats | None
    update_info: KomodoUpdateInfo | None
    labels: dict[str, str]
    env: list[str]
    update_source: str

    def __init__(self, item: StackServiceWithUpdate, update_info: KomodoUpdateInfo | None = None):
        self.name = item.service
        self.image = item.image
        self.latest_image = getattr(item, "latest_image", None)
        self.config_image = None
        self.image_digests = []
        self.update_available = item.update_available
        self.state = None
        self.container_id = None
        self.stats = None
        self.labels = {}
        self.env = []
        self.update_source = "komodo"
        if item.update_available:
            self.update_info = update_info
        else:
            self.update_info = None

    @property
    def installed_revision(self) -> str | None:
        """Return short commit revision SHA from container labels if available."""
        return extract_revision_from_labels(self.labels)

    @property
    def source_url(self) -> str | None:
        """Return OCI source/VCS URL from container labels if available."""
        for key in (
            "org.opencontainers.image.source",
            "org.label-schema.vcs-url",
            "org.opencontainers.image.url",
        ):
            if val := self.labels.get(key):
                if val.strip().startswith(("http://", "https://", "git@")):
                    return val.strip()
        return None

    @property
    def has_container(self) -> bool:
        """True when Komodo reported a container for this service."""
        return self.state is not None

    def apply_container(self, container: ContainerListItem) -> None:
        """Apply the container summary from ListAllStackServices.

        Note: Komodo core never sends `labels` in container list items (too
        big, skip_serializing on the Rust side), so those have to come from
        inspectStackContainer - see KomodoCoordinator._fetch_container_labels.
        """
        self.state = container.state
        self.container_id = container.id
        self.stats = container.stats
        if container.image:
            # Preserve repo name if container only reported an image hash
            if (
                not container.image.startswith("sha256:")
                or not self.image
                or self.image.startswith("sha256:")
            ):
                self.image = container.image

    def apply_stack_service(self, item: Any) -> None:
        """Apply stack service information including image digests."""
        if getattr(item, "image_digests", None):
            self.image_digests = list(item.image_digests)
        if getattr(item, "container", None):
            self.apply_container(item.container)

    @property
    def effective_image(self) -> str:
        """Return the best usable image reference for registry queries."""
        if self.config_image and not self.config_image.startswith("sha256:"):
            return clean_image_name(self.config_image)
        if self.latest_image and not self.latest_image.startswith("sha256:"):
            return clean_image_name(self.latest_image)
        if self.image and not self.image.startswith("sha256:"):
            return clean_image_name(self.image)
        for d in self.image_digests:
            if "@sha256:" in d:
                repo = d.split("@sha256:")[0]
                if repo and not repo.startswith("sha256:"):
                    return clean_image_name(repo)
        return self.image or ""

    @property
    def installed_digest(self) -> str | None:
        """Return first normalized local RepoDigest ('sha256:...') if present."""
        for d in self.image_digests:
            if "@sha256:" in d:
                return "sha256:" + d.split("@sha256:", 1)[1].strip()
            if d.startswith("sha256:"):
                return d.strip()
        return None

    @property
    def installed_version(self) -> str:
        """Return the resolved installed version of the container."""
        if (
            self.update_info
            and self.update_info.current_version
            and not is_generic_version(self.update_info.current_version)
        ):
            return self.update_info.current_version

        if ver := extract_version_from_labels(self.labels):
            return ver

        if ver := extract_version_from_env(self.env, service_name=self.name):
            return ver

        img = self.effective_image or self.image
        if img and (tag := extract_version_from_image_tag(img)):
            return tag

        if rev := extract_revision_from_labels(self.labels):
            return rev

        if self.image and self.image.startswith("sha256:"):
            return self.image[7:15]

        if self.container_id:
            return self.container_id[:8]

        return "0"

    def _stats_pair(self, field: str) -> tuple[float | None, float | None]:
        """Parse a 'a / b' docker stats field into two byte values."""
        if self.stats is None:
            return None, None
        first, second = split_docker_pair(getattr(self.stats, field))
        return parse_docker_size(first), parse_docker_size(second)

    @property
    def cpu_percent(self) -> float | None:
        """CPU usage of the container in percent (can exceed 100 on multi-core)."""
        if self.stats is None:
            return None
        return parse_docker_percent(self.stats.cpu_perc)

    @property
    def memory_used_bytes(self) -> float | None:
        """Memory used by the container, in bytes."""
        return self._stats_pair("mem_usage")[0]

    @property
    def network_rx_bytes(self) -> float | None:
        """Network bytes received by the container."""
        return self._stats_pair("net_io")[0]

    @property
    def network_tx_bytes(self) -> float | None:
        """Network bytes sent by the container."""
        return self._stats_pair("net_io")[1]

    @property
    def block_read_bytes(self) -> float | None:
        """Bytes read from block devices by the container."""
        return self._stats_pair("block_io")[0]

    @property
    def block_write_bytes(self) -> float | None:
        """Bytes written to block devices by the container."""
        return self._stats_pair("block_io")[1]

    def apply_update_info(
        self,
        update_info: KomodoUpdateInfo,
    ) -> None:
        """Apply new update info."""
        self.update_info = update_info
