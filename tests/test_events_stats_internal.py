"""Internal and local traffic in the event numbers (contract 27): local events are not counted, declared internal types are marked and can be left out,
and the busiest history prefers declared non-internal types.  The vectors of the Node and .NET servers are run here too."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events.stats import BUSIEST_PER_INTERVAL, CliEventStats, busiest_tiered
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_server_abstractions import CliEventPublishOptions

from .command_helpers import V1

E = f"{V1}/events"
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-event-stats-vectors.json").read_text())
T0 = 1_700_000_000.0


@pytest.mark.parametrize("case", VECTORS["busiestTiers"], ids=lambda c: c["name"][:60])
def test_busiest_tiers_vector(case):
    assert busiest_tiered(case["tiers"], case["n"]) == case["expected"]


def test_the_50_busiest_history_keeps_declared_non_internal_types_in_preference_to_internal_ones():
    stats = CliEventStats(lambda: T0)
    stats.declared = lambda _type: True
    stats.internal = lambda type_: type_.startswith("int:")
    for i in range(30):
        for _ in range(100):
            stats.publish(f"int:{i}")
    for i in range(45):
        stats.publish(f"pub:{i}")
    stats.sample({"now": T0 + 10, "gauges": {}})
    window = {"from": int(T0), "to": int(T0) + 100, "step": 10}
    assert all(stats.history("type", f"pub:{i}", window) for i in range(45))
    assert sum(1 for i in range(30) if stats.history("type", f"int:{i}", window)) == BUSIEST_PER_INTERVAL - 45


async def test_a_local_event_is_not_published_traffic_no_counter_no_total():
    bus = CliEventBus()
    seen: list = []
    bus.subscribe("log:*", lambda e: seen.append(e))
    await bus.publish("log:entry", {"level": "INFO"}, options=CliEventPublishOptions(local=True))
    await bus.publish("real:event")
    assert len(seen) == 1
    assert bus.stats.type_counter("log:entry") is None
    assert bus.stats.totals()["published"] == 1 and bus.stats.totals()["delivered"] == 0
    assert bus.stats.type_counter("real:event").published == 1


def test_rows_carry_internal_for_a_declared_internal_type_and_internal_0_leaves_them_out_of_types_but_not_out_of_the_totals():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    with TestClient(cli.app) as c:
        for i in range(5):
            c.portal.call(cli.event_bus.publish, "server:heartbeat", {"n": i})
        c.portal.call(cli.event_bus.publish, "order:created", {})
        every = c.get(f"{E}/stats?types=100").json()

        def row(body: dict, type_: str):
            return next((t for t in body["types"] if t["type"] == type_), None)

        assert row(every, "server:heartbeat")["internal"] is True and row(every, "server:heartbeat")["published"] == 5
        assert row(every, "order:created") is not None and "internal" not in row(every, "order:created")
        for query in ("internal=0", "internal=false"):
            body = c.get(f"{E}/stats?types=100&{query}").json()
            assert row(body, "server:heartbeat") is None and row(body, "order:created") is not None
            assert body["totals"]["published"] == every["totals"]["published"]
        assert row(c.get(f"{E}/stats?types=100&internal=1").json(), "server:heartbeat") is not None
        assert c.get(f"{E}/stats?internal=maybe").status_code == 400
        one = c.get(f"{E}/types/server:heartbeat/stats").json()
        assert one["type"] == "server:heartbeat" and one["internal"] is True
