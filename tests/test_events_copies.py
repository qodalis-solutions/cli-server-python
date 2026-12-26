"""Every copy is visible (contract 29.1): heartbeats between copies, the copies list, the sums, the problems and their 60 s grace, the probes, and the log lines
other copies forward.  Two buses share a hub transport; time is the test's clock."""

from __future__ import annotations

import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events.copies import COPY_TTL_SECONDS, HEARTBEAT_EVENT, MAX_COPIES, MAX_HEARTBEAT_BYTES
from qodalis_cli.events.remote_logs import LOG_REMOTE_PER_SECOND, RemoteLogs, validate_remote_log
from qodalis_cli.events.stats_api import StatsContext, StatsLookupError, event_stats
from qodalis_cli_server_abstractions import CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import create_cli_event

from .command_helpers import V1, add_users, protect
from .events_copies_helpers import Clock, Gate, Hub, heartbeat, make_copy

STATUS = f"{V1}/status"


def event_of(data):
    event = create_cli_event(HEARTBEAT_EVENT, data if isinstance(data, dict) else {}, None, None)
    event.data = data  # what a peer sent, as it arrived
    return event


async def two_copies(**over):
    hub, clock = Hub(), Clock()
    a_bus, a = make_copy(hub, "copy-a", clock, **over.get("a", {}))
    b_bus, b = make_copy(hub, "copy-b", clock, **over.get("b", {}))
    await a_bus.start()
    await b_bus.start()
    a._unsubscribe = a_bus.subscribe_unlisted(HEARTBEAT_EVENT, a._receive)
    b._unsubscribe = b_bus.subscribe_unlisted(HEARTBEAT_EVENT, b._receive)
    return hub, clock, (a_bus, a), (b_bus, b)


async def test_two_copies_see_each_others_heartbeat_this_one_first_the_age_from_the_receivers_clock():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies(b={"plugins": ["jobs@1.0.0", "flows@1.0.0"], "runs": {"jobs": False, "flows": True, "outbox": None}})
    await b.tick()
    clock.advance(7)
    await a.tick()
    seen = a.copies()
    assert [c["instanceId"] for c in seen] == ["copy-a", "copy-b"]
    own, other = seen
    assert own["self"] is True and own["heartbeatAge"] == 0 and own["host"] == "host-copy-a" and own["role"] == "all"
    assert other["self"] is False and other["heartbeatAge"] == 7 and other["plugins"] == ["jobs@1.0.0", "flows@1.0.0"]
    assert other["runs"] == {"jobs": False, "flows": True, "outbox": None, "groups": []}
    assert other["status"] == {"cpu": 2.5, "cores": 4, "memory": 100.0}
    # B received A's beat too
    assert [c["instanceId"] for c in b.copies()] == ["copy-b", "copy-a"]
    await a_bus.stop()
    await b_bus.stop()


async def test_the_last_heartbeat_of_a_copy_is_kept_for_two_minutes():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    await b.tick()
    clock.advance(COPY_TTL_SECONDS)
    assert len(a.copies()) == 2
    clock.advance(1)
    assert [c["instanceId"] for c in a.copies()] == ["copy-a"]
    await a_bus.stop()
    await b_bus.stop()


async def test_a_copy_that_sends_a_new_heartbeat_replaces_its_old_one_and_its_age_restarts():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    await b.tick()
    clock.advance(100)
    await b.tick()
    assert a.copies()[1]["heartbeatAge"] == 0
    await a_bus.stop()
    await b_bus.stop()


async def test_a_heartbeat_that_is_malformed_too_large_or_claims_this_copys_id_is_not_kept_and_the_first_two_are_counted():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    a._receive(event_of({"instanceId": "x"}))
    a._receive(event_of("a string"))
    a._receive(event_of(heartbeat("big", plugins=["p" * 50] * 200, health=[{"id": "h", "name": "n", "error": "e" * 200}] * 50, host="h" * 100) | {"filler": "x" * MAX_HEARTBEAT_BYTES}))
    a._receive(event_of(heartbeat("copy-a", version="9.9.9")))
    assert a.dropped_heartbeats == 3
    assert [c["instanceId"] for c in a.copies()] == ["copy-a"] and a.copies()[0]["version"] == "1.0.0"
    await a_bus.stop()
    await b_bus.stop()


