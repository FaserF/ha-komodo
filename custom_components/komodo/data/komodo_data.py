# Arrange servers into a mapping where the key is the name property

from komodo_api.types import (
    ListActionsResponse,
    ListAlertsResponse,
    ListAllStackServicesResponse,
    ListBuildsResponse,
    ListProceduresResponse,
    ListServersResponse,
    ListStacksResponse,
    ResourceTargetServer,
    ResourceTargetStack,
)

from .action import KomodoAction
from .build import KomodoBuild
from .deployment import KomodoDeployment
from .procedure import KomodoProcedure
from .repo import KomodoRepo
from .server import KomodoServer
from .service import KomodoService
from .stack import KomodoStack
from .update_record import KomodoUpdateRecord


class KomodoData:
    """Wrapper to represent all data fetched from the API."""

    servers: dict[str, KomodoServer]
    stacks: dict[str, KomodoStack]
    deployments: dict[str, KomodoDeployment]
    repos: dict[str, KomodoRepo]
    builds: dict[str, KomodoBuild]
    procedures: dict[str, KomodoProcedure]
    actions: dict[str, KomodoAction]
    recent_updates: list[KomodoUpdateRecord]
    alert_count: int | None
    alert_list: list[str] | None

    def __init__(self):
        self.servers = {}
        self.stacks = {}
        self.deployments = {}
        self.repos = {}
        self.builds = {}
        self.procedures = {}
        self.actions = {}
        self.recent_updates = []
        self.alert_count = None
        self.alert_list = None

    def add_servers(self, servers: ListServersResponse):
        """Add servers from response."""
        for server in servers:
            self.servers[server.id] = KomodoServer(server)

    def get_server(
        self, server_id: str | None, server_name: str | None = None
    ) -> KomodoServer | None:
        """Get server by ID, creating unknown server placeholder only if ID is non-empty."""
        if not server_id:
            return None
        server = self.servers.get(server_id)
        if server is None:
            server = KomodoServer.unknown(server_id, server_name=server_name)
            self.servers[server_id] = server
        elif server_name and server.is_unknown and server.name.startswith("Unknown Server"):
            server.name = server_name
        return server

    def add_stacks(self, stacks: ListStacksResponse):
        """Add stacks from response.
        services: Mapping of (stack_id, service_name) to service details.
        """
        for _stack in stacks:
            stack = KomodoStack(_stack)
            self.stacks[_stack.id] = stack

            # Update server stack count if assigned to a server
            server = self.get_server(stack.server_id, server_name=stack.server_name)
            if server:
                server.add_stack()
                server.add_services(len(_stack.info.services))

            for service in _stack.info.services:
                stack.add_service(KomodoService(service))

    def add_builds(self, builds: ListBuildsResponse):
        """Add builds from response."""
        for build in builds:
            self.builds[build.id] = KomodoBuild(build)

    def add_procedures(self, procedures: ListProceduresResponse):
        """Add procedures from response."""
        for procedure in procedures:
            self.procedures[procedure.id] = KomodoProcedure(procedure)

    def add_actions(self, actions: ListActionsResponse):
        """Add actions from response."""
        for action in actions:
            self.actions[action.id] = KomodoAction(action)

    def add_deployments(self, deployments) -> None:
        """Add standalone Docker deployments from response."""
        for item in deployments or ():
            dep = KomodoDeployment(item)
            if dep.id:
                self.deployments[dep.id] = dep

    def add_repos(self, repos) -> None:
        """Add Git repository resources from response."""
        for item in repos or ():
            repo = KomodoRepo(item)
            if repo.id:
                self.repos[repo.id] = repo

    def add_updates(self, updates_resp) -> None:
        """Add recent update history entries from ListUpdates response."""
        raw_items = getattr(updates_resp, "updates", None) or updates_resp or ()
        self.recent_updates = [KomodoUpdateRecord(u) for u in raw_items]

    @property
    def pending_updates_count(self) -> int:
        """Return total pending updates across stack services and deployments."""
        stack_pending = sum(
            1
            for stack in self.stacks.values()
            for svc in stack.services.values()
            if svc.update_available
        )
        dep_pending = sum(1 for dep in self.deployments.values() if dep.update_available)
        return stack_pending + dep_pending

    def server_pending_updates_count(self, server_id: str) -> int:
        """Return pending updates count for a specific server."""
        stack_pending = sum(
            1
            for stack in self.stacks.values()
            if stack.server_id == server_id
            for svc in stack.services.values()
            if svc.update_available
        )
        dep_pending = sum(
            1
            for dep in self.deployments.values()
            if dep.server_id == server_id and dep.update_available
        )
        return stack_pending + dep_pending

    @property
    def failed_updates_count(self) -> int:
        """Return count of recent failed Komodo updates."""
        return sum(1 for rec in self.recent_updates if not rec.success)

    def add_stack_services(self, services: ListAllStackServicesResponse):
        """Attach container state/image/labels/digests to the services from add_stacks.

        Must run after add_stacks. Services without a container (stack down,
        server unreachable, swarm mode) keep state None.
        """
        for item in services:
            stack = self.stacks.get(item.stack_id)
            if stack is None:
                continue
            service = stack.services.get(item.service)
            if service is not None:
                if hasattr(service, "apply_stack_service"):
                    service.apply_stack_service(item)
                elif item.container is not None:
                    service.apply_container(item.container)

    def get_stack(self, stack_id: str) -> KomodoStack:
        """Get stack by ID."""
        stack = self.stacks.get(stack_id)
        if stack is None:
            stack = KomodoStack.unknown(stack_id)
            self.stacks[stack_id] = stack
        return stack

    def add_alerts(self, alerts: ListAlertsResponse):
        """Add alerts from response."""
        self.alert_count = len(alerts.alerts) + (0 if alerts.next_page is None else 99)
        self.alert_list = [alert.data.type for alert in alerts.alerts]
        for alert in alerts.alerts:
            if isinstance(alert.target, ResourceTargetServer):
                srv = self.get_server(alert.target.id)
                if srv:
                    srv.add_alert(alert)
            elif isinstance(alert.target, ResourceTargetStack):
                self.get_stack(alert.target.id).add_alert(alert)
