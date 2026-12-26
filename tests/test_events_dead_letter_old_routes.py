"""The older dead-letter routes and commands obey the group rules (contract 32): ``events:operate``, the anonymous refusal, ``confirm`` for a system group, at most
500 ids a call, audited; ``--all`` is the group's replay-all / discard-all."""

from __future__ import annotations

from fastapi.testclient import TestClient

from qodalis_cli_server_abstractions import CliEventSubscribeOptions
from qodalis_cli_server_abstractions.events import event_group_declaration

from .command_helpers import add_users, protect, run_command
from .test_events_queues_api import E, bearer, server, settle


def failing_group(cli, c, name: str = "identity.links", **declared):
    def fail(event):
        raise RuntimeError("no")

    cli.event_bus.subscribe("w:*", fail, CliEventSubscribeOptions(group=name, max_attempts=1, **declared))
    for i in range(3):
        c.portal.call(cli.event_bus.publish, "w:job", {"n": i})
    c.portal.call(cli.event_bus.idle)


def test_an_anonymous_caller_of_a_server_without_sign_in_is_refused_and_it_is_audited():
    cli, sink = server(allow_anonymous_admin=False)
    with TestClient(cli.app) as c:
        failing_group(cli, c, **event_group_declaration("identity.links"))
        for action in ("discard", "replay"):
            res = c.post(f"{E}/dead-letters/{action}", json={"group": "identity.links"})
            assert res.status_code == 403 and "events:operate" in res.json()["error"]
            assert c.post(f"{E}/dead-letters/{action}", json={"group": "identity.links", "ids": ["x"]}).status_code == 403
        assert c.get(f"{E}/dead-letters?group=identity.links").status_code == 200  # reading the list is not operating
        settle(c)
    assert any(e == "events.discard" and "refused forbidden" in d for e, d in sink.events())
    assert not any("events.discard" == e and d.endswith(" 3") for e, d in sink.events())


def test_events_admin_without_events_operate_is_refused_and_a_system_group_needs_confirm():
    cli, sink = server()
    protect(cli)
    with TestClient(cli.app) as c:
        failing_group(cli, c, **event_group_declaration("identity.links"))
        tokens = add_users(c, {"admin": ["events:read", "events:admin", "commands:execute"], "boss": ["events:read", "events:admin", "events:operate", "commands:execute"]})
        denied = c.post(f"{E}/dead-letters/discard", json={"group": "identity.links"}, headers=bearer(tokens["admin"]))
        assert denied.status_code == 403 and "events:operate" in denied.json()["error"]
        missing = c.post(f"{E}/dead-letters/discard", json={"group": "identity.links"}, headers=bearer(tokens["boss"]))
        assert missing.status_code == 409 and missing.json()["code"] == "confirm_required"
        by_ids = c.post(f"{E}/dead-letters/replay", json={"group": "identity.links", "ids": ["a"]}, headers=bearer(tokens["boss"]))
        assert by_ids.status_code == 409 and by_ids.json()["code"] == "confirm_required"
        done = c.post(f"{E}/dead-letters/discard", json={"group": "identity.links", "confirm": "identity.links"}, headers=bearer(tokens["boss"]))
        assert done.status_code == 200 and done.json()["discarded"] == 3 and done.json()["more"] is False
        settle(c)
    logged = sink.events()
    assert ("events.discard", "identity.links refused forbidden") in logged
    assert ("events.discard", "identity.links refused confirm_required") in logged
    assert ("events.discard", "identity.links 3") in logged


def test_more_than_500_ids_is_refused_and_an_unknown_group_is_404_and_audited():
    cli, sink = server()
    with TestClient(cli.app) as c:
        failing_group(cli, c, "w.work")
        too_many = c.post(f"{E}/dead-letters/discard", json={"group": "w.work", "ids": [str(i) for i in range(501)]})
        assert too_many.status_code == 400 and too_many.json()["code"] == "too_many_ids"
        assert c.post(f"{E}/dead-letters/discard", json={"group": "w.work", "ids": [str(i) for i in range(500)]}).json() == {"discarded": 0}
        gone = c.post(f"{E}/dead-letters/replay", json={"group": "nobody.here\x1b[2J"})
        assert gone.status_code == 404 and gone.json()["code"] == "unknown_group"
        settle(c)
    assert ("events.discard", "w.work refused too_many_ids") in sink.events()
    assert ("events.replay", "nobody.here [2J refused unknown_group") in sink.events()


