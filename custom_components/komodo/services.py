"""Services for the Komodo integration."""

import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from komodo_api.types import (
    BackupCoreDatabase,
    DeployStack,
    GlobalAutoUpdate,
    PruneBuildx,
    PruneContainers,
    PruneImages,
    PruneSystem,
    PruneVolumes,
    PullStack,
    RestartAllContainers,
    RotateAllServerKeys,
    RunAction,
    RunProcedure,
)

from .base import KomodoBase
from .const import DOMAIN
from .services_docker import (
    SERVICE_BATCH_DEPLOY_IF_CHANGED,
    SERVICE_CHECK_ALL_UPDATES,
    SERVICE_DEPLOY_DEPLOYMENT,
    SERVICE_DEPLOY_STACK_IF_CHANGED,
    SERVICE_PULL_DEPLOYMENT,
    SERVICE_PULL_REPO,
    SERVICE_RUN_BUILD,
    build_extended_service_handlers,
)
from .utils import wait_for_completion

_LOGGER = logging.getLogger(__name__)

SERVICE_PRUNE_DOCKER = "prune_docker"
SERVICE_RESTART_ALL_CONTAINERS = "restart_all_containers"
SERVICE_GLOBAL_AUTO_UPDATE = "global_auto_update"
SERVICE_RUN_PROCEDURE = "run_procedure"
SERVICE_RUN_ACTION = "run_action"
SERVICE_BACKUP_CORE_DATABASE = "backup_core_database"
SERVICE_ROTATE_ALL_SERVER_KEYS = "rotate_all_server_keys"
SERVICE_PULL_STACK = "pull_stack"
SERVICE_DEPLOY_STACK = "deploy_stack"


def _get_komodo_instances(hass: HomeAssistant) -> list[KomodoBase]:
    """Get all loaded KomodoBase instances."""
    if DOMAIN not in hass.data:
        return []
    return [inst for inst in hass.data[DOMAIN].values() if isinstance(inst, KomodoBase)]


def _resolve_resource_id(mapping: dict | None, target: str) -> str:
    """Resolve a Komodo resource ID from an exact ID or case-insensitive name."""
    if not mapping:
        return target
    if target in mapping:
        return target
    target_lower = target.strip().lower()
    for item in mapping.values():
        name = getattr(item, "name", None)
        if isinstance(name, str) and name.strip().lower() == target_lower:
            return getattr(item, "id", target)
    return target


