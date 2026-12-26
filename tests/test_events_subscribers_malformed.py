"""A malformed provider entry (no pattern, a pattern that is not text, an unknown kind...) is left out and the answer is ``incomplete``, never a 500 (contract 32)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import CliEventSubscribersRegistry
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_server_abstractions.events import EVENTS_SUBSCRIBERS_SERVICE, query_event_subscribers

from .command_helpers import V1


def test_malformed_entries_are_left_out_and_the_good_ones_are_kept():
    bus = CliEventBus()
    reg = CliEventSubscribersRegistry(lambda: bus, lambda: [])
    reg.for_source("acme-plugin").register(None, lambda: [
        {"kind": "flow", "pattern": "a:b", "id": "1"},
        {"kind": "flow", "title": "no pattern"},
        {"kind": "flow", "pattern": 7, "id": "2"},
        {"kind": "mystery", "pattern": "a:b"},
        {"kind": "flow", "pattern": "a:b", "id": "3", "title": 5},
        {"kind": "flow-wait", "pattern": "a:b", "id": "4", "count": -1},
        "not even a dict",
    ])
    entries, incomplete = asyncio.run(reg.collect())
    assert incomplete is True
    out = query_event_subscribers(entries, {"page": 1, "size": 20}, lambda p: True)
    assert [e["id"] for e in out["items"] if e["kind"] == "flow"] == ["1"]


def test_the_route_answers_200_incomplete_for_every_caller():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    registrar = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE).for_source("acme")
    registrar.register(None, lambda: [{"kind": "flow", "title": "no pattern"}, {"kind": "flow", "pattern": "a:b", "id": "1", "title": "ok"}])
    with TestClient(cli.app) as c:
        res = c.get(f"{V1}/events/subscribers?kind=flow")
        assert res.status_code == 200
        body = res.json()
        assert body["incomplete"] is True and [e["id"] for e in body["items"]] == ["1"]
