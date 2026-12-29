"""The per-plugin upgrade step: the shared before/after vectors, running twice, a failure that leaves the old settings, the moved secret, a plugin version
without declarations, old code options, a provider's source and the hook in ``context.settings``.

Ported from cli-server-node ``src/__tests__/connection-upgrade.test.ts``."""

from __future__ import annotations

import copy
import json
import os
import re
from typing import Any

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.connections import CliConnections, JsonFileConnectionStore
from qodalis_cli.connections.connection_upgrade import upgrade_plugin_settings
from qodalis_cli.server_plugins.cli_server_plugins import server_existed_before
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import CliPluginEntryInfo, CliSecretSetOptions, InMemoryConfigStore
from qodalis_cli_server_abstractions.config import CliConfigSectionDefinition, CliConfigSettingDefinition, CliStoredConfigProvider
from qodalis_cli_server_abstractions.connections import CliConnectionInput

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8") as _f:
    VECTORS = json.load(_f)


class Logs:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []
        outer = self

        class Logger:
            def debug(self, *a: Any) -> None: ...
            def info(self, m: str, *a: Any) -> None:
                outer.infos.append(m % a if a else m)

            def warning(self, m: str, *a: Any) -> None:
                outer.warnings.append(m % a if a else m)

            def error(self, *a: Any) -> None: ...

        self.logger = Logger()


@pytest.fixture
def dir_(tmp_path):
    return str(tmp_path)


@pytest.fixture
def rig(dir_):
    made: list[Any] = []

    async def make():
        secrets = CliSecrets(
            store=JsonFileSecretStore(os.path.join(dir_, "secrets.json")),
            keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([7]) * 32).hex()}, dir_, allow_generated=False), logger=Logs().logger,
        )
        await secrets.start()
        connections = CliConnections(store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=secrets, logger=Logs().logger, data_dir=dir_)
        await connections.start()
        made.append((connections, secrets))

        class Rig:
            pass

        r = Rig()
        r.secrets, r.connections, r.store = secrets, connections, InMemoryConfigStore()
        return r

    yield make
    for connections, secrets in made:
        connections.stop()
        secrets.stop()


def sections_of(data: list[dict[str, Any]]) -> list[CliConfigSectionDefinition]:
    return [
        CliConfigSectionDefinition(id=s["id"], settings=[CliConfigSettingDefinition.of(copy.deepcopy(x)) for x in s["settings"]]) for s in copy.deepcopy(data)
    ]


async def provider_of(r, id_: str, sections: list[CliConfigSectionDefinition], stored: dict[str, dict[str, Any]]) -> CliStoredConfigProvider:
    for section, values in stored.items():
        if values:
            await r.store.write(id_, section, values)
    provider = CliStoredConfigProvider(id=id_, title=id_, sections=copy.deepcopy(sections))
    await provider.attach_store(r.store)
    return provider


def subst(value: Any, dir_: str) -> Any:
    return json.loads(json.dumps(value).replace("<dataDir>", json.dumps(os.path.join(dir_, "plugin-data"))[1:-1]))


