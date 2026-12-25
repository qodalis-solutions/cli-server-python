"""``events``: the event catalog and publishing from the terminal.  ``events catalog [--q] [--page] [--size] [--json]`` needs
``events:read``, ``events publish <type> [--data <json>]`` needs ``events:publish``."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliEventAudience,
    CliEventPublishOptions,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    ICliEventBus,
    col,
    get_positionals,
)
from qodalis_cli_server_abstractions.config import has_cli_permission

from ..events import CliEventCatalog
from ..services.cli_command_executor_service import get_cli_caller

READ = "events:read"
PUBLISH = "events:publish"
_TYPE_RE = re.compile(r"^[^\s:*]+:[^\s*]+$")


def _int_arg(command: CliProcessCommand, name: str, fallback: int, low: int, high: int) -> int:
    """A whole number from ``low`` to ``high`` in ``--name``, else ``fallback``."""
    raw = (command.args or {}).get(name)
    if isinstance(raw, bool):
        return fallback
    if isinstance(raw, int):
        number: Optional[int] = raw
    elif isinstance(raw, str) and re.fullmatch(r"\d+", raw):
        number = int(raw)
    else:
        number = None
    return number if number is not None and low <= number <= high else fallback


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or value == "true"


class EventsCatalogProcessor(CliCommandProcessor):
    command = "catalog"
    description = "Lists the event types the server and its plugins publish, sorted by type"
    required_permissions = [READ]
    parameters = [
        CliCommandParameterDescriptor("q", "Text in the type or the description", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean"),
    ]

    def __init__(self, catalog: CliEventCatalog) -> None:
        self._catalog = catalog

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        q = (command.args or {}).get("q")
        page = _int_arg(command, "page", 1, 1, 1_000_000)
        size = _int_arg(command, "size", 20, 1, 100)
        found = self._catalog.search(q if isinstance(q, str) else None)
        items = found[(page - 1) * size:page * size]
        if _flag(command, "json"):
            out.text(json.dumps({"items": [e.to_dict() for e in items], "total": len(found)}, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No events.")
            return 0
        out.table(
            [[e.type, e.group, e.source, e.permission or "", e.description] for e in items],
            [col.code("Type"), col.text("Group"), col.text("Source"), col.code("Permission"), col.text("Description")],
            page={"skip": (page - 1) * size, "take": size}, total=len(found),
        )
        return 0


class EventsPublishProcessor(CliCommandProcessor):
    command = "publish"
    description = "Publishes an event (events publish <type> [--data <json>]); the audience is the catalog entry's permission, else everyone"
    value_required: Optional[bool] = True
    required_permissions = [PUBLISH]
    parameters = [CliCommandParameterDescriptor("data", "The event data, a JSON object", False, "string")]

    def __init__(self, catalog: CliEventCatalog, bus: Callable[[], Optional[ICliEventBus]]) -> None:
        self._catalog = catalog
        self._bus = bus

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        def fail(text: str) -> int:
            out.error(f"Error: {text}")
            return 1

        positionals = get_positionals(command)
        if not positionals:
            return fail("usage: events publish <type> [--data <json>]")
        type = positionals[0]  # noqa: A001 - the spec's name
        if not _TYPE_RE.match(type):
            return fail(f"invalid event type: {type} (namespace:name)")
        data: dict[str, Any] = {}
        raw = (command.args or {}).get("data")
        if raw is not None and raw is not True and raw != "":
            try:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                return fail("--data is not valid JSON")
            if not isinstance(parsed, dict):
                return fail("--data must be a JSON object")
            data = parsed
        bus = self._bus()
        if bus is None:
            return fail("the event bus is not available")
        entry = self._catalog.find(type)
        if entry is not None and not entry.publishable:
            return fail(f"the event type {type} is reserved: only the {entry.source} plugin publishes it")
        permission = entry.permission if entry is not None else None
        # Source "manual": told apart from a real event of the same type
        await bus.publish(
            type, data, CliEventAudience(permission=permission) if permission else None,
            options=CliEventPublishOptions(source="manual"),
        )
        out.success(f"Published {type}.")
        return 0


class CliEventsCommandProcessor(CliCommandProcessor):
    """The ``events`` command (see the module's docstring)."""

    command = "events"
    description = "Server events: the catalog of event types, and publishing one"
    module = "events"
    icon = "📣"

    def __init__(self, catalog: CliEventCatalog, bus: Callable[[], Optional[ICliEventBus]]) -> None:
        self._list = EventsCatalogProcessor(catalog)
        self._processors: list[ICliCommandProcessor] = [self._list, EventsPublishProcessor(catalog, bus)]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    @property
    def parameters(self) -> list[Any]:
        return self._list.parameters

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the catalog (the root has no permission of its own, so it is checked here)."""
        caller = get_cli_caller()
        if caller is not None and not has_cli_permission(caller.permissions, READ):
            out.error(f"Error: forbidden: missing permission {READ}")
            return 1
        return await self._list.handle_output(command, out)