def test_the_commands_follow_the_same_rules_and_all_is_the_groups_replay_all_or_discard_all():
    cli, sink = server(allow_anonymous_admin=False)
    protect(cli)
    with TestClient(cli.app) as c:
        failing_group(cli, c, **event_group_declaration("identity.links"))
        tokens = add_users(c, {"admin": ["events:read", "events:admin", "commands:execute"], "boss": ["events:read", "events:admin", "events:operate", "commands:execute"]})
        assert run_command(c, cli, "events discard --group identity.links --all --yes", tokens["admin"]).exit_code != 0
        refused = run_command(c, cli, "events discard --group identity.links --all --yes", tokens["boss"])
        assert refused.exit_code == 1 and "confirm_required" in refused.plain
        done = run_command(c, cli, "events discard --group identity.links --all --yes --confirm identity.links", tokens["boss"])
        assert done.exit_code == 0 and "Discarded 3" in done.plain
        settle(c)
    assert ("events.discard", "identity.links refused confirm_required") in sink.events()
    assert ("events.discard", "identity.links 3") in sink.events()


def test_the_command_refuses_an_anonymous_caller_of_a_server_without_sign_in():
    cli, sink = server(allow_anonymous_admin=False)
    with TestClient(cli.app) as c:
        failing_group(cli, c, "w.work")
        res = run_command(c, cli, "events discard --group w.work --all --yes")
        assert res.exit_code == 1 and "events:operate" in res.plain
        settle(c)
    assert ("events.discard", "w.work refused forbidden") in sink.events()


async def test_listing_the_scheduled_events_is_one_paged_call_of_the_store_never_a_scan():
    from qodalis_cli.services.cli_event_bus import CliEventBus

    calls: list = []

    class Store:
        async def list(self, pattern, skip, take):
            calls.append((pattern, skip, take))
            return [], 100_000

    bus = CliEventBus()
    bus._scheduled_store = lambda: Store()  # type: ignore[method-assign]
    assert await bus.list_scheduled("t:*", 3, 20) == ([], 100_000)
    assert calls == [("t:*", 40, 20)]


def test_a_before_that_is_not_a_time_is_a_400_not_a_silent_now():
    cli, sink = server()
    with TestClient(cli.app) as c:
        failing_group(cli, c, "w.work")
        bad = c.post(f"{E}/groups/w.work/dead-letters/replay-all?before=yesterday-ish")
        assert bad.status_code == 400 and bad.json()["code"] == "invalid_request"
        settle(c)
    assert ("events.group.replay-all", "w.work refused invalid_request") in sink.events()


def test_ids_absent_is_the_whole_group_present_it_is_a_non_empty_list_of_strings_and_an_unreadable_before_is_refused_and_audited():
    cli, sink = server()
    with TestClient(cli.app) as c:
        failing_group(cli, c, "w.work")
        for body in ({"ids": []}, {"ids": None}, {"ids": "a"}, {"ids": [1]}, {"before": "not a time"}, {"before": ""}, {"before": None}, {"before": 5}, {"before": ["2026-12-26T10:00:00Z"]}):
            for action in ("replay", "discard"):
                res = c.post(f"{E}/dead-letters/{action}", json={"group": "w.work", **body})
                assert (res.status_code, res.json().get("code")) == (400, "invalid_request"), (action, body)
        for action in ("replay", "discard"):
            res = c.post(f"{E}/groups/w.work/dead-letters/{action}-all", json={"before": "not a time"})
            assert (res.status_code, res.json().get("code")) == (400, "invalid_request")
        assert c.post(f"{E}/dead-letters/discard", json={"group": "w.work", "ids": ["a"]}).status_code == 200
        assert c.post(f"{E}/dead-letters/discard", json={"group": "w.work", "before": "2099-12-26T10:00:00Z"}).status_code == 200
        settle(c)
    assert ("events.discard", "w.work refused invalid_request") in sink.events()