@pytest.mark.parametrize("case", VECTORS["upgrade"]["cases"], ids=[c["name"] for c in VECTORS["upgrade"]["cases"]])
async def test_vectors_upgrade(case, rig, dir_):
    r = await rig()
    for b in case.get("connectionsBefore", []):
        await r.connections.create(CliConnectionInput(name=b["name"], type=b["type"], settings=b.get("settings", {})))
    for id_ in case.get("upgradedBefore", []):
        await r.connections.mark_upgraded(id_)
    logs = Logs()
    data_dir = os.path.join(dir_, "plugin-data")
    for run in subst(case["runs"], dir_):
        sections = sections_of(run["sections"])
        provider = await provider_of(r, run["pluginId"], sections, run["stored"])
        await upgrade_plugin_settings(
            plugin_id=run["pluginId"], provider=provider, sections=sections, code_options=run["codeOptions"], connections=r.connections, secrets=r.secrets,
            data_dir=data_dir, logger=logs.logger, **({"existed": False} if run.get("existed") is False else {}),
        )
    # After the step of every plugin of the start: the defaults of the kinds the step made connections for
    await r.connections.settle_upgrade()
    want = subst(case["expected"], dir_)
    for id_, values in want["stored"].items():
        assert (await r.store.read(id_, "settings")).values == values, f"stored {id_}"
    stored = [x for x in r.connections.list()["items"] if x.origin == "stored"]
    assert sorted(x.name for x in stored) == sorted(x["name"] for x in want["connections"])
    for w in want["connections"]:
        rec = r.connections.get(w["name"])
        assert rec.type == w["type"]
        resolved = r.connections.resolve(w["name"])
        assert resolved.connection_string == w["connectionString"]
        for k, v in (w.get("settings") or {}).items():
            assert resolved.settings[k] == v
        assert sorted(k for k, s in rec.secrets.items() if s.get("isSet")) == sorted(w["secretKeys"])
        for k in w["secretKeys"]:
            assert r.secrets.describe_sync(f"connection:{w['name']}:{k}").managed is True
    for kind, name in want["defaults"].items():
        assert r.connections.default_of(kind).name == name
    assert sorted(want["defaults"]) == sorted({x.kind for x in stored if r.connections.default_of(x.kind)})
    assert r.connections.upgraded() == want["upgraded"]
    assert len(logs.warnings) == want["warnings"]
    externals = [x for x in r.connections.list()["items"] if x.origin == "code"]
    assert sorted(x.name for x in externals) == sorted(x["name"] for x in want["externals"])
    for w in want["externals"]:
        assert r.connections.resolve(w["name"]).connection_string == w["connectionString"]


DB = sections_of([{
    "id": "settings",
    "settings": [
        {"key": "connection", "type": "connection", "connection": {"kind": "sql", "legacy": {
            "from": "connectionString", "typeFrom": "dialect", "nameFrom": "name", "nameDefault": "main", "typeDefault": "postgres"}}},
        {"key": "migrationsFolder", "type": "string"},
    ],
}])


ERA_CASES = VECTORS["upgrade"]["eraCases"]["cases"]


@pytest.mark.parametrize("n", range(len(ERA_CASES)))
async def test_vectors_the_server_level_era_decision(n, dir_):
    c = ERA_CASES[n]
    root = os.path.join(dir_, "era")
    if c["serverFiles"] is not None:
        os.makedirs(root, exist_ok=True)
        for name in c["serverFiles"]:
            with open(os.path.join(root, name), "w", encoding="utf-8") as f:
                f.write("{}" if name.endswith(".json") else "")
    store = os.path.join(dir_, "era-connections.json")
    with open(store, "w", encoding="utf-8") as f:
        json.dump({"format": 1, "items": [], "defaults": {}, "upgraded": ["format:2", "era:2026-12-29T00:00:00.000Z"] if c["markerRecorded"] else []}, f)
    connections = CliConnections(store=JsonFileConnectionStore(store), secrets=None, logger=Logs().logger, data_dir=root)
    await connections.start()
    assert connections.decide_era(server_existed_before(root)) is c["expectedExisted"]
    connections.stop()


def args(r, provider, logs, dir_, **extra):
    return {
        "plugin_id": "databases", "provider": provider, "sections": DB, "code_options": {}, "connections": r.connections, "secrets": r.secrets,
        "data_dir": os.path.join(dir_, "plugin-data"), "logger": logs.logger, **extra,
    }


