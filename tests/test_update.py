from unittest.mock import MagicMock

from komodo_api.types import StackServiceWithUpdate

from custom_components.komodo.data.komodo_data import KomodoData
from custom_components.komodo.data.service import KomodoUpdateInfo
from custom_components.komodo.update import KomodoUpdateEntity


def _coordinator():
    coord = MagicMock()
    data = KomodoData()
    coord.data = data
    return coord


def test_update_entity_with_pending_update():
    coord = _coordinator()
    stack = MagicMock()
    stack.id = "s1"
    stack.name = "paseo"
    stack.info.server_id = "srv1"
    svc_item = StackServiceWithUpdate(
        service="dind",
        image="sha256:e39da29cc49bd85cabdc2fcb223e8d565048cf47cf4af042022d15510badcacd",
        latest_image="docker:29-dind",
        update_available=True,
    )
    stack.info.services = [svc_item]
    coord.data.add_stacks([stack])

    dind = coord.data.stacks["s1"].services["dind"]
    dind.env = ["DOCKER_VERSION=29.9.1"]
    uinfo = KomodoUpdateInfo(100.0, current_version="29.9.1", new_version="29.9.3-dind")
    uinfo.release_summary = "Docker 29.9.3"
    uinfo.release_url = "https://github.com/docker-library/docker"
    dind.update_info = uinfo

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_dind",
        stack_id="s1",
        stack_name="paseo",
        service_name="dind",
        device_info=MagicMock(),
    )

    assert entity.installed_version == "29.9.1"
    assert entity.latest_version == "29.9.3-dind"
    assert entity.has_update is True
    assert entity.release_summary == "Docker 29.9.3"
    assert entity.release_url == "https://github.com/docker-library/docker"


def test_update_entity_up_to_date():
    coord = _coordinator()
    stack = MagicMock()
    stack.id = "s1"
    stack.name = "jarvis"
    stack.info.server_id = "srv1"
    svc_item = StackServiceWithUpdate(
        service="redis",
        image="redis:7-alpine",
        latest_image="redis:7-alpine",
        update_available=False,
    )
    stack.info.services = [svc_item]
    coord.data.add_stacks([stack])

    redis_svc = coord.data.stacks["s1"].services["redis"]
    redis_svc.env = ["REDIS_VERSION=7.4.12"]

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_redis",
        stack_id="s1",
        stack_name="jarvis",
        service_name="redis",
        device_info=MagicMock(),
    )

    assert entity.installed_version == "7.4.12"
    assert entity.latest_version == "7.4.12"
    assert entity.has_update is False


def test_update_entity_release_notes_fallback():
    coord = _coordinator()
    stack = MagicMock()
    stack.id = "s1"
    stack.name = "jarvis"
    stack.info.server_id = "srv1"
    svc_item = StackServiceWithUpdate(
        service="tailscale",
        image="tailscale/tailscale:latest",
        latest_image="tailscale/tailscale:latest",
        update_available=True,
    )
    stack.info.services = [svc_item]
    coord.data.add_stacks([stack])

    svc = coord.data.stacks["s1"].services["tailscale"]
    svc.labels = {"org.opencontainers.image.version": "1.78.0"}
    up_info = KomodoUpdateInfo(updated_at=100.0, current_version="1.78.0", new_version="1.80.0")
    up_info.release_url = "https://hub.docker.com/r/tailscale/tailscale/tags"
    svc.update_info = up_info

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_tailscale",
        stack_id="s1",
        stack_name="jarvis",
        service_name="tailscale",
        device_info=MagicMock(),
    )

    assert entity.has_update is True
    assert entity.release_url == "https://hub.docker.com/r/tailscale/tailscale/tags"
    notes = entity.release_notes()
    assert notes is not None
    assert "Update available for tailscale" in notes
    assert (
        "[View Changelog / Release Notes](https://hub.docker.com/r/tailscale/tailscale/tags)"
        in notes
    )


