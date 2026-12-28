"""The live data explorer registry and the manager of stored sources (design 3.1 to 3.3): created, changed and deleted at run time, error states, policy, usage.

Ported from cli-server-node ``src/__tests__/data-explorer-sources.test.ts``."""

from __future__ import annotations

import asyncio
import os
import stat

import pytest
import pytest_asyncio

from qodalis_cli_server_abstractions import InMemoryConfigStore
from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceError, DataExplorerSourceRecord

from .data_explorer_sources_helpers import DE, PASSWORD, Calls, FakeProvider, boot, cleanup, fake_type, new_folder, rig, stop_server


@pytest_asyncio.fixture
async def made():
    rigs: list = []
    yield rigs
    for r in rigs:
        await r.stop()
    cleanup(*rigs)


async def start(made, **kwargs):
    r = await rig(**kwargs)
    made.append(r)
    return r


async def rejected(awaitable, code, **fields):
    with pytest.raises(DataExplorerSourceError) as caught:
        await awaitable
    assert caught.value.code == code
    for key in fields:
        assert key in (caught.value.fields or {}), (key, caught.value.fields)
    return caught.value


async def test_start_opens_every_stored_source_and_lists_code_sources_with_origin_code(made):
    r = await start(made, code_source=True)
    await r.db("c1")
    await r.manager.create({"name": "old", "connection": "c1"})
    listed = {(s.name, s.origin, s.state) for s in r.manager.list()["items"]}
    assert {("old", "stored", "ready"), ("codesrc", "code", "ready")} <= listed
    sources = (await r.client.get(f"{DE}/sources")).json()
    assert next(s for s in sources if s["name"] == "codesrc")["origin"] == "code"
    old = next(s for s in sources if s["name"] == "old")
    assert (old["origin"], old["type"]) == ("stored", "fake")


async def test_two_stored_sources_on_one_connection_are_both_served(made):
    r = await start(made)
    await r.db("shared")
    await r.manager.create({"name": "a", "connection": "shared"})
    await r.manager.create({"name": "b", "connection": "shared", "readOnly": False})
    assert (await r.run("a")).json()["success"] is True
    assert (await r.run("b")).json()["success"] is True
    assert len([c for c in r.calls.created if c.endswith("shared.db")]) == 2


async def test_create_is_queryable_at_once_without_a_restart(made):
    r = await start(made)
    await r.db("c1")
    first = (await r.run("late")).json()
    assert (first["success"], first["errorCode"]) == (False, "unknown_source")
    created = await r.manager.create({"name": "late", "connection": "c1"})
    assert (created.name, created.type, created.origin, created.state, created.version) == ("late", "fake", "stored", "ready", 1)
    assert (created.read_only, created.timeout_ms, created.max_rows) == (True, 30000, 1000)
    body = (await r.run("late")).json()
    assert body["success"] is True and body["rows"] == [[1]]


async def test_update_replaces_the_provider_disposes_the_old_one_and_drops_the_schema_cache_of_that_name(made):
    r = await start(made)
    await r.db("c1")
    await r.db("c2")
    await r.manager.create({"name": "s", "connection": "c1"})
    registry = r.manager.registry
    dropped: list[str] = []

    class Cache:
        async def delete_by_prefix(self, prefix: str) -> None:
            dropped.append(prefix)

    registry.schema_cache = Cache()
    updated = await r.manager.update("s", {"connection": "c2", "maxRows": 50}, 1)
    assert (updated.connection, updated.max_rows, updated.version, updated.state) == ("c2", 50, 2, "ready")
    await asyncio.sleep(0.02)
    assert r.calls.disposed == ["s"]
    assert r.calls.created[-1].startswith("s@") and r.calls.created[-1].endswith("c2.db")
    assert any(p.startswith("schema:s:") for p in dropped)
    assert registry.get("s").options.max_rows == 50
    await rejected(r.manager.update("s", {"maxRows": 5}, 1), "version_conflict")