async def test_running_twice_changes_nothing(rig, dir_):
    r = await rig()
    logs = Logs()
    provider = await provider_of(r, "databases", DB, {"settings": {"name": "main", "dialect": "postgres", "connectionString": "postgres://h/d"}})
    await upgrade_plugin_settings(**args(r, provider, logs, dir_))

    async def snapshot():
        return json.dumps([[x.to_json() for x in r.connections.list()["items"]], (await r.store.read("databases", "settings")).values, r.connections.upgraded()])

    first = await snapshot()
    await upgrade_plugin_settings(**args(r, provider, logs, dir_))
    assert await snapshot() == first
    assert logs.warnings == []


async def test_a_failure_while_creating_the_connection_leaves_the_old_settings_and_the_plugin_can_read_them(rig, dir_):
    r = await rig()
    logs = Logs()
    old = "postgres://u:hunter2hunter2@h/d"
    provider = await provider_of(r, "databases", DB, {"settings": {"name": "main", "dialect": "postgres", "connectionString": old}})
    before = await r.store.read("databases", "settings")

    class Broken:
        def __getattr__(self, name):
            return getattr(r.connections, name)

        async def create(self, *a, **k):
            raise RuntimeError("boom")

    await upgrade_plugin_settings(**args(r, provider, logs, dir_, connections=Broken()))
    assert await r.store.read("databases", "settings") == before
    assert r.connections.upgraded() == []
    assert r.connections.list()["total"] == 0
    assert len(logs.warnings) == 1
    assert "boom" in logs.warnings[0]
    assert "hunter2" not in logs.warnings[0]
    assert provider.legacy_value("connectionString") == old
    assert provider.legacy_value("dialect") == "postgres"
    # the next start tries again and succeeds
    await upgrade_plugin_settings(**args(r, provider, Logs(), dir_))
    assert r.connections.upgraded() == ["databases"]
    assert provider.legacy_value("connectionString") is None


async def test_a_failure_after_the_connection_was_created_removes_it_again_and_keeps_the_old_settings(rig, dir_):
    r = await rig()
    logs = Logs()
    provider = await provider_of(r, "databases", DB, {"settings": {"name": "main", "dialect": "sqlite", "connectionString": "app.db", "migrationsFolder": "m"}})
    before = await r.store.read("databases", "settings")
    calls = {"n": 0}

    class Failing:
        def __getattr__(self, name):
            return getattr(provider, name)

        async def update(self, section, changes, expected=None, *a):
            # the first write sets the new setting, the second clears the old keys
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk full")
            return await provider.update(section, changes, expected)

    await upgrade_plugin_settings(**args(r, Failing(), logs, dir_))
    assert (await r.store.read("databases", "settings")).values == before.values
    assert r.connections.list()["total"] == 0
    assert r.connections.upgraded() == []
    assert "disk full" in "\n".join(logs.warnings)


async def test_the_moved_secret_is_in_the_vault_and_the_old_setting_is_cleared(rig, dir_):
    r = await rig()
    provider = await provider_of(r, "databases", DB, {"settings": {"name": "main", "dialect": "postgres", "connectionString": "postgres://u:literal-secret-1@h/d"}})
    await upgrade_plugin_settings(**args(r, provider, Logs(), dir_))
    assert r.secrets.get_sync("connection:main:connectionString") == "postgres://u:literal-secret-1@h/d"
    assert "literal-secret-1" not in json.dumps((await r.store.read("databases", "settings")).values)
    assert "literal-secret-1" not in json.dumps(r.connections.get("main").to_json())


async def test_a_secret_kept_in_the_vault_under_the_old_key_moves_to_the_connection_and_the_old_managed_secret_goes(rig, dir_):
    r = await rig()
    await r.secrets.set("config:cache-redis:settings:url", "redis://:pw-secret-2@h:6379/0", CliSecretSetOptions(owner=None, managed=True))
    sections = sections_of([{"id": "settings", "settings": [{"key": "connection", "type": "connection", "connection": {"kind": "redis", "legacy": {"from": "url", "type": "redis"}}}]}])
    provider = await provider_of(r, "cache-redis", sections, {"settings": {"url": "secret://config:cache-redis:settings:url"}})
    await upgrade_plugin_settings(**{**args(r, provider, Logs(), dir_), "plugin_id": "cache-redis", "sections": sections})
    assert r.connections.resolve("cache-redis").connection_string == "redis://:pw-secret-2@h:6379/0"
    assert (await r.store.read("cache-redis", "settings")).values == {"connection": "cache-redis"}
    assert r.secrets.describe_sync("config:cache-redis:settings:url") is None