def test_update_entity_release_notes_hides_generic_latest():
    coord = _coordinator()
    stack = MagicMock()
    stack.id = "s1"
    stack.name = "stacks"
    stack.info.server_id = "srv1"
    stack.info.services = [
        StackServiceWithUpdate(
            service="shielddns",
            image="ghcr.io/faserf/shielddns:latest",
            latest_image="ghcr.io/faserf/shielddns:latest",
            update_available=True,
        )
    ]
    coord.data.add_stacks([stack])

    svc = coord.data.stacks["s1"].services["shielddns"]
    up_info = KomodoUpdateInfo(
        updated_at=100.0, current_version="1.13.17", new_version="update available"
    )
    up_info.release_url = "https://github.com/FaserF/shielddns/releases"
    svc.update_info = up_info

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_shielddns",
        stack_id="s1",
        stack_name="stacks",
        service_name="shielddns",
        device_info=MagicMock(),
    )

    notes = entity.release_notes()
    assert notes is not None
    assert "- **Current version**: 1.13.17" in notes
    assert "- **Latest version**: New image digest available" in notes
    assert "Latest version**: update available" not in notes


def test_update_info_ignores_branch_tag_labels_and_uses_revision_fallback():
    from unittest.mock import MagicMock

    uinfo = KomodoUpdateInfo(updated_at=100.0, current_version="0")
    uinfo.apply_labels(
        {
            "org.opencontainers.image.version": "master",
            "org.opencontainers.image.revision": "370d4fb89ab873b22f27656f864207462bbf5b24",
        }
    )
    assert uinfo.current_version == "0"

    check = MagicMock()
    check.current_version = "1.3.4"
    check.latest_version = None
    check.current_info = None
    check.latest_info = None
    check.release_notes = None
    uinfo.apply_release_info(check)
    assert uinfo.current_version == "1.3.4"
    assert uinfo.new_version == "update available"

    uinfo.apply_registry_labels(
        {
            "org.opencontainers.image.version": "master",
            "org.opencontainers.image.revision": "abcdef1234567890",
            "org.opencontainers.image.source": "https://github.com/FaserF/hassio-addons",
        },
        image="ghcr.io/faserf/antigravity-headless:latest",
        current_revision="370d4fb8",
    )
    assert uinfo.new_version == "abcdef12"
    assert uinfo.release_url == "https://github.com/FaserF/hassio-addons/commit/abcdef12"

    # When registry label is 'master' but Config.Env has APP_VERSION=1.5.2, prefer 1.5.2
    uinfo2 = KomodoUpdateInfo(updated_at=100.0, current_version="1.4.0")
    uinfo2.apply_registry_labels(
        {
            "org.opencontainers.image.version": "master",
            "org.opencontainers.image.revision": "068d2912b39b496c76f2e62dca357d50718940a9",
            "org.opencontainers.image.source": "https://github.com/FaserF/hassio-addons/tree/master/antigravity-headless",
        },
        image="ghcr.io/faserf/antigravity-headless:latest",
        current_revision="d4e0a1ce",
        env=["APP_VERSION=1.5.2", "ANTIGRAVITY_VERSION=1.6.1"],
        service_name="antigravity",
        digest="sha256:057b32ed",
    )
    assert uinfo2.new_version == "1.5.2"
    assert uinfo2.latest_revision == "068d2912"
    assert uinfo2.latest_digest == "sha256:057b32ed"
    assert (
        uinfo2.release_url
        == "https://github.com/FaserF/hassio-addons/blob/master/antigravity-headless/CHANGELOG.md"
    )


