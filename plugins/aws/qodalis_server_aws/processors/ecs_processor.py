from __future__ import annotations

from typing import Any

from qodalis_server_abstractions import (
    get_positional_text,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
    col,
)

from ..services.aws_credential_manager import AwsCredentialManager
from ..utils.output_helpers import (
    ECS_CLUSTER_TONES,
    ECS_SERVICE_TONES,
    ECS_TASK_TONES,
    iso_date,
    get_output_format,
    region_of,
    with_progress,
    write_error,
    write_list,
    write_sub_commands,
)


class _EcsClustersProcessor(CliCommandProcessor):
    """Lists all ECS clusters with status and task counts."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "clusters"

    @property
    def description(self) -> str:
        return "List ECS clusters"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The clusters: a typed table (Status a status, task counts numbers), rows open ``aws ecs services <name>``."""
        client = self._credential_manager.get_client("ecs", region=region_of(command))

        def call() -> list[dict[str, Any]]:
            arns = client.list_clusters().get("clusterArns", [])
            return client.describe_clusters(clusters=arns).get("clusters", []) if arns else []

        try:
            clusters = with_progress(out, command, "Listing ECS clusters ...", call)
        except Exception as exc:
            return write_error(out, f"Failed to list ECS clusters: {exc}")
        if not clusters:
            out.info("No ECS clusters found.")
            return 0
        return write_list(
            out, command,
            raw=clusters,
            text_rows=[
                [c.get("clusterName", "(unknown)"), c.get("status", "(unknown)"), str(c.get("runningTasksCount", 0)),
                 str(c.get("pendingTasksCount", 0))]
                for c in clusters
            ],
            rows=[[c.get("clusterName"), c.get("status"), c.get("runningTasksCount", 0), c.get("pendingTasksCount", 0)]
                  for c in clusters],
            columns=[col.text("Cluster Name"), col.status("Status", ECS_CLUSTER_TONES), col.number("Running Tasks"),
                     col.number("Pending Tasks")],
            row_command=[f"aws ecs services {c['clusterName']}" if c.get("clusterName") else None for c in clusters],
        )


class _EcsServicesProcessor(CliCommandProcessor):
    """Lists ECS services in a specified cluster."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "services"

    @property
    def description(self) -> str:
        return "List ECS services in a cluster"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The services of a cluster: a typed table; action Tasks."""
        cluster = get_positional_text(command)
        if not cluster:
            return write_error(out, "Cluster name or ARN is required. Usage: ecs services <cluster>")
        client = self._credential_manager.get_client("ecs", region=region_of(command))

        def call() -> list[dict[str, Any]]:
            arns = client.list_services(cluster=cluster).get("serviceArns", [])
            return client.describe_services(cluster=cluster, services=arns).get("services", []) if arns else []

        try:
            services = with_progress(out, command, f"Listing ECS services in {cluster} ...", call)
        except Exception as exc:
            return write_error(out, f"Failed to list ECS services: {exc}")
        if not services:
            out.info(f'No ECS services found in cluster "{cluster}".')
            return 0
        write_list(
            out, command,
            raw=services,
            text_rows=[
                [s.get("serviceName", "(unknown)"), s.get("status", "(unknown)"), str(s.get("desiredCount", 0)),
                 str(s.get("runningCount", 0)), str(s.get("pendingCount", 0))]
                for s in services
            ],
            rows=[[s.get("serviceName"), s.get("status"), s.get("desiredCount", 0), s.get("runningCount", 0),
                   s.get("pendingCount", 0)] for s in services],
            columns=[col.text("Service Name"), col.status("Status", ECS_SERVICE_TONES), col.number("Desired"),
                     col.number("Running"), col.number("Pending")],
        )
        if get_output_format(command) == "table":
            out.actions([{"label": "Tasks", "command": f"aws ecs tasks {cluster}"}])
        return 0


class _EcsTasksProcessor(CliCommandProcessor):
    """Lists ECS tasks in a specified cluster."""

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._credential_manager = credential_manager

    @property
    def command(self) -> str:
        return "tasks"

    @property
    def description(self) -> str:
        return "List ECS tasks in a cluster"

    @property
    def value_required(self) -> bool | None:
        return True

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor(name="region", description="AWS region override", required=False, type="string", aliases=["-r"]),
            CliCommandParameterDescriptor(name="output", description="Output format (table|json|text)", required=False, type="string", aliases=["-o"], default_value="table"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """The tasks of a cluster: a typed table (Started a datetime)."""
        cluster = get_positional_text(command)
        if not cluster:
            return write_error(out, "Cluster name or ARN is required. Usage: ecs tasks <cluster>")
        client = self._credential_manager.get_client("ecs", region=region_of(command))

        def call() -> list[dict[str, Any]]:
            arns = client.list_tasks(cluster=cluster).get("taskArns", [])
            return client.describe_tasks(cluster=cluster, tasks=arns).get("tasks", []) if arns else []

        try:
            tasks = with_progress(out, command, f"Listing ECS tasks in {cluster} ...", call)
        except Exception as exc:
            return write_error(out, f"Failed to list ECS tasks: {exc}")
        if not tasks:
            out.info(f'No ECS tasks found in cluster "{cluster}".')
            return 0

        def last(arn: Any) -> str | None:
            return arn.split("/")[-1] if arn else None

        return write_list(
            out, command,
            raw=tasks,
            text_rows=[
                [
                    last(t.get("taskArn")) or "(unknown)",
                    t.get("lastStatus", "(unknown)"),
                    last(t.get("taskDefinitionArn")) or "(unknown)",
                    t["startedAt"].strftime("%Y-%m-%d %H:%M:%S") if t.get("startedAt") else "(not started)",
                ]
                for t in tasks
            ],
            rows=[[last(t.get("taskArn")), t.get("lastStatus"), last(t.get("taskDefinitionArn")), iso_date(t.get("startedAt"))]
                  for t in tasks],
            columns=[col.code("Task ID"), col.status("Status", ECS_TASK_TONES), col.text("Definition"),
                     col.datetime("Started")],
        )


class AwsEcsProcessor(CliCommandProcessor):
    """Parent processor for ECS sub-commands (clusters, services, tasks)."""
    read_only = True

    def __init__(self, credential_manager: AwsCredentialManager) -> None:
        super().__init__()
        self._sub_processors: list[ICliCommandProcessor] = [
            _EcsClustersProcessor(credential_manager),
            _EcsServicesProcessor(credential_manager),
            _EcsTasksProcessor(credential_manager),
        ]

    @property
    def command(self) -> str:
        return "ecs"

    @property
    def description(self) -> str:
        return "AWS ECS operations — clusters, services, tasks"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        """Returns sub-processors for ECS operations."""
        return self._sub_processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return write_sub_commands(out, "aws ecs", self.description, self._sub_processors)
