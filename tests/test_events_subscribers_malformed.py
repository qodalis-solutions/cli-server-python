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


def test_count_infers_the_kind_only_for_the_official_flows_and_jobs_plugins():
    seen: list = []
    reg = CliEventSubscribersRegistry(lambda: CliEventBus(), lambda: [], counter=lambda source, kind, id_, outcome: seen.append((source, kind, id_, outcome)))
    reg.for_source("qodalis-cli-server-plugin-flows").count("f1", "started")
    reg.for_source("qodalis-cli-server-plugin-jobs").count("j1", "started")
    reg.for_source("acme-flows").count("x", "started")
    reg.for_source("acme-flows").count("y", "started", "flow")
    assert seen == [("qodalis-cli-server-plugin-flows", "flow", "f1", "started"), ("qodalis-cli-server-plugin-jobs", "job", "j1", "started"), ("acme-flows", "flow", "y", "started")]


def test_a_plugin_view_of_the_bus_cannot_name_who_asked_or_when():
    import asyncio as aio

    from qodalis_cli_server_abstractions import CliEventPublishOptions, cli_event_bus_with_source

    got: list = []

    class Bus:
        async def publish(self, type_, data=None, audience=None, options=None):
            got.append(options)

        async def publish_checked(self, type_, data=None, audience=None, options=None):
            got.append(options)

    view = cli_event_bus_with_source(Bus(), "acme")
    aio.run(view.publish("a:b", {}, None, options=CliEventPublishOptions(requested_by="someone", requested_at="2026-01-01T00:00:00.000Z")))
    aio.run(view.publish_checked("a:b", {}, None, options=CliEventPublishOptions(requested_by="someone", requested_at="2026-01-01T00:00:00.000Z")))
    assert [(o.requested_by, o.requested_at, o.source) for o in got] == [(None, None, "acme")] * 2


def test_a_malformed_entry_is_logged_once_per_provider_not_on_every_request(caplog):
    bus = CliEventBus()
    reg = CliEventSubscribersRegistry(lambda: bus, lambda: [])
    reg.for_source("acme-plugin").register(None, lambda: [{"kind": "flow", "title": "no pattern"}, {"kind": "mystery", "pattern": "a:b"}])
    reg.for_source("other-plugin").register(None, lambda: [{"kind": "flow", "title": "no pattern"}])
    with caplog.at_level("WARNING"):
        for _ in range(3):
            entries, incomplete = asyncio.run(reg.collect())
            assert incomplete is True  # every answer still says so
    lines = [r.getMessage() for r in caplog.records if "left out" in r.getMessage()]
    assert len([line for line in lines if "acme-plugin" in line]) == 1 and len([line for line in lines if "other-plugin" in line]) == 1
