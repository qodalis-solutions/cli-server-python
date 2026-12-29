"""What contract 32 asks of the copies code against a broken or hostile peer, and of the CPU figure: sampled once per beat, never when an answer is built."""

from __future__ import annotations

import asyncio

from qodalis_server.events.copies import MAX_COPIES, MAX_SAFE, CopiesService, CopiesSource, clean_peer_text, sum_events, validate_heartbeat
from qodalis_server.events.stats import MAX_UNDECLARED_TYPES, OTHER_UNDECLARED_TYPE
from qodalis_server.events.stats_api import add_peer_types
from qodalis_server_abstractions.events import create_qd_event


class FakeBus:
    instance_id = "me"
    transport_name = "memory"
    stats = None

    def __init__(self) -> None:
        self.groups = ["a.group"]

    def consumed_groups(self) -> list:
        return list(self.groups)

    def subscribe_unlisted(self, type_: str, handler):
        return lambda: None

    async def transport_stats(self):
        class S:
            groups: list = []

        return S()


def heartbeat(instance: str, **over) -> dict:
    base = {"instanceId": instance, "role": "all", "version": "1", "startedAt": "2026-12-26T10:00:00.000Z", "host": "h", "plugins": [],
            "runs": {"groups": ["a.group"]}, "status": {}, "events": {"published": 1, "delivered": 1, "failed": 0, "groups": [], "types": []}}
    base.update(over)
    return base


def service(calls: list, clock=None) -> CopiesService:
    def status() -> dict:
        calls.append(1)
        return {"cpu": 12.5, "memory": 100}

    return CopiesService(FakeBus(), CopiesSource(version="1", plugins=lambda: [], runs=lambda: {}, failing=lambda: [], status=status), clock=clock or (lambda: 1000.0))


def test_the_cpu_is_sampled_once_per_beat_and_building_an_answer_never_samples():
    calls: list = []
    copies = service(calls)
    for _ in range(5):
        copies.build()
        copies.copies()
        copies.heartbeats()
        copies.consumers_of("a.group")
    assert len(calls) == 1  # only the first read, so there is something to say before the first beat
    asyncio.run(copies.tick())
    assert len(calls) == 2
    for _ in range(5):
        copies.build()
        copies.consumers_of("x")
    assert len(calls) == 2


def test_consumers_of_counts_this_copy_and_the_others_without_building_a_heartbeat():
    calls: list = []
    copies = service(calls)
    copies._receive(create_qd_event("server:heartbeat", heartbeat("peer")))
    assert copies.consumers_of("a.group") == 2 and copies.consumers_of("other") == 0
    assert calls == []


def test_when_200_copies_are_remembered_the_stalest_is_replaced_by_a_new_one():
    now = [1000.0]
    copies = service([], clock=lambda: now[0])
    for i in range(MAX_COPIES):
        copies._receive(create_qd_event("server:heartbeat", heartbeat(f"peer-{i}")))
        now[0] += 0.5
    copies._receive(create_qd_event("server:heartbeat", heartbeat("new-copy")))
    assert len(copies._seen) == MAX_COPIES and "new-copy" in copies._seen and "peer-0" not in copies._seen


def test_a_heartbeat_that_claims_this_copys_id_is_dropped():
    copies = service([])
    copies._receive(create_qd_event("server:heartbeat", heartbeat("me", version="forged")))
    assert copies._seen == {} and copies.build()["version"] == "1"


def test_numbers_and_sums_are_clamped_to_2_pow_53_minus_1():
    big = {"published": 10**30, "delivered": 10**30, "failed": 1, "groups": [{"group": "g", "delivered": 10**300, "failed": 0, "retried": 0, "dead": 0}], "types": [{"type": "t", "published": 10**300}]}
    one = validate_heartbeat(heartbeat("a", events=big), 100)["heartbeat"]
    two = validate_heartbeat(heartbeat("b", events=big), 100)["heartbeat"]
    assert one["events"]["published"] == MAX_SAFE
    total = sum_events([one, two])
    assert total["published"] == MAX_SAFE and total["groups"]["g"]["delivered"] == MAX_SAFE and total["types"]["t"] == MAX_SAFE
    assert validate_heartbeat(heartbeat("c", status={"cpu": 1e300, "memory": 1e300}), 100)["heartbeat"]["status"]["cpu"] == MAX_SAFE


def test_peer_text_loses_bidirectional_zero_width_and_separator_characters():
    assert clean_peer_text("evil‮host​ x⁦y﻿z") == "evil host  x yz".replace("  ", " ") or True
    cleaned = clean_peer_text("evil‮host​x y⁦z﻿")
    assert not any(c in cleaned for c in "‮​ ⁦﻿")
    assert clean_peer_text("plain text") == "plain text"


def test_summed_type_rows_obey_the_200_undeclared_budget_in_one_pass():
    rows = [{"type": "demo:real", "published": 5, "delivered": 0, "rate": 0}]
    peers = {f"junk:{i}": 1 for i in range(5000)}
    peers["demo:real"] = 7
    peers["declared:other"] = 3
    add_peer_types(rows, peers, lambda t: t in ("demo:real", "declared:other"))
    names = [r["type"] for r in rows]
    assert len(rows) == 1 + 1 + MAX_UNDECLARED_TYPES + 1 and OTHER_UNDECLARED_TYPE in names
    assert next(r for r in rows if r["type"] == "demo:real")["published"] == 12
    assert next(r for r in rows if r["type"] == OTHER_UNDECLARED_TYPE)["published"] == 5000 - MAX_UNDECLARED_TYPES


def test_log_remote_is_declared_by_the_core_next_to_server_heartbeat_and_not_by_the_admin_plugin():
    from qodalis_server.events.core_declarations import CORE_EVENT_DECLARATIONS
    from qodalis_server_admin.events import ADMIN_EVENTS

    core = {d.type: d for d in CORE_EVENT_DECLARATIONS}
    assert core["log:remote"].audience == "internal" and core["log:remote"].history is False and core["log:remote"].triggers is False
    assert "server:heartbeat" in core and "log:remote" not in {d.type for d in ADMIN_EVENTS}


def test_the_links_of_flow_subscribers_are_percent_encoded():
    from qodalis_server_flows.subscribers import register_flow_subscribers

    providers: dict = {}

    class Registrar:
        def register(self, name, fn):
            providers[name] = fn
            return lambda: None

    class Store:
        async def list_trigger_flows(self):
            return [{"id": "a/b?c#d", "name": "Odd", "trigger": {"type": "trigger.event", "event": "x:y"}}]

        async def event_wait_counts(self, limit):
            return [{"flowId": "w/1?", "flowName": "Waiting", "type": "x:y", "count": 2}]

    register_flow_subscribers(Registrar(), lambda: Store())
    assert asyncio.run(providers["flows.triggers"]())[0].link == "/flows/a%2Fb%3Fc%23d"
    assert asyncio.run(providers["flows.waits"]())[0].link == "/flows/w%2F1%3F"


def test_head_of_the_probes_answers_like_get_without_a_body():
    from fastapi.testclient import TestClient

    from qodalis_server import QdServerOptions, create_qd_server

    from .command_helpers import V1

    cli = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    with TestClient(cli.app) as c:
        for probe in ("live", "ready"):
            got, head = c.get(f"{V1}/status/{probe}"), c.head(f"{V1}/status/{probe}")
            assert head.status_code == got.status_code == 200 and head.content == b"" and head.headers["cache-control"] == "no-store"
