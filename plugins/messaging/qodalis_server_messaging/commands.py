"""Terminal commands: ``messaging`` — ``send``, ``log``, ``show``, ``retry``, ``providers list|test``, ``templates list|preview``
and ``suppress list|add|rm`` (port of the Node reference ``commands.ts``).  Each subcommand declares the permission it needs; the
service checks it again against the caller built from the command's context.  Lists take ``--skip`` / ``--take``."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    QdPageRequest,
    QdPaging,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from .model import MESSAGING_ADMIN, MESSAGING_MANAGE, MESSAGING_READ, MESSAGING_SEND, MessagingError
from .service import SYSTEM_CALLER, MessagingCaller, MessagingService

TONES = {"queued": "info", "sending": "info", "sent": "success", "delivered": "success", "bounced": "error", "complained": "error",
         "failed": "error", "suppressed": "warning", "rate_limited": "warning", "cancelled": "muted"}

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


def terminal_caller() -> MessagingCaller:
    """The signed-in user running the command, or (a server without sign-in) the system."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
        from qodalis_server_abstractions.config import has_qd_permission
    except ImportError:
        return SYSTEM_CALLER
    caller = get_qd_caller()
    if caller is None:
        return SYSTEM_CALLER
    granted = list(getattr(caller, "permissions", None) or [])
    return MessagingCaller(name=getattr(caller, "user_name", None) or None, user_id=getattr(caller, "user_id", None), signed_in=True,
                           can_fn=lambda permission: has_qd_permission(granted, permission))


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def _arg(command: CliProcessCommand, name: str) -> str | None:
    value = (command.args or {}).get(name)
    if value is None or value is True or value == "":
        return None
    return str(value)


def _json_arg(command: CliProcessCommand, default: Any) -> Any:
    raw = _arg(command, "data")
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        raise MessagingError("--data must be valid JSON", 400) from None


def _fail(out: CliOutput, error: BaseException) -> int:
    out.error(f"Error: {error.message if isinstance(error, MessagingError) else error}")
    return 1