async def test_delete_removes_it_from_get_sources_and_cancels_its_running_query(made):
    r = await start(made)
    await r.db("c1")
    await r.manager.create({"name": "gone", "connection": "c1"})
    pending = asyncio.ensure_future(r.run("gone", "select 'hang'"))
    for _ in range(100):
        if r.calls.started:
            break
        await asyncio.sleep(0.01)
    assert r.calls.started == 1
    assert await r.manager.delete("gone") is True
    res = (await pending).json()
    assert res["success"] is False
    assert "cancel" in str(res["error"]).lower()
    assert not any(s["name"] == "gone" for s in (await r.client.get(f"{DE}/sources")).json())
    await asyncio.sleep(0.02)
    assert "gone" in r.calls.disposed
    assert await r.manager.delete("gone") is False


async def test_a_connection_that_changed_reopens_its_sources_one_that_is_deleted_leaves_them_in_error_and_the_list_intact(made):
    r = await start(made)
    await r.db("c1")
    await r.manager.create({"name": "s", "connection": "c1"})
    before = len(r.calls.created)
    record = r.connections.get("c1")
    await r.connections.update("c1", {"file": os.path.join(r.dir, "other.db")}, record.version)
    assert len(r.calls.created) == before + 1
    await asyncio.sleep(0.02)
    assert r.calls.disposed == ["s"]
    await r.connections.delete("c1", force=True)
    state = r.manager.get("s")
    assert state.state == "error"
    assert "c1" in state.message
    assert (await r.run("s")).json()["errorCode"] == "unknown_source"
    assert r.manager.list()["total"] == 1
    await r.db("c1")
    await asyncio.sleep(0.02)
    assert r.manager.get("s").state == "ready"


async def test_a_source_whose_provider_fails_to_open_is_listed_with_state_error_and_no_secret_in_the_message(made):
    def broken(calls):
        def create(connection, source):
            raise RuntimeError(f"cannot open postgres://app:{PASSWORD}@db.example.com/app")

        return [fake_type(calls, create=create)]

    r = await start(made, types=broken)
    await r.db("c1")
    created = await r.manager.create({"name": "broken", "connection": "c1"})
    assert created.state == "error"
    assert PASSWORD not in created.message
    assert "postgres://" not in created.message
    assert (await r.run("broken")).json()["errorCode"] == "unknown_source"
    # a record stored for a type that is not installed is kept and listed
    await r.manager.create_stored({"name": "orphan", "connection": "c1", "settings": {}})
    assert r.manager.get("orphan") is not None


async def test_type_is_inferred_when_exactly_one_type_fits_and_required_when_two_fit(made):
    r = await start(made, types=lambda c: [fake_type(c), fake_type(c, type="other", title="Other")])
    await r.db("c1")
    await rejected(r.manager.create({"name": "amb", "connection": "c1"}), "invalid", type=True)
    assert (await r.manager.create({"name": "amb", "connection": "c1", "type": "other"})).type == "other"
    one = await start(made)
    await one.db("c1")
    assert (await one.manager.create({"name": "x", "connection": "c1"})).type == "fake"
    await rejected(one.manager.create({"name": "y", "connection": "c1", "type": "nope"}), "invalid")


async def test_validates_unknown_or_missing_connection_name_pattern_a_taken_name_also_by_a_code_source_limits(made):
    r = await start(made, code_source=True)
    await r.db("c1")
    await rejected(r.manager.create({"name": "a", "connection": "ghost"}), "invalid", connection=True)
    await rejected(r.manager.create({"name": "a", "connection": ""}), "invalid", connection=True)
    await rejected(r.manager.create({"name": "a", "connection": "default"}), "invalid")
    await rejected(r.manager.create({"name": "-bad name", "connection": "c1"}), "invalid", name=True)
    await rejected(r.manager.create({"name": "a", "connection": "c1", "maxRows": 0}), "invalid", maxRows=True)
    await rejected(r.manager.create({"name": "a", "connection": "c1", "masking": "bogus"}), "invalid", masking=True)
    await rejected(r.manager.create({"name": "codesrc", "connection": "c1"}), "exists")
    await r.manager.create({"name": "a", "connection": "c1"})
    await rejected(r.manager.create({"name": "a", "connection": "c1"}), "exists")
    await rejected(r.manager.update("codesrc", {"description": "x"}, 1), "read_only_origin")
    await rejected(r.manager.delete("codesrc"), "read_only_origin")
    await rejected(r.manager.update("ghost", {"description": "x"}, 1), "not_found")


