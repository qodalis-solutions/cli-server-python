"""Declares test event types in a server's catalog (an undeclared type is internal and reaches no socket)."""

from __future__ import annotations

from typing import Any

from qodalis_cli.events import EVENTS_CATALOG_SERVICE
from qodalis_cli_server_abstractions import CliEventDeclaration, event_fields


def declare(result: Any, event_type: str, audience: Any = "authenticated", *fields: str, publishable: bool = True) -> None:
    result.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add(
        "tests", [CliEventDeclaration(event_type, event_type, "Tests", audience=audience, publishable=publishable, schema=event_fields(*fields))],
    )


def bus_with_core_events():
    """A bus whose catalog holds the core's own event declarations (what ``create_cli_server`` gives its bus)."""
    from qodalis_cli.events import CliEventCatalog
    from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS
    from qodalis_cli.services.cli_event_bus import CliEventBus

    catalog = CliEventCatalog()
    catalog.add("core", CORE_EVENT_DECLARATIONS)
    return CliEventBus(catalog=lambda: catalog)
