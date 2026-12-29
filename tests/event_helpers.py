"""Declares test event types in a server's catalog (an undeclared type is internal and reaches no socket)."""

from __future__ import annotations

from typing import Any

from qodalis_server.events import EVENTS_CATALOG_SERVICE
from qodalis_server_abstractions import QdEventDeclaration, event_fields


def declare(result: Any, event_type: str, audience: Any = "authenticated", *fields: str, publishable: bool = True) -> None:
    result.event_catalog.add(
        "tests", [QdEventDeclaration(event_type, event_type, "Tests", audience=audience, publishable=publishable, schema=event_fields(*fields))],
    )


def bus_with_core_events():
    """A bus whose catalog holds the core's own event declarations (what ``create_qd_server`` gives its bus)."""
    from qodalis_server.events import QdEventCatalog
    from qodalis_server.events.core_declarations import CORE_EVENT_DECLARATIONS
    from qodalis_server.services.qd_event_bus import QdEventBus

    catalog = QdEventCatalog()
    catalog.add("core", CORE_EVENT_DECLARATIONS)
    return QdEventBus(catalog=lambda: catalog)