class _Sub(CliCommandProcessor):
    value_required = False

    def __init__(self, service: MessagingService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return _fail(out, exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:  # pragma: no cover - abstract
        raise NotImplementedError


class _Send(_Sub):
    command = "send"
    description = "Sends a message (queued; the log shows what happened)"
    required_permissions = [MESSAGING_SEND]
    parameters = [
        CliCommandParameterDescriptor("channel", "email, sms, push or chat", True, "string"),
        CliCommandParameterDescriptor("to", "The recipient address (a comma separated list for several)", True, "string"),
        CliCommandParameterDescriptor("template", "The template key (with --data)", False, "string"),
        CliCommandParameterDescriptor("data", "The template data as JSON: --data '{\"name\":\"Ana\"}'", False, "string"),
        CliCommandParameterDescriptor("language", "The template language (default en)", False, "string"),
        CliCommandParameterDescriptor("subject", "The subject", False, "string"),
        CliCommandParameterDescriptor("text", "The text body", False, "string"),
        CliCommandParameterDescriptor("provider", "Force this provider", False, "string"),
        _JSON,
    ]
    examples = [CliCommandExample("messaging send --channel email --to ana@example.com --subject Hi --text 'Hello'", "Send a plain message")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        data = _json_arg(command, None)
        message = {
            "channel": _arg(command, "channel") or "",
            "to": [a.strip() for a in (_arg(command, "to") or "").split(",") if a.strip()],
            "template": _arg(command, "template"), "data": data, "language": _arg(command, "language"),
            "subject": _arg(command, "subject"), "text": _arg(command, "text"), "provider": _arg(command, "provider"),
        }
        result = await self.service.send({k: v for k, v in message.items() if v is not None}, terminal_caller())
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            out.success(f"Message {result['id']}: {result['status']}")
        return 0


class _Log(_Sub):
    command = "log"
    description = "The delivery log: status, channel, recipient, provider and time"
    required_permissions = [MESSAGING_READ]
    parameters = [
        CliCommandParameterDescriptor("status", "queued, sent, delivered, failed, bounced, ...", False, "string"),
        CliCommandParameterDescriptor("channel", "email, sms, push or chat", False, "string"),
        CliCommandParameterDescriptor("to", "An address", False, "string"),
        CliCommandParameterDescriptor("template", "A template key", False, "string"),
        _JSON, *QdPaging.parameters(20),
    ]
    examples = [CliCommandExample("messaging log --status failed", "The failed messages")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        paging = QdPaging.from_command(command, 20)
        page = QdPageRequest(paging.skip, min(paging.take, 100))
        query = self.service.parse_query({k: _arg(command, k) for k in ("status", "channel", "to", "template")})
        result = await self.service.list_messages(terminal_caller(), replace(query, skip=page.skip, take=page.take))
        if _flag(command, "json"):
            out.text(json.dumps({"items": result["items"], "total": result["total"]}, indent=2, ensure_ascii=False))
            return 0
        items = result["items"]
        if not items:
            out.info("No messages.")
            return 0
        out.table(
            [[m["id"], m["channel"], ", ".join(m["to"]), m.get("template") or "", m["status"], m.get("provider") or "", m["createdAt"]] for m in items],
            [col.code("Id"), col.text("Channel"), col.text("To"), col.text("Template"), col.status("Status", TONES), col.text("Provider"), col.datetime("Created")],
            page=page, total=result["total"],
        )
        return 0


class _Show(_Sub):
    command = "show"
    read_only = True
    description = "One message with its timeline"
    required_permissions = [MESSAGING_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        message_id = (get_positionals(command) or [""])[0]
        if not message_id:
            return _fail(out, MessagingError("name the message: messaging show <id>"))
        m = await self.service.get_message(terminal_caller(), message_id)
        if _flag(command, "json"):
            out.text(json.dumps(m, indent=2, ensure_ascii=False))
            return 0
        out.heading(f"Message {m['id']}", icon="file")
        out.key_value({"Channel": m["channel"], "To": ", ".join(m["to"]), "Status": m["status"], "Provider": m.get("provider") or "",
                       "Attempts": str(m["attempts"]), "Error": m.get("error") or "", "Subject": m.get("subject") or ""})
        out.table([[e["at"], e["status"], e.get("detail") or ""] for e in m["events"]],
                  [col.datetime("At"), col.status("Status", TONES), col.text("Detail")])
        return 0


class _Retry(_Sub):
    command = "retry"
    destructive = True
    description = "Retries a failed message"
    required_permissions = [MESSAGING_MANAGE]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        message_id = (get_positionals(command) or [""])[0]
        if not message_id:
            return _fail(out, MessagingError("name the message: messaging retry <id>"))
        await self.service.retry(terminal_caller(), message_id)
        out.success(f"Message {message_id} is queued again.")
        return 0


class _Group(CliCommandProcessor):
    """A command with subcommands; run alone it does what its first subcommand (the list) does."""

    value_required = False
    required_permissions: list[str] = []

    def __init__(self, subs: list[ICliCommandProcessor]) -> None:
        self._subs = subs

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._subs[0].handle_output(command, out)


class _ProvidersList(_Sub):
    command = "list"
    description = "Lists the providers: type, channels, order, state"
    required_permissions = [MESSAGING_ADMIN]
    parameters = [_JSON, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        paging = QdPaging.from_command(command, 20)
        size = min(paging.take, 100)
        result = await self.service.list_providers(terminal_caller(), {"skip": paging.skip, "take": size})
        items = result["items"]
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No providers.")
            return 0
        out.table(
            [[p["id"], p.get("type") or "", ", ".join(p.get("channels") or []), p["priority"],
              ("enabled" if p["enabled"] else "disabled") + (" (certificate not verified)" if p.get("certificateVerified") is False else ""),
              "code" if p.get("readOnly") else "stored"] for p in items],
            [col.code("Id"), col.text("Type"), col.text("Channels"), col.number("Order"), col.text("State"), col.text("Source")],
            page=QdPageRequest(paging.skip, size), total=result["total"],
        )
        return 0


class _ProvidersTest(_Sub):
    command = "test"
    description = "Checks a provider's credentials"
    required_permissions = [MESSAGING_ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        provider_id = (get_positionals(command) or [""])[0]
        if not provider_id:
            return _fail(out, MessagingError("name the provider: messaging providers test <id>"))
        result = await self.service.test_provider(terminal_caller(), provider_id)
        if result.get("ok"):
            out.success(f"{provider_id}: ok")
            return 0
        out.error(f"{provider_id}: {result.get('error')}")
        return 1


class _ProvidersGroup(_Group):
    command = "providers"
    read_only = True
    description = "Providers: list, test"


class _TemplatesList(_Sub):
    command = "list"
    description = "Lists the templates (defaults and overrides)"
    required_permissions = [MESSAGING_MANAGE]
    parameters = [_JSON, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        paging = QdPaging.from_command(command, 20)
        size = min(paging.take, 100)
        result = await self.service.list_templates(terminal_caller(), {"skip": paging.skip, "take": size})
        items = result["items"]
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        out.table(
            [[t["key"], t["channel"], t["language"], t["version"], "default" if t["isDefault"] else "override"] for t in items],
            [col.code("Key"), col.text("Channel"), col.text("Language"), col.number("Version"), col.text("Source")],
            page=QdPageRequest(paging.skip, size), total=result["total"],
        )
        return 0


class _TemplatesPreview(_Sub):
    command = "preview"
    description = "Renders a template with data"
    required_permissions = [MESSAGING_MANAGE]
    parameters = [
        CliCommandParameterDescriptor("channel", "email, sms, push or chat", True, "string"),
        CliCommandParameterDescriptor("language", "The language (default en)", False, "string"),
        CliCommandParameterDescriptor("data", "The data as JSON", False, "string"),
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        key = (get_positionals(command) or [""])[0]
        if not key:
            return _fail(out, MessagingError("name the template: messaging templates preview <key> --channel email"))
        rendered = await self.service.preview(terminal_caller(), {
            "key": key, "channel": _arg(command, "channel"), "language": _arg(command, "language"), "data": _json_arg(command, {}),
        })
        if rendered.get("subject"):
            out.text(f"Subject: {rendered['subject']}")
        if rendered.get("text"):
            out.text(rendered["text"])
        if rendered.get("html"):
            out.text(rendered["html"])
        return 0


class _TemplatesGroup(_Group):
    command = "templates"
    read_only = True
    description = "Templates: list, preview"


class _SuppressList(_Sub):
    command = "list"
    read_only = True
    description = "Lists the suppressed addresses"
    required_permissions = [MESSAGING_ADMIN]
    parameters = [
        CliCommandParameterDescriptor("channel", "email, sms, push or chat", False, "string"),
        CliCommandParameterDescriptor("q", "Text in the address", False, "string"),
        _JSON, *QdPaging.parameters(20),
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        paging = QdPaging.from_command(command, 20)
        size = min(paging.take, 100)
        result = await self.service.list_suppressions(terminal_caller(), {
            "channel": _arg(command, "channel"), "q": _arg(command, "q"), "skip": paging.skip, "take": size,
        })
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not result["items"]:
            out.info("No suppressed addresses.")
            return 0
        out.table(
            [[s["channel"], s["address"], s["reason"], s["createdAt"], s.get("detail") or ""] for s in result["items"]],
            [col.text("Channel"), col.code("Address"), col.text("Reason"), col.datetime("Since"), col.text("Detail")],
            page=QdPageRequest(paging.skip, size), total=result["total"],
        )
        return 0


_CHANNEL = CliCommandParameterDescriptor("channel", "email, sms, push or chat (default email)", False, "string")


class _SuppressAdd(_Sub):
    command = "add"
    description = "Suppresses an address: nothing is sent to it"
    required_permissions = [MESSAGING_ADMIN]
    parameters = [_CHANNEL]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        address = (get_positionals(command) or [""])[0]
        if not address:
            return _fail(out, MessagingError("name the address: messaging suppress add <address>"))
        await self.service.add_suppression(terminal_caller(), {"channel": _arg(command, "channel") or "email", "address": address, "reason": "manual"})
        out.success(f"{address} is suppressed.")
        return 0


class _SuppressRm(_Sub):
    command = "rm"
    destructive = True
    description = "Removes an address from the suppression list"
    required_permissions = [MESSAGING_ADMIN]
    parameters = [_CHANNEL]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        address = (get_positionals(command) or [""])[0]
        if not address:
            return _fail(out, MessagingError("name the address: messaging suppress rm <address>"))
        await self.service.remove_suppression(terminal_caller(), _arg(command, "channel") or "email", address)
        out.success(f"{address} is not suppressed any more.")
        return 0


class _SuppressGroup(_Group):
    command = "suppress"
    description = "The suppression list: list, add, rm"


class CliMessagingCommandProcessor(CliCommandProcessor):
    """``messaging``: ``send``, ``log``, ``show``, ``retry``, ``providers``, ``templates`` and ``suppress``."""

    command = "messaging"
    description = "Messaging: send email, SMS, push and chat messages, the delivery log, templates, providers and suppressions"
    module = "messaging"
    icon = "✉️"
    value_required = False
    required_permissions: list[str] = []

    def __init__(self, service: MessagingService) -> None:
        self._log = _Log(service)
        self._processors: list[ICliCommandProcessor] = [
            _Send(service), self._log, _Show(service), _Retry(service),
            _ProvidersGroup([_ProvidersList(service), _ProvidersTest(service)]),
            _TemplatesGroup([_TemplatesList(service), _TemplatesPreview(service)]),
            _SuppressGroup([_SuppressList(service), _SuppressAdd(service), _SuppressRm(service)]),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._log.handle_output(command, out)


def create_command_processors(service: MessagingService) -> list[ICliCommandProcessor]:
    """The processors to register: the single ``messaging`` command."""
    return [CliMessagingCommandProcessor(service)]
