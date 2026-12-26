"""Who reacts to events (contract 26): ``GET /events/subscribers``, the registry, the ``events subscribers`` command and the shared vectors."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import CliEventSubscribersRegistry
from qodalis_cli_server_abstractions import CliEventSubscribeOptions, query_event_subscribers
from qodalis_cli_server_abstractions.events import (
    EVENTS_SUBSCRIBERS_SERVICE, CliEventSubscriberDraft, event_subscriber_key, is_official_source,
)

from .command_helpers import V1, add_users, protect, run_command
from .jobs_helpers import SYSTEM_JOBS_CALLER, jobs_rig

E = f"{V1}/events"
VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-event-subscribers-vectors.json").read_text())


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def server():
    return create_cli_server(CliServerOptions(allow_anonymous_admin=True))


def registrar(cli: Any, source: str) -> Any:
    return cli.builder.plugin_services.get(EVENTS_SUBSCRIBERS_SERVICE).for_source(source)


def listing(c: TestClient, query: str = "") -> dict:
    res = c.get(f"{E}/subscribers{query}")
    assert res.status_code == 200, res.text
    return res.json()


def own(items: list[dict]) -> list[dict]:
    """Without the server's own plumbing (``system``), which every server has."""
    return [i for i in items if not i.get("system")]


@pytest.mark.parametrize("case", VECTORS["cases"], ids=[c["name"][:70] for c in VECTORS["cases"]])
def test_the_vectors_shared_with_the_node_and_dotnet_servers(case):
    assert query_event_subscribers(VECTORS["entries"], case["query"], lambda p: p in case["can"]) == case["expected"]


DEDUPE = VECTORS["dedupe"]


@pytest.mark.parametrize("case", DEDUPE["cases"], ids=[c["name"][:70] for c in DEDUPE["cases"]])
def test_the_dedupe_vectors_shared_with_the_node_and_dotnet_servers(case):
    assert query_event_subscribers(DEDUPE["entries"], case["query"], lambda p: p in case["can"]) == case["expected"]


class TestTheQuery:
    def test_entries_with_the_same_key_are_listed_once_with_the_count_of_those_sharing_it_and_the_first_title(self):
        entries = [
            {"kind": "handler", "pattern": "a:*", "source": "p", "title": "First"},
            {"kind": "handler", "pattern": "a:*", "source": "p", "title": "Second"},
            {"kind": "handler", "pattern": "a:*", "source": "p"},
            {"kind": "handler", "pattern": "a:*", "source": "other"},
            {"kind": "handler", "pattern": "x:y", "source": "g", "group": "g.one"},
            {"kind": "handler", "pattern": "x:y", "source": "g", "group": "g.one"},
        ]
        items = query_event_subscribers(entries, {"page": 1, "size": 20}, lambda p: True)["items"]
        assert items == [
            {"kind": "handler", "pattern": "a:*", "source": "other", "key": "other~a%3A%2A"},
            {"kind": "handler", "pattern": "a:*", "source": "p", "title": "First", "key": "p~a%3A%2A", "count": 3},
            {"kind": "handler", "pattern": "x:y", "source": "g", "group": "g.one", "key": "g.one", "count": 2},
        ]

    def test_keys_are_percent_encoded_parts_joined_by_a_tilde(self):
        assert event_subscriber_key({"kind": "handler", "source": "core", "pattern": "user:*"}) == "core~user%3A%2A"
        assert event_subscriber_key({"kind": "handler", "source": "core", "pattern": "a", "group": "flows.triggers"}) == "flows.triggers"
        assert event_subscriber_key({"kind": "job", "id": "def:n o~(x)!'"}) == "job~def%3An%20o%7E%28x%29%21%27"
        assert event_subscriber_key({"kind": "flow-wait", "id": "f1", "pattern": "acme:ping"}) == "flow-wait~f1~acme%3Aping"
        assert event_subscriber_key({"kind": "socket", "pattern": "*"}) == "socket~%2A"
        assert event_subscriber_key({"kind": "flow", "pattern": "a:b"}) is None
        assert event_subscriber_key({"kind": "handler", "source": "é", "pattern": "a"}) == "%C3%A9~a"

    def test_a_hidden_flow_has_no_key_so_two_of_them_stay_two_entries(self):
        entries = [{"kind": "flow", "pattern": "a:b", "source": "f", "id": f"f{i}", "title": "T", "link": "/x", "readPermission": "flows:read"} for i in (1, 2)]
        assert query_event_subscribers(entries, {"page": 1, "size": 20}, lambda p: False) == {"items": [{"kind": "flow", "pattern": "a:b", "source": "f"}] * 2, "total": 2}


