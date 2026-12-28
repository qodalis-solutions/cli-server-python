"""The flow step ``messaging.send``, shared with the flows plugin as the service ``flows.steps:messaging``: sends a message as the flow (its
caller holds the permissions the flow lists, so the flow must grant ``messaging:send``).  The step's idempotency key is the message's, so a
retried step sends once."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_cli_permission

from .model import CHANNELS, MessagingError
from .service import MessagingCaller

__all__ = ["create_messaging_flow_steps"]


def create_messaging_flow_steps(service: Any) -> list[FlowStepType]:
    async def execute(ctx: Any) -> Any:
        c = ctx.config
        permissions = ctx.caller.permissions
        caller = MessagingCaller(name=ctx.caller.user_name, user_id=ctx.caller.user_id, signed_in=True, can_fn=lambda permission: has_cli_permission(permissions, permission))
        message: dict[str, Any] = {
            "channel": str(c.get("channel") if c.get("channel") is not None else ""),
            "to": [x.strip() for x in str(c.get("to") if c.get("to") is not None else "").split(",") if x.strip()],
            "idempotencyKey": ctx.idempotency_key,
        }
        if isinstance(c.get("subject"), str) and c["subject"]:
            message["subject"] = c["subject"]
        if isinstance(c.get("body"), str) and c["body"]:
            message["text"] = c["body"]
        if isinstance(c.get("template"), str) and c["template"]:
            message["template"] = c["template"]
        if isinstance(c.get("data"), dict):
            message["data"] = c["data"]
        try:
            result = await service.send(message, caller)
        except MessagingError as err:
            raise FlowStepError("config_error" if 400 <= err.status < 500 and err.status != 403 else "step_error", err.message) from None
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("step_error", str(err)) from None
        return FlowStepPort(port="out", output={"messageId": result["id"]})

    return [FlowStepType(
        type="messaging.send", secrets=True, title="Send a message", group="Messaging", icon="✉️",
        description="Sends an email, SMS, push or chat message through the messaging plugin (queued; the delivery log shows what happened)",
        ports=["out"],
        config_schema={"type": "object", "properties": {
            "channel": {"type": "string", "title": "Channel", "description": "email, sms, push or chat", "enum": list(CHANNELS)},
            "to": {"type": "string", "title": "To", "description": "The address, device token or chat id (a comma separated list for several)"},
            "subject": {"type": "string", "title": "Subject"},
            "body": {"type": "string", "title": "Body", "description": "The text of the message", "format": "multiline"},
            "template": {"type": "string", "title": "Template", "description": "A template key of the messaging plugin (with data)",
                         "choices": {"provider": "messaging.templates", "allowCustom": True}},
            "data": {"type": "object", "title": "Data", "description": "The values of the template"}}, "required": ["channel", "to"]},
        output_schema={"type": "object", "properties": {"messageId": {"type": "string"}}},
        required_permissions=["messaging:send"], execute=execute)]
