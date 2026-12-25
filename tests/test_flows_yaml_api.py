"""The YAML routes of the flows API: schema, check, export, import (all or none, overwrite, code flows, enabled, escalation, size) (ported from
the Node reference ``flows-yaml-api.test.ts``)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_flows import SYSTEM_CALLER
from qodalis_cli_server_abstractions import FlowStepType

from .flows_api_helpers import F, rig

HELLO = """name: hello
title: Say hello
trigger:
  type: manual
steps:
  - id: greeting
    type: set
    values:
      text: "Hello, {{ coalesce(trigger.input.name, 'world') }}!"
  - id: done
    type: end
    output:
      greeting: "{{ vars.text }}"
"""


def second(name: str, extra: str = "") -> str:
    return f"name: {name}\ntrigger:\n  type: manual\n{extra}steps:\n  - id: done\n    type: end\n"


def call(r: Any, fn: Any, *args: Any) -> Any:
    return r.client.portal.call(lambda: fn(*args))


def names(r: Any) -> list[str]:
    return sorted(f["name"] for f in call(r, r.flows.service.list, SYSTEM_CALLER, {"size": 100})["items"])


def test_check_reads_and_never_writes_flows_on_success_errors_with_line_and_column_otherwise() -> None:
    with rig() as r:
        ok = r.api("post", "/yaml/check", body={"yaml": HELLO}).json()
        assert ok["errors"] == []
        assert (ok["flows"][0]["name"], ok["flows"][0]["title"], ok["flows"][0]["line"]) == ("hello", "Say hello", 1)
        assert [n["id"] for n in ok["flows"][0]["definition"]["nodes"]] == ["trigger", "greeting", "done"]
        bad = r.api("post", "/yaml/check", body={"yaml": "name: x\ntrigger:\n  type: manual\n  foo: 1\nsteps:\n  - id: a\n    type: end\n"}).json()
        assert bad["flows"] == []
        assert [(e["line"], e["column"], e["code"]) for e in bad["errors"]] == [(4, 3, "unknown_key")]
        defaults = r.api("post", "/yaml/check", body={"yaml": "trigger:\n  type: manual\nsteps:\n  - id: a\n    type: end\n", "defaults": {"name": "kept", "title": "Kept title"}}).json()
        assert (defaults["flows"][0]["name"], defaults["flows"][0]["title"]) == ("kept", "Kept title")
        assert r.api("post", "/yaml/check", body={}).status_code == 400
        assert names(r) == []


def test_post_yaml_writes_a_definition_or_stored_flows_as_yaml() -> None:
    with rig() as r:
        r.api("post", "/import", body={"yaml": HELLO})
        stored = r.api("post", "/yaml", body={"ids": ["hello"]}).json()["yaml"]
        assert "name: hello\ntitle: Say hello\nenabled: false\ntrigger:" in stored
        view = call(r, r.flows.service.get, SYSTEM_CALLER, "hello")
        given = r.api("post", "/yaml", body={"name": "copy", "title": "Copy", "definition": view["definition"]}).json()["yaml"]
        assert given == stored.replace("name: hello\ntitle: Say hello\nenabled: false\n", "name: copy\ntitle: Copy\n")
        assert r.api("post", "/yaml", body={"ids": ["nope"]}).status_code == 404
        assert r.api("post", "/yaml", body={}).status_code == 400
        # what /yaml writes, /import reads back as the same flow
        assert r.api("post", "/import", body={"yaml": given}).status_code == 200
        assert call(r, r.flows.service.get, SYSTEM_CALLER, "copy")["definition"] == view["definition"]


def test_import_drafts_disabled_unpublished_the_audit_entry_and_the_events() -> None:
    audits: list[dict] = []

    async def audit(entry: dict) -> None:
        audits.append(entry)

    with rig(configure=lambda b: b.set_audit(audit)) as r:
        seen: list[str] = []
        r.client.portal.call(lambda: r.cli.event_bus.subscribe("flow:*", lambda e: seen.append(e.type)))
        res = r.api("post", "/import", body={"yaml": f"{HELLO}---\n{second('other')}"})
        assert res.status_code == 200
        assert [(f["name"], f["created"]) for f in res.json()["flows"]] == [("hello", True), ("other", True)]
        flow = call(r, r.flows.service.get, SYSTEM_CALLER, "hello")
        assert (flow["enabled"], flow["publishedVersion"], flow["draftRevision"], flow["title"]) == (False, None, 1, "Say hello")
        assert [a["target"] for a in audits if a["event"] == "flows.import"] == ["flow:hello", "flow:other"]
        assert seen.count("flow:created") == 2


def test_import_is_all_or_none_a_problem_in_the_second_flow_a_taken_name_a_duplicate_in_the_text() -> None:
    with rig() as r:
        broken = r.api("post", "/import", body={"yaml": f"{HELLO}---\nname: bad\ntrigger:\n  type: manual\nsteps:\n  - id: a\n    type: end\n    foo: 1\n"})
        assert broken.status_code == 400 and broken.json()["error"] == "invalid_yaml"
        assert [(e["line"], e["column"], e["code"]) for e in broken.json()["errors"]] == [(21, 5, "unknown_key")]
        assert names(r) == []
        r.api("post", "/import", body={"yaml": second("taken")})
        clash = r.api("post", "/import", body={"yaml": f"{second('fresh')}---\n{second('taken')}"})
        assert clash.status_code == 409 and clash.json()["error"] == "name_taken" and "taken" in clash.json()["message"]
        assert names(r) == ["taken"]
        assert r.api("post", "/import", body={"yaml": f"{second('twice')}---\n{second('twice')}"}).status_code == 409
        assert r.api("post", "/import", body={"yaml": "# nothing\n"}).status_code == 400
        assert names(r) == ["taken"]


def test_overwrite_replaces_the_draft_of_a_flow_of_the_console_with_a_new_revision_a_code_flow_is_never_overwritten() -> None:
    with rig() as r:
        r.api("post", "/import", body={"yaml": second("mine")})
        before = call(r, r.flows.service.get, SYSTEM_CALLER, "mine")
        changed = "name: mine\ntitle: Changed\ntrigger:\n  type: event\n  event: app:thing\nsteps:\n  - id: a\n    type: set\n    values: {n: 1}\n  - id: done\n    type: end\n"
        assert r.api("post", "/import", body={"yaml": changed}).status_code == 409
        res = r.api("post", "/import", body={"yaml": changed, "overwrite": True})
        assert res.status_code == 200
        assert [(f["id"], f["name"], f["created"]) for f in res.json()["flows"]] == [(before["id"], "mine", False)]
        after = call(r, r.flows.service.get, SYSTEM_CALLER, "mine")
        assert (after["id"], after["title"], after["draftRevision"]) == (before["id"], "Changed", before["draftRevision"] + 1)
        assert [n["id"] for n in after["definition"]["nodes"]] == ["trigger", "a", "done"]
        # a flow of a file or of code
        record = call(r, r.flows.store.get_flow, "mine")
        call(r, r.flows.store.delete_flow, record["id"])
        call(r, r.flows.store.insert_flow, {**record, "origin": "code", "originSource": "files"})
        refused = r.api("post", "/import", body={"yaml": f"{second('fresh')}---\n{changed}", "overwrite": True})
        assert refused.status_code == 409 and refused.json()["error"] == "code_flow"
        assert names(r) == ["mine"]
        assert call(r, r.flows.service.get, SYSTEM_CALLER, "mine")["title"] == "Changed"


def test_enabled_true_publishes_and_enables_the_flow_the_publisher_must_hold_its_permissions() -> None:
    users = {"publisher": ["commands:execute", "flows:read", "flows:edit", "flows:publish"], "editor": ["commands:execute", "flows:read", "flows:edit"],
             "full": ["commands:execute", "flows:read", "flows:edit", "flows:publish", "events:publish"]}
    live = "name: live\ntitle: Live\nenabled: true\npermissions: [events:publish]\ntrigger:\n  type: manual\nsteps:\n  - id: tell\n    type: publish_event\n    event: app:thing\n"
    with rig(users) as r:
        escalation = r.api("post", "/import", "publisher", {"yaml": f"{second('first')}---\n{live}"})
        assert escalation.status_code == 403 and escalation.json()["error"] == "permission_escalation" and "events:publish" in escalation.json()["message"]
        assert names(r) == []
        assert r.api("post", "/import", "editor", {"yaml": live}).status_code == 403
        assert names(r) == []
        assert r.api("post", "/import", "full", {"yaml": live}).status_code == 200
        flow = call(r, r.flows.service.get, SYSTEM_CALLER, "live")
        assert (flow["enabled"], flow["publishedVersion"], flow["hasDraftChanges"]) == (True, 1, False)
        # without enabled: true the flow stays a draft even for a publisher
        r.api("post", "/import", "full", {"yaml": second("quiet")})
        quiet = call(r, r.flows.service.get, SYSTEM_CALLER, "quiet")
        assert (quiet["enabled"], quiet["publishedVersion"]) == (False, None)


def test_permissions_schema_check_and_export_need_flows_read_import_flows_edit() -> None:
    with rig({"reader": ["flows:read"], "editor": ["flows:read", "flows:edit"], "nobody": []}) as r:
        definition = {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}], "edges": []}
        routes = [("get", "/schema", None, "reader", "nobody"), ("post", "/yaml/check", {"yaml": HELLO}, "reader", "nobody"),
                  ("post", "/yaml", {"definition": definition}, "reader", "nobody"), ("post", "/import", {"yaml": HELLO}, "editor", "reader")]
        for method, path, body, ok, denied in routes:
            assert (path, r.api(method, path, denied, body).status_code) == (path, 403)
            assert (path, r.api(method, path, ok, body).status_code) == (path, 200)


def test_a_body_over_256_kb_is_413_too_large_on_the_yaml_routes_get_schema_has_an_etag_that_changes_with_the_steps() -> None:
    with rig() as r:
        big = r.api("post", "/yaml/check", body={"yaml": f"name: big\n# {'x' * (300 * 1024)}\n"})
        assert big.status_code == 413 and big.json()["error"] == "too_large"
        first = r.api("get", "/schema")
        assert first.status_code == 200 and first.json()["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        etag = first.headers["etag"]
        assert r.client.get(f"{F}/schema", headers={"If-None-Match": etag}).status_code == 304
        r.flows.registry.register(FlowStepType(type="demo.shout", title="Shout", group="demo", ports=["out"], config_schema={"type": "object", "properties": {"text": {"type": "string"}}}), "demo")
        changed = r.client.get(f"{F}/schema", headers={"If-None-Match": etag})
        assert changed.status_code == 200 and changed.headers["etag"] != etag and "demo.shout" in changed.text
