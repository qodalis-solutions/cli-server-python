"""The types the server (or a plugin) publishes for itself are refused for a user who holds ``events:publish``: the route, the ``events publish`` command and a flow's publish-event step."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server_flows.events import FLOWS_EVENTS
from qodalis_server_flows.steps.publish_event import create_publish_event_step
from qodalis_server_messaging.events import MESSAGING_EVENTS
from qodalis_server_abstractions import QdEvent, FlowStepError

from .command_helpers import V1, add_users, protect, run_command
from .test_flows_step_cache import ctx

E = f"{V1}/events"
RESERVED = ["cache:invalidated", "config:changed", "flows:actions-changed", "messaging:providers-changed", "server:heartbeat", "log:remote", "events:group-changed"]


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def rig():
    cli = create_qd_server()
    # The flows and messaging plugins declare their types when mounted: the same declarations, without mounting them
    cli.event_catalog.add("flows", FLOWS_EVENTS)
    cli.event_catalog.add("messaging", MESSAGING_EVENTS)
    protect(cli)
    seen: list[QdEvent] = []
    cli.event_bus.subscribe("*", lambda e: seen.append(e))
    return cli, seen


def reserved_seen(seen: list[QdEvent]) -> list[str]:
    return [e.type for e in seen if e.type in RESERVED]


def test_every_reserved_type_is_declared_and_not_publishable_so_a_regression_of_the_declaration_is_caught_first():
    cli, _ = rig()
    for type_ in RESERVED:
        declared = cli.event_catalog.find(type_)
        assert declared is not None, type_
        assert getattr(declared, "publishable", False) is not True, type_


def test_post_events_publish_is_403_reserved_event_type_for_each_with_and_without_data_and_nothing_is_published():
    cli, seen = rig()
    with TestClient(cli.app) as c:
        token = add_users(c, {"pub": ["events:read", "events:publish", "commands:execute"]})["pub"]
        for type_ in RESERVED:
            for body in ({"type": type_}, {"type": type_, "data": {"name": "x", "id": "x", "instanceId": "x", "level": "ERROR", "message": "forged"}}):
                res = c.post(f"{E}/publish", headers=bearer(token), json=body)
                assert res.status_code == 403, type_
                assert res.json()["code"] == "reserved_event_type", type_
        c.portal.call(lambda: __import__("asyncio").sleep(0.05))
    assert reserved_seen(seen) == []


def test_the_events_publish_command_refuses_each_and_nothing_is_published():
    cli, seen = rig()
    with TestClient(cli.app) as c:
        token = add_users(c, {"pub": ["events:read", "events:publish", "commands:execute"]})["pub"]
        for type_ in RESERVED:
            out = run_command(c, cli, f"events publish {type_}", token)
            assert "reserved" in out.plain + str(out.body), type_
            assert "Published" not in out.plain, type_
        c.portal.call(lambda: __import__("asyncio").sleep(0.05))
    assert reserved_seen(seen) == []


async def test_a_flows_publish_event_step_fails_for_each_and_nothing_is_published():
    cli, seen = rig()
    step = create_publish_event_step(cli.event_bus, cli.event_catalog.find)
    for type_ in RESERVED:
        with pytest.raises(FlowStepError) as err:
            await step(ctx({"event": type_, "data": {"name": "x"}}, "f", "n"))
        assert err.value.code == "config_error" and "reserved" in str(err.value), type_
    assert reserved_seen(seen) == []


def test_a_custom_type_that_a_user_may_publish_still_works_through_the_route_and_the_command_the_refusal_is_not_a_blanket_one():
    cli, seen = rig()
    with TestClient(cli.app) as c:
        token = add_users(c, {"pub": ["events:read", "events:publish", "commands:execute"]})["pub"]
        assert c.post(f"{E}/publish", headers=bearer(token), json={"type": "app:note", "data": {}}).status_code == 201
        out = run_command(c, cli, "events publish app:note2", token)
        assert "Published" in out.plain
    assert {"app:note", "app:note2"} <= {e.type for e in seen}