async def test_no_more_than_200_copies_are_remembered_the_stalest_makes_room_for_a_new_one_and_a_known_copy_can_still_update():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    for i in range(MAX_COPIES):
        a._receive(event_of(heartbeat(f"peer-{i}")))
    assert len(a.copies()) == MAX_COPIES + 1
    a._receive(event_of(heartbeat("one-more")))
    ids = [c["instanceId"] for c in a.copies()]
    assert a.dropped_heartbeats == 0 and len(ids) == MAX_COPIES + 1 and "one-more" in ids and "peer-0" not in ids
    a._receive(event_of(heartbeat("peer-3", version="2.0.0")))
    assert next(c for c in a.copies() if c["instanceId"] == "peer-3")["version"] == "2.0.0"
    await a_bus.stop()
    await b_bus.stop()


async def test_text_from_a_peer_is_clean_a_control_character_never_reaches_the_list():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    a._receive(event_of(heartbeat("peer", host="evil\x1b[2Jhost", plugins=["a\nb@1"], version="1\x00.0")))
    other = a.copies()[1]
    assert other["host"] == "evil [2Jhost" and other["plugins"] == ["a b@1"] and other["version"] == "1 .0"
    await a_bus.stop()
    await b_bus.stop()


async def test_the_memory_transport_sends_no_heartbeat_there_is_no_other_copy():
    clock = Clock()
    from qodalis_cli.services.cli_event_bus import CliEventBus
    from qodalis_cli.events.copies import CopiesService, CopiesSource

    bus = CliEventBus()
    published: list = []
    bus.subscribe(HEARTBEAT_EVENT, lambda e: published.append(e))
    copies = CopiesService(bus, CopiesSource(version="1", plugins=lambda: [], runs=lambda: {"jobs": None, "flows": None, "outbox": None}, failing=lambda: [], status=lambda: {"cpu": None, "memory": None}), clock=clock)
    await copies.tick()
    assert published == [] and [c["instanceId"] for c in copies.copies()] == [bus.instance_id]


async def test_the_group_consumers_come_from_the_heartbeats_of_the_copies():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    a_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.work", source="test"))
    b_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.work", source="test"))
    b_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.only-b", source="test"))
    await settle()
    await b.tick()
    rows = {g["group"]: g for g in await a_bus.list_groups()}
    assert rows["q.work"]["consumers"] == 2 and rows["q.only-b"]["consumers"] == 1
    await a_bus.stop()
    await b_bus.stop()


async def test_event_numbers_are_summed_over_the_copies_and_copy_asks_for_one():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies()
    b_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.work", source="test"))
    a_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="q.work", source="test"))
    for _ in range(3):
        await a_bus.publish("t:one", {})
    for _ in range(5):
        await b_bus.publish("t:two", {})
    await settle()
    await b.tick()
    ctx = StatsContext(a_bus, None, lambda p: True, lambda: 0, lambda t: False, copies=a)
    summed = await event_stats(ctx, {"types": "100", "subscribers": "100"})
    own = a_bus.stats.totals()["published"]
    assert summed["copies"] == 2 and summed["instanceId"] == "copy-a"
    b_published = a.heartbeat_of("copy-b")["events"]["published"]  # what B said when it sent its beat: its five and nothing else
    assert b_published == 5 and summed["totals"]["published"] == own + b_published
    types = {t["type"]: t["published"] for t in summed["types"]}
    assert types["t:one"] == 3 and types["t:two"] == 5
    # A third copy reports what its group did: the row of the group adds it (the row exists because the transport lists the group)
    a._receive(event_of(heartbeat("copy-c", events={"published": 2, "delivered": 7, "failed": 1, "groups": [{"group": "q.work", "delivered": 7, "failed": 1, "retried": 2, "dead": 1}], "types": [{"type": "t:one", "published": 2}]})))
    again = await event_stats(ctx, {"types": "100", "subscribers": "100"})
    work = next(s for s in again["subscribers"] if s.get("group") == "q.work")
    assert (work["delivered"], work["failed"], work["retried"], work["deadLettered"]) == (7, 1, 2, 1) and work["kind"] == "handler" and work["source"] == "test"
    assert again["copies"] == 3 and {t["type"]: t["published"] for t in again["types"]}["t:one"] == 5
    one = await event_stats(ctx, {"copy": "copy-b", "types": "100"})
    assert one["copies"] == 1 and one["instanceId"] == "copy-b" and one["totals"]["published"] == b_published
    assert {t["type"]: t["published"] for t in one["types"]}.get("t:two") == 5 and "t:one" not in {t["type"] for t in one["types"]}
    own_only = await event_stats(ctx, {"copy": "copy-a"})
    assert own_only["copies"] == 1 and own_only["instanceId"] == "copy-a" and own_only["totals"]["published"] == own
    for query, status, code in (({"copy": "nobody"}, 404, "unknown_copy"), ({"copy": ""}, 400, "invalid_request")):
        with pytest.raises(StatsLookupError) as raised:
            await event_stats(ctx, query)
        assert (raised.value.status, raised.value.code) == (status, code)
    await a_bus.stop()
    await b_bus.stop()