async def test_a_plugin_version_without_legacy_declarations_is_not_touched(rig, dir_):
    r = await rig()
    sections = sections_of([{"id": "settings", "settings": [{"key": "connectionString", "type": "string"}]}])
    provider = await provider_of(r, "databases", sections, {"settings": {"connectionString": "postgres://h/d"}})
    await upgrade_plugin_settings(**{**args(r, provider, Logs(), dir_), "sections": sections})
    assert r.connections.upgraded() == []
    assert r.connections.list()["total"] == 0
    assert (await r.store.read("databases", "settings")).values == {"connectionString": "postgres://h/d"}


async def test_code_options_under_old_keys_become_a_code_connection_and_warn_once_naming_the_option(rig, dir_):
    r = await rig()
    logs = Logs()
    provider = await provider_of(r, "databases", DB, {})
    await upgrade_plugin_settings(**args(r, provider, logs, dir_, code_options={"connectionString": "postgres://code/db", "dialect": "postgres"}))
    assert len(logs.warnings) == 1
    assert "connectionString" in logs.warnings[0]
    assert re.search(r"declare a connection", logs.warnings[0])
    rec = r.connections.get("main")
    assert (rec.origin, rec.type) == ("code", "postgres")
    assert provider.value("settings", "connection") == "main"
    stored = await r.store.read("databases", "settings")
    assert (stored.values, stored.version) == ({}, 0)
    assert r.connections.upgraded() == []


LEGACY_SOURCE = {"nameFrom": "name", "descriptionFrom": "description", "options": {"readOnly": "readOnly", "maxRows": "maxRows"}}
MONGO = sections_of([{"id": "settings", "settings": [{"key": "connection", "type": "connection", "connection": {
    "types": ["mongodb"], "legacy": {"from": "connectionString", "type": "mongodb", "nameFrom": "name", "extra": {"database": "database"}}}}]}])


async def test_a_provider_plugin_converts_its_source_through_the_injected_service_and_waits_for_it_when_there_is_none(rig, dir_):
    stored = {"settings": {"name": "docs", "description": "The docs", "connectionString": "mongodb://h:27017", "database": "app", "readOnly": True, "maxRows": 500}}

    waiting = await rig()
    p1 = await provider_of(waiting, "data-explorer-mongodb", MONGO, stored)
    await upgrade_plugin_settings(**{**args(waiting, p1, Logs(), dir_), "plugin_id": "data-explorer-mongodb", "sections": MONGO, "legacy_source": LEGACY_SOURCE})
    assert waiting.connections.upgraded() == []
    assert waiting.connections.list()["total"] == 0
    assert (await waiting.store.read("data-explorer-mongodb", "settings")).values == stored["settings"]

    r = await rig()
    created: list[dict[str, Any]] = []

    class Sources:
        async def create_stored(self, record):
            created.append(record)

    p2 = await provider_of(r, "data-explorer-mongodb", MONGO, stored)
    await upgrade_plugin_settings(**{**args(r, p2, Logs(), dir_), "plugin_id": "data-explorer-mongodb", "sections": MONGO, "legacy_source": LEGACY_SOURCE, "sources": Sources()})
    assert created == [{"name": "docs", "connection": "docs", "description": "The docs", "settings": {"readOnly": True, "maxRows": 500}}]
    rec = r.connections.get("docs")
    assert rec.type == "mongodb" and rec.settings["database"] == "app"
    assert (await r.store.read("data-explorer-mongodb", "settings")).values == {"connection": "docs"}
    assert r.connections.upgraded() == ["data-explorer-mongodb"]