class TestTheSystemRule:
    def test_system_is_for_the_core_and_the_official_plugins(self):
        assert [is_official_source(s) for s in (
            "core", "cache", "cache-redis", "qodalis-cli-server-plugin-flows", "qodalis_cli_server_plugin_users", "Qodalis.CLI.Server.Plugin-Admin", "third-party", "flows",
            "evil-qodalis-cli-x",
            # a name that only starts with qodalis-cli- is not official: the list decides (contract 32)
            "qodalis-cli-server-plugin-metrics", "qodalis-cli-flows", "qodalis-cli-evil", "qodalis-cli-server-plugin-",
        )] == [True, False, False, True, True, True, False, False, False, False, False, False, False]

    def test_every_plugin_of_this_repo_is_in_the_official_list(self):
        import pathlib

        from qodalis_cli_server_abstractions.events import OFFICIAL_PLUGIN_IDS

        folders = {p.name for p in (pathlib.Path(__file__).resolve().parent.parent / "plugins").iterdir() if p.is_dir()}
        assert folders == set(OFFICIAL_PLUGIN_IDS)  # the list names the plugins this server has (Node has users-postgres, Python does not: contract 34)

    def test_a_subscription_says_system_only_when_its_source_may_and_a_title_is_kept_for_anyone(self):
        cli = server()
        bus = cli.event_bus
        bus.subscribe("a:*", lambda e: None, CliEventSubscribeOptions(source="qodalis-cli-server-plugin-users", system=True, title="Official bookkeeping"))
        bus.subscribe("b:*", lambda e: None, CliEventSubscribeOptions(source="third-party", system=True, title="Claims to be system"))
        bus.subscribe("c:*", lambda e: None, CliEventSubscribeOptions(group="third.group", source="third-party", system=True, title="A group"))
        with TestClient(cli.app) as c:
            items = listing(c, "?size=500")["items"]
        find = {i["pattern"]: i for i in items}
        assert find["a:*"]["system"] is True and find["a:*"]["title"] == "Official bookkeeping"
        assert find["b:*"]["title"] == "Claims to be system" and "system" not in find["b:*"]
        assert find["c:*"]["title"] == "A group" and "system" not in find["c:*"]

    def test_a_provider_draft_follows_the_same_rule(self):
        cli = server()
        registrar(cli, "qodalis-cli-server-plugin-users").register(None, lambda: [{"kind": "handler", "pattern": "o:*", "system": True}])
        registrar(cli, "stranger").register(None, lambda: [{"kind": "handler", "pattern": "s:*", "system": True}])
        with TestClient(cli.app) as c:
            find = {i["pattern"]: i for i in listing(c, "?size=500")["items"]}
        assert find["o:*"]["system"] is True and "system" not in find["s:*"]


