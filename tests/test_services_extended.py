import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.komodo.base import KomodoBase
from custom_components.komodo.const import DOMAIN
from custom_components.komodo.services import (
    SERVICE_BACKUP_CORE_DATABASE,
    SERVICE_DEPLOY_STACK,
    SERVICE_PULL_STACK,
    SERVICE_ROTATE_ALL_SERVER_KEYS,
    SERVICE_RUN_ACTION,
    SERVICE_RUN_PROCEDURE,
    async_setup_services,
    async_unload_services,
)


@pytest.fixture
def mock_hass():
    hass = MagicMock()
    hass.data = {DOMAIN: {}}
    services = {}

    def async_register(domain, service, handler):
        services[(domain, service)] = handler

    def async_remove(domain, service):
        services.pop((domain, service), None)

    def has_service(domain, service):
        return (domain, service) in services

    hass.services.async_register = MagicMock(side_effect=async_register)
    hass.services.async_remove = MagicMock(side_effect=async_remove)
    hass.services.has_service = MagicMock(side_effect=has_service)
    hass._services = services
    return hass


@pytest.fixture
def mock_komodo(mock_hass):
    komodo = MagicMock(spec=KomodoBase)
    komodo.api = MagicMock()
    komodo.api.execute.runProcedure = AsyncMock()
    komodo.api.execute.runAction = AsyncMock()
    komodo.api.execute.backupCoreDatabase = AsyncMock()
    komodo.api.execute.rotateAllServerKeys = AsyncMock()
    komodo.api.execute.pullStack = AsyncMock()
    komodo.api.execute.deployStack = AsyncMock()

    proc = MagicMock(id="proc_1")
    proc.name = "Backup Core Database"
    action = MagicMock(id="act_1")
    action.name = "Daily Host Maintenance"
    stack = MagicMock(id="stk_1")
    stack.name = "jarvis"

    komodo.coordinator = MagicMock()
    komodo.coordinator.data = MagicMock()
    komodo.coordinator.data.servers = {}
    komodo.coordinator.data.procedures = {"proc_1": proc}
    komodo.coordinator.data.actions = {"act_1": action}
    komodo.coordinator.data.stacks = {"stk_1": stack}
    komodo.coordinator.async_request_refresh = AsyncMock()

    mock_hass.data[DOMAIN]["entry_1"] = komodo
    return komodo


def test_extended_services_registered_and_unloaded(mock_hass):
    asyncio.run(async_setup_services(mock_hass))
    for svc in (
        SERVICE_RUN_PROCEDURE,
        SERVICE_RUN_ACTION,
        SERVICE_BACKUP_CORE_DATABASE,
        SERVICE_ROTATE_ALL_SERVER_KEYS,
        SERVICE_PULL_STACK,
        SERVICE_DEPLOY_STACK,
    ):
        assert mock_hass.services.has_service(DOMAIN, svc)

    mock_hass.data[DOMAIN].clear()
    asyncio.run(async_unload_services(mock_hass))
    assert not mock_hass.services.has_service(DOMAIN, SERVICE_RUN_PROCEDURE)
    assert not mock_hass.services.has_service(DOMAIN, SERVICE_DEPLOY_STACK)


def test_extended_services_execution_and_name_resolution(mock_hass, mock_komodo):
    asyncio.run(async_setup_services(mock_hass))
    with patch("custom_components.komodo.services.wait_for_completion", AsyncMock()):
        call = MagicMock()
        call.data = {"procedure": "backup core database"}
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_RUN_PROCEDURE)](call))
        assert mock_komodo.api.execute.runProcedure.call_args.args[0].procedure == "proc_1"

        call.data = {"action": "Daily Host Maintenance"}
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_RUN_ACTION)](call))
        assert mock_komodo.api.execute.runAction.call_args.args[0].action == "act_1"

        call.data = {}
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_BACKUP_CORE_DATABASE)](call))
        assert mock_komodo.api.execute.backupCoreDatabase.await_count == 1

        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_ROTATE_ALL_SERVER_KEYS)](call))
        assert mock_komodo.api.execute.rotateAllServerKeys.await_count == 1

        call.data = {"stack": "jarvis"}
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_PULL_STACK)](call))
        assert mock_komodo.api.execute.pullStack.call_args.args[0].stack == "stk_1"

        call.data = {"stack": "stk_1"}
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_DEPLOY_STACK)](call))
        assert mock_komodo.api.execute.deployStack.call_args.args[0].stack == "stk_1"


def test_missing_required_fields_raise(mock_hass, mock_komodo):
    asyncio.run(async_setup_services(mock_hass))
    call = MagicMock()
    call.data = {}
    with pytest.raises(HomeAssistantError):
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_RUN_PROCEDURE)](call))
    with pytest.raises(HomeAssistantError):
        asyncio.run(mock_hass._services[(DOMAIN, SERVICE_PULL_STACK)](call))