def test_version_is_newer_and_matching():
    from custom_components.komodo.utils import versions_match

    assert versions_match("1.31.10", "1.31.10-alpine") is True
    assert versions_match("v2026.12.0", "2026.12.0") is True
    assert versions_match("29.9.1", "29.9.3-dind") is False

    coord = _coordinator()
    stack = MagicMock()
    stack.id = "s1"
    stack.name = "production-stack"
    stack.info.server_id = "srv1"
    svc_item = StackServiceWithUpdate(
        service="tailnet-proxy",
        image="nginx:alpine",
        latest_image="nginx:alpine",
        update_available=True,
    )
    stack.info.services = [svc_item]
    coord.data.add_stacks([stack])

    svc = coord.data.stacks["s1"].services["tailnet-proxy"]
    svc.update_info = KomodoUpdateInfo(
        updated_at=100.0,
        current_version="1.31.10",
        new_version="1.31.10 (update available)",
    )

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_tailnet_proxy",
        stack_id="s1",
        stack_name="production-stack",
        service_name="tailnet-proxy",
        device_info=MagicMock(),
    )

    assert entity.version_is_newer("1.31.10 (update available)", "1.31.10") is True
    assert entity.version_is_newer("1.31.10-alpine", "1.31.10") is True

    svc.update_available = False
    assert entity.version_is_newer("1.31.10 (update available)", "1.31.10") is False


async def test_resolve_valid_release_url_fallbacks():
    from unittest.mock import AsyncMock

    from custom_components.komodo.utils import resolve_valid_release_url

    def _mock_resp(status: int):
        resp = MagicMock()
        resp.status = status
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=resp)
        cm.__aexit__ = AsyncMock(return_value=None)
        return cm

    session = MagicMock()
    # 1. Both v-prefixed and non-v-prefixed 404 -> falls back to OCI url
    session.head = MagicMock(side_effect=[_mock_resp(404), _mock_resp(404)])
    resolved = await resolve_valid_release_url(
        session,
        "https://github.com/nginx/docker-nginx/releases/tag/v1.31.10-alpine",
        image="nginx:alpine",
        labels={"org.opencontainers.image.url": "https://hub.docker.com/_/nginx"},
    )
    assert resolved == "https://hub.docker.com/_/nginx"

    # 2. v-prefixed 404, non-v-prefixed 200 -> returns non-v-prefixed URL
    session.head = MagicMock(side_effect=[_mock_resp(404), _mock_resp(200)])
    resolved = await resolve_valid_release_url(
        session,
        "https://github.com/cloudflare/cloudflared/releases/tag/v2026.12.0",
        image="cloudflare/cloudflared:latest",
    )
    assert resolved == "https://github.com/cloudflare/cloudflared/releases/tag/2026.12.0"


async def test_update_entity_async_install_pulls_then_deploys():
    from unittest.mock import AsyncMock, patch

    from komodo_api.types import UpdateStatus

    coord = _coordinator()
    coord.async_refresh = AsyncMock()
    pull_upd = MagicMock()
    pull_upd.status = UpdateStatus.COMPLETE
    pull_upd.success = True
    deploy_upd = MagicMock()
    deploy_upd.status = UpdateStatus.COMPLETE
    deploy_upd.success = True
    coord.my_api.execute.pullStack = AsyncMock(return_value=pull_upd)
    coord.my_api.execute.deployStack = AsyncMock(return_value=deploy_upd)

    stack = MagicMock()
    stack.id = "s1"
    stack.name = "production-stack"
    stack.info.server_id = "srv1"
    stack.info.services = [
        StackServiceWithUpdate(
            service="cloudflared",
            image="cloudflare/cloudflared:latest",
            latest_image="cloudflare/cloudflared:latest",
            update_available=True,
        )
    ]
    coord.data.add_stacks([stack])

    entity = KomodoUpdateEntity(
        coordinator=coord,
        item_id="entry_s1_cloudflared",
        stack_id="s1",
        stack_name="production-stack",
        service_name="cloudflared",
        device_info=MagicMock(),
    )
    entity.async_write_ha_state = MagicMock()

    with patch("custom_components.komodo.update.wait_for_completion", AsyncMock()) as mock_wait:
        await entity.async_install(version=None, backup=False)

    coord.my_api.execute.pullStack.assert_awaited_once()
    coord.my_api.execute.deployStack.assert_awaited_once()
    assert mock_wait.await_count == 2
    coord.async_refresh.assert_awaited_once()