class TestTheRoute:
    def test_lists_handlers_with_their_source_and_group_not_the_plumbing_of_the_fan_out_and_a_provider_with_a_group_replaces_that_group(self):
        cli = server()
        bus = cli.event_bus
        bus.subscribe("demo:*", lambda e: None)
        bus.subscribe("demo:one", lambda e: None, CliEventSubscribeOptions(group="demo.worker"))
        bus.subscribe("*", lambda e: None, CliEventSubscribeOptions(group="plug.catchall", source="plug"))
        with TestClient(cli.app) as c:
            before = listing(c, "?size=500")
            assert {i["kind"] for i in before["items"]} == {"handler"}
            system = [i for i in before["items"] if i.get("system")]
            assert [[i["pattern"], i["title"]] for i in system if i["source"] == "core"] and {(i["pattern"], i["title"]) for i in system} >= {
                ("events:types-changed", "Reloads the custom event types"),
                ("user:*", "Makes the events sockets check again who they belong to"),
                ("group:*", "Makes the events sockets check again who they belong to"),
                ("token:*", "Makes the events sockets check again who they belong to"),
                ("session:*", "Makes the events sockets check again who they belong to"),
                ("server:restart-required", "Shows or clears the restart notice"),
            }
            assert all(i["title"] for i in system)
            # the fan-out of every event to the sockets is not a handler: the socket entries are that fan-out
            assert not any(i["pattern"] == "*" and i["source"] == "core" for i in before["items"])
            assert [[i["pattern"], i["source"], i.get("group")] for i in own(before["items"])] == [
                ["*", "plug", "plug.catchall"], ["demo:*", "core", None], ["demo:one", "core", "demo.worker"],
            ]
            registrar(cli, "plug").register("plug.catchall", lambda: [{"kind": "job", "pattern": "x:y", "id": "j1", "title": "J"}])
            after = listing(c, "?size=500")
            assert [[i["kind"], i["pattern"], i["source"], i.get("group")] for i in own(after["items"])] == [
                ["job", "x:y", "plug", None], ["handler", "demo:*", "core", None], ["handler", "demo:one", "core", "demo.worker"],
            ]

    def test_the_source_is_the_handles_never_the_providers(self):
        cli = server()
        registrar(cli, "honest").register(None, lambda: [{"kind": "handler", "pattern": "a:b", "source": "forged", "key": "forged"}])
        with TestClient(cli.app) as c:
            assert own(listing(c, "?size=500")["items"]) == [{"kind": "handler", "pattern": "a:b", "source": "honest", "key": "honest~a%3Ab"}]

    def test_type_uses_the_bus_rule_kind_and_q_filter_paging_and_the_order(self):
        cli = server()
        registrar(cli, "p").register(None, lambda: [
            {"kind": "handler", "pattern": "user:*", "title": "b"},
            {"kind": "handler", "pattern": "user:created", "title": "a"},
            {"kind": "handler", "pattern": "*", "title": "c", "group": "p.all"},
            {"kind": "handler", "pattern": "order:paid"},
            {"kind": "job", "pattern": "user:created", "id": "def:j", "title": "Job"},
            {"kind": "flow", "pattern": "user:created", "id": "f", "title": "Flow"},
        ])
        with TestClient(cli.app) as c:
            typed = own(listing(c, "?type=user:created&size=500")["items"])
            assert [[i["kind"], i["pattern"], i.get("title")] for i in typed] == [
                ["flow", "user:created", "Flow"], ["job", "user:created", "Job"], ["handler", "*", "c"], ["handler", "user:*", "b"], ["handler", "user:created", "a"],
            ]
            assert [i["pattern"] for i in own(listing(c, "?type=order:paid&size=500")["items"])] == ["*", "order:paid"]
            assert listing(c, "?kind=job")["total"] == 1
            assert [i["title"] for i in listing(c, "?q=p.all")["items"]] == ["c"]
            everything = listing(c, "?size=500")
            page = listing(c, "?size=2&page=2")
            assert page["total"] == everything["total"] > 6
            assert page["items"] == everything["items"][2:4]
            for bad in ("size=501", "size=0", "size=x", "page=0", "page=-1"):
                res = c.get(f"{E}/subscribers?{bad}")
                assert res.status_code == 400 and res.json()["field"] == bad.split("=")[0], bad

    def test_needs_events_admin(self):
        cli = create_cli_server()
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["events:read"], "admin": ["events:read", "events:admin"]})
            denied = c.get(f"{E}/subscribers", headers=bearer(tokens["reader"]))
            assert denied.status_code == 403 and "events:admin" in denied.json()["error"]
            assert c.get(f"{E}/subscribers", headers=bearer(tokens["admin"])).status_code == 200

    def test_a_throwing_provider_is_left_out_and_the_answer_is_incomplete_the_rest_is_answered_and_the_group_is_still_replaced(self, caplog):
        cli = server()
        cli.event_bus.subscribe("*", lambda e: None, CliEventSubscribeOptions(group="bad.group", source="bad"))

        def boom() -> list:
            raise RuntimeError("boom")

        registrar(cli, "bad").register("bad.group", boom)
        registrar(cli, "good").register(None, lambda: [{"kind": "handler", "pattern": "g:*"}])
        with caplog.at_level("WARNING"), TestClient(cli.app) as c:
            answer = listing(c, "?size=500")
        assert answer["incomplete"] is True
        assert own(answer["items"]) == [{"kind": "handler", "pattern": "g:*", "source": "good", "key": "good~g%3A%2A"}]
        assert any("boom" in r.getMessage() for r in caplog.records)

    def test_an_async_provider_and_a_draft_object_work_too(self):
        cli = server()

        async def provider() -> list:
            await asyncio.sleep(0)
            return [CliEventSubscriberDraft("job", "x:*", id="j", title="Async", link="/jobs/j", read_permission="jobs:read")]

        registrar(cli, "p").register(None, provider)
        with TestClient(cli.app) as c:
            assert own(listing(c, "?size=500")["items"]) == [{"kind": "job", "pattern": "x:*", "source": "p", "id": "j", "title": "Async", "link": "/jobs/j", "key": "job~j"}]

    def test_over_http_a_provider_slower_than_2_seconds_gives_incomplete_true_and_the_rest_of_the_answer(self):
        cli = server()
        asked = []

        async def never() -> list:
            asked.append(1)
            await asyncio.Event().wait()
            return []

        registrar(cli, "slow").register("slow.group", never)
        registrar(cli, "fast").register(None, lambda: [{"kind": "handler", "pattern": "f:*"}])
        with TestClient(cli.app) as c:
            started = time.monotonic()
            res = c.get(f"{E}/subscribers?size=500")
            took = time.monotonic() - started
        assert asked and res.status_code == 200 and res.json()["incomplete"] is True
        assert 1.9 <= took < 4
        assert own(res.json()["items"]) == [{"kind": "handler", "pattern": "f:*", "source": "fast", "key": "fast~f%3A%2A"}]

    async def test_a_slow_provider_is_left_out_by_the_registry_after_its_timeout_and_the_fast_one_answers(self):
        registry = CliEventSubscribersRegistry(lambda: type("B", (), {"subscriptions": lambda self: []})(), lambda: [], lambda: 0.05)

        async def never() -> list:
            await asyncio.Event().wait()
            return []

        registry.for_source("slow").register(None, never)
        registry.for_source("fast").register(None, lambda: [{"kind": "handler", "pattern": "f:*"}])
        entries, incomplete = await registry.collect()
        assert incomplete is True and [e["source"] for e in entries] == ["fast"]

    async def test_a_registration_can_be_removed(self):
        registry = CliEventSubscribersRegistry(lambda: type("B", (), {"subscriptions": lambda self: []})(), lambda: [])
        off = registry.for_source("p").register(None, lambda: [{"kind": "handler", "pattern": "a:b"}])
        assert len((await registry.collect())[0]) == 1
        off()
        off()
        assert (await registry.collect()) == ([], False)

    def test_sockets_connections_per_pattern_version_1_as_a_star_never_who(self):
        cli = server()
        with TestClient(cli.app) as c:
            with c.websocket_connect("/ws/v2/qcli/events") as w1, c.websocket_connect("/ws/v2/qcli/events") as w2, \
                    c.websocket_connect("/ws/v2/qcli/events") as w3, c.websocket_connect("/ws/qcli/events") as _v1:
                for ws in (w1, w2, w3, _v1):
                    ws.receive_text()
                for ws, frames in ((w1, [("a", ["demo:*", "user:created"])]), (w2, [("a", ["demo:*", "user:created"])]), (w3, [("a", ["demo:*"]), ("b", ["demo:*"])])):
                    for id_, patterns in frames:
                        ws.send_text(json.dumps({"op": "subscribe", "id": id_, "patterns": patterns}))
                        assert json.loads(ws.receive_text())["op"] == "subscribed"
                sockets = listing(c, "?kind=socket")["items"]
                assert sockets == [
                    {"kind": "socket", "pattern": "*", "source": "core", "count": 1, "key": "socket~%2A"},
                    {"kind": "socket", "pattern": "demo:*", "source": "core", "count": 3, "key": "socket~demo%3A%2A"},
                    {"kind": "socket", "pattern": "user:created", "source": "core", "count": 2, "key": "socket~user%3Acreated"},
                ]
                assert sorted(sockets[0]) == ["count", "key", "kind", "pattern", "source"]
            assert listing(c, "?kind=socket")["items"] == []

    def test_the_handle_of_a_mounted_plugin_is_stamped_with_its_source(self):
        cli = server()
        got: list[Any] = []

        class Plugin:
            prefix = "/api/v1/demo-sub"
            router = None

            def set_event_subscribers(self, registrar_: Any) -> None:
                got.append(registrar_)

        cli.mount_plugin(Plugin(), "demo-sub-source")
        assert got
        got[0].register(None, lambda: [{"kind": "handler", "pattern": "m:*"}])
        with TestClient(cli.app) as c:
            item = next(i for i in listing(c, "?size=500")["items"] if i["pattern"] == "m:*")
        assert item["source"] == "demo-sub-source" and "system" not in item

    def test_a_plugin_view_of_the_bus_stamps_the_source_of_plain_handlers_too(self):
        from qodalis_cli_server_abstractions import cli_event_bus_with_source

        cli = server()
        view = cli_event_bus_with_source(cli.event_bus, "qodalis-cli-server-plugin-weather")
        view.subscribe("v:*", lambda e: None, CliEventSubscribeOptions(title="Plain", system=True, source="forged"))
        view.subscribe("w:*", lambda e: None)
        with TestClient(cli.app) as c:
            find = {i["pattern"]: i for i in listing(c, "?size=500")["items"]}
        assert find["v:*"]["source"] == "qodalis-cli-server-plugin-weather" and find["v:*"]["system"] is True and find["w:*"]["source"] == "qodalis-cli-server-plugin-weather"


