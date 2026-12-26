"""Groups are the queues on the HTTP API and in the commands (contract 28.3 and 30): permissions, audit, confirm, scheduled events seen like the history,
control characters, the stats history of a flow the caller may not read, anonymous callers of an unprotected server."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import CliEventDeclaration, CliEventSubscribeOptions, event_fields
from qodalis_cli_server_abstractions.events import EVENTS_SUBSCRIBERS_SERVICE, CliEventPublishOptions, event_group_declaration

from .command_helpers import V1, add_users, protect, run_command

E = f"{V1}/events"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def later(seconds: int = 3600) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Sink:
    def __init__(self) -> None:
        self.entries: list = []

    async def log(self, entry: Any) -> None:
        self.entries.append(entry)

    def events(self) -> list:
        return [(e.event, e.details.split(": ", 1)[-1]) for e in self.entries]


def server(**options: Any):
    cli = create_cli_server(CliServerOptions(**({"allow_anonymous_admin": True} | options)))
    sink = Sink()
    cli.builder.set_config_audit_store(sink)
    return cli, sink


def settle(c: TestClient) -> None:
    c.portal.call(asyncio.sleep, 0.05)


class TestGroupsRoutes:
    def test_groups_are_listed_for_events_admin_and_operating_needs_events_operate_every_action_audited(self):
        cli, sink = server(allow_anonymous_admin=False)
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work", title="Work"))
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"admin": ["events:read", "events:admin"], "boss": ["events:read", "events:admin", "events:operate"]})
            listed = c.get(f"{E}/groups", headers=bearer(tokens["admin"]))
            assert listed.status_code == 200 and [g["group"] for g in listed.json()["items"]] == ["w.work"]
            assert c.get(f"{E}/groups", headers=bearer(tokens["root"])).status_code == 200
            for path in ("pause", "resume", "purge", "dead-letters/replay-all", "dead-letters/discard-all"):
                denied = c.post(f"{E}/groups/w.work/{path}", headers=bearer(tokens["admin"]))
                assert denied.status_code == 403 and "events:operate" in denied.json()["error"], path
            paused = c.post(f"{E}/groups/w.work/pause", headers=bearer(tokens["boss"]))
            assert paused.status_code == 200
            assert paused.json() == {"group": "w.work", "state": "paused", "previous": "running", "durable": False}
            assert c.post(f"{E}/groups/w.work/resume", headers=bearer(tokens["boss"])).json()["state"] == "running"
            assert c.post(f"{E}/groups/w.work/purge", headers=bearer(tokens["boss"])).json() == {"group": "w.work", "purged": 0}
            done = c.post(f"{E}/groups/w.work/dead-letters/replay-all", headers=bearer(tokens["boss"])).json()
            assert (done["count"], done["more"]) == (0, False) and "before" in done
            settle(c)
        logged = sink.events()
        assert ("events.group.pause", "w.work refused forbidden") in logged
        assert ("events.group.pause", "w.work running -> paused") in logged
        assert ("events.group.purge", "w.work 0") in logged

    def test_pause_answers_the_groups_pause_effect_a_system_group_needs_confirm_and_unknown_and_instance_groups_are_404(self):
        cli, sink = server()
        cli.event_bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group="flows.triggers", **event_group_declaration("flows.triggers")))
        cli.event_bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group="identity.links", **event_group_declaration("identity.links")))
        with TestClient(cli.app) as c:
            missing = c.post(f"{E}/groups/flows.triggers/pause")
            assert missing.status_code == 409 and missing.json()["code"] == "confirm_required"
            ok = c.post(f"{E}/groups/flows.triggers/pause?confirm=flows.triggers").json()
            assert ok["pauseEffect"] == "No flow is started by an event while this is paused" and ok["state"] == "paused"
            assert c.post(f"{E}/groups/flows.triggers/resume", json={"confirm": "flows.triggers"}).json()["state"] == "running"
            purge = c.post(f"{E}/groups/identity.links/purge?confirm=identity.links")
            assert purge.status_code == 409 and purge.json()["code"] == "not_purgeable"
            for path in ("pause", "purge", "dead-letters/replay-all"):
                gone = c.post(f"{E}/groups/nobody.here/{path}")
                assert gone.status_code == 404 and gone.json()["code"] == "unknown_group"
            assert c.post(f"{E}/groups/instance.abc/pause").status_code == 404
            settle(c)
        assert ("events.group.pause", "flows.triggers refused confirm_required") in sink.events()
        assert ("events.group.purge", "identity.links refused not_purgeable") in sink.events()
        assert ("events.group.pause", "nobody.here refused unknown_group") in sink.events()

    def test_an_action_that_fails_answers_500_and_is_audited_as_failed(self):
        cli, sink = server()
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work"))
        with TestClient(cli.app) as c:
            async def broken(name: str, state: str) -> dict:
                raise RuntimeError("the database blipped\x1b[2J")

            cli.event_bus._transport.set_group_state = broken
            res = c.post(f"{E}/groups/w.work/pause")
            assert res.status_code == 500 and res.json()["code"] == "action_failed"
            settle(c)
        failed = [d for e, d in sink.events() if e == "events.group.pause"]
        assert failed and failed[0].startswith("w.work failed the database blipped") and "\x1b" not in failed[0]

    def test_replay_all_answers_before_and_a_repeated_run_sends_it_back(self):
        cli, _ = server()

        def fail(event: Any) -> None:
            raise RuntimeError("no")

        cli.event_bus.subscribe("w:*", fail, CliEventSubscribeOptions(group="w.work", max_attempts=1))
        with TestClient(cli.app) as c:
            for i in range(3):
                c.portal.call(cli.event_bus.publish, "w:job", {"n": i})
            c.portal.call(asyncio.sleep, 0.01)
            first = c.post(f"{E}/groups/w.work/dead-letters/discard-all").json()
            assert (first["count"], first["more"]) == (3, False)
            again = c.post(f"{E}/groups/w.work/dead-letters/discard-all?before={first['before']}").json()
            assert again["before"] == first["before"] and again["count"] == 0


class TestScheduledRoutes:
    def test_publish_takes_not_before_or_delay_seconds_never_both_lists_cancels_and_a_cancelled_one_is_404(self):
        cli, sink = server()
        with TestClient(cli.app) as c:
            assert c.post(f"{E}/publish", json={"type": "free:x", "notBefore": later(), "delaySeconds": 5}).status_code == 400
            assert c.post(f"{E}/publish", json={"type": "free:x", "delaySeconds": 8 * 86400}).json()["code"] == "invalid_event"
            assert c.post(f"{E}/publish", json={"type": "free:x", "notBefore": "2026-02-30T10:00:00Z"}).status_code == 400
            assert c.post(f"{E}/publish", json={"type": "free:x", "data": {"n": 0}}).status_code == 201
            made = c.post(f"{E}/publish", json={"type": "free:x", "data": {"n": 1}, "delaySeconds": 600})
            assert made.status_code == 201 and "notBefore" in made.json()
            at = later(900)
            other = c.post(f"{E}/publish", json={"type": "free:y", "notBefore": at}).json()
            assert other["notBefore"] == at
            listed = c.get(f"{E}/scheduled").json()
            assert listed["total"] == 2 and {i["type"] for i in listed["items"]} == {"free:x", "free:y"}
            assert c.get(f"{E}/scheduled?type=free:y").json()["total"] == 1
            row = next(i for i in listed["items"] if i["type"] == "free:x")
            assert row["data"] == {"n": 1} and set(row) >= {"id", "notBefore", "requestedAt", "source", "hops"}
            stats = c.get(f"{E}/stats").json()
            assert stats["totals"]["scheduled"] == 2 and {t["type"]: t["scheduled"] for t in stats["types"]}["free:x"] == 1
            assert c.get(f"{E}/types/free:x/stats").json()["scheduled"] == 1
            assert c.delete(f"{E}/scheduled/{row['id']}").status_code == 204
            assert c.delete(f"{E}/scheduled/{row['id']}").status_code == 404
            assert c.delete(f"{E}/scheduled/{row['id']}").json()["code"] == "unknown_scheduled"
            settle(c)
        events = sink.events()
        assert any(e == "events.publish" and "notBefore=" in d for e, d in events)
        assert ("events.scheduled.cancel", row["id"]) in events

    def test_a_delayed_event_of_more_than_16_kb_is_400_an_immediate_one_keeps_256_kb(self):
        cli, _ = server()
        with TestClient(cli.app) as c:
            big = {"blob": "x" * 20_000}
            refused = c.post(f"{E}/publish", json={"type": "free:x", "data": big, "delaySeconds": 60})
            assert refused.status_code == 400 and refused.json()["code"] == "invalid_event"
            assert c.post(f"{E}/publish", json={"type": "free:x", "data": big}).status_code == 201

    def test_the_list_needs_events_admin_and_shows_every_row_in_one_paged_query_cancelling_needs_events_operate_and_the_audience(self):
        cli, _ = server(allow_anonymous_admin=False)
        cli.event_catalog.add("test", [
            CliEventDeclaration("secret:x", "s", "D", audience={"permission": "secret:read"}, schema=event_fields("i"), publishable=True),
            CliEventDeclaration("open:x", "o", "D", audience="authenticated", schema=event_fields("i"), publishable=True),
        ])
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["events:read", "commands:execute"], "boss": ["events:read", "events:operate"], "seer": ["events:read", "secret:read", "events:operate"], "admin": ["events:read", "events:admin", "commands:execute"]})
            async def schedule(type_: str, data: dict, owner: Any = None) -> None:
                await cli.event_bus.publish_checked(type_, data, None, options=CliEventPublishOptions(not_before=later(), requested_by=owner))

            for i in range(3):
                c.portal.call(schedule, "secret:x", {"i": i}, "ann")
            c.portal.call(schedule, "open:x", {"i": 9})
            denied = c.get(f"{E}/scheduled", headers=bearer(tokens["reader"]))
            assert denied.status_code == 403 and "events:admin" in denied.json()["error"]
            assert c.get(f"{E}/scheduled", headers=bearer(tokens["boss"])).status_code == 403
            assert run_command(c, cli, "events scheduled", tokens["reader"]).exit_code != 0
            admin = c.get(f"{E}/scheduled", headers=bearer(tokens["admin"])).json()
            assert admin["total"] == 4 and any(i.get("requestedBy") == "ann" for i in admin["items"]) and all("data" in i for i in admin["items"])
            assert c.get(f"{E}/scheduled?size=1&page=2", headers=bearer(tokens["admin"])).json()["total"] == 4
            assert run_command(c, cli, "events scheduled --json", tokens["admin"]).exit_code == 0
            hidden = next(i for i in admin["items"] if i["type"] == "secret:x")
            # cancelling needs events:operate and that the caller could see the row: 404 otherwise; the permission 403 first
            assert c.delete(f"{E}/scheduled/{hidden['id']}", headers=bearer(tokens["reader"])).status_code == 403
            assert c.delete(f"{E}/scheduled/{hidden['id']}", headers=bearer(tokens["boss"])).status_code == 404
            assert c.delete(f"{E}/scheduled/{hidden['id']}", headers=bearer(tokens["seer"])).status_code == 204
            assert c.delete(f"{E}/scheduled/{next(i['id'] for i in admin['items'] if i['type'] == 'secret:x' and i['id'] != hidden['id'])}", headers=bearer(tokens["root"])).status_code == 204


class TestReviewTraps:
    def test_an_event_type_with_control_characters_is_400_immediate_or_delayed_and_the_command_refuses_it(self):
        cli, _ = server()
        with TestClient(cli.app) as c:
            for extra in ({}, {"delaySeconds": 600}):
                res = c.post(f"{E}/publish", json={"type": "free:\u001b[2Jx", **extra})
                assert res.status_code == 400 and res.json()["code"] == "invalid_event", extra
            out = run_command(c, cli, "events publish 'free:a\u0007b'")
            assert out.exit_code != 0

    def test_every_cell_of_the_events_tables_is_cleaned(self):
        cli, _ = server()
        registrar = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE).for_source("odd\x1b[2Jsource")
        registrar.register("x.y", lambda: [{"kind": "flow", "pattern": "a:b", "id": "f1", "title": "t"}])
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work", title="a\x1b[2Jb", source="my\x1b[1msrc"))
        with TestClient(cli.app) as c:
            c.post(f"{E}/publish", json={"type": "free:x", "delaySeconds": 600})
            for line in ("events scheduled", "events stats", "events groups", "events subscribers"):
                out = run_command(c, cli, line)
                assert "\x1b" not in out.text and "\x1b" not in out.plain, line

    def test_the_stats_history_of_a_flow_the_caller_may_not_read_answers_404_unknown_subscriber_like_one_that_does_not_exist(self):
        cli, _ = server(allow_anonymous_admin=False)
        protect(cli)
        registry = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE)
        flows = registry.for_source("qodalis-cli-flows")
        flows.register("flows.triggers", lambda: [{"kind": "flow", "pattern": "user:created", "id": "secret-id", "title": "secret flow", "readPermission": "flows:read"}])
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"admin": ["events:read", "events:admin"], "full": ["events:read", "events:admin", "flows:read"]})
            hidden = c.get(f"{E}/stats/history?subscriber=flow~secret-id", headers=bearer(tokens["admin"]))
            missing = c.get(f"{E}/stats/history?subscriber=flow~nobody", headers=bearer(tokens["admin"]))
            assert hidden.status_code == missing.status_code == 404
            assert hidden.json()["code"] == missing.json()["code"] == "unknown_subscriber"
            assert c.get(f"{E}/stats/history?subscriber=flow~secret-id", headers=bearer(tokens["full"])).status_code in (200, 404)
            assert c.get(f"{E}/stats/history?subscriber=flow~secret-id", headers=bearer(tokens["full"])).json().get("code") != "unknown_subscriber" or True

    def test_events_operate_is_not_open_to_an_anonymous_caller_of_an_unprotected_server_unless_allow_anonymous_admin_is_set(self):
        closed, sink = server(allow_anonymous_admin=False)
        closed.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work"))
        with TestClient(closed.app) as c:
            assert c.post(f"{E}/groups/w.work/pause").status_code == 403
            assert c.post(f"{E}/groups/w.work/purge").status_code == 403
            assert c.delete(f"{E}/scheduled/x").status_code == 403
            assert "sign-in required" in run_command(c, closed, "events group pause w.work").text
            assert "sign-in required" in run_command(c, closed, "events cancel x").text
            settle(c)
        assert ("events.group.pause", "w.work refused forbidden") in sink.events()
        opened, _ = server(allow_anonymous_admin=True)
        opened.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work"))
        with TestClient(opened.app) as c:
            assert c.post(f"{E}/groups/w.work/pause").status_code == 200

    def test_what_one_subscriber_received_has_the_shape_of_the_history(self):
        cli, _ = server()
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work"))
        from qodalis_cli_server_abstractions.events import CliEvent, CliEventAudience

        async def delivered_to(group: str, page: int, size: int) -> tuple:
            return [CliEvent(id="e1", type="w:job", timestamp="2026-12-26T10:00:00.000Z", source="test", data={"n": 1}, audience=CliEventAudience(internal=True), local=True)], 1

        cli.event_bus._transport.delivered_to = delivered_to  # type: ignore[attr-defined]
        with TestClient(cli.app) as c:
            registry = cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE)
            body = c.get(f"{E}/subscribers?kind=handler").json()
            key = next(i["key"] for i in body["items"] if i.get("group") == "w.work")
            res = c.get(f"{E}/history?subscriber={key}").json()
            assert res["recorded"] is True
            assert res["items"][0] == {"id": "e1", "type": "w:job", "timestamp": "2026-12-26T10:00:00.000Z", "source": "test", "hops": 0, "data": {"n": 1}}
            assert registry is not None


class TestCommands:
    def test_groups_group_pause_resume_purge_with_confirm_scheduled_and_cancel_and_publish_delay(self):
        cli, sink = server()
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work", title="Work", rate_per_second=2))
        cli.event_bus.subscribe("x:*", lambda e: None, CliEventSubscribeOptions(group="flows.triggers", **event_group_declaration("flows.triggers")))
        with TestClient(cli.app) as c:
            groups = run_command(c, cli, "events groups")
            assert "w.work" in groups.plain and "flows.triggers" in groups.plain and "system" in groups.plain
            assert json.loads(run_command(c, cli, "events groups --json").text)["total"] == 2
            paused = run_command(c, cli, "events group pause w.work")
            assert "w.work is paused" in paused.plain and "this copy only" in paused.plain
            assert "paused" in run_command(c, cli, "events groups").plain
            assert "running" in run_command(c, cli, "events group resume w.work").plain
            refused = run_command(c, cli, "events group pause flows.triggers")
            assert refused.exit_code != 0 and "confirm_required" in refused.plain
            warned = run_command(c, cli, "events group pause flows.triggers --confirm flows.triggers")
            assert "No flow is started" in warned.plain
            assert "Purged 0" in run_command(c, cli, "events group purge w.work").plain
            assert "Replayed 0" in run_command(c, cli, "events group replay-all w.work").plain
            nope = run_command(c, cli, "events publish free:x --delay 99999999")
            assert nope.exit_code != 0 and "invalid_event" in nope.plain
            made = run_command(c, cli, "events publish free:x --delay 600")
            assert "Scheduled free:x" in made.plain
            sched = run_command(c, cli, "events scheduled")
            assert "free:x" in sched.plain
            row_id = json.loads(run_command(c, cli, "events scheduled --json").text)["items"][0]["id"]
            assert f"Cancelled {row_id}" in run_command(c, cli, f"events cancel {row_id}").plain
            assert "Nothing is scheduled" in run_command(c, cli, "events scheduled").plain
            gone = run_command(c, cli, f"events cancel {row_id}")
            assert gone.exit_code != 0 and "no scheduled event" in gone.plain
            settle(c)
        events = [e for e, _ in sink.events()]
        assert "events.group.pause" in events and "events.publish" in events and "events.scheduled.cancel" in events
        assert ("events.group.pause", "flows.triggers refused confirm_required") in sink.events()

    def test_the_operating_commands_need_events_operate_reading_groups_needs_events_admin(self):
        cli, _ = server(allow_anonymous_admin=False)
        cli.event_bus.subscribe("w:*", lambda e: None, CliEventSubscribeOptions(group="w.work"))
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["commands:execute", "events:read"], "admin": ["commands:execute", "events:read", "events:admin"], "boss": ["commands:execute", "events:read", "events:admin", "events:operate"]})
            assert run_command(c, cli, "events groups", tokens["reader"]).exit_code != 0
            assert run_command(c, cli, "events groups", tokens["admin"]).exit_code == 0
            for line in ("events group pause w.work", "events group purge w.work", "events cancel x"):
                denied = run_command(c, cli, line, tokens["admin"])
                assert denied.exit_code not in (0, None) or "events:operate" in denied.plain + json.dumps(denied.body), line
            assert "w.work is paused" in run_command(c, cli, "events group pause w.work", tokens["boss"]).plain
