"""The flow step ``docker.container``, shared with the flows plugin as the service ``flows.steps:docker``: starts, stops or restarts a container as the flow,
through the plugin's own rules (hidden, protected and locked containers, read-only mode, the audit log)."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_cli_permission

from .engine import DockerError
from .service import DockerCaller

__all__ = ["create_docker_flow_steps"]

ACTIONS = ("start", "stop", "restart")


def create_docker_flow_steps(service: Callable[[], Any]) -> list[FlowStepType]:
    async def execute(ctx: Any) -> Any:
        action = str(ctx.config.get("action") or "")
        if action not in ACTIONS:
            raise FlowStepError("config_error", f"action must be {', '.join(ACTIONS)}")
        permissions = ctx.caller.permissions
        if not has_cli_permission(permissions, "docker:manage"):
            raise FlowStepError("permission_denied", "needs docker:manage")
        caller = DockerCaller(name=ctx.caller.user_name, signed_in=True, admin=has_cli_permission(permissions, "docker:admin"))
        host = ctx.config.get("host") if isinstance(ctx.config.get("host"), str) and ctx.config.get("host") else None
        try:
            result = await service().container_action(host, str(ctx.config.get("container") or ""), action, caller)
        except DockerError as err:
            raise FlowStepError("permission_denied" if err.status == 403 else "config_error" if err.status == 404 else "step_error", err.message) from None
        return FlowStepPort(port="out", output={"state": result["container"]["state"]})

    return [FlowStepType(
        type="docker.container", title="Start, stop or restart a container", group="Docker", icon="🐳",
        description="Starts, stops or restarts a container. The plugin's rules apply: a protected, locked or hidden container, or a read-only plugin, fail the step.",
        ports=["out"], required_permissions=["docker:manage"],
        config_schema={"type": "object", "properties": {
            "container": {"type": "string", "title": "Container", "description": "Its name or id", "format": "docker-container",
                          "choices": {"provider": "docker.containers", "paramsFrom": {"host": "host"}, "allowCustom": True}},
            "action": {"type": "string", "title": "Action", "enum": list(ACTIONS), "default": "restart"},
            "host": {"type": "string", "title": "Docker host", "description": "A host of the plugin (default: the local one)", "choices": {"provider": "docker.hosts"}}}, "required": ["container", "action"]},
        output_schema={"type": "object", "properties": {"state": {"type": "string"}}}, execute=execute)]