class TestFlowsAndJobs:
    DEFINITION = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "user:*"}}, {"id": "done", "type": "control.end", "config": {}}],
                  "edges": [{"id": "e", "from": "trigger", "to": "done", "port": "out"}]}
    MANUAL = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "done", "type": "control.end", "config": {}}],
              "edges": [{"id": "e", "from": "trigger", "to": "done", "port": "out"}]}
    WAITER = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "w", "type": "control.waitForEvent", "config": {"event": "acme:ping", "timeout": "1h"}},
                                       {"id": "done", "type": "control.end", "config": {}}],
              "edges": [{"id": "e1", "from": "trigger", "to": "w", "port": "out"}, {"id": "e2", "from": "w", "to": "done", "port": "out"}]}

    @staticmethod
    def create(rig, name: str, definition: dict, enable: bool = True) -> dict:
        from qodalis_cli_flows import SYSTEM_CALLER

        async def go() -> dict:
            flow = await rig.h.flows.service.create(SYSTEM_CALLER, {"name": name, "definition": definition})
            await rig.h.flows.service.publish(SYSTEM_CALLER, flow["id"], {})
            if enable:
                await rig.h.flows.service.set_enabled(SYSTEM_CALLER, flow["id"], True)
            return flow

        return rig.client.portal.call(go)

    def test_a_flow_with_an_event_trigger_a_waiting_run_and_a_job_with_on_event_appear_with_their_fields_and_the_groups_they_hold_are_replaced(self):
        from qodalis_cli_flows import SYSTEM_CALLER

        with jobs_rig(flows=True) as rig:
            welcome = self.create(rig, "welcome", self.DEFINITION)
            self.create(rig, "off", {**self.DEFINITION}, enable=False)
            self.create(rig, "manual", self.MANUAL)
            waiter = self.create(rig, "waiter", self.WAITER)
            rig.client.portal.call(lambda: rig.h.flows.service.start_run("waiter", {}, SYSTEM_CALLER))
            store = rig.h.flows._impl.store
            for _ in range(200):
                if rig.client.portal.call(lambda: store.event_wait_counts(10)):
                    break
                time.sleep(0.02)
            rig.client.portal.call(lambda: rig.h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {
                "name": "nightly", "title": "Nightly", "permissions": ["commands:execute"], "onEvent": "order:*", "run": {"type": "command", "commands": ["echo hi"]}}}))
            res = listing(rig.client, "?size=500")
            by_kind = lambda k: [i for i in res["items"] if i["kind"] == k]  # noqa: E731
            flow_items = by_kind("flow")
            assert [{k: v for k, v in i.items() if k != "source"} for i in flow_items] == [
                {"kind": "flow", "pattern": "user:*", "id": welcome["id"], "title": "welcome", "link": f"/flows/{welcome['id']}", "key": f"flow~{welcome['id']}"}]
            waits = by_kind("flow-wait")
            assert [{k: v for k, v in i.items() if k != "source"} for i in waits] == [
                {"kind": "flow-wait", "pattern": "acme:ping", "id": waiter["id"], "title": "waiter", "link": f"/flows/{waiter['id']}", "count": 1, "key": f"flow-wait~{waiter['id']}~acme%3Aping"}]
            assert [{k: v for k, v in i.items() if k != "source"} for i in by_kind("job")] == [
                {"kind": "job", "pattern": "order:*", "id": "def:nightly", "title": "Nightly", "link": "/jobs/def%3Anightly", "key": "job~def%3Anightly"}]
            # the catch-all groups of flows and jobs are not handler entries any more
            assert [i for i in res["items"] if i.get("group") in ("flows.triggers", "flows.waits", "jobs.events")] == []
            # flows' own bookkeeping is a titled system handler of the flows plugin
            bookkeeping = next(i for i in by_kind("handler") if i["pattern"] == "server:plugins-changed")
            assert bookkeeping["system"] is True and bookkeeping["title"] and bookkeeping["source"] == flow_items[0]["source"] == waits[0]["source"]
            assert "incomplete" not in res

    def test_a_caller_without_flows_read_or_jobs_read_sees_the_entries_without_id_title_and_link_and_cannot_search_for_them(self):
        users = {"admin": ["events:read", "events:admin"], "both": ["events:read", "events:admin", "flows:read", "jobs:read"]}
        with jobs_rig(users=users, flows=True) as rig:
            flow = self.create(rig, "secret-flow", self.DEFINITION)
            rig.client.portal.call(lambda: rig.h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {
                "name": "nightly", "title": "Nightly", "permissions": ["commands:execute"], "onEvent": "order:*", "run": {"type": "command", "commands": ["echo hi"]}}}))

            def as_(who: str, query: str) -> list[dict]:
                res = rig.client.get(f"{E}/subscribers{query}", headers=rig.headers(who))
                assert res.status_code == 200
                return res.json()["items"]

            hidden = as_("admin", "?kind=flow")
            assert [{k: v for k, v in i.items() if k != "source"} for i in hidden] == [{"kind": "flow", "pattern": "user:*"}]
            assert flow["id"] not in json.dumps(as_("admin", "?size=500"))
            assert [{k: v for k, v in i.items() if k != "source"} for i in as_("admin", "?kind=job")] == [{"kind": "job", "pattern": "order:*"}]
            seen = as_("both", "?kind=flow")[0]
            assert (seen["id"], seen["title"], seen["link"]) == (flow["id"], "secret-flow", f"/flows/{flow['id']}")
            assert as_("both", "?kind=job")[0]["id"] == "def:nightly"
            assert rig.client.get(f"{E}/subscribers?q=secret-flow", headers=rig.headers("admin")).json()["total"] == 0
            assert rig.client.get(f"{E}/subscribers?q=nightly", headers=rig.headers("admin")).json()["total"] == 0

    def test_a_disabled_job_is_not_listed(self):
        with jobs_rig(flows=True) as rig:
            rig.client.portal.call(lambda: rig.h.definitions.create(SYSTEM_JOBS_CALLER, {"definition": {
                "name": "asleep", "enabled": False, "permissions": ["commands:execute"], "onEvent": "order:paid", "run": {"type": "command", "commands": ["echo hi"]}}}))
            assert listing(rig.client, "?kind=job")["total"] == 0