# ------------------------------------------------------------------------------------------------------------------ problems


class Reports:
    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, key, title, failing, detail):
        self.calls.append((key, failing))


async def test_a_group_with_a_backlog_nobody_consumes_is_reported_after_60_s_as_a_health_entry_and_ends_when_a_copy_consumes_it():
    reports = Reports()
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies(a={"report": reports})
    hub.pending["mail.send"] = 4
    clock.advance(61)  # this copy is old enough
    await a.tick()
    await b.tick()
    await a.tick()
    assert a.problems() == []  # the condition just began
    clock.advance(59)
    await a.tick()
    assert a.problems() == []
    clock.advance(1)
    await a.tick()
    problems = a.problems()
    assert [p["key"] for p in problems] == ["no_consumer:mail.send"] and problems[0]["kind"] == "no_consumer"
    assert ("no_consumer:mail.send", True) in reports.calls
    b_bus.subscribe("t:*", lambda e: None, CliEventSubscribeOptions(group="mail.send", source="test"))
    await b.tick()
    await a.tick()
    assert a.problems() == [] and ("no_consumer:mail.send", False) in reports.calls
    await a_bus.stop()
    await b_bus.stop()


async def test_nothing_is_reported_while_the_events_service_fails_or_the_transport_does_not_answer_and_every_wait_starts_again():
    failing = [False]
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies(a={"events_failing": lambda: failing[0]})
    hub.pending["mail.send"] = 1
    clock.advance(61)
    await a.tick()
    clock.advance(61)
    failing[0] = True
    await a.tick()
    assert a.problems() == []
    failing[0] = False
    await a.tick()
    assert a.problems() == []  # the wait began again
    clock.advance(60)
    await a.tick()
    assert [p["key"] for p in a.problems()] == ["no_consumer:mail.send"]
    a_bus._transport.stats_fail = True
    await a.tick()
    assert a.problems() == []
    await a_bus.stop()
    await b_bus.stop()


async def test_copies_on_different_versions_or_plugin_sets_and_work_nobody_runs_are_reported_after_the_grace():
    hub, clock, (a_bus, a), (b_bus, b) = await two_copies(
        a={"version": "1.0.0", "plugins": ["jobs@1", "flows@1"], "runs": {"jobs": False, "flows": True, "outbox": None}},
        b={"version": "1.1.0", "plugins": ["jobs@1"], "runs": {"jobs": False, "flows": None, "outbox": None}},
    )
    clock.advance(61)
    await b.tick()
    await a.tick()
    clock.advance(61)
    await a.tick()
    keys = {p["key"]: p for p in a.problems()}
    assert set(keys) == {"jobs_not_run", "versions", "plugin_sets"}
    assert keys["versions"]["detail"] == "1.0.0, 1.1.0" and keys["plugin_sets"]["detail"] == "flows@1"
    assert keys["jobs_not_run"]["detail"] == "2 of 2 copies have the plugin and none of them runs it"
    await a_bus.stop()
    await b_bus.stop()