def _resolve_server_id(komodo: KomodoBase, target: str) -> str:
    """Resolve server ID from server name or ID."""
    servers = (
        komodo.coordinator.data.servers if komodo.coordinator and komodo.coordinator.data else None
    )
    return _resolve_resource_id(servers, target)


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register custom Komodo services."""

    async def handle_prune_docker(call: ServiceCall) -> None:
        """Handle docker pruning service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")

        target_server = call.data.get("server")
        prune_type = str(call.data.get("prune_type", "system")).lower()

        for komodo in instances:
            servers_to_prune: list[str] = []
            if target_server:
                servers_to_prune.append(_resolve_server_id(komodo, str(target_server)))
            elif komodo.coordinator and komodo.coordinator.data:
                servers_to_prune = [
                    s.id
                    for s in komodo.coordinator.data.servers.values()
                    if s.id and not s.is_unknown
                ]

            for srv_id in servers_to_prune:
                _LOGGER.info("Pruning %s on server %s", prune_type, srv_id)
                if prune_type == "images":
                    update = await komodo.api.execute.pruneImages(PruneImages(server=srv_id))
                elif prune_type == "containers":
                    update = await komodo.api.execute.pruneContainers(
                        PruneContainers(server=srv_id)
                    )
                elif prune_type == "volumes":
                    update = await komodo.api.execute.pruneVolumes(PruneVolumes(server=srv_id))
                elif prune_type == "buildx":
                    update = await komodo.api.execute.pruneBuildx(PruneBuildx(server=srv_id))
                elif prune_type == "networks":
                    import komodo_api.types as _kt

                    fn = getattr(komodo.api.execute, "pruneNetworks", None)
                    cls = getattr(_kt, "PruneNetworks", None)
                    if not callable(fn) or cls is None:
                        raise HomeAssistantError("Komodo API does not support pruneNetworks.")
                    update = await fn(cls(server=srv_id))
                elif prune_type == "builders":
                    import komodo_api.types as _kt

                    fn = getattr(komodo.api.execute, "pruneDockerBuilders", None)
                    cls = getattr(_kt, "PruneDockerBuilders", None)
                    if not callable(fn) or cls is None:
                        raise HomeAssistantError("Komodo API does not support pruneDockerBuilders.")
                    update = await fn(cls(server=srv_id))
                else:
                    update = await komodo.api.execute.pruneSystem(PruneSystem(server=srv_id))

                await wait_for_completion(komodo.api, update, f"Prune {prune_type} on {srv_id}")

            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_restart_all_containers(call: ServiceCall) -> None:
        """Handle restart all containers service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")

        target_server = call.data.get("server")
        if not target_server:
            raise HomeAssistantError("A target server must be specified.")

        for komodo in instances:
            srv_id = _resolve_server_id(komodo, str(target_server))
            _LOGGER.info("Restarting all containers on server %s", srv_id)
            update = await komodo.api.execute.restartAllContainers(
                RestartAllContainers(server=srv_id)
            )
            await wait_for_completion(komodo.api, update, f"Restart containers on {srv_id}")
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_global_auto_update(call: ServiceCall) -> None:
        """Handle global auto update service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")

        skip_auto_update = bool(call.data.get("skip_auto_update", False))
        for komodo in instances:
            _LOGGER.info("Triggering global auto update")
            update = await komodo.api.execute.globalAutoUpdate(
                GlobalAutoUpdate(skip_auto_update=skip_auto_update)
            )
            await wait_for_completion(komodo.api, update, "Global auto update")
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_run_procedure(call: ServiceCall) -> None:
        """Handle run procedure service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        target = call.data.get("procedure")
        if not target:
            raise HomeAssistantError("A target procedure must be specified.")
        for komodo in instances:
            procs = (
                komodo.coordinator.data.procedures
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            proc_id = _resolve_resource_id(procs, str(target))
            _LOGGER.info("Running procedure %s", proc_id)
            update = await komodo.api.execute.runProcedure(RunProcedure(procedure=proc_id))
            await wait_for_completion(komodo.api, update, f"Procedure {proc_id}")
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_run_action(call: ServiceCall) -> None:
        """Handle run action service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        target = call.data.get("action")
        if not target:
            raise HomeAssistantError("A target action must be specified.")
        for komodo in instances:
            actions = (
                komodo.coordinator.data.actions
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            action_id = _resolve_resource_id(actions, str(target))
            _LOGGER.info("Running action %s", action_id)
            update = await komodo.api.execute.runAction(RunAction(action=action_id))
            await wait_for_completion(komodo.api, update, f"Action {action_id}")
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_backup_core_database(call: ServiceCall) -> None:
        """Handle backup core database service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        for komodo in instances:
            _LOGGER.info("Triggering Komodo core database backup")
            update = await komodo.api.execute.backupCoreDatabase(BackupCoreDatabase())
            await wait_for_completion(komodo.api, update, "Backup core database")

    async def handle_rotate_all_server_keys(call: ServiceCall) -> None:
        """Handle rotate all server keys service call."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        for komodo in instances:
            _LOGGER.info("Rotating all Komodo server keys")
            update = await komodo.api.execute.rotateAllServerKeys(RotateAllServerKeys())
            await wait_for_completion(komodo.api, update, "Rotate all server keys")

    async def _handle_stack_op(call: ServiceCall, op_name: str, api_fn_name: str, req_cls) -> None:
        """Shared helper for stack pull and deploy operations."""
        instances = _get_komodo_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        target = call.data.get("stack")
        if not target:
            raise HomeAssistantError("A target stack must be specified.")
        for komodo in instances:
            stacks = (
                komodo.coordinator.data.stacks
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            stack_id = _resolve_resource_id(stacks, str(target))
            _LOGGER.info("%s stack %s", op_name, stack_id)
            update = await getattr(komodo.api.execute, api_fn_name)(req_cls(stack=stack_id))
            await wait_for_completion(komodo.api, update, f"{op_name} stack {stack_id}")
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_pull_stack(call: ServiceCall) -> None:
        """Handle pull stack service call."""
        await _handle_stack_op(call, "Pull", "pullStack", PullStack)

    async def handle_deploy_stack(call: ServiceCall) -> None:
        """Handle deploy stack service call."""
        await _handle_stack_op(call, "Deploy", "deployStack", DeployStack)

    service_handlers = {
        SERVICE_PRUNE_DOCKER: handle_prune_docker,
        SERVICE_RESTART_ALL_CONTAINERS: handle_restart_all_containers,
        SERVICE_GLOBAL_AUTO_UPDATE: handle_global_auto_update,
        SERVICE_RUN_PROCEDURE: handle_run_procedure,
        SERVICE_RUN_ACTION: handle_run_action,
        SERVICE_BACKUP_CORE_DATABASE: handle_backup_core_database,
        SERVICE_ROTATE_ALL_SERVER_KEYS: handle_rotate_all_server_keys,
        SERVICE_PULL_STACK: handle_pull_stack,
        SERVICE_DEPLOY_STACK: handle_deploy_stack,
        **build_extended_service_handlers(hass, _get_komodo_instances, _resolve_resource_id),
    }
    for service_name, handler in service_handlers.items():
        if not hass.services.has_service(DOMAIN, service_name):
            hass.services.async_register(DOMAIN, service_name, handler)


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unload Komodo services if no config entries remain."""
    if DOMAIN in hass.data and len(hass.data[DOMAIN]) > 0:
        return

    for service in (
        SERVICE_PRUNE_DOCKER,
        SERVICE_RESTART_ALL_CONTAINERS,
        SERVICE_GLOBAL_AUTO_UPDATE,
        SERVICE_RUN_PROCEDURE,
        SERVICE_RUN_ACTION,
        SERVICE_BACKUP_CORE_DATABASE,
        SERVICE_ROTATE_ALL_SERVER_KEYS,
        SERVICE_PULL_STACK,
        SERVICE_DEPLOY_STACK,
        SERVICE_CHECK_ALL_UPDATES,
        SERVICE_DEPLOY_STACK_IF_CHANGED,
        SERVICE_BATCH_DEPLOY_IF_CHANGED,
        SERVICE_PULL_REPO,
        SERVICE_PULL_DEPLOYMENT,
        SERVICE_DEPLOY_DEPLOYMENT,
        SERVICE_RUN_BUILD,
    ):
        if hass.services.has_service(DOMAIN, service):
            hass.services.async_remove(DOMAIN, service)