class TestTheCommand:
    def test_prints_the_table_and_honours_type_and_kind_and_json(self):
        cli = server()
        registrar(cli, "p").register(None, lambda: [
            {"kind": "job", "pattern": "order:*", "id": "def:n", "title": "Nightly"},
            {"kind": "handler", "pattern": "user:*"},
        ])
        with TestClient(cli.app) as c:
            everything = run_command(c, cli, "events subscribers")
            assert everything.exit_code == 0
            assert all(text in everything.plain for text in ("Nightly", "order:*", "user:*", "Kind", "Pattern", "Title", "Source", "Count"))
            jobs = run_command(c, cli, "events subscribers --kind job")
            assert "Nightly" in jobs.plain and "user:*" not in jobs.plain
            typed = run_command(c, cli, "events subscribers --type user:created")
            assert "user:*" in typed.plain and "Nightly" not in typed.plain
            as_json = json.loads(run_command(c, cli, "events subscribers --kind job --json").plain)
            assert as_json["total"] == 1 and as_json["items"][0]["key"] == "job~def%3An"
            assert "No subscribers." in run_command(c, cli, "events subscribers --kind flow").plain

    def test_says_when_the_answer_is_incomplete(self):
        cli = server()

        def boom() -> list:
            raise RuntimeError("no")

        registrar(cli, "p").register(None, boom)
        with TestClient(cli.app) as c:
            assert "Incomplete" in run_command(c, cli, "events subscribers").plain

    def test_needs_events_admin(self):
        cli = create_cli_server()
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"reader": ["commands:execute", "events:read"], "admin": ["commands:execute", "events:read", "events:admin"]})
            denied = run_command(c, cli, "events subscribers", tokens["reader"])
            assert denied.exit_code != 0 and "events:admin" in denied.plain + json.dumps(denied.body)
            assert run_command(c, cli, "events subscribers", tokens["admin"]).exit_code == 0


