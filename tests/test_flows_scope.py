"""The scope of a flow (``{plugin, id}``): kept as the draft says, listed and filtered by ``GET /flows?scope=<plugin>:<id>``, followed when the draft changes,
and ``disable_scope`` for the plugin that owns the thing the flows belong to.  Port of the scope part of ``flows-store.test.ts`` and the service."""

from __future__ import annotations

import pytest

from .flows_helpers import admin, simple
from .test_flows_service import T, fails, made

SITE = {"plugin": "site", "id": "01JX9"}


async def test_the_scope_of_the_draft_is_kept_listed_filtered_and_follows_the_draft():
    t = await made(name="mine", definition=simple(scope=dict(SITE)))
    await made(t, name="other", definition=simple(scope={"plugin": "site", "id": "OTHER"}))
    await made(t, name="free")
    rows = {r["name"]: r for r in (await t.service.list(admin))["items"]}
    assert rows["mine"]["scope"] == SITE and rows["other"]["scope"] == {"plugin": "site", "id": "OTHER"} and rows["free"]["scope"] is None
    scoped = await t.service.list(admin, {"scope": "site:01JX9"})
    assert [r["name"] for r in scoped["items"]] == ["mine"] and scoped["total"] == 1
    assert [r["name"] for r in (await t.service.list(admin, {"scope": "site:01JX9", "enabled": "true"}))["items"]] == []
    # the row follows the draft: changed, then taken away
    view = await t.service.get(admin, "mine")
    await t.service.save_draft(admin, "mine", {"definition": simple(scope={"plugin": "site", "id": "MOVED"}), "expectedRevision": view["draftRevision"]})
    assert [r["name"] for r in (await t.service.list(admin, {"scope": "site:MOVED"}))["items"]] == ["mine"]
    view = await t.service.get(admin, "mine")
    await t.service.save_draft(admin, "mine", {"definition": simple(), "expectedRevision": view["draftRevision"]})
    assert (await t.service.get(admin, "mine"))["scope"] is None


@pytest.mark.parametrize("value", ["site", ":x", "Site:x", "site:a b", "site:" + "x" * 101, "bad plugin:x"])
async def test_a_scope_that_is_not_plugin_colon_id_is_400_invalid_field_on_scope(value):
    t = await made()
    await fails(t.service.list(admin, {"scope": value}), 400, "invalid_field", "scope")


async def test_a_scope_with_a_malformed_value_cannot_be_published():
    t = await made(name="bad", definition=simple(scope={"plugin": "Site", "id": "x"}))
    issues = (await t.service.get(admin, "bad"))["issues"]
    assert any(i["code"] == "invalid_field" and i.get("field") == "scope" and i["severity"] == "error" for i in issues)
    await fails(t.service.publish(admin, "bad"), 400, "invalid_definition")


async def test_disable_scope_disables_what_a_person_switches_and_leaves_the_rest():
    t = await made(name="a", definition=simple(scope=dict(SITE)))
    await made(t, name="b", definition=simple(scope=dict(SITE)))
    await made(t, name="c", definition=simple(scope={"plugin": "site", "id": "OTHER"}))
    for name in ("a", "b", "c"):
        await t.service.publish(admin, name)
        await t.service.set_enabled(admin, name, True)
    # a flow a definition source switches by its file is left alone
    flow = await t.store.get_flow("b")
    await t.store.set_flow_state(flow["id"], {"origin": "code", "originSource": "files", "enabledBySource": True}, "2026-12-30T10:00:00.000Z")
    assert await t.service.disable_scope(dict(SITE), "site") == 1
    state = {r["name"]: r["enabled"] for r in (await t.service.list(admin))["items"]}
    assert state == {"a": False, "b": True, "c": True}
    assert any(e["event"] == "flows.disable" and e.get("properties", {}).get("scope") == SITE for e in t.audits)
    assert await t.service.disable_scope(dict(SITE), "site") == 0