async def test_beats_never_overlap_and_the_loop_survives_a_failing_beat_logging_it_once(caplog):
    hub, clock = Hub(), Clock()
    gate = Gate()
    state = {"fail": 2}
    bus, copies = make_copy(hub, "copy-a", clock, sleep=gate)
    original = copies.source.status

    def status():
        if state["fail"]:
            state["fail"] -= 1
            raise RuntimeError("status broke")
        return original()

    copies.source.status = status
    await bus.start()
    with caplog.at_level(logging.WARNING, logger="qodalis_cli.events.copies"):
        copies.start()
        for _ in range(3):
            for _ in range(200):
                await asyncio.sleep(0)
                if gate.waits >= _ + 1:
                    break
            gate.release()
        await asyncio.sleep(0.05)
    assert gate.waits >= 3
    assert len([r for r in caplog.records if "heartbeat beat failed" in r.getMessage()]) == 1
    assert copies._task is not None and not copies._task.done()
    await copies.stop()
    assert copies._task is None
    await bus.stop()


async def test_start_sends_a_heartbeat_at_once_and_every_beat_after_the_wait_stop_cancels_the_task():
    hub, clock = Hub(), Clock()
    gate = Gate()
    a_bus, a = make_copy(hub, "copy-a", clock, sleep=gate)
    b_bus, b = make_copy(hub, "copy-b", clock)
    await a_bus.start()
    await b_bus.start()
    b._unsubscribe = b_bus.subscribe_unlisted(HEARTBEAT_EVENT, b._receive)
    a.start()
    for _ in range(200):
        await asyncio.sleep(0)
        if gate.waits:
            break
    assert [c["instanceId"] for c in b.copies()] == ["copy-b", "copy-a"]
    clock.advance(10)
    gate.release()
    for _ in range(200):
        await asyncio.sleep(0)
        if gate.waits == 2:
            break
    assert b.copies()[1]["heartbeatAge"] == 0 and gate.waits == 2
    await a.stop()
    assert a._task is None
    await a_bus.stop()
    await b_bus.stop()


# ------------------------------------------------------------------------------------------------------------------ the routes


def test_live_and_ready_need_no_sign_in_copies_needs_admin_access_and_ready_is_503_until_the_server_started():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    protect(cli)
    not_started = TestClient(cli.app, base_url="http://localhost")
    assert not_started.get(f"{STATUS}/live").json() == {"status": "ok"}
    assert not_started.get(f"{STATUS}/ready").status_code == 503
    with TestClient(cli.app, base_url="http://localhost") as c:
        assert c.get(f"{STATUS}/ready").json() == {"status": "ok"}
        assert c.get(f"{STATUS}/ready").headers["cache-control"] == "no-store"
        tokens = add_users(c, {"viewer": ["events:read"], "admin": ["admin:access"]})
        assert c.get(f"{STATUS}/copies").status_code == 401
        assert c.get(f"{STATUS}/copies", headers={"Authorization": f"Bearer {tokens['viewer']}"}).status_code == 403
        body = c.get(f"{STATUS}/copies", headers={"Authorization": f"Bearer {tokens['admin']}"}).json()
        assert body["instanceId"] == cli.event_bus.instance_id and body["transport"] == "memory" and body["heartbeatSeconds"] == 15 and body["keptSeconds"] == 120
        assert body["droppedHeartbeats"] == 0 and body["problems"] == [] and [i["self"] for i in body["items"]] == [True]
        assert set(body["items"][0]) == {"instanceId", "self", "role", "version", "startedAt", "host", "heartbeatAge", "plugins", "runs", "health", "status"}
        assert set(body["items"][0]["status"]) == {"cpu", "cores", "memory"}
    assert TestClient(cli.app, base_url="http://localhost").get(f"{STATUS}/ready").status_code == 503


def test_events_stats_answers_copies_and_a_command_sums_too():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    with TestClient(cli.app, base_url="http://localhost") as c:
        body = c.get(f"{V1}/events/stats").json()
        assert body["copies"] == 1
        assert c.get(f"{V1}/events/stats?copy={cli.event_bus.instance_id}").json()["copies"] == 1
        missing = c.get(f"{V1}/events/stats?copy=nobody")
        assert missing.status_code == 404 and missing.json()["code"] == "unknown_copy"


# ------------------------------------------------------------------------------------------------------------------ forwarded log lines


