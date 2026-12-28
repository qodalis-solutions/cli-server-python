"""The flow step ``users.notify``, shared with the flows plugin as the service ``flows.steps:users``: tells people through the server's notifications.
The people are the actors of section 7c: named users (id or name), the members of groups (as of now) and, for a permission, everyone who holds it
through a group.  One notification per flow step: a second run updates it for the people it names."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_cli_permission
from qodalis_cli_server_abstractions.definitions import actors_empty, validate_actors

__all__ = ["create_users_flow_steps"]


def create_users_flow_steps(user_store: Callable[[], Any], group_store: Callable[[], Any], notifications: Callable[[], Any]) -> list[FlowStepType]:
    async def execute(ctx: Any) -> Any:
        if not has_cli_permission(ctx.caller.permissions, "users:read"):
            raise FlowStepError("permission_denied", "needs users:read")
        service = notifications()
        if service is None:
            raise FlowStepError("step_unavailable", "the server has no notifications service")
        given = ctx.config.get("actors")
        if not isinstance(given, dict) or actors_empty(given) or validate_actors(given, "actors"):
            raise FlowStepError("config_error", "actors must name users, groups or a permission")
        wanted: dict[str, None] = {}
        users = [u for u in await user_store().get_users() if not getattr(u, "disabled", False)]
        for name in given.get("users") or []:
            user = next((u for u in users if u.id == name or u.name.lower() == str(name).lower()), None)
            if user is not None:
                wanted[user.id] = None
        groups = {str(g).lower() for g in given.get("groups") or []}
        if groups:
            for u in users:
                if any(g.lower() in groups for g in (getattr(u, "groups", None) or [])):
                    wanted[u.id] = None
        if given.get("permission"):
            holding = {g.name.lower() for g in await group_store().get_groups() if has_cli_permission(list(g.permissions or []), given["permission"])}
            for u in users:
                if any(g.lower() in holding for g in (getattr(u, "groups", None) or [])):
                    wanted[u.id] = None
        if not wanted:
            return FlowStepPort(port="out", output={"count": 0})
        link = ctx.config.get("link") if isinstance(ctx.config.get("link"), str) and ctx.config.get("link") else None
        notification: dict[str, Any] = {
            "kind": "flows.notify", "severity": "info", "title": str(ctx.config.get("title") or "")[:200], "message": str(ctx.config.get("message") or "")[:2000],
            "data": {"flowId": ctx.flow.id, "flowName": ctx.flow.name, "runId": ctx.run_id, "nodeId": ctx.node_id},
            "key": f"flows:{ctx.flow.id}:{ctx.node_id}", "audienceUsers": list(wanted),
        }
        if link:
            notification["link"] = link
        try:
            service.notify(notification)
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("step_error", str(err)) from None
        return FlowStepPort(port="out", output={"count": len(wanted)})

    return [FlowStepType(
        type="users.notify", title="Notify a user or a group", group="Users", icon="🔔",
        description="Sends a notification to the named users, the members of the named groups and the holders of a permission (resolved when the step runs). Only they see it in the Console.",
        ports=["out"], required_permissions=["users:read"],
        config_schema={"type": "object", "properties": {
            "actors": {"type": "object", "title": "Who", "description": "users (ids or names), groups and permission",
                       "properties": {"users": {"type": "array", "items": {"type": "string"}, "choices": {"provider": "users", "allowCustom": True}},
                                      "groups": {"type": "array", "items": {"type": "string"}, "choices": {"provider": "groups"}},
                                      "permission": {"type": "string", "format": "permission", "choices": {"provider": "permissions", "allowCustom": True}}}},
            "title": {"type": "string", "title": "Title"}, "message": {"type": "string", "title": "Message", "format": "multiline"},
            "link": {"type": "string", "title": "Link", "description": "A Console path or an http(s) URL"}}, "required": ["actors", "title"]},
        output_schema={"type": "object", "properties": {"count": {"type": "integer"}}}, execute=execute)]