class TestTheServersOwnSubscriptions:
    def test_the_sign_in_cache_and_the_cache_listeners_are_listed_with_their_titles_and_a_tail_is_not_listed(self):
        cli = create_cli_server()
        protect(cli)
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"admin": ["events:read", "events:admin"]})
            items = c.get(f"{E}/subscribers?kind=handler&size=500", headers=bearer(tokens["admin"])).json()["items"]
        cache = [i for i in items if i["source"] == "cache" and i.get("system")]
        assert {(i["pattern"], i["title"]) for i in cache} >= {(p, "Forgets cached sign-ins") for p in ("user:*", "group:*", "session:*", "token:*")}
        assert not any(i["pattern"] == "*" and i["source"] == "core" for i in items)

    def test_events_tail_is_not_listed_while_it_runs(self):
        async def run() -> None:
            from qodalis_cli_server_abstractions import CliProcessCommand

            cli = server()
            tail = next(p for p in cli.registry.find_processor("events").processors if p.command == "tail")
            stop = asyncio.Event()
            command = CliProcessCommand(command="events tail", chain_commands=["events", "tail"], raw_command="events tail demo:*", value="demo:*", args={})
            done = asyncio.ensure_future(tail.handle_stream_async(command, lambda o: None, stop))
            await asyncio.sleep(0.05)
            assert not any(s["pattern"] == "demo:*" for s in cli.event_bus.subscriptions())
            stop.set()
            await done

        asyncio.run(run())
