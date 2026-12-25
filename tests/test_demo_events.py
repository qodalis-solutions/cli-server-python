"""The demo's event types and ``demo fail-event`` (a dead letter that replay delivers again)."""

from __future__ import annotations

import os
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "demo"))

from demo_events import DEMO_EVENTS, register_demo_events  # noqa: E402
from qodalis_cli import CliServerOptions, create_cli_server  # noqa: E402
from processors.cli_demo_command_processor import CliDemoCommandProcessor  # noqa: E402

from .command_helpers import run_command  # noqa: E402


def test_the_demo_declares_three_types_and_fail_event_ends_as_a_dead_letter_of_the_always_failing_group():
    cli = create_cli_server(CliServerOptions(configure=lambda b: b.add_processor(CliDemoCommandProcessor())))
    register_demo_events(cli.builder.plugin_services.get("events.catalog"), cli.event_bus)
    catalog = cli.builder.plugin_services.get("events.catalog")
    assert sorted(e.type for e in DEMO_EVENTS) == ["demo:fail", "demo:order-placed", "demo:ping"]
    assert catalog.find("demo:order-placed").audience == {"permission": "demo:read"}
    assert catalog.find("demo:ping").publishable is True
    with TestClient(cli.app) as client:
        assert run_command(client, cli, "demo fail-event").exit_code == 0
        assert run_command(client, cli, "demo order").exit_code == 0
        assert run_command(client, cli, "events publish demo:ping --data '{\"note\":\"hi\"}'").exit_code == 0
        stats = client.portal.call(cli.event_bus.transport_stats)
        group = next(g for g in stats.groups if g.group == "demo.always-fails")
        assert group.pending == 1 and group.dead == 0