async def test_the_policy_force_read_only_max_rows_cap_applies_to_stored_sources(made):
    r = await start(made)
    await r.db("c1")
    r.cli.builder.plugin_services.set("data-explorer.policy", {"force_read_only": True, "max_rows": 100})
    created = await r.manager.create({"name": "p", "connection": "c1", "readOnly": False, "maxRows": 5000})
    assert (created.read_only, created.max_rows) == (False, 5000)
    entry = r.manager.registry.get("p")
    assert entry.options.read_only is True
    assert entry.options.max_rows == 100


async def test_usage_the_connection_lists_its_sources_in_used_by_and_a_delete_without_force_names_them(made):
    from qodalis_cli_server_abstractions.connections import CliConnectionError

    r = await start(made)
    await r.db("c1")
    await r.manager.create({"name": "u1", "connection": "c1"})
    assert any(u.kind == "source" and u.source == "u1" for u in r.connections.used_by("c1"))
    with pytest.raises(CliConnectionError) as caught:
        await r.connections.delete("c1")
    assert caught.value.code == "in_use"


async def test_test_opens_a_provider_and_runs_its_check_a_failing_one_answers_ok_false_without_a_secret(made):
    async def fine(provider):
        return None

    good = await start(made, types=lambda c: [fake_type(c, check=fine)])
    await good.db("c1")
    result = await good.manager.test({"connection": "c1"})
    assert result.ok is True and isinstance(result.latency_ms, (int, float))

    async def failing(provider):
        from urllib.parse import quote

        raise RuntimeError(f"login failed for app with {PASSWORD} at postgres://app:{quote(PASSWORD, safe='')}@db.example.com:5432/app")

    bad = await start(made, types=lambda c: [fake_type(c, connection_types=["postgres"], check=failing)])
    from qodalis_cli_server_abstractions.connections import CliConnectionInput

    await bad.connections.create(CliConnectionInput(name="pg", type="postgres", settings={"host": "db.example.com", "database": "app", "username": "app", "password": PASSWORD}))
    outcome = await bad.manager.test({"connection": "pg"})
    assert outcome.ok is False
    text = str(outcome.to_json())
    from urllib.parse import quote

    assert PASSWORD not in text and quote(PASSWORD, safe="") not in text
    assert "login failed" in outcome.message
    assert (await bad.manager.test({"connection": "ghost"})).ok is False


async def test_records_hold_no_credential_only_the_connection_name(made):
    r = await start(made)
    await r.db("c1")
    await r.manager.create({"name": "k", "connection": "c1"})
    file = os.path.join(r.dir, "data-explorer", "sources.json")
    with open(file, encoding="utf-8") as f:
        text = f.read()
    assert '"connection": "c1"' in text
    import re

    assert not re.search(r"password|connectionString|secret", text, re.I)
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600


# --- across starts, plugins and stores -----------------------------------------------------------------------------------------------------------


async def test_a_second_start_over_the_same_folder_opens_the_stored_sources_again(made):
    first = await start(made)
    await first.db("c1")
    await first.manager.create({"name": "keep", "connection": "c1", "maxRows": 77})
    folder = first.dir
    stop_server(first.cli)
    calls = Calls()
    again = await boot(folder, calls, lambda b: b.add_data_explorer_source_type(fake_type(calls)))
    made.append(again)
    await asyncio.sleep(0.03)
    state = again.manager.get("keep")
    assert (state.state, state.max_rows, state.version) == ("ready", 77, 1)
    assert len(calls.created) == 1
    assert (await again.run("keep")).json()["success"] is True


