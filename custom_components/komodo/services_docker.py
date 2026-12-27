"""Extended Komodo Docker lifecycle & update service handlers."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from .utils import wait_for_completion

_LOGGER = logging.getLogger(__name__)

SERVICE_CHECK_ALL_UPDATES = "check_all_updates"
SERVICE_DEPLOY_STACK_IF_CHANGED = "deploy_stack_if_changed"
SERVICE_BATCH_DEPLOY_IF_CHANGED = "batch_deploy_if_changed"
SERVICE_PULL_REPO = "pull_repo"
SERVICE_PULL_DEPLOYMENT = "pull_deployment"
SERVICE_DEPLOY_DEPLOYMENT = "deploy_deployment"
SERVICE_RUN_BUILD = "run_build"


async def _exec_optional(
    komodo: Any,
    method: str,
    type_name: str,
    title: str,
    *,
    group: str = "execute",
    **kwargs: Any,
) -> None:
    import komodo_api.types as kt

    client_group = getattr(komodo.api, group, None)
    fn = getattr(client_group, method, None) if client_group is not None else None
    cls = getattr(kt, type_name, None)
    if not callable(fn) or cls is None:
        raise HomeAssistantError(f"Komodo API client does not support {group}.{method}.")
    update = await fn(cls(**kwargs))
    if isinstance(update, list):
        return
    if hasattr(update, "status") or hasattr(update, "id"):
        await wait_for_completion(komodo.api, update, title)


def build_extended_service_handlers(
    hass: HomeAssistant, get_instances: Any, resolve_id: Any
) -> dict[str, Any]:
    """Return extended Komodo service handlers for updates, repos, deployments & builds."""

    def _require_instances() -> list[Any]:
        instances = get_instances(hass)
        if not instances:
            raise HomeAssistantError("No active Komodo instances found.")
        return instances

    async def handle_check_all_updates(_call: ServiceCall) -> None:
        for komodo in _require_instances():
            await _exec_optional(
                komodo,
                "batchCheckStackForUpdate",
                "BatchCheckStackForUpdate",
                "Check stacks",
                group="write",
                pattern=str(_call.data.get("pattern") or "*"),
            )
            try:
                await _exec_optional(
                    komodo,
                    "batchCheckDeploymentForUpdate",
                    "BatchCheckDeploymentForUpdate",
                    "Check deployments",
                    group="write",
                    pattern=str(_call.data.get("pattern") or "*"),
                )
            except HomeAssistantError:
                _LOGGER.debug("Deployment batch update check unavailable on this Komodo version")
            if komodo.coordinator:
                komodo.coordinator._registry_update_cache.clear()
                komodo.coordinator._registry_probe._info_cache.clear()
                await komodo.coordinator.async_request_refresh()

    async def handle_deploy_stack_if_changed(call: ServiceCall) -> None:
        target = call.data.get("stack")
        if not target:
            raise HomeAssistantError("A target stack must be specified.")
        for komodo in _require_instances():
            stacks = (
                komodo.coordinator.data.stacks
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            stack_id = resolve_id(stacks, str(target))
            await _exec_optional(
                komodo,
                "deployStackIfChanged",
                "DeployStackIfChanged",
                f"Deploy stack if changed {stack_id}",
                stack=stack_id,
            )
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_batch_deploy_if_changed(call: ServiceCall) -> None:
        pattern = str(call.data.get("pattern") or "*")
        for komodo in _require_instances():
            await _exec_optional(
                komodo,
                "batchDeployStackIfChanged",
                "BatchDeployStackIfChanged",
                "Batch deploy changed stacks",
                pattern=pattern,
            )
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_pull_repo(call: ServiceCall) -> None:
        target = call.data.get("repo")
        if not target:
            raise HomeAssistantError("A target repo must be specified.")
        for komodo in _require_instances():
            repos = (
                getattr(komodo.coordinator.data, "repos", None)
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            repo_id = resolve_id(repos, str(target))
            await _exec_optional(
                komodo, "pullRepo", "PullRepo", f"Pull repo {repo_id}", repo=repo_id
            )
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def _handle_deployment_op(
        call: ServiceCall, method: str, type_name: str, label: str
    ) -> None:
        target = call.data.get("deployment")
        if not target:
            raise HomeAssistantError("A target deployment must be specified.")
        for komodo in _require_instances():
            deps = (
                getattr(komodo.coordinator.data, "deployments", None)
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            dep_id = resolve_id(deps, str(target))
            await _exec_optional(komodo, method, type_name, f"{label} {dep_id}", deployment=dep_id)
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    async def handle_pull_deployment(call: ServiceCall) -> None:
        await _handle_deployment_op(call, "pullDeployment", "PullDeployment", "Pull deployment")

    async def handle_deploy_deployment(call: ServiceCall) -> None:
        await _handle_deployment_op(call, "deploy", "Deploy", "Deploy")

    async def handle_run_build(call: ServiceCall) -> None:
        target = call.data.get("build")
        if not target:
            raise HomeAssistantError("A target build must be specified.")
        for komodo in _require_instances():
            builds = (
                komodo.coordinator.data.builds
                if komodo.coordinator and komodo.coordinator.data
                else None
            )
            build_id = resolve_id(builds, str(target))
            await _exec_optional(
                komodo, "runBuild", "RunBuild", f"Run build {build_id}", build=build_id
            )
            if komodo.coordinator:
                await komodo.coordinator.async_request_refresh()

    return {
        SERVICE_CHECK_ALL_UPDATES: handle_check_all_updates,
        SERVICE_DEPLOY_STACK_IF_CHANGED: handle_deploy_stack_if_changed,
        SERVICE_BATCH_DEPLOY_IF_CHANGED: handle_batch_deploy_if_changed,
        SERVICE_PULL_REPO: handle_pull_repo,
        SERVICE_PULL_DEPLOYMENT: handle_pull_deployment,
        SERVICE_DEPLOY_DEPLOYMENT: handle_deploy_deployment,
        SERVICE_RUN_BUILD: handle_run_build,
    }
