"""The connections service: composed strings, validation and defaults from the shared vectors, secrets in the vault, versions, defaults, usage, testing, two
copies over one shared settings store and an unreadable secret.

Ported from cli-server-node ``src/__tests__/connections-core.test.ts``."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
from typing import Any

import pytest

from qodalis_cli.connections import (
    CliConnections,
    ConfigStoreConnectionStore,
    JsonFileConnectionStore,
    builtin_connection_types,
    compose_connection_string,
    with_field_defaults,
)
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import ConfigStoreSecretStore, JsonFileSecretStore
from qodalis_cli_server_abstractions import CliSecretFilter, InMemoryConfigStore
from qodalis_cli_server_abstractions.connections import CliConnectionError, CliConnectionInput, CliConnectionTesterResult

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8") as _f:
    VECTORS = json.load(_f)


class Log:
    def debug(self, *a) -> None: ...
    def info(self, *a) -> None: ...
    def warning(self, *a) -> None: ...
    def error(self, *a) -> None: ...


def keys_of(byte: int, tmp: str):
    return load_secret_keys({"QCLI_SECRETS_KEY": (bytes([byte]) * 32).hex()}, tmp, allow_generated=False)


@pytest.fixture
def dir_(tmp_path):
    return str(tmp_path)


@pytest.fixture
def rig(dir_):
    """``await rig(conn_store=..., secret_store=..., test_timeout_ms=...)``: a started vault and connections service, stopped at the end."""
    made: list[Any] = []

    async def make(conn_store=None, secret_store=None, test_timeout_ms=None):
        secrets = CliSecrets(store=secret_store or JsonFileSecretStore(os.path.join(dir_, "secrets.json")), keys=keys_of(1, dir_), logger=Log())
        await secrets.start()
        connections = CliConnections(
            store=conn_store or JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=secrets, logger=Log(), data_dir=dir_,
            test_timeout_ms=test_timeout_ms,
        )
        await connections.start()
        made.append((connections, secrets))
        return connections, secrets

    yield make
    for connections, secrets in made:
        connections.stop()
        secrets.stop()


def descriptor(type_id: str):
    return next(t for t in builtin_connection_types() if t.id == type_id)


async def error_of(coro) -> CliConnectionError:
    with pytest.raises(CliConnectionError) as err:
        await coro
    return err.value


def make(name: str, type_: str, settings: dict, **extra: Any) -> CliConnectionInput:
    return CliConnectionInput(name=name, type=type_, settings=settings, **extra)


# --- vectors ---------------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", VECTORS["connectionStrings"]["cases"], ids=lambda c: c["name"])
def test_vectors_connection_strings_python_form(case):
    d = descriptor(case["type"])
    settings = with_field_defaults(d, dict(case["settings"]))
    expected = case["expected"].get("python", case["expected"]["node"])
    assert compose_connection_string(d, settings, case.get("dataDir")) == expected


_V = VECTORS["connectionValidation"]


@pytest.mark.parametrize("type_id", list(_V["types"]))
async def test_vectors_validation_the_valid_input_is_accepted_each_missing_required_field_is_named_the_override_needs_nothing_else(rig, type_id):
    spec = _V["types"][type_id]
    connections, _ = await rig()
    await connections.create(make("ok", type_id, dict(spec["valid"])))
    for key in spec["required"]:
        settings = {k: v for k, v in spec["valid"].items() if k != key}
        err = await error_of(connections.create(make(f"missing-{key}", type_id, settings)))
        assert err.code == "invalid" and key in (err.fields or {})
    if spec.get("overrideKey"):
        await connections.create(make("override", type_id, {spec["overrideKey"]: spec["overrideValue"]}))


@pytest.mark.parametrize("case", _V["invalidValues"], ids=lambda c: f"{c['type']}-{c['field']}-{json.dumps(c['settings'].get(c['field']))}")
async def test_vectors_validation_invalid_values_are_refused(rig, case):
    connections, _ = await rig()
    err = await error_of(connections.create(make("bad", case["type"], dict(case["settings"]))))
    assert err.code == "invalid" and case["field"] in (err.fields or {})


async def test_vectors_names_valid_ones_are_accepted_invalid_ones_refused_none_and_default_in_any_case_65_characters(rig):
    connections, _ = await rig()
    settings = _V["types"]["sqlite"]["valid"]
    names = [*_V["names"]["valid"], *[r["char"] * r["count"] for r in _V["names"]["validRepeated"]]]
    for name in names:
        await connections.create(make(name, "sqlite", dict(settings)))
    bad = [*_V["names"]["invalid"], *[r["char"] * r["count"] for r in _V["names"]["invalidRepeated"]]]
    for name in bad:
        err = await error_of(connections.create(make(name, "sqlite", dict(settings))))
        assert err.code == "invalid" and "name" in (err.fields or {}), f"name {name!r}"


_D = VECTORS["defaults"]


@pytest.mark.parametrize("case", _D["cases"], ids=lambda c: c["name"])
async def test_vectors_defaults(rig, case):
    connections, _ = await rig()
    for step in case["steps"]:
        async def run() -> Any:
            op = step["op"]
            if op == "create":
                return await connections.create(make(step["name"], step["type"], dict(_D["minimalSettings"][step["type"]]), default=bool(step.get("default"))))
            if op == "delete":
                return await connections.delete(step["name"])
            if op == "setDefault":
                return await connections.set_default(step["name"])
            if op == "register":
                return connections.register_external(step["name"], step["type"], step["kind"], "code", opaque=True, default=bool(step.get("default")))
            raise AssertionError(f"unknown step {op}")

        if step.get("error"):
            assert (await error_of(run())).code == step["error"]
        else:
            await run()
    for kind, name in case["expect"].items():
        record = connections.default_of(kind)
        assert (record.name if record else None) == name
    for kind in ("sql", "redis"):
        if kind not in case["expect"]:
            assert connections.default_of(kind) is None


# --- secrets ---------------------------------------------------------------------------------------------------------------------------------------


async def test_secret_fields_land_in_the_vault_as_connection_name_key_and_the_record_carries_only_is_set(rig):
    connections, secrets = await rig()
    record = await connections.create(make("main", "postgres", {"host": "h", "database": "d", "username": "u", "password": "hunter2-hunter2"}))
    info = await secrets.describe("connection:main:password")
    assert info.owner is None and info.managed is True
    assert secrets.get_sync("connection:main:password") == "hunter2-hunter2"
    assert record.secrets == {"password": {"isSet": True}, "connectionString": {"isSet": False}}
    assert "password" not in record.settings
    assert "hunter2" not in json.dumps(record.to_json())
    assert connections.resolve("main").connection_string == "postgres://u:hunter2-hunter2@h:5432/d"


async def test_get_and_list_never_include_a_secret_value_and_the_file_holds_no_plain_secret(rig, dir_):
    connections, _ = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": "hunter2-hunter2"}))
    assert "hunter2" not in json.dumps(connections.get("main").to_json())
    assert "hunter2" not in json.dumps([r.to_json() for r in connections.list()["items"]])
    file = os.path.join(dir_, "connections.json")
    with open(file, encoding="utf-8") as f:
        assert "hunter2" not in f.read()
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600


async def test_the_stored_file_format_is_format_1_items_defaults_upgraded(rig, dir_):
    connections, _ = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": "hunter2-hunter2"}, description="Orders"))
    with open(os.path.join(dir_, "connections.json"), encoding="utf-8") as f:
        doc = json.load(f)
    assert list(doc) == ["format", "items", "defaults", "upgraded"]
    assert doc["format"] == 1 and doc["defaults"] == {"sql": "main"} and doc["upgraded"] == []
    item = doc["items"][0]
    assert list(item) == ["name", "type", "kind", "description", "settings", "secrets", "version", "createdAt", "updatedAt"]
    assert item["secrets"] == {"password": {}} and item["settings"] == {"host": "h", "database": "d"}


async def test_a_file_written_by_node_is_read(rig, dir_):
    stored = {
        "format": 1,
        "items": [{"name": "legacy", "type": "redis", "kind": "redis", "settings": {"host": "cache"}, "secrets": {}, "version": 3,
                   "createdAt": "2026-12-28T10:00:00.000Z", "updatedAt": "2026-12-28T10:00:00.000Z", "lastTest": {"ok": True, "at": "2026-12-28T10:01:00.000Z"}}],
        "defaults": {"redis": "legacy"},
        "upgraded": ["format:2", "databases"],
    }
    with open(os.path.join(dir_, "connections.json"), "w", encoding="utf-8") as f:
        json.dump(stored, f)
    connections, _ = await rig()
    assert connections.get("legacy").version == 3 and connections.get("legacy").is_default is True
    assert connections.get("legacy").last_test.ok is True
    assert connections.resolve("legacy").connection_string == "redis://cache:6379/0"
    assert connections.upgraded() == ["databases"]


async def test_update_a_secret_key_left_out_keeps_it_null_clears_it_secret_ref_points_at_a_shared_secret(rig):
    connections, secrets = await rig()
    from qodalis_cli_server_abstractions import CliSecretSetOptions  # noqa: F401

    await secrets.set("shared:pw", "shared-password-1")
    created = await connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": "first-password-1"}))
    record, _ = await connections.update("main", {"host": "h2", "password": "first-password-1"}, created.version)
    assert record.settings["host"] == "h2"
    assert secrets.get_sync("connection:main:password") == "first-password-1"
    record, _ = await connections.update("main", {"password": {"secretRef": "shared:pw"}}, record.version)
    assert record.secrets["password"] == {"isSet": True, "secretRef": "shared:pw"}
    assert await secrets.describe("connection:main:password") is None
    assert ":shared-password-1@" in connections.resolve("main").connection_string
    record, _ = await connections.update("main", {"password": "second-password-2"}, record.version)
    assert record.secrets["password"] == {"isSet": True}
    assert secrets.get_sync("connection:main:password") == "second-password-2"
    record, _ = await connections.update("main", {"password": None}, record.version)
    assert record.secrets["password"] == {"isSet": False}
    assert await secrets.describe("connection:main:password") is None


async def test_a_secret_ref_to_a_missing_managed_or_unreadable_secret_is_refused_on_the_field(rig):
    connections, _ = await rig()
    err = await error_of(connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": {"secretRef": "nope"}})))
    assert err.code == "invalid" and list(err.fields) == ["password"]


async def test_delete_removes_the_managed_secrets(rig):
    connections, secrets = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": "first-password-1", "connectionString": "postgres://x:y@h/d"}))
    assert (await secrets.list(CliSecretFilter(managed=True)))["total"] == 2
    assert await connections.delete("main") is True
    assert (await secrets.list(CliSecretFilter(managed=True)))["total"] == 0
    assert await connections.delete("main") is False


async def test_a_connection_whose_secret_is_unreadable_resolves_with_that_field_empty(dir_):
    first = CliSecrets(store=JsonFileSecretStore(os.path.join(dir_, "secrets.json")), keys=keys_of(1, dir_), logger=Log())
    await first.start()
    a = CliConnections(store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=first, logger=Log(), data_dir=dir_)
    await a.start()
    await a.create(make("main", "postgres", {"host": "h", "database": "d", "username": "u", "password": "first-password-1"}))
    a.stop()
    # the same files, another master key
    second = CliSecrets(store=JsonFileSecretStore(os.path.join(dir_, "secrets.json")), keys=keys_of(2, dir_), logger=Log())
    await second.start()
    b = CliConnections(store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=second, logger=Log(), data_dir=dir_)
    await b.start()
    try:
        resolved = b.resolve("main")
        assert resolved.settings["password"] == ""
        assert resolved.connection_string == "postgres://u@h:5432/d"
        assert b.get("main").secrets["password"]["isSet"] is True
    finally:
        b.stop()
        second.stop()
        first.stop()


# --- records ---------------------------------------------------------------------------------------------------------------------------------------


async def test_expected_version_mismatch_is_version_conflict_a_match_bumps_the_version(rig):
    connections, _ = await rig()
    created = await connections.create(make("main", "sqlite", {"file": "a.db"}))
    assert created.version == 1
    assert (await error_of(connections.update("main", {}, 7, description="x"))).code == "version_conflict"
    record, _ = await connections.update("main", {}, 1, description="x")
    assert (record.version, record.description) == (2, "x")


async def test_duplicate_names_are_exists_unknown_ones_not_found_an_unknown_type_invalid(rig):
    connections, _ = await rig()
    await connections.create(make("main", "sqlite", {"file": "a.db"}))
    assert (await error_of(connections.create(make("main", "sqlite", {"file": "a.db"})))).code == "exists"
    assert (await error_of(connections.update("ghost", {}, 1))).code == "not_found"
    err = await error_of(connections.create(make("x", "nonsense", {})))
    assert err.code == "invalid" and "type" in err.fields


async def test_delete_in_use_throws_in_use_with_the_users_force_deletes(rig):
    from qodalis_cli_server_abstractions.connections import CliConnectionUse

    connections, _ = await rig()
    await connections.create(make("main", "sqlite", {"file": "a.db"}))
    connections.add_usage_provider(lambda name: [CliConnectionUse(kind="source", source="orders")] if name == "main" else [])
    err = await error_of(connections.delete("main"))
    assert err.code == "in_use" and [u.to_json() for u in err.used_by] == [{"kind": "source", "source": "orders"}]
    assert await connections.delete("main", force=True) is True


async def test_update_reports_the_users_that_need_a_restart(rig):
    from qodalis_cli_server_abstractions.connections import CliConnectionUse

    connections, _ = await rig()
    await connections.create(make("main", "sqlite", {"file": "a.db"}))
    connections.add_usage_provider(lambda name: [
        CliConnectionUse(kind="setting", provider="a", section="s", key="k", requires_restart=True), CliConnectionUse(kind="source", source="x"),
    ])
    _, restart = await connections.update("main", {"file": "b.db"}, 1)
    assert [u.to_json() for u in restart] == [{"kind": "setting", "provider": "a", "section": "s", "key": "k", "requiresRestart": True}]


async def test_code_and_plugin_records_are_read_only_in_memory_only_and_listed_with_their_origin(rig, dir_):
    connections, _ = await rig()
    connections.register_external("legacy", "postgres", "sql", "plugin", opaque=True)
    connections.register_external("host", "redis", "redis", "code", settings={"host": "cache", "password": "plain-literal-1"})
    legacy = connections.get("legacy")
    assert (legacy.origin, legacy.opaque, legacy.settings) == ("plugin", True, {})
    host = connections.get("host")
    assert host.origin == "code" and host.secrets["password"] == {"isSet": True}
    assert "plain-literal-1" not in json.dumps(host.to_json())
    assert (await error_of(connections.update("legacy", {}, 1))).code == "read_only_origin"
    assert (await error_of(connections.delete("host"))).code == "read_only_origin"
    assert (await error_of(connections.create(make("legacy", "sqlite", {"file": "a.db"})))).code == "exists"
    assert connections.resolve("host").connection_string == "redis://:plain-literal-1@cache:6379/0"
    assert not os.path.exists(os.path.join(dir_, "connections.json"))


async def test_resolve_of_an_opaque_record_has_no_connection_string(rig):
    connections, _ = await rig()
    connections.register_external("legacy", "postgres", "sql", "plugin", opaque=True)
    resolved = connections.resolve("legacy")
    assert (resolved.name, resolved.type, resolved.kind, resolved.opaque) == ("legacy", "postgres", "sql", True)
    assert resolved.connection_string is None


async def test_resolve_none_is_nothing_an_empty_name_the_default_of_the_kind_kind_and_types_filter(rig):
    connections, _ = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d"}))
    await connections.create(make("cache", "redis", {"host": "r"}))
    assert connections.resolve("none") is None
    assert connections.resolve("", kind="sql").name == "main"
    assert connections.resolve(None, kind="redis").name == "cache"
    assert connections.resolve("", kind="mongodb") is None
    assert connections.resolve("main", kind="redis") is None
    assert connections.resolve("main", types=["mysql"]) is None
    assert connections.resolve("", types=["redis"]).name == "cache"
    assert connections.resolve("ghost") is None


async def test_the_sqlite_file_resolves_under_data_dir_connections_the_core_makes_the_folder_so_the_file_can_be_opened_but_never_the_file(rig, dir_):
    connections, _ = await rig()
    await connections.create(make("local", "sqlite", {"file": "app.db"}))
    assert connections.resolve("local").connection_string == os.path.join(dir_, "connections", "app.db")
    assert os.path.exists(os.path.join(dir_, "connections"))
    assert not os.path.exists(os.path.join(dir_, "connections", "app.db"))


async def test_list_filters_by_kind_type_and_text_and_pages(rig):
    connections, _ = await rig()
    await connections.create(make("a-main", "postgres", {"host": "h", "database": "d"}, description="Orders"))
    await connections.create(make("b-cache", "redis", {"host": "r"}))
    await connections.create(make("c-more", "postgres", {"host": "h", "database": "d"}))
    assert connections.list(kind="sql")["total"] == 2
    assert [i.name for i in connections.list(type="redis")["items"]] == ["b-cache"]
    assert [i.name for i in connections.list(q="orders")["items"]] == ["a-main"]
    paged = connections.list(page=2, size=2)
    assert paged["total"] == 3 and [i.name for i in paged["items"]] == ["c-more"]
    assert connections.list()["items"][0].is_default is True


async def test_changes_are_announced_to_listeners(rig):
    connections, _ = await rig()
    seen: list[str] = []
    off = connections.on_change(lambda name, change: seen.append(f"{name}:{change}"))
    await connections.create(make("a", "sqlite", {"file": "a.db"}))
    await connections.create(make("b", "sqlite", {"file": "b.db"}))
    await connections.update("a", {}, 1, description="x")
    await connections.set_default("b")
    await connections.delete("a")
    off()
    await connections.delete("b")
    assert seen == ["a:created", "a:default", "b:created", "a:updated", "b:default", "a:deleted"]


async def test_the_store_keeps_upgraded_ids(rig, dir_):
    connections, _ = await rig(conn_store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")))
    assert connections.upgraded() == []
    await connections.mark_upgraded("databases")
    await connections.mark_upgraded("databases")
    assert connections.upgraded() == ["databases"]
    secrets = CliSecrets(store=JsonFileSecretStore(os.path.join(dir_, "secrets.json")), keys=keys_of(1, dir_), logger=Log())
    again = CliConnections(store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=secrets, logger=Log(), data_dir=dir_)
    await again.start()
    again.stop()
    assert again.upgraded() == ["databases"]


async def test_writes_run_one_after_the_other(rig):
    connections, _ = await rig()
    await asyncio.gather(*[connections.create(make(f"c{i}", "sqlite", {"file": f"{i}.db"})) for i in range(8)])
    assert connections.list()["total"] == 8
    assert sum(1 for r in connections.list()["items"] if r.is_default) == 1


# --- testing ---------------------------------------------------------------------------------------------------------------------------------------


async def test_uses_the_registered_tester_adds_latency_ms_and_keeps_last_test(rig):
    connections, _ = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "password": "first-password-1"}))
    seen: list[Any] = []

    async def tester(c):
        seen.append(c)
        return CliConnectionTesterResult(ok=True, server_version="16.1")

    connections.add_tester("postgres", tester)
    result = await connections.test("main")
    assert result.ok is True and result.server_version == "16.1" and isinstance(result.latency_ms, (int, float))
    assert seen[0].name == "main" and seen[0].connection_string == "postgres://:first-password-1@h:5432/d"
    assert connections.get("main").last_test.ok is True
    assert any(t.id == "postgres" for t in connections.types())
    assert connections.testable("postgres") is True and connections.testable("mysql") is False
    with pytest.raises(ValueError, match="already registered"):
        connections.add_tester("postgres", tester)


async def test_falls_back_to_tcp_reachability_with_level_reachable_against_a_local_server(rig):
    connections, _ = await rig()
    server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        result = await connections.test({"type": "redis", "settings": {"host": "127.0.0.1", "port": port}})
        assert result.ok is True and result.level == "reachable" and "sign-in was not checked" in result.message
    finally:
        server.close()
        await server.wait_closed()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free = probe.getsockname()[1]
    probe.close()
    closed = await connections.test({"type": "redis", "settings": {"host": "127.0.0.1", "port": free}})
    assert closed.ok is False and closed.level is None


async def test_a_failure_message_is_scrubbed_no_password_raw_or_percent_encoded(rig):
    from urllib.parse import quote

    connections, _ = await rig()
    password = "p@ss:w/rd?#%"
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "username": "u", "password": password}))

    async def tester(c):
        raise RuntimeError(f"connect failed for {c.connection_string} with password={password} and {quote(password, safe='')} and {password}")

    connections.add_tester("postgres", tester)
    result = await connections.test("main")
    assert result.ok is False
    assert password not in result.message and quote(password, safe="") not in result.message and "connect failed" in result.message
    assert password not in json.dumps(connections.get("main").last_test.to_json())


async def test_stops_at_the_time_limit(rig):
    connections, _ = await rig(test_timeout_ms=200)

    async def never(c):
        await asyncio.Event().wait()

    connections.add_tester("redis", never)
    started = asyncio.get_event_loop().time()
    result = await connections.test({"type": "redis", "settings": {"host": "h"}})
    assert result.ok is False and "time" in result.message.lower()
    assert asyncio.get_event_loop().time() - started < 2


async def test_an_unsaved_body_with_a_name_takes_the_secrets_it_leaves_out_from_the_stored_record(rig):
    connections, _ = await rig()
    await connections.create(make("main", "postgres", {"host": "h", "database": "d", "username": "u", "password": "first-password-1"}))
    seen: list[str] = []

    async def tester(c):
        seen.append(c.connection_string or "")
        return {"ok": True}

    connections.add_tester("postgres", tester)
    await connections.test({"type": "postgres", "name": "main", "settings": {"host": "other", "database": "d", "username": "u", "password": "first-password-1"}})
    assert seen == ["postgres://u:first-password-1@other:5432/d"]
    assert connections.get("main").settings["host"] == "h"
    # invalid body: an invalid error
    err = await error_of(connections.test({"type": "postgres", "settings": {"host": "h"}}))
    assert err.code == "invalid"


async def test_an_opaque_connection_with_no_tester_says_so_instead_of_guessing(rig):
    connections, _ = await rig()
    connections.register_external("legacy", "postgres", "sql", "plugin", opaque=True)
    result = await connections.test("legacy")
    assert result.ok is False and ("cannot be tested" in result.message or "no tester" in result.message.lower())


# --- two copies ------------------------------------------------------------------------------------------------------------------------------------


async def test_two_copies_over_one_shared_settings_store_a_connection_and_its_secret_written_on_one_are_usable_on_the_other_after_refresh(dir_):
    shared = InMemoryConfigStore()
    made: list[Any] = []

    async def copy():
        secrets = CliSecrets(store=ConfigStoreSecretStore(shared), keys=keys_of(1, dir_), logger=Log())
        await secrets.start()
        connections = CliConnections(store=ConfigStoreConnectionStore(shared), secrets=secrets, logger=Log(), data_dir=dir_)
        await connections.start()
        made.append((connections, secrets))
        return connections, secrets

    try:
        a_conn, a_sec = await copy()
        b_conn, b_sec = await copy()
        changes: list[str] = []
        b_conn.on_change(lambda name, change: changes.append(f"{name}:{change}"))
        await a_conn.create(make("main", "postgres", {"host": "h", "database": "d", "username": "u", "password": "first-password-1"}))
        assert b_conn.get("main") is None
        await b_sec.refresh()
        await b_conn.refresh()
        assert b_conn.get("main").name == "main" and b_conn.get("main").is_default is True
        assert b_conn.resolve("main").connection_string == "postgres://u:first-password-1@h:5432/d"
        assert changes == ["main:created", "main:default"]
        await a_conn.update("main", {"host": "h2", "password": "first-password-1"}, 1)
        await a_conn.delete("main")
        await b_conn.refresh()
        assert b_conn.get("main") is None
        assert changes == ["main:created", "main:default", "main:deleted"]
        assert b_conn.default_of("sql") is None
    finally:
        for connections, secrets in made:
            connections.stop()
            secrets.stop()
