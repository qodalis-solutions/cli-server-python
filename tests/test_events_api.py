"""The events API and commands (contract section 9): publish, custom types, transport, history, connections, dead letters."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE, CliEventCatalog
from qodalis_cli.events.custom_types import CustomEventTypes
from qodalis_cli_server_abstractions import CliEvent, CliEventDeclaration, CliEventSubscribeOptions, event_fields

from .command_helpers import V1, add_users, protect, run_command

E = f"{V1}/events"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def server():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    catalog = cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE)
    catalog.add("test", [
        CliEventDeclaration("demo:open", "open", "Demo", audience="authenticated", publishable=True, schema={"type": "object", "properties": {"n": {"type": "number"}}, "required": ["n"]}),
        CliEventDeclaration("demo:closed", "closed", "Demo", audience="authenticated", schema=event_fields("n")),
        CliEventDeclaration("demo:secret", "secret", "Demo", audience={"permission": "demo:read"}, schema=event_fields("n")),
        CliEventDeclaration("demo:inner", "inner", "Demo", audience="internal"),
    ])
    return cli, catalog


class TestPublish:
    def test_publishes_a_publishable_declared_type_and_an_undeclared_one_refuses_a_reserved_type_and_checks_the_schema(self):
        cli, _ = server()
        seen: list[CliEvent] = []
        cli.event_bus.subscribe("*", lambda e: seen.append(e))
        with TestClient(cli.app) as c:
            ok = c.post(f"{E}/publish", json={"type": "demo:open", "data": {"n": 1}})
            assert ok.status_code == 201 and ok.json()["type"] == "demo:open"
            published = next(e for e in seen if e.type == "demo:open")
            assert (published.id, published.source, published.data) == (ok.json()["id"], "manual", {"n": 1})
            assert c.post(f"{E}/publish", json={"type": "free:thing"}).status_code == 201
            reserved = c.post(f"{E}/publish", json={"type": "demo:closed", "data": {}})
            assert reserved.status_code == 403 and reserved.json()["code"] == "reserved_event_type"
            bad = c.post(f"{E}/publish", json={"type": "demo:open", "data": {"n": "x"}})
            assert bad.status_code == 400 and bad.json()["code"] == "invalid_data" and bad.json()["issues"][0]["field"] == "n"
            missing = c.post(f"{E}/publish", json={"type": "demo:open", "data": {}})
            assert missing.status_code == 400 and "required" in missing.json()["issues"][0]["message"]
            assert c.post(f"{E}/publish", json={"type": "nonsense"}).status_code == 400


class TestCustomTypes:
    def test_create_list_update_and_delete_invalid_input_has_issues_a_taken_type_is_409_and_it_is_stored_in_the_config_store(self):
        cli, catalog = server()
        body = {"type": "app:order.paid", "description": "An order was paid", "audience": "orders:read", "schema": {"type": "object", "properties": {"id": {"type": "string", "description": "order id"}}}}
        with TestClient(cli.app) as c:
            created = c.post(f"{E}/types", json=body)
            assert created.status_code == 201
            assert created.json()["type"] == "app:order.paid" and created.json()["group"] == "Custom" and created.json()["custom"] is True
            assert created.json()["source"] == "custom" and created.json()["audience"] == {"permission": "orders:read"} and created.json()["publishable"] is True
            assert catalog.find("app:order.paid").custom is True
            taken = c.post(f"{E}/types", json=body)
            assert taken.status_code == 409 and taken.json()["code"] == "type_taken"
            invalid = c.post(f"{E}/types", json={"type": "Bad Type", "audience": "x"})
            assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_type"
            assert sorted(i["field"] for i in invalid.json()["issues"]) == ["audience", "description", "type"]
            listed = c.get(f"{E}/types").json()
            assert listed["total"] == 1 and listed["items"][0]["type"] == "app:order.paid"
            seen: list[CliEvent] = []
            cli.event_bus.subscribe("app:*", lambda e: seen.append(e))
            assert c.post(f"{E}/publish", json={"type": "app:order.paid", "data": {"id": "o1"}}).status_code == 201
            assert seen[0].audience.permission == "orders:read"

            # kept in the config store: a fresh catalog reads it back
            again = CliEventCatalog()
            c.portal.call(CustomEventTypes(again, lambda: cli.builder.config_registry.default_store).load)
            found = again.find("app:order.paid")
            assert found.description == "An order was paid" and found.custom is True

            updated = c.put(f"{E}/types/app:order.paid", json={**body, "description": "Paid"})
            assert updated.status_code == 200 and updated.json()["description"] == "Paid"
            assert c.put(f"{E}/types/demo:open", json=body).status_code == 404
            assert c.delete(f"{E}/types/app:order.paid").status_code == 204
            assert catalog.find("app:order.paid") is None
            assert c.delete(f"{E}/types/app:order.paid").status_code == 404

    def test_at_most_200_custom_types(self):
        cli, _ = server()
        with TestClient(cli.app) as c:
            for i in range(200):
                assert c.post(f"{E}/types", json={"type": f"app:t{i}", "description": "x", "audience": "internal"}).status_code == 201
            assert c.post(f"{E}/types", json={"type": "app:one-more", "description": "x", "audience": "internal"}).status_code == 400

    def test_a_type_another_copy_changed_is_read_again_when_types_changed_is_published(self):
        cli, catalog = server()
        with TestClient(cli.app) as c:
            store = cli.builder.config_registry.default_store
            c.portal.call(store.write, "events", "types", {"app:x": {"type": "app:x", "description": "x", "audience": "internal", "group": "Custom", "publishable": True}})
            c.portal.call(cli.event_bus.publish, "events:types-changed", {})
            for _ in range(50):
                if catalog.find("app:x") is not None:
                    break
                c.portal.call(asyncio.sleep, 0.02)
            assert catalog.find("app:x") is not None and catalog.find("app:x").custom is True


class TestTransportHistoryCatalog:
    def test_transport_name_durable_instance_id_and_the_groups_sorted_by_name(self):
        cli, _ = server()
        cli.event_bus.subscribe("demo:*", lambda e: None, CliEventSubscribeOptions(group="zeta.group"))
        cli.event_bus.subscribe("demo:*", lambda e: None, CliEventSubscribeOptions(group="alpha.group"))
        with TestClient(cli.app) as c:
            body = c.get(f"{E}/transport").json()
            assert (body["name"], body["durable"], body["instanceId"]) == ("memory", False, cli.event_bus.instance_id)
            assert [g["group"] for g in body["groups"]] == ["alpha.group", "zeta.group"]

    def test_history_newest_first_type_is_a_pattern_and_q_and_correlation_id_filter(self):
        from qodalis_cli_server_abstractions import CliEventPublishOptions

        cli, _ = server()
        with TestClient(cli.app) as c:
            run = c.portal.call
            run(cli.event_bus.publish, "demo:open", {"n": 1})
            run(lambda: cli.event_bus.publish("demo:closed", {"n": 2, "hidden": "x"}, None, options=CliEventPublishOptions(correlation_id="c-1")))
            run(cli.event_bus.publish, "demo:inner", {"secretValue": 1})
            body = c.get(f"{E}/history").json()
            # anonymous with allow_anonymous_admin is an administrator: it sees internal events with all their data
            assert [i["type"] for i in body["items"][:3]] == ["demo:inner", "demo:closed", "demo:open"]
            second = body["items"][1]
            assert second["source"] == "core" and second["correlationId"] == "c-1" and second["hops"] == 0 and second["data"] == {"n": 2, "hidden": "x"}
            assert [i["type"] for i in c.get(f"{E}/history?type=demo:open").json()["items"]] == ["demo:open"]
            assert c.get(f"{E}/history?correlationId=c-1").json()["total"] == 1
            assert c.get(f"{E}/history?q=closed&size=1").json()["total"] == 1

    def test_catalog_source_filter_and_a_type_outside_the_callers_audience_is_listed_without_schema_and_sample(self):
        cli = create_cli_server()
        cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add("test", [
            CliEventDeclaration("demo:secret", "s", "D", audience={"permission": "demo:read"}, schema=event_fields("n"), sample={"n": 1}),
            CliEventDeclaration("demo:plain", "p", "D", audience="authenticated", schema=event_fields("n"), sample={"n": 1}),
        ])
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["events:read"], "boss": ["events:read", "demo:read"]})

            def find(token: str, type_: str) -> dict:
                items = c.get(f"{E}/catalog?q={type_}&size=100", headers=bearer(token)).json()["items"]
                return next(i for i in items if i["type"] == type_)

            assert "schema" not in find(tokens["reader"], "demo:secret") and "sample" not in find(tokens["reader"], "demo:secret")
            assert "schema" in find(tokens["reader"], "demo:plain")
            assert "schema" in find(tokens["boss"], "demo:secret")
            by_source = c.get(f"{E}/catalog?source=test&size=100", headers=bearer(tokens["reader"])).json()
            assert [i["type"] for i in by_source["items"]] == ["demo:plain", "demo:secret"]


class TestPermissions:
    def test_events_admin_guards_connections_types_dead_letters_and_internal_history_events_publish_guards_publish(self):
        cli = create_cli_server()
        cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add("test", [
            CliEventDeclaration("demo:inner", "i", "D", audience="internal", schema=event_fields("a")),
            CliEventDeclaration("demo:mine", "m", "D", audience="authenticated", schema=event_fields("a")),
        ])
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["events:read"], "publisher": ["events:read", "events:publish"], "admin": ["events:read", "events:admin"]})
            c.portal.call(cli.event_bus.publish, "demo:inner", {"a": 1, "secret": 2})
            c.portal.call(cli.event_bus.publish, "demo:mine", {"a": 1, "secret": 2})
            for method, path, perm in [
                ("get", "/connections", "events:admin"), ("post", "/types", "events:admin"), ("get", "/dead-letters?group=x.y", "events:admin"),
                ("post", "/dead-letters/replay", "events:admin"), ("post", "/publish", "events:publish"),
            ]:
                res = getattr(c, method)(f"{E}{path}", headers=bearer(tokens["reader"]), **({"json": {}} if method == "post" else {}))
                assert res.status_code == 403, f"{method} {path}"
                assert perm in res.json()["error"]
            assert c.post(f"{E}/publish", headers=bearer(tokens["publisher"]), json={"type": "free:x"}).status_code == 201
            assert c.get(f"{E}/connections", headers=bearer(tokens["admin"])).status_code == 200
            reader_history = c.get(f"{E}/history", headers=bearer(tokens["reader"])).json()["items"]
            assert not any(i["type"] == "demo:inner" for i in reader_history)
            assert next(i for i in reader_history if i["type"] == "demo:mine")["data"] == {"a": 1}
            admin_history = c.get(f"{E}/history", headers=bearer(tokens["admin"])).json()["items"]
            assert next(i for i in admin_history if i["type"] == "demo:inner")["data"] == {"a": 1, "secret": 2}
            assert next(i for i in admin_history if i["type"] == "demo:mine")["data"] == {"a": 1, "secret": 2}


def test_connections_lists_the_open_events_sockets_with_protocol_subscriptions_sent_and_dropped():
    cli, _ = server()
    with TestClient(cli.app) as c, c.websocket_connect("/ws/v2/qcli/events") as ws:
        ws.receive_text()
        ws.send_text(json.dumps({"op": "subscribe", "id": "a", "patterns": ["demo:*"]}))
        assert json.loads(ws.receive_text())["op"] == "subscribed"
        body = c.get(f"{E}/connections").json()
        assert body["total"] == 1
        row = body["items"][0]
        assert (row["protocol"], row["subscriptions"], row["dropped"]) == (2, 1, 0) and isinstance(row["address"], str) and row["sent"] >= 2


class TestDeadLetters:
    @staticmethod
    def with_dead_letter(cli, c):
        state = {"fail": True}

        def handler(event):
            if state["fail"]:
                raise RuntimeError("boom")

        cli.event_bus.subscribe("demo:open", handler, CliEventSubscribeOptions(group="demo.worker", max_attempts=1))
        c.portal.call(cli.event_bus.publish, "demo:open", {"n": 1})
        c.portal.call(cli.event_bus.idle)
        return state

    def test_list_replay_and_discard_through_the_api_group_required_and_unknown_group(self):
        cli, _ = server()
        with TestClient(cli.app) as c:
            state = self.with_dead_letter(cli, c)
            assert c.get(f"{E}/dead-letters").json()["code"] == "group_required"
            assert c.get(f"{E}/dead-letters?group=nope.group").json()["code"] == "unknown_group"
            listed = c.get(f"{E}/dead-letters?group=demo.worker").json()
            assert listed["total"] == 1
            row = listed["items"][0]
            assert (row["group"], row["attempts"], row["error"], row["event"]["type"]) == ("demo.worker", 1, "boom", "demo:open")
            state["fail"] = False
            assert c.post(f"{E}/dead-letters/replay", json={"group": "demo.worker"}).json() == {"replayed": 1}
            c.portal.call(cli.event_bus.idle)
            assert c.get(f"{E}/dead-letters?group=demo.worker").json()["total"] == 0
        again, _ = server()
        with TestClient(again.app) as c:
            self.with_dead_letter(again, c)
            id_ = c.get(f"{E}/dead-letters?group=demo.worker").json()["items"][0]["id"]
            assert c.post(f"{E}/dead-letters/discard", json={"group": "demo.worker", "ids": [id_]}).json() == {"discarded": 1}
            assert c.post(f"{E}/dead-letters/discard", json={}).status_code == 400

    def test_the_commands(self):
        cli, _ = server()
        with TestClient(cli.app) as c:
            self.with_dead_letter(cli, c)
            assert "demo.worker" in run_command(c, cli, "events transport").plain
            assert "demo:open" in run_command(c, cli, "events dead-letters --group demo.worker").plain
            assert run_command(c, cli, "events replay --group demo.worker").exit_code == 1
            assert run_command(c, cli, "events discard --group demo.worker --all").exit_code == 1
            assert run_command(c, cli, "events discard --group demo.worker --all --yes").exit_code == 0
            assert run_command(c, cli, "events dead-letters --group nope.group").exit_code == 1
            assert run_command(c, cli, 'events types add app:x.y --description "X happened" --audience authenticated').exit_code == 0
            assert "app:x.y" in run_command(c, cli, "events types").plain
            assert run_command(c, cli, "events types remove app:x.y").exit_code == 1
            assert run_command(c, cli, "events types remove app:x.y --yes").exit_code == 0
            c.portal.call(cli.event_bus.publish, "demo:closed", {"n": 5})
            assert "demo:closed" in run_command(c, cli, "events list --type demo:closed").plain
            assert run_command(c, cli, "events connections").exit_code == 0

    async def test_events_tail_streams_the_events_the_caller_may_see_until_stopped(self):
        from qodalis_cli_server_abstractions import CliProcessCommand

        cli, _ = server()
        tail = next(p for p in cli.registry.find_processor("events").processors if p.command == "tail")
        lines: list[str] = []
        stop = asyncio.Event()
        command = CliProcessCommand(command="events tail", chain_commands=["events", "tail"], raw_command="events tail demo:*", value="demo:*", args={})
        done = asyncio.ensure_future(tail.handle_stream_async(command, lambda o: lines.append(str(o.get("value"))), stop))
        await asyncio.sleep(0.02)
        await cli.event_bus.publish("demo:closed", {"n": 7, "hidden": "x"})
        await cli.event_bus.publish("other:thing", {})
        await asyncio.sleep(0.02)
        stop.set()
        assert await done == 0
        assert len(lines) == 1 and "demo:closed" in lines[0] and '"n": 7' in lines[0]
