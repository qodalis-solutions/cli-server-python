"""The demo's own event types, each with its audience and schema (an undeclared type is internal: no socket receives it).

- ``demo:ping``: for everyone signed in, and a person may publish it (``events publish demo:ping --data '{"note":"hi"}'``), so a flow can react to it.
- ``demo:order-placed``: only for holders of ``demo:read``; the demo publishes it itself (``demo order``).
- ``demo:fail``: published by ``demo fail-event``; the group ``demo.always-fails`` always raises on it, so after the retries it is a dead letter
  (``events dead-letters --group demo.always-fails``, then ``events replay`` or ``events discard``).
"""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration, CliEventSubscribeOptions, event_fields

from processors.cli_demo_command_processor import demo_event_bus

DEMO_EVENTS = [
    CliEventDeclaration("demo:ping", "A ping anyone may publish", "Demo", audience="authenticated", publishable=True, schema=event_fields({"note": "string"}), sample={"note": "hi"}),
    CliEventDeclaration("demo:order-placed", "An order was placed (demo command `demo order`)", "Demo", audience={"permission": "demo:read"},
                        schema=event_fields({"orderId": "string", "total": "number"}), sample={"orderId": "o-1", "total": 42}),
    CliEventDeclaration("demo:fail", "An event the demo group `demo.always-fails` always fails on (dead letters and replay)", "Demo", audience="authenticated",
                        schema=event_fields({"n": "number"}), sample={"n": 1}),
]


def register_demo_events(catalog, bus) -> None:  # noqa: ANN001
    """Declares the demo's events and subscribes the group that always fails (max_attempts 3, so a dead letter appears after the first retries)."""
    catalog.add("demo", DEMO_EVENTS)
    demo_event_bus["current"] = bus

    def always_fails(event) -> None:  # noqa: ANN001
        raise RuntimeError("the demo group always fails")

    bus.subscribe("demo:fail", always_fails, CliEventSubscribeOptions(group="demo.always-fails", max_attempts=3))