async def test_a_source_that_cannot_be_created_undoes_the_connection_and_keeps_the_old_settings(rig, dir_):
    sections = sections_of([{"id": "settings", "settings": [{"key": "connection", "type": "connection", "connection": {
        "types": ["mongodb"], "legacy": {"from": "connectionString", "type": "mongodb", "nameFrom": "name"}}}]}])
    r = await rig()
    stored = {"settings": {"name": "docs", "connectionString": "mongodb://h:27017", "readOnly": True}}
    provider = await provider_of(r, "data-explorer-mongodb", sections, stored)

    class Down:
        async def create_stored(self, record):
            raise RuntimeError("sources are down")

    await upgrade_plugin_settings(**{
        **args(r, provider, Logs(), dir_), "plugin_id": "data-explorer-mongodb", "sections": sections,
        "legacy_source": {"nameFrom": "name", "options": {"readOnly": "readOnly"}}, "sources": Down(),
    })
    assert r.connections.list()["total"] == 0
    assert (await r.store.read("data-explorer-mongodb", "settings")).values == stored["settings"]
    assert r.connections.upgraded() == []


# --- the hook in context.settings -------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def servers():
    made: list[Any] = []
    yield made
    for cli in made:
        if cli.builder.secrets is not None:
            cli.builder.secrets.stop()
        if cli.builder.connections is not None:
            cli.builder.connections.stop()


def probe_entry(seen: dict[str, Any]):
    async def create_plugin(context):
        seen["runs"] = seen.get("runs", 0) + 1
        seen["provider"] = await context.settings(id="upgrade-probe", title="Probe", sections=copy.deepcopy(DB))

    create_plugin.plugin = CliPluginEntryInfo(id="upgrade-probe", package="acme-upgrade-probe")
    return create_plugin


async def seed_and_start(dir_, servers, stored, options=None):
    with open(os.path.join(dir_, "plugin-settings.json"), "w", encoding="utf-8") as f:
        json.dump({"upgrade-probe": {"settings": {"values": stored, "version": 1}}}, f)
    seen: dict[str, Any] = {}
    cli = create_cli_server(CliServerOptions(data_dir=dir_, configure=lambda b: b.add_plugin(probe_entry(seen), options or {})))
    servers.append(cli)
    await cli.server_plugins.ready()
    return cli, seen


async def test_the_hook_converts_the_plugin_once_when_it_loads_and_a_second_start_changes_nothing(dir_, servers):
    cli, seen = await seed_and_start(dir_, servers, {"name": "main", "dialect": "sqlite", "connectionString": "app.db"})
    connections = cli.builder.connections
    assert connections.get("main").type == "sqlite"
    assert connections.upgraded() == ["upgrade-probe"]
    assert seen["provider"].value("settings", "connection") == "main"
    assert seen["provider"].legacy_value("connectionString") is None
    with open(os.path.join(dir_, "plugin-settings.json"), encoding="utf-8") as f:
        assert json.load(f)["upgrade-probe"]["settings"]["values"] == {"connection": "main"}
    servers.pop().builder.connections.stop()

    again = create_cli_server(CliServerOptions(data_dir=dir_, configure=lambda b: b.add_plugin(probe_entry({}), {})))
    servers.append(again)
    await again.server_plugins.ready()
    assert again.builder.connections.list()["total"] == 1
    assert again.builder.connections.upgraded() == ["upgrade-probe"]


async def test_the_hook_turns_old_code_options_into_a_code_connection_the_plugin_is_pointed_at(dir_, servers):
    cli, seen = await seed_and_start(dir_, servers, {}, {"connectionString": "postgres://code/db", "dialect": "postgres"})
    assert cli.builder.connections.get("main").origin == "code"
    assert seen["provider"].value("settings", "connection") == "main"
    assert cli.builder.connections.upgraded() == []