async def test_stored_sources_are_listed_in_error_when_no_source_type_is_registered_and_the_routes_are_mounted_for_them(made):
    first = await start(made)
    await first.db("c1")
    await first.manager.create({"name": "orphan", "connection": "c1"})
    folder = first.dir
    stop_server(first.cli)
    bare = await boot(folder)
    made.append(bare)
    await asyncio.sleep(0.03)
    listed = await bare.client.get(f"{DE}/admin/sources")
    assert listed.status_code == 200
    item = listed.json()["items"][0]
    assert (item["name"], item["state"]) == ("orphan", "error")
    assert "fake" in item["message"]


async def test_a_source_a_plugin_adds_from_its_own_settings_is_listed_with_origin_plugin_and_cannot_be_changed(made):
    from qodalis_cli_server_abstractions import CliPluginEntryInfo, DataExplorerProviderOptions

    calls = Calls()

    async def create_plugin(context):
        context.builder.add_data_explorer_provider(FakeProvider(calls, "legacy"), DataExplorerProviderOptions(name="legacy", description="Old"))
        return None

    create_plugin.plugin = CliPluginEntryInfo(id="old-provider", package="acme-old-provider")
    create_plugin.order = 70
    Entry = create_plugin

    def configure(b):
        b.add_data_explorer_source_type(fake_type(calls))
        b.add_plugin(Entry)

    r = await boot(new_folder("sources-"), calls, configure)
    made.append(r)
    got = await r.client.get(f"{DE}/admin/sources/legacy")
    body = got.json()
    assert (body["name"], body["origin"], body["state"]) == ("legacy", "plugin", "ready")
    put = await r.client.put(f"{DE}/admin/sources/legacy", json={"description": "x", "expectedVersion": 1})
    assert put.status_code == 409 and put.json()["code"] == "read_only_origin"
    listed = (await r.client.get(f"{DE}/sources")).json()
    assert next(s for s in listed if s["name"] == "legacy")["origin"] == "plugin"


async def test_the_settings_store_backed_store_keeps_records_under_item_name_and_refuses_a_stale_version():
    from datetime import datetime, timezone

    from qodalis_cli_data_explorer.sources.config_store import ConfigStoreDataExplorerSourceStore

    store = ConfigStoreDataExplorerSourceStore(InMemoryConfigStore())
    now = datetime.now(timezone.utc).isoformat()
    record = DataExplorerSourceRecord(name="a", type="fake", connection="c", read_only=True, timeout_ms=1, max_rows=1, origin="stored", version=1, created_at=now, updated_at=now)
    await store.put(record, 0)
    assert [r.name for r in await store.list()] == ["a"]
    record2 = DataExplorerSourceRecord(**{**record.__dict__, "version": 2})
    with pytest.raises(DataExplorerSourceError) as caught:
        await store.put(record2, 0)
    assert caught.value.code == "version_conflict"
    await store.put(record2, 1)
    assert (await store.get("a")).version == 2
    assert await store.delete("a") is True
    assert await store.delete("a") is False


async def test_the_json_file_keeps_nodes_shape_and_moves_a_corrupt_file_aside(tmp_path):
    import json

    from qodalis_cli_data_explorer.sources.json_store import JsonFileDataExplorerSourceStore

    file = tmp_path / "data-explorer" / "sources.json"
    store = JsonFileDataExplorerSourceStore(str(file))
    record = DataExplorerSourceRecord(
        name="a", type="fake", connection="c", description="Ünï", read_only=False, timeout_ms=5, max_rows=7, masking="results", mask_columns=["x"],
        origin="stored", version=1, created_at="2026-12-28T00:00:00.000Z", updated_at="2026-12-28T00:00:00.000Z",
    )
    await store.put(record, 0)
    text = file.read_text(encoding="utf-8")
    assert text.endswith("}\n")
    stored = json.loads(text)
    assert stored["format"] == 1
    assert list(stored["items"][0]) == [
        "name", "description", "type", "connection", "readOnly", "timeoutMs", "maxRows", "masking", "maskColumns", "origin", "version", "createdAt", "updatedAt",
    ]
    assert "Ünï" in text
    file.write_text("{not json", encoding="utf-8")
    fresh = JsonFileDataExplorerSourceStore(str(file))
    assert await fresh.list() == []
    assert any(".corrupt-" in name for name in os.listdir(file.parent))