async def two_loggers(clock):
    hub = Hub()
    a_bus, _ = make_copy(hub, "copy-a", clock)
    b_bus, _ = make_copy(hub, "copy-b", clock)
    await a_bus.start()
    await b_bus.start()
    got_a: list = []
    got_b: list = []
    a = RemoteLogs(a_bus, lambda: got_a.append, clock=clock)
    b = RemoteLogs(b_bus, lambda: got_b.append, clock=clock)
    a.start()
    b.start()
    return (a_bus, a, got_a), (b_bus, b, got_b)


async def log_entry(bus, level="WARN", message="disk almost full", **extra):
    await bus.publish("log:entry", {"timestamp": "2026-12-26T10:00:00.000Z", "level": level, "message": message, "source": "app", **extra}, options=None)


async def settle():
    for _ in range(10):
        await asyncio.sleep(0)
    await asyncio.sleep(0.02)


async def test_a_warning_of_one_copy_reaches_the_other_with_the_copys_name_and_is_never_sent_back():
    clock = Clock()
    (a_bus, a, got_a), (b_bus, b, got_b) = await two_loggers(clock)
    await log_entry(a_bus, "WARNING", "disk almost full")
    await log_entry(a_bus, "INFO", "just info")
    await settle()
    assert got_a == [] and len(got_b) == 1
    entry = got_b[0]
    assert entry["level"] == "WARN" and entry["message"] == "disk almost full" and entry["source"] == "app" and entry["instanceId"] == "copy-a" and entry["copy"]
    assert entry["timestamp"].endswith("Z") and entry["timestamp"].startswith("20")  # the time the line was captured, not the time it arrived
    # B's buffer adds the line as a log:entry with the copy's name: it is not forwarded again
    await log_entry(b_bus, "WARN", "disk almost full", copy=entry["copy"], instanceId="copy-a")
    await settle()
    assert got_a == []
    await a_bus.stop()
    await b_bus.stop()


async def test_a_copy_sending_more_than_20_lines_a_second_is_cut_off_on_both_sides_and_the_next_second_opens_again():
    clock = Clock()
    (a_bus, a, got_a), (b_bus, b, got_b) = await two_loggers(clock)
    for i in range(30):
        await log_entry(a_bus, "ERROR", f"line {i}")
    await settle()
    assert len(got_b) == LOG_REMOTE_PER_SECOND and a.skipped == 10
    clock.advance(1)
    await log_entry(a_bus, "ERROR", "again")
    await settle()
    assert len(got_b) == LOG_REMOTE_PER_SECOND + 1
    # the receiver limits a peer that is not limited by its own sender
    for i in range(30):
        b._receive(create_cli_event("log:remote", {"instanceId": "rogue", "level": "ERROR", "message": f"m{i}"}, None, None))
    assert len([e for e in got_b if e["instanceId"] == "rogue"]) == LOG_REMOTE_PER_SECOND
    await a_bus.stop()
    await b_bus.stop()


def test_a_forwarded_line_is_data_from_a_peer_the_level_must_be_warn_or_error_text_is_cleaned_and_cut():
    now = 1_800_000_000_000
    assert validate_remote_log({"instanceId": "c", "level": "info", "message": "x"}, now) is None
    assert validate_remote_log({"instanceId": "", "level": "warn", "message": "x"}, now) is None
    assert validate_remote_log({"instanceId": "c", "level": "warn", "message": "  "}, now) is None
    assert validate_remote_log("text", now) is None
    entry = validate_remote_log({"instanceId": "abcdefghijkl", "level": "critical", "message": "a\x1b[31mb" + "x" * 3000, "source": "s" * 300, "timestamp": "nonsense"}, now)
    assert entry["level"] == "ERROR" and "\x1b" not in entry["message"] and len(entry["message"]) == 2000 and len(entry["source"]) == 100
    assert entry["copy"] == "abcdefgh" and entry["timestamp"] == "2027-01-15T08:00:00.000Z"


async def test_nothing_is_forwarded_on_the_memory_transport():
    from qodalis_cli.services.cli_event_bus import CliEventBus

    bus = CliEventBus()
    sent: list = []
    bus.subscribe("log:remote", lambda e: sent.append(e))
    RemoteLogs(bus, lambda: None).start()
    await bus.publish("log:entry", {"level": "ERROR", "message": "boom"})
    await settle()
    assert sent == []
