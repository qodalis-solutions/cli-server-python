"""The databases plugin on connections: ``database(name=None)`` over any SQL connection (opened on first use, reopened after a change), databases added in
code as opaque connections, testers, every dialect of a stored connection opened from the resolved connection, the upgrade of the old three settings and the
plugin without the connections service.

Ported from cli-server-node ``src/__tests__/databases-connections.test.ts``."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.connections import CliConnections, JsonFileConnectionStore
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_databases import CliDatabases, CliDatabasesBuilder, CliMigrationDatabaseOptions, CliMigrationRunner, plugin as entry, sqlite_connection
from qodalis_cli_server_abstractions import InMemoryConfigStore
from qodalis_cli_server_abstractions.config import CliConfigSectionDefinition, CliStoredConfigProvider
from qodalis_cli_server_abstractions.connections import CliConnectionInput, CliResolvedConnection

from qodalis_cli_databases import plugin as plugin_module  # noqa: F401  (the module: open_resolved, sql_connection_tester)


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


@pytest.fixture
def dir_(tmp_path):
    return str(tmp_path)


@pytest.fixture
def closers():
    items: list[Any] = []
    yield items
    for c in reversed(items):
        c()


@pytest.fixture
def rig(dir_, closers):
    async def make():
        secrets = CliSecrets(
            store=JsonFileSecretStore(os.path.join(dir_, "secrets.json")),
            keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([3]) * 32).hex()}, dir_, allow_generated=False), logger=Log(),
        )
        await secrets.start()
        connections = CliConnections(store=JsonFileConnectionStore(os.path.join(dir_, "connections.json")), secrets=secrets, logger=Log(), data_dir=dir_)
        await connections.start()
        databases = CliDatabases()
        databases.use_connections(connections, lambda resolved: plugin_module.open_resolved(resolved, dir_))
        closers.append(lambda: (databases.dispose(), connections.stop(), secrets.stop()))
        return SimpleNamespace(secrets=secrets, connections=connections, databases=databases)

    return make


def file(dir_: str, name: str) -> str:
    return os.path.join(dir_, name)


async def rows(runner: CliMigrationRunner, sql: str) -> list[dict[str, Any]]:
    async with runner.options.connection.session() as s:
        return await s.query(sql)


def sqlite_in(dir_: str, name: str, name_: str | None = None) -> CliConnectionInput:
    return CliConnectionInput(name=name, type="sqlite", settings={"file": file(dir_, name_ or f"{name}.db")})


async def test_database_with_no_name_returns_a_runner_on_the_default_sql_connection(rig, dir_):
    r = await rig()
    assert r.databases.database() is None
    await r.connections.create(sqlite_in(dir_, "first"))
    await r.connections.create(sqlite_in(dir_, "second"))
    runner = r.databases.database()
    assert runner.name == "first" and runner.dialect == "sqlite"
    assert r.databases.database("first") is runner
    assert r.databases.require().name == "first"


async def test_two_stored_sqlite_connections_give_two_runners_opened_on_the_first_call_and_then_kept(rig, dir_):
    r = await rig()
    await r.connections.create(sqlite_in(dir_, "a"))
    await r.connections.create(sqlite_in(dir_, "b"))
    assert r.databases.databases == []
    a, b = r.databases.database("a"), r.databases.database("b")
    assert a is not b and r.databases.database("a") is a
    async with a.options.connection.session() as s:
        await s.exec("CREATE TABLE only_a (id INTEGER)")
    assert len(await rows(a, "SELECT name FROM sqlite_master WHERE name = 'only_a'")) == 1
    assert len(await rows(b, "SELECT name FROM sqlite_master WHERE name = 'only_a'")) == 0
    assert r.databases.database("nope") is None


async def test_updating_a_connections_file_reopens_the_runner_on_the_next_call(rig, dir_):
    r = await rig()
    await r.connections.create(sqlite_in(dir_, "a", "one.db"))
    first = r.databases.database("a")
    async with first.options.connection.session() as s:
        await s.exec("CREATE TABLE in_one (id INTEGER)")
    record = r.connections.get("a")
    await r.connections.update("a", {"file": file(dir_, "two.db")}, record.version)
    await asyncio.sleep(0.05)
    second = r.databases.database("a")
    assert second is not first
    assert len(await rows(second, "SELECT name FROM sqlite_master WHERE name = 'in_one'")) == 0
    assert os.path.exists(file(dir_, "two.db"))


async def test_a_deleted_connection_is_no_longer_there(rig, dir_):
    r = await rig()
    await r.connections.create(sqlite_in(dir_, "a"))
    assert r.databases.database("a") is not None
    await r.connections.delete("a")
    await asyncio.sleep(0.05)
    assert r.databases.database("a") is None
    assert r.databases.databases == []


async def test_the_connections_are_listed_by_name_without_opening_any_and_the_overview_does_not_open_them_either(rig, dir_):
    r = await rig()
    await r.connections.create(sqlite_in(dir_, "a"))
    await r.connections.create(sqlite_in(dir_, "b"))
    assert [(c.name, c.dialect, c.opaque, c.opened, c.is_default) for c in r.databases.sql_connections()] == [
        ("a", "sqlite", False, False, True), ("b", "sqlite", False, False, False),
    ]
    overview = await r.databases.overview()
    assert [(o["name"], o["opened"]) for o in overview] == [("a", False), ("b", False)]
    assert r.databases.databases == []
    r.databases.database("b")
    assert next(c for c in r.databases.sql_connections() if c.name == "b").opened is True
    assert "opened" not in next(o for o in await r.databases.overview() if o["name"] == "b")


async def test_databases_added_in_code_are_listed_as_opaque_connections_and_database_returns_the_same_runner(rig, dir_, closers):
    r = await rig()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    closers.append(db.close)
    built = CliDatabasesBuilder().add_database("app", CliMigrationDatabaseOptions(sqlite_connection(db))).build()
    registered = built.databases.database("app")

    def never(_resolved):
        raise AssertionError("not opened")

    built.databases.use_connections(r.connections, never)
    rec = r.connections.get("app")
    assert (rec.name, rec.type, rec.kind, rec.origin, rec.opaque, rec.settings, rec.secrets) == ("app", "sqlite", "sql", "code", True, {}, {})
    assert built.databases.database("app") is registered
    later = sqlite3.connect(":memory:", check_same_thread=False)
    closers.append(later.close)
    built.databases.add(CliMigrationRunner("later", CliMigrationDatabaseOptions(sqlite_connection(later))))
    assert r.connections.get("later").opaque is True
    assert [c.name for c in built.databases.sql_connections()] == ["app", "later"]
    assert [c.name for c in r.databases.sql_connections()] == ["app", "later"]


# --- testers ---------------------------------------------------------------------------------------------------------------------------------------


def resolved_of(type_: str, settings: dict[str, Any], connection_string: str | None) -> CliResolvedConnection:
    return CliResolvedConnection(name="t", type=type_, kind="sql", settings=settings, connection_string=connection_string)


async def test_the_sqlite_tester_reports_ok_and_a_version(dir_):
    result = await plugin_module.sql_connection_tester("sqlite", dir_)(resolved_of("sqlite", {"file": file(dir_, "t.db")}, file(dir_, "t.db")))
    assert result.ok is True
    assert result.server_version and result.server_version[0].isdigit()


async def test_the_tester_reports_a_scrubbed_failure_for_an_unreachable_postgres(dir_):
    url = "postgres://app:hunter2-secret@127.0.0.1:1/app"
    result = await plugin_module.sql_connection_tester("postgres", dir_)(resolved_of("postgres", {"password": "hunter2-secret"}, url))
    assert result.ok is False
    assert result.message
    assert "hunter2-secret" not in result.message


async def test_the_tester_says_when_the_driver_package_is_not_installed(dir_, monkeypatch):
    monkeypatch.setitem(sys.modules, "aiomysql", None)  # an import of it raises ImportError
    result = await plugin_module.sql_connection_tester("mysql", dir_)(resolved_of("mysql", {}, "mysql://u:p@127.0.0.1:1/d"))
    assert (result.ok, result.message) == (False, "the aiomysql package is not installed")


# --- every dialect of a stored connection opens from the resolved connection --------------------------------------------------------------------------


class FakePg:
    """An ``asyncpg`` stand-in: records how the pool was created."""

    def __init__(self) -> None:
        self.calls: list[Any] = []
        outer = self

        class Pool:
            def acquire(self):
                raise RuntimeError("no server")

            async def close(self):
                outer.calls.append("closed")

        async def create_pool(*args, **kwargs):
            outer.calls.append((args, kwargs))
            return Pool()

        self.module = types.SimpleNamespace(create_pool=create_pool)


async def test_a_stored_postgres_connection_opens_with_its_composed_url_on_first_use(rig, dir_, monkeypatch):
    fake = FakePg()
    monkeypatch.setitem(sys.modules, "asyncpg", fake.module)
    r = await rig()
    await r.connections.create(CliConnectionInput(name="pg", type="postgres", settings={"host": "db.example.com", "database": "app", "username": "u", "password": "p@ss/w:rd"}))
    runner = r.databases.database("pg")
    assert runner.dialect == "postgres"
    assert fake.calls == []  # nothing is connected until a session is taken
    with pytest.raises(Exception):
        async with runner.options.connection.session():
            pass
    assert fake.calls[0][0] == ("postgres://u:p%40ss%2Fw%3Ard@db.example.com:5432/app",)


async def test_a_stored_mssql_connection_in_the_ado_form_opens_with_its_parts(rig, dir_, monkeypatch):
    seen: list[dict[str, Any]] = []

    class Cursor:
        def execute(self, *a): ...
        def fetchall(self): return []
        def close(self): ...

    class Conn:
        def cursor(self, *a, **k): return Cursor()
        def close(self): ...
        def commit(self): ...

    def connect(**kwargs):
        seen.append(kwargs)
        return Conn()

    monkeypatch.setitem(sys.modules, "pymssql", types.SimpleNamespace(connect=connect))
    r = await rig()
    await r.connections.create(CliConnectionInput(
        name="ms", type="mssql", settings={"host": "sql.example.com", "port": 1444, "database": "Shop", "username": "sa", "password": " a;b}c "},
    ))
    runner = r.databases.database("ms")
    assert runner.dialect == "mssql"
    try:
        async with runner.options.connection.session():
            pass
    except Exception:  # the fake is only as deep as the connect call
        pass
    assert seen, "pymssql.connect was not called"
    assert (seen[0]["server"], seen[0]["port"], seen[0]["user"], seen[0]["password"], seen[0]["database"]) == ("sql.example.com", 1444, "sa", " a;b}c ", "Shop")


async def test_a_stored_mssql_connection_given_as_a_url_still_opens(rig, dir_, monkeypatch):
    seen: list[dict[str, Any]] = []

    def connect(**kwargs):
        seen.append(kwargs)
        raise RuntimeError("stop")

    monkeypatch.setitem(sys.modules, "pymssql", types.SimpleNamespace(connect=connect))
    r = await rig()
    await r.connections.create(CliConnectionInput(name="ms", type="mssql", settings={"connectionString": "mssql://sa:p%40ss@h:1433/Shop"}))
    runner = r.databases.database("ms")
    with pytest.raises(Exception):
        async with runner.options.connection.session():
            pass
    assert (seen[0]["server"], seen[0]["user"], seen[0]["password"], seen[0]["database"]) == ("h", "sa", "p@ss", "Shop")


async def test_a_stored_mysql_connection_opens_with_its_fields(rig, dir_, monkeypatch):
    seen: list[dict[str, Any]] = []

    async def create_pool(**kwargs):
        seen.append(kwargs)
        raise RuntimeError("stop")

    monkeypatch.setitem(sys.modules, "aiomysql", types.SimpleNamespace(create_pool=create_pool))
    r = await rig()
    await r.connections.create(CliConnectionInput(name="my", type="mysql", settings={"host": "m.example.com", "database": "shop", "username": "u", "password": "p%x"}))
    runner = r.databases.database("my")
    with pytest.raises(Exception):
        async with runner.options.connection.session():
            pass
    assert (seen[0]["host"], seen[0]["port"], seen[0]["user"], seen[0]["password"], seen[0]["db"]) == ("m.example.com", 3306, "u", "p%x", "shop")


# --- the plugin on a server ------------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def servers():
    made: list[Any] = []
    yield made
    for cli in made:
        databases = cli.builder.plugin_services.get("databases")
        if databases is not None:
            databases.dispose()
        if cli.builder.secrets is not None:
            cli.builder.secrets.stop()
        if cli.builder.connections is not None:
            cli.builder.connections.stop()


async def start(dir_, servers, options, stored=None):
    if stored is not None:
        with open(os.path.join(dir_, "plugin-settings.json"), "w", encoding="utf-8") as f:
            json.dump({"databases": {"settings": {"values": stored, "version": 1}}}, f)
    cli = create_cli_server(CliServerOptions(data_dir=dir_, configure=lambda b: b.add_plugin(entry, options)))
    servers.append(cli)
    await cli.server_plugins.ready()
    return cli, cli.builder.plugin_services.get("databases")


async def test_an_install_with_the_old_settings_ends_with_the_connection_main_the_setting_main_and_the_same_file_opened(dir_, servers):
    plugin_data = os.path.join(dir_, "plugin-data", "databases")
    os.makedirs(plugin_data)
    old = sqlite3.connect(os.path.join(plugin_data, "app.db"))
    old.execute("CREATE TABLE notes (id INTEGER)")
    old.execute("INSERT INTO notes VALUES (42)")
    old.commit()
    old.close()
    cli, databases = await start(dir_, servers, {}, {"name": "main", "dialect": "sqlite", "connectionString": "app.db", "migrationsFolder": ""})
    connections = cli.builder.connections
    rec = connections.get("main")
    assert (rec.type, rec.origin, rec.is_default) == ("sqlite", "stored", True)
    assert connections.resolve("main").connection_string == os.path.join(plugin_data, "app.db")
    assert "databases" in connections.upgraded()
    with open(os.path.join(dir_, "plugin-settings.json"), encoding="utf-8") as f:
        assert json.load(f)["databases"]["settings"]["values"] == {"migrationsFolder": "", "connection": "main"}
    assert await rows(databases.database("main"), "SELECT id FROM notes") == [{"id": 42}]
    assert await rows(databases.database(), "SELECT id FROM notes") == [{"id": 42}]


async def test_migrations_folder_and_apply_on_startup_apply_to_the_chosen_connection_only(dir_, servers):
    folder = os.path.join(dir_, "migrations")
    os.makedirs(folder)
    with open(os.path.join(folder, "0001_notes.up.sql"), "w", encoding="utf-8") as f:
        f.write('CREATE TABLE "Notes" ("Id" INTEGER PRIMARY KEY);')
    with open(os.path.join(folder, "0001_notes.down.sql"), "w", encoding="utf-8") as f:
        f.write('DROP TABLE "Notes";')
    item = lambda n: {  # noqa: E731
        "name": n, "type": "sqlite", "kind": "sql", "settings": {"file": file(dir_, f"{n}.db")}, "secrets": {}, "version": 1,
        "createdAt": "2026-12-28T00:00:00.000Z", "updatedAt": "2026-12-28T00:00:00.000Z",
    }
    with open(os.path.join(dir_, "connections.json"), "w", encoding="utf-8") as f:
        json.dump({"format": 1, "items": [item("a"), item("b")], "defaults": {"sql": "a"}, "upgraded": []}, f)
    _, databases = await start(dir_, servers, {"migrationsFolder": folder, "applyOnStartup": True, "connection": "b"})
    assert databases.database("b").source_names == ["app"]
    assert databases.database("a").source_names == []
    assert len(await rows(databases.database("b"), "SELECT name FROM sqlite_master WHERE name = 'Notes'")) == 1
    assert len(await rows(databases.database("a"), "SELECT name FROM sqlite_master WHERE name = 'Notes'")) == 0


async def test_the_setting_definition_is_the_connection_setting_of_kind_sql_with_the_legacy_declaration():
    keys = [s.key for s in plugin_module.settings()]
    assert keys == ["connection", "migrationsFolder", "applyOnStartup"]
    first = plugin_module.settings()[0]
    assert first.type == "connection" and first.requires_restart is True
    assert first.connection.to_dict() == {
        "kind": "sql", "optional": True, "noneLabel": "None (needs a connection)",
        "legacy": {"from": "connectionString", "typeFrom": "dialect", "typeDefault": "postgres", "nameFrom": "name", "nameDefault": "main"},
    }


async def test_the_four_testers_are_registered_when_the_plugin_loads(dir_, servers):
    cli, _ = await start(dir_, servers, {})
    for type_ in ("postgres", "mysql", "mssql", "sqlite"):
        settings = {"file": file(dir_, "x.db")} if type_ == "sqlite" else {"host": "127.0.0.1", "port": 1, "database": "d"}
        created = await cli.builder.connections.create(CliConnectionInput(name=f"t-{type_}", type=type_, settings=settings))
        test = await cli.builder.connections.test(created.name)
        assert test.level is None


# --- without the connections service ---------------------------------------------------------------------------------------------------------------


async def legacy_context(dir_, stored, options=None):
    services: dict[str, Any] = {}
    store = InMemoryConfigStore()
    if stored:
        await store.write("databases", "settings", stored)
    seen: dict[str, Any] = {"keys": [], "missing": None}

    async def settings(*, settings=None, **_kw):
        seen["keys"] = [s.key for s in settings or []]
        provider = CliStoredConfigProvider(id="databases", title="Databases", sections=[CliConfigSectionDefinition(id="settings", title="Settings", settings=settings)])
        await provider.attach_store(store)
        return provider

    def needs_configuration(reason):
        seen["missing"] = list(reason) if isinstance(reason, (list, tuple)) else [reason]

    ctx = SimpleNamespace(
        plugin_id="databases", options=options or {}, data_dir=dir_, logger=Log(),
        services=SimpleNamespace(set=lambda k, v: services.__setitem__(k, v), get=services.get, has=lambda k: k in services),
        restart=SimpleNamespace(), builder=SimpleNamespace(), settings=settings, needs_configuration=needs_configuration, connections=None,
    )
    return ctx, services, seen


async def test_without_the_connections_service_it_behaves_as_before_the_old_three_settings_and_the_single_database(dir_, closers):
    ctx, services, seen = await legacy_context(dir_, {"name": "legacy", "dialect": "sqlite", "connectionString": file(dir_, "legacy.db")})
    await entry.create_plugin(ctx)
    assert seen["keys"] == ["name", "dialect", "connectionString", "migrationsFolder", "applyOnStartup"]
    databases = services["databases"]
    closers.append(databases.dispose)
    assert databases.database("legacy").dialect == "sqlite"
    assert [c.name for c in databases.sql_connections()] == ["legacy"]
    assert databases.database().name == "legacy"


async def test_without_the_connections_service_it_needs_configuration_without_a_connection_string_or_configure(dir_):
    ctx, services, seen = await legacy_context(dir_, {})
    await entry.create_plugin(ctx)
    assert seen["missing"] == ["settings.connectionString"]
    assert "databases" not in services
