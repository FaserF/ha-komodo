"""Unit tests for extended Docker services, backup_service, and config_flow."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.komodo import config_flow
from custom_components.komodo.backup_service import (
    _redact,
    async_create_backup_snapshot,
    async_register_backup_service,
)
from custom_components.komodo.const import (
    CONF_API_KEY,
    CONF_API_SECRET,
    CONF_GITHUB_TOKEN,
    CONF_HOST,
    CONF_REGISTRY_UPDATE_CHECK,
    DOMAIN,
)
from custom_components.komodo.services_docker import (
    SERVICE_BATCH_DEPLOY_IF_CHANGED,
    SERVICE_CHECK_ALL_UPDATES,
    SERVICE_DEPLOY_DEPLOYMENT,
    SERVICE_DEPLOY_STACK_IF_CHANGED,
    SERVICE_PULL_DEPLOYMENT,
    SERVICE_PULL_REPO,
    SERVICE_RUN_BUILD,
    build_extended_service_handlers,
)


def _fake_komodo_types() -> SimpleNamespace:
    def _mk(name: str):
        return type(name, (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})

    return SimpleNamespace(
        BatchCheckStackForUpdate=_mk("BatchCheckStackForUpdate"),
        BatchCheckDeploymentForUpdate=_mk("BatchCheckDeploymentForUpdate"),
        DeployStackIfChanged=_mk("DeployStackIfChanged"),
        BatchDeployStackIfChanged=_mk("BatchDeployStackIfChanged"),
        PullRepo=_mk("PullRepo"),
        PullDeployment=_mk("PullDeployment"),
        Deploy=_mk("Deploy"),
        RunBuild=_mk("RunBuild"),
    )


def _make_komodo_instance() -> MagicMock:
    komodo = MagicMock()
    komodo.api = MagicMock()
    komodo.api.write.batchCheckStackForUpdate = AsyncMock(return_value=[])
    komodo.api.write.batchCheckDeploymentForUpdate = AsyncMock(return_value=[])
    komodo.api.execute.deployStackIfChanged = AsyncMock(return_value=SimpleNamespace(id="u1", status="Complete"))
    komodo.api.execute.batchDeployStackIfChanged = AsyncMock(return_value=[])
    komodo.api.execute.pullRepo = AsyncMock(return_value=SimpleNamespace(id="u2", status="Complete"))
    komodo.api.execute.pullDeployment = AsyncMock(return_value=SimpleNamespace(id="u3", status="Complete"))
    komodo.api.execute.deploy = AsyncMock(return_value=SimpleNamespace(id="u4", status="Complete"))
    komodo.api.execute.runBuild = AsyncMock(return_value=SimpleNamespace(id="u5", status="Complete"))

    komodo.coordinator = MagicMock()
    komodo.coordinator.data = SimpleNamespace(
        stacks={"stk1": SimpleNamespace(id="stk1", name="jarvis")},
        repos={"rep1": SimpleNamespace(id="rep1", name="dotfiles")},
        deployments={"dep1": SimpleNamespace(id="dep1", name="app")},
        builds={"bld1": SimpleNamespace(id="bld1", name="ci-build")},
    )
    komodo.coordinator._registry_update_cache = {"k": "v"}
    komodo.coordinator._registry_probe._info_cache = {"i": "v"}
    komodo.coordinator.async_request_refresh = AsyncMock()
    return komodo


@pytest.mark.asyncio
async def test_services_docker_all_handlers() -> None:
    komodo = _make_komodo_instance()
    handlers = build_extended_service_handlers(
        MagicMock(),
        get_instances=lambda _h: [komodo],
        resolve_id=lambda mapping, target: next(
            (k for k, v in (mapping or {}).items() if k == target or v.name == target), target
        ),
    )

    with (
        patch.dict(sys.modules, {"komodo_api.types": _fake_komodo_types()}),
        patch("custom_components.komodo.services_docker.wait_for_completion", AsyncMock()),
    ):
        await handlers[SERVICE_CHECK_ALL_UPDATES](SimpleNamespace(data={"pattern": "*"}))
        assert komodo.coordinator._registry_update_cache == {}
        assert komodo.coordinator._registry_probe._info_cache == {}

        await handlers[SERVICE_DEPLOY_STACK_IF_CHANGED](SimpleNamespace(data={"stack": "jarvis"}))
        await handlers[SERVICE_BATCH_DEPLOY_IF_CHANGED](SimpleNamespace(data={"pattern": "jar*"}))
        await handlers[SERVICE_PULL_REPO](SimpleNamespace(data={"repo": "dotfiles"}))
        await handlers[SERVICE_PULL_DEPLOYMENT](SimpleNamespace(data={"deployment": "app"}))
        await handlers[SERVICE_DEPLOY_DEPLOYMENT](SimpleNamespace(data={"deployment": "dep1"}))
        await handlers[SERVICE_RUN_BUILD](SimpleNamespace(data={"build": "ci-build"}))

    assert komodo.api.execute.deployStackIfChanged.await_count == 1
    assert komodo.api.execute.batchDeployStackIfChanged.await_count == 1
    assert komodo.api.execute.pullRepo.await_count == 1
    assert komodo.api.execute.pullDeployment.await_count == 1
    assert komodo.api.execute.deploy.await_count == 1
    assert komodo.api.execute.runBuild.await_count == 1


@pytest.mark.asyncio
async def test_services_docker_validation_errors() -> None:
    handlers = build_extended_service_handlers(
        MagicMock(), get_instances=lambda _h: [], resolve_id=lambda _m, t: t
    )
    with pytest.raises(HomeAssistantError):
        await handlers[SERVICE_CHECK_ALL_UPDATES](SimpleNamespace(data={}))
    for svc in (
        SERVICE_DEPLOY_STACK_IF_CHANGED,
        SERVICE_PULL_REPO,
        SERVICE_PULL_DEPLOYMENT,
        SERVICE_DEPLOY_DEPLOYMENT,
        SERVICE_RUN_BUILD,
    ):
        with pytest.raises(HomeAssistantError):
            await handlers[svc](SimpleNamespace(data={}))


def test_backup_redact_and_register() -> None:
    payload = {
        "host": "https://komodo.example",
        "api_key": "secret-key",
        "nested": [{"token": "tok", "ok": 123}, SimpleNamespace(x=1)],
    }
    redacted = _redact(payload)
    assert redacted["host"] == "https://komodo.example"
    assert redacted["api_key"] == "**REDACTED**"
    assert redacted["nested"][0]["token"] == "**REDACTED**"
    assert redacted["nested"][0]["ok"] == 123

    hass = MagicMock()
    hass.services.has_service = MagicMock(return_value=False)
    async_register_backup_service(hass)
    hass.services.async_register.assert_called_once()

    hass.services.has_service = MagicMock(return_value=True)
    async_register_backup_service(hass)
    hass.services.async_register.assert_called_once()


@pytest.mark.asyncio
async def test_async_create_backup_snapshot() -> None:
    entry = SimpleNamespace(
        entry_id="e1",
        title="Komodo",
        options={"backup_retention_days": 7},
        runtime_data=SimpleNamespace(data={"password": "pw", "name": "ok"}),
    )
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    hass.config_entries.async_entries = MagicMock(return_value=[entry])

    with patch(
        "custom_components.komodo.backup_service.async_write_backup_file",
        AsyncMock(return_value={"path": "/config/backups/komodo/test.json"}),
    ) as mock_write:
        res = await async_create_backup_snapshot(hass, pre_update=True, stem="manual")

    assert res["path"].endswith("test.json")
    written_payload = mock_write.call_args.args[3]
    assert written_payload["entries"]["e1"]["data"]["password"] == "**REDACTED**"
    assert written_payload["entries"]["e1"]["data"]["name"] == "ok"


@pytest.mark.asyncio
async def test_config_flow_schemas_and_user_step() -> None:
    s1 = config_flow._komodo_schema("https://k", "k", "s")
    assert s1 is not None
    assert config_flow._container_entities_schema(frozenset())
    assert config_flow._update_options_schema({CONF_REGISTRY_UPDATE_CHECK: False})

    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    flow.async_finish_with_privacy = AsyncMock(side_effect=lambda **kw: {"type": "create_entry", **kw})

    res_form = await flow.async_step_user(None)
    assert res_form["type"] == "form"

    user_input = {
        CONF_HOST: "https://komodo.example",
        CONF_API_KEY: "key",
        CONF_API_SECRET: "secret",
        CONF_GITHUB_TOKEN: " ghp_abc ",
    }
    with patch(
        "custom_components.komodo.config_flow.validate_input",
        AsyncMock(return_value={"host": "https://komodo.example", "title": "Komodo"}),
    ):
        res_ok = await flow.async_step_user(user_input)
    assert res_ok["type"] == "create_entry"
    assert res_ok["options"][CONF_GITHUB_TOKEN] == "ghp_abc"

    with patch(
        "custom_components.komodo.config_flow.validate_input",
        AsyncMock(side_effect=RuntimeError("unexpected")),
    ):
        res_err = await flow.async_step_user(dict(user_input))
    assert res_err["errors"]["base"] == "unknown"


@pytest.mark.asyncio
async def test_config_flow_reconfigure_and_options() -> None:
    entry = SimpleNamespace(
        entry_id="e1",
        data={CONF_HOST: "https://old", CONF_API_KEY: "k", CONF_API_SECRET: "s"},
        options={CONF_REGISTRY_UPDATE_CHECK: True, CONF_GITHUB_TOKEN: ""},
    )
    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config_entries.async_update_entry = MagicMock()
    flow.hass.config_entries.async_reload = AsyncMock()
    flow._get_reconfigure_entry = MagicMock(return_value=entry)
    flow.async_abort = MagicMock(side_effect=lambda **kw: {"type": "abort", **kw})
    flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})

    res_form = await flow.async_step_reconfigure(None)
    assert res_form["type"] == "form"

    with patch(
        "custom_components.komodo.config_flow.validate_input",
        AsyncMock(return_value={"host": "https://new", "title": "Komodo"}),
    ):
        res_ok = await flow.async_step_reconfigure(
            {CONF_HOST: "https://new", CONF_API_KEY: "k2", CONF_API_SECRET: "s2"}
        )
    assert res_ok["type"] == "abort"
    assert res_ok["reason"] == "reconfiguration_successful"

    opts_flow = config_flow.OptionsFlowHandler()
    opts_flow.async_show_form = MagicMock(side_effect=lambda **kw: {"type": "form", **kw})
    opts_flow.async_create_entry = MagicMock(side_effect=lambda **kw: {"type": "create_entry", **kw})
    with patch.object(
        config_flow.OptionsFlowHandler, "config_entry", new_callable=PropertyMock, return_value=entry
    ):
        res_init = await opts_flow.async_step_init(None)
        assert res_init["type"] == "form"
        res_save = await opts_flow.async_step_init({CONF_GITHUB_TOKEN: " ghp_1 "})
        assert res_save["data"][CONF_GITHUB_TOKEN] == "ghp_1"
