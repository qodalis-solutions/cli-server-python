"""Groups are the queues (contract 28 and 30): the vectors shared with the Node and .NET servers, run with whole-JSON comparison."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from qodalis_cli.events.stats import MAX_UNDECLARED_TYPES, OTHER_UNDECLARED_TYPE, CliEventStats
from qodalis_cli.services.cli_event_bus import CliEventBus, CliEventGroupError
from qodalis_cli_server_abstractions.events import (
    EVENT_GROUP_DECLARATIONS,
    MAX_DATABASE_SCHEDULED,
    MAX_EVENT_DELAY_MS,
    MAX_MEMORY_SCHEDULED,
    MAX_MEMORY_SCHEDULED_BYTES,
    MAX_SCHEDULED_DATA_BYTES,
    MAX_SCHEDULED_PER_CALLER,
    SCHEDULED_CLAIM_MARGIN_MS,
    SCHEDULED_CLAIM_MS,
    SCHEDULED_PAGE,
    SCHEDULED_SWEEP_MS,
    CliEventGroupStats,
    CliEventSubscribeOptions,
    CliEventTransportStats,
    CliScheduledEvent,
    EventTokenBucket,
    cli_event_limit_problem,
    event_group_declaration,
    parse_iso_ms,
    release_scheduled_event,
    resolve_event_delay,
)

FIXTURES = Path(__file__).parent / "fixtures"
V = json.loads((FIXTURES / "2026-12-26-event-queues-vectors.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", V["tokenBucket"], ids=lambda c: c["name"])
def test_token_bucket(case):
    bucket = EventTokenBucket(case["ratePerSecond"], case["steps"][0]["at"])
    for step in case["steps"]:
        assert bucket.take(step["take"], step["at"]) == step["expect"]
        if "msUntilToken" in step:
            assert bucket.ms_until_token(step["at"]) == step["msUntilToken"]


def test_system_groups_are_the_shared_list():
    declared = [
        {"group": g, "title": event_group_declaration(g)["title"], "system": True, "purge": event_group_declaration(g)["purge"], "pauseEffect": event_group_declaration(g)["pause_effect"]}
        for g in EVENT_GROUP_DECLARATIONS
    ]
    assert declared == V["systemGroups"]
    assert event_group_declaration("mail.deliveries") == {}


@pytest.mark.parametrize("case", V["scheduledValidation"]["cases"], ids=lambda c: json.dumps(c["input"]))
def test_scheduled_validation(case):
    now = parse_iso_ms(V["scheduledValidation"]["now"].replace(".000Z", "Z"))
    got = resolve_event_delay(case["input"].get("notBefore"), case["input"].get("delaySeconds"), now)
    expected = case["expected"]
    assert got["ok"] is expected["ok"]
    if expected["ok"]:
        assert got.get("notBefore") == expected.get("notBefore")
    else:
        assert got["code"] == expected["code"]


@pytest.mark.parametrize("case", V["scheduledRelease"]["cases"], ids=lambda c: c["name"])
def test_scheduled_release(case):
    r = case["row"]
    row = CliScheduledEvent(
        id=r["id"], type=r["type"], data=r["data"], audience=r["audience"], source=r["source"], hops=r["hops"], not_before=r["notBefore"],
        requested_at=r["requestedAt"], correlation_id=r.get("correlationId"), causation_id=r.get("causationId"),
    )
    assert json.dumps(release_scheduled_event(row, case["releasedAt"]), sort_keys=True) == json.dumps(case["expected"], sort_keys=True)


def test_scheduled_limits():
    lim = V["scheduledLimits"]
    assert (MAX_MEMORY_SCHEDULED, MAX_DATABASE_SCHEDULED, MAX_EVENT_DELAY_MS, SCHEDULED_SWEEP_MS, SCHEDULED_CLAIM_MS) == (
        lim["memory"], lim["database"], lim["maxDelayMs"], lim["sweepMs"], lim["claimMs"],
    )
    assert (MAX_SCHEDULED_DATA_BYTES, MAX_SCHEDULED_PER_CALLER, MAX_MEMORY_SCHEDULED_BYTES, SCHEDULED_PAGE, SCHEDULED_CLAIM_MARGIN_MS) == (
        lim["dataBytes"], lim["perCaller"], lim["memoryBytes"], lim["claimPage"], lim["claimMarginMs"],
    )


@pytest.mark.parametrize("case", V["eventTypeValidation"]["cases"], ids=lambda c: repr(c["type"])[:40])
def test_event_type_validation(case):
    assert (cli_event_limit_problem(case["type"], {}) is not None) is case["refused"]


async def test_group_declarations_a_copy_did_not_subscribe():
    bus = CliEventBus()
    await bus.start()
    real = bus._transport.stats

    async def fake_stats():
        groups = [CliEventGroupStats(group=c["group"], pattern="x:*", source="other") for c in V["groupDeclarations"]["cases"]]
        return CliEventTransportStats(name="memory", durable=False, groups=groups)

    bus._transport.stats = fake_stats  # type: ignore[method-assign]
    listed = {g["group"]: g for g in await bus.list_groups()}
    for c in V["groupDeclarations"]["cases"]:
        assert {k: listed[c["group"]][k] for k in c["expected"]} == c["expected"]
    actions = V["groupDeclarations"]["actions"]
    with pytest.raises(CliEventGroupError) as missing:
        await bus.set_group_state("mystery.work", "paused")
    assert {"status": missing.value.status, "code": missing.value.code} == actions["missingConfirm"]
    with pytest.raises(CliEventGroupError) as nope:
        await bus.purge_group("identity.links", confirm="identity.links")
    assert {"status": nope.value.status, "code": nope.value.code} == actions["notPurgeable"]
    bus._transport.stats = real  # type: ignore[method-assign]
    await bus.stop()


@pytest.mark.parametrize("case", V["deadLetterRuns"]["cases"], ids=lambda c: c["name"])
async def test_dead_letter_runs(case):
    bus = CliEventBus()

    def boom(event):
        raise RuntimeError("boom")

    bus.subscribe("t:*", boom, CliEventSubscribeOptions(group="test.bad", max_attempts=1))
    await bus.start()
    for i in range(case["dead"]):
        await bus.publish("t:x", {"i": i})
    await bus.idle()
    await asyncio.sleep(0.005)
    before = None
    for call in case["calls"]:
        done = await bus.act_on_all_dead_letters("test.bad", "replay", confirm="test.bad" if False else None, before=before)
        assert {"count": done["count"], "more": done["more"]} == call
        before = done["before"]
    await bus.stop()


S = json.loads((FIXTURES / "2026-12-26-event-stats-vectors.json").read_text(encoding="utf-8"))["undeclaredTypes"]


@pytest.mark.parametrize("case", S["cases"], ids=lambda c: c["name"])
def test_undeclared_types_share_the_counters(case):
    stats = CliEventStats(lambda: 0)

    def is_declared(type_: str) -> bool:
        return any(d == type_ or ("{i}" in d and type_.startswith(d.split("{i}")[0])) for d in case["declared"])

    stats.declared = is_declared
    for run in case["publish"]:
        if "pattern" in run:
            for i in range(run["count"]):
                stats.publish(run["pattern"].replace("{i}", str(i)))
        else:
            for _ in range(run["times"]):
                stats.publish(run["type"])
    for type_, published in case["expected"].items():
        if type_ == "counters":
            assert stats.type_count == published
        else:
            counter = stats.type_counter(type_)
            assert (counter.published if counter else None) == published
    assert S["other"] == OTHER_UNDECLARED_TYPE and S["maxUndeclared"] == MAX_UNDECLARED_TYPES
