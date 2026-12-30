"""The upgrade keeps every install where it was (spec 2x).  For each consumer of a connection and each starting state, the storage the plugin resolves
to is the same before the upgrade, right after it, after a restart and after an administrator creates the first connection of a kind: nothing silently
lands on the server default.  A fresh server and a plugin installed later keep "empty means the default".  The upgrade run twice, and a stop after each
single write followed by a rerun, end the same.

Ported from server-node ``src/__tests__/upgrade-keeps-installs.test.ts``.  Node's users-postgres rows are not ported: Python has no users-postgres
plugin."""

from __future__ import annotations

import copy
import json
import os
import shutil
import sqlite3
from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.connections import QdConnections, JsonFileConnectionStore
from qodalis_server.connections.connection_upgrade import upgrade_plugin_settings
from qodalis_server.secrets.qd_secrets import QdSecrets
from qodalis_server.secrets.secret_key import load_secret_keys
from qodalis_server.secrets.secret_stores import JsonFileSecretStore
from qodalis_server.server_plugins.qd_server_plugins import server_existed_before
from qodalis_server_cache_redis import plugin as cache_redis_entry
from qodalis_server_content import plugin as content_entry
from qodalis_server_site import plugin as site_entry
from qodalis_server_data_explorer import plugin as data_explorer_entry
from qodalis_server_data_explorer_sql import plugin as data_explorer_sql_entry
from qodalis_server_databases import QdDatabasesBuilder, QdMigrationDatabaseOptions, sqlite_connection
from qodalis_server_databases import plugin as databases_entry
from qodalis_server_events_database import plugin as events_database_entry
from qodalis_server_events_rabbitmq import plugin as events_rabbitmq_entry
from qodalis_server_flows import plugin as flows_entry
from qodalis_server_jobs import plugin as jobs_entry
from qodalis_server_messaging import plugin as messaging_entry
from qodalis_server_reports import plugin as reports_entry
from qodalis_server_abstractions import InMemoryConfigStore
from qodalis_server_abstractions.config import QdConfigSectionDefinition, QdStoredConfigProvider, validate_qd_config_value
from qodalis_server_abstractions.connections import QdConnectionError, QdConnectionInput
from qodalis_server_tasks import plugin as tasks_entry
from qodalis_server_users import plugin as users_entry

NOW = "2026-12-29T00:00:00.000Z"


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


LOGGER = Log()


@pytest.fixture
def dir_(tmp_path, monkeypatch):
    monkeypatch.delenv("QD_CACHE_REDIS_URL", raising=False)
    monkeypatch.delenv("QD_RABBITMQ_URL", raising=False)
    monkeypatch.delenv("QD_CACHE_BACKEND", raising=False)
    return str(tmp_path)


def stop(cli: Any) -> None:
    try:
        if cli.builder.plugin_services.has("databases"):
            cli.builder.plugin_services.get("databases").dispose()
    except Exception:  # noqa: BLE001
        pass
    if cli.builder.secrets is not None:
        cli.builder.secrets.stop()
    if cli.builder.connections is not None:
        cli.builder.connections.stop()


@pytest.fixture
def servers():
    made: list[Any] = []
    yield made
    for cli in made:
        stop(cli)


def file(dir_: str, name: str) -> str:
    return os.path.join(dir_, name)


def sqlite(dir_: str, name: str) -> dict[str, Any]:
    return {"name": name, "type": "sqlite", "kind": "sql", "settings": {"file": file(dir_, f"{name}.db")}, "secrets": {}, "version": 1, "createdAt": NOW, "updatedAt": NOW}


def seed(dir_: str, connections: list[Any] | None = None, settings: dict[str, dict[str, Any]] | None = None, existing: list[str] | None = None) -> None:
    """``existing``: plugin folders that exist (the server is an existing one by any file other than the feature's own)."""
    if connections is not None:
        with open(file(dir_, "connections.json"), "w", encoding="utf-8") as f:
            json.dump({"format": 1, "items": connections, "defaults": {}, "upgraded": []}, f)
    if settings is not None:
        with open(file(dir_, "plugin-settings.json"), "w", encoding="utf-8") as f:
            json.dump({id_: {"settings": {"values": values, "version": 1}} for id_, values in settings.items()}, f)
    for id_ in existing or []:
        os.makedirs(file(dir_, f"plugin-data/{id_}"), exist_ok=True)


def stored_settings(dir_: str, id_: str) -> dict[str, Any]:
    path = file(dir_, "plugin-settings.json")
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f).get(id_, {}).get("settings", {}).get("values", {})


async def boot(dir_: str, servers: list[Any], configure: Any, **extra: Any) -> Any:
    cli = create_qd_server(QdServerOptions(data_dir=dir_, allow_anonymous_admin=True, configure=configure, **extra))
    servers.append(cli)
    await cli.server_plugins.ready()
    return cli


async def restart(servers: list[Any], run: Any) -> Any:
    old = servers.pop() if servers else None
    if old is not None:
        stop(old)
    return await run()


def opened(cli: Any) -> list[str]:
    return sorted(c.name for c in cli.builder.plugin_services.get("databases").sql_connections() if c.opened)


async def admin_creates(cli: Any, dir_: str, step: int) -> None:
    """What an administrator creating connections later does: the first of each kind (it becomes that kind's default)."""
    c = cli.builder.connections
    if step == 0:
        await c.create(QdConnectionInput(name="later-sql", type="sqlite", settings={"file": file(dir_, "later-sql.db")}))
    if step == 1:
        await c.create(QdConnectionInput(name="later-redis", type="redis", settings={"host": "later-redis-host"}))
    if step == 2:
        await c.create(QdConnectionInput(name="later-mq", type="rabbitmq", settings={"host": "later-mq-host"}))
    if step == 3:
        await c.create(QdConnectionInput(name="later-pg", type="postgres", settings={"host": "later-pg-host", "database": "d", "username": "u"}))


STEPS = [0, 1, 2, 3]
#: The PostgreSQL connection first: it is the default SQL connection a PostgreSQL consumer would be captured by.
PG_FIRST = [3, 1, 2, 0]

# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The SQL consumers: what they open
# ---------------------------------------------------------------------------------------------------------------------------------------------------

SECRET = "a-secret-that-is-at-least-32-characters-long"


class Broker:
    async def connect_robust(self, url):
        raise RuntimeError("not a broker")


# id, provider, key, entry, the plugins that come first, what nothing configured meant ("none" or "main")
SQL = [
    ("content", "content", "database", content_entry, [databases_entry, jobs_entry], "none"),
    ("site", "site", "database", site_entry, [databases_entry, jobs_entry], "none"),
    ("messaging", "messaging", "database", messaging_entry, [databases_entry, jobs_entry], "none"),
    ("jobs", "jobs-definitions", "database", jobs_entry, [databases_entry], "none"),
    ("flows", "flows", "database", flows_entry, [databases_entry, jobs_entry], "none"),
    ("reports", "reports", "database", reports_entry, [databases_entry, jobs_entry], "none"),
    ("tasks", "tasks", "database", tasks_entry, [users_entry, databases_entry, jobs_entry], "none"),
    ("events-database", "events-database", "database", events_database_entry, [databases_entry], "main"),
    ("data-explorer", "data-explorer", "database", data_explorer_entry, [databases_entry], "none"),
    ("events-rabbitmq", "events-rabbitmq", "scheduleDatabase", events_rabbitmq_entry, [databases_entry], "none"),
]
IDS = [row[0] for row in SQL]


def options_of(row: tuple, extra: dict[str, Any]) -> dict[str, Any]:
    return {"secret": SECRET, "driver": Broker(), **extra} if row[0] == "events-rabbitmq" else extra


async def start_sql(dir_, servers, row, options, monkeypatch) -> Any:
    id_, _provider, _key, entry, before, _old = row
    if id_ == "events-rabbitmq":
        monkeypatch.setenv("QD_RABBITMQ_URL", "amqp://env-host:5672")

    def configure(b):
        for e in before:
            b.add_plugin(e, {"defaultAdminPassword": "rootpass1"} if e is users_entry else {})
        b.add_plugin(entry, options_of(row, options))

    cli = await boot(dir_, servers, configure, **({"events": {"transport": "rabbitmq"}} if id_ == "events-rabbitmq" else {}))
    if id_ == "data-explorer":
        store = cli.builder.plugin_services.get("data-explorer.saved-queries")
        if store is not None:
            await store.ready()
    return cli


def sql_target(dir_: str, row: tuple, cli: Any, options: dict[str, Any]) -> str:
    """The storage target: the databases opened plus what the setting resolves to."""
    _id, provider, key, entry, _before, _old = row
    stored = stored_settings(dir_, provider).get(key)
    value = stored if isinstance(stored, str) else options.get(key) if isinstance(options.get(key), str) else ""
    decl = next(s for s in entry.settings() if s.key == key).connection
    resolved = None if value == "none" else cli.builder.connections.resolve_declared(decl, value)
    name = "none" if value == "none" else (resolved.name if resolved is not None else (value or "none"))
    return f"{name}|{','.join(opened(cli))}"


def sql_states(dir_: str, row: tuple) -> list[tuple[str, dict[str, Any], dict[str, Any], str]]:
    id_, provider, key, entry, before, old = row
    ids = [id_, *(e.plugin.id for e in before)]
    dbs = [sqlite(dir_, "a"), sqlite(dir_, "b"), *([sqlite(dir_, "main")] if old == "main" else [])]
    other = next((s for s in entry.settings() if s.type != "connection" and s.default not in (None, "") and not isinstance(s.default, (dict, list))), None)
    other_stored = {other.key: other.default} if other is not None else {}
    # The jobs plugin next to it would take part: it is kept out of the probe
    quiet = {"jobs-definitions": {"database": "none"}} if jobs_entry in before and id_ != "jobs" else {}
    base = {"existing": ids, "connections": dbs}
    nothing = "main|main" if old == "main" else "none|"
    return [
        ("nothing configured", {**base, "settings": {**quiet}}, {}, nothing),
        ("in memory: no data folder, nothing stored (the server existed)", {"connections": dbs, "settings": {**quiet, "unrelated": {"x": 1}}}, {}, nothing),
        ("nothing but another setting stored", {**base, "settings": {**quiet, provider: {**other_stored}}}, {}, nothing),
        ("a stored name", {**base, "settings": {**quiet, provider: {key: "b"}}}, {}, "b|b"),
        ("a stored none", {**base, "settings": {**quiet, provider: {key: "none"}}}, {}, "none|"),
        ("a code option", {**base, "settings": {**quiet}}, {key: "b"}, "b|b"),
        ("a code option and another setting stored", {**base, "settings": {**quiet, provider: {**other_stored}}}, {key: "b"}, "b|b"),
    ]


STATE_NAMES = [n for n, *_ in sql_states("/x", SQL[0])]


@pytest.mark.parametrize("state_name", STATE_NAMES)
@pytest.mark.parametrize("row", SQL, ids=IDS)
async def test_a_consumer_keeps_its_storage_across_the_upgrade(row, state_name, dir_, servers, monkeypatch):
    name, state_seed, options, want = next(s for s in sql_states(dir_, row) if s[0] == state_name)
    seed(dir_, **state_seed)
    cli = await start_sql(dir_, servers, row, options, monkeypatch)
    assert sql_target(dir_, row, cli, options) == want, "right after the upgrade"
    cli = await restart(servers, lambda: start_sql(dir_, servers, row, options, monkeypatch))
    assert sql_target(dir_, row, cli, options) == want, "after a restart"
    for step in STEPS:
        await admin_creates(cli, dir_, step)
        if row[0] == "data-explorer":
            store = cli.builder.plugin_services.get("data-explorer.saved-queries")
            if store is not None:
                await store.ready()
        assert sql_target(dir_, row, cli, options) == want, f"after the administrator created connection {step}"
        again = await restart(servers, lambda: start_sql(dir_, servers, row, options, monkeypatch))
        assert sql_target(dir_, row, again, options) == want, f"after a restart following connection {step}"
        cli = again


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The connection string consumers (cache-redis, events-rabbitmq)
# ---------------------------------------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def redis_urls(monkeypatch):
    from qodalis_server_abstractions.cache import MemoryCacheStore
    from qodalis_server_cache_redis import plugin as module

    urls: list[str] = []

    def spy(*, url=None, client=None, key_prefix="", **_kw):
        urls.append(url or "")
        return MemoryCacheStore()

    monkeypatch.setattr(module, "RedisCacheStore", spy)
    monkeypatch.setenv("QD_CACHE_BACKEND", "redis")
    return urls


@pytest.fixture
def rabbit_urls(monkeypatch):
    from qodalis_server_events_rabbitmq import plugin as module

    urls: list[str] = []
    real = module.RabbitEventTransport

    def spy(url, *a, **kw):
        urls.append(url)
        return real(url, *a, **kw)

    monkeypatch.setattr(module, "RabbitEventTransport", spy)
    return urls


CONN = [
    # id, entry, the old stored settings, the same configuration given in code
    ("cache-redis", cache_redis_entry, {"url": "redis://:pw@old-host:6379/0"}, {"url": "redis://:pw@code-host:6379/0"}),
    ("events-rabbitmq", events_rabbitmq_entry, {"url": "amqp://u:pw@old-host:5672"}, {"url": "amqp://u:pw@code-host:5672"}),
]


def used_of(id_: str, redis_urls: list[str], rabbit_urls: list[str]) -> list[str]:
    return redis_urls if id_ == "cache-redis" else rabbit_urls


async def start_conn(dir_, servers, id_, entry, options=None):
    def configure(b):
        b.add_plugin(databases_entry, {})
        b.add_plugin(entry, {"secret": SECRET, "driver": Broker(), **(options or {})} if id_ == "events-rabbitmq" else dict(options or {}))

    return await boot(dir_, servers, configure, **({"events": {"transport": "rabbitmq"}} if id_ == "events-rabbitmq" else {}))


def status(cli: Any, name: str) -> str | None:
    return next((s.to_dict()["status"] for s in cli.server_plugins.states() if s.name == name), None)


@pytest.mark.parametrize("row", CONN, ids=[r[0] for r in CONN])
async def test_with_nothing_configured_it_still_needs_configuration_after_the_administrator_creates_connections_never_opening_one(row, dir_, servers, redis_urls, rabbit_urls):
    id_, entry, _old, _code = row
    seed(dir_, existing=[id_, "databases"])
    cli = await start_conn(dir_, servers, id_, entry)
    assert status(cli, id_) == "needs-configuration"
    for step in PG_FIRST:
        await admin_creates(cli, dir_, step)
        cli = await restart(servers, lambda: start_conn(dir_, servers, id_, entry))
        assert status(cli, id_) == "needs-configuration", f"after connection {step}"
        assert used_of(id_, redis_urls, rabbit_urls) == [], f"after connection {step}"


@pytest.mark.parametrize("row", CONN, ids=[r[0] for r in CONN])
async def test_a_stored_old_configuration_keeps_opening_the_same_server(row, dir_, servers, redis_urls, rabbit_urls):
    id_, entry, old, _code = row
    seed(dir_, settings={id_: old}, existing=[id_, "databases"])
    cli = await start_conn(dir_, servers, id_, entry)
    used = used_of(id_, redis_urls, rabbit_urls)
    assert len(used) > 0 and "old-host" in used[0]
    for step in PG_FIRST:
        await admin_creates(cli, dir_, step)
        used.clear()
        cli = await restart(servers, lambda: start_conn(dir_, servers, id_, entry))
        assert "old-host" in used[0], f"after connection {step}"


@pytest.mark.parametrize("row", CONN, ids=[r[0] for r in CONN])
async def test_the_old_option_given_in_code_keeps_opening_the_same_server(row, dir_, servers, redis_urls, rabbit_urls):
    id_, entry, _old, code = row
    seed(dir_, existing=[id_, "databases"])
    cli = await start_conn(dir_, servers, id_, entry, code)
    used = used_of(id_, redis_urls, rabbit_urls)
    assert "code-host" in used[0]
    for step in PG_FIRST:
        await admin_creates(cli, dir_, step)
        used.clear()
        cli = await restart(servers, lambda: start_conn(dir_, servers, id_, entry, code))
        assert "code-host" in used[0], f"after connection {step}"


async def test_cache_redis_and_events_rabbitmq_keep_the_environment_variable_when_a_default_connection_appears(dir_, servers, redis_urls, rabbit_urls, monkeypatch):
    monkeypatch.setenv("QD_CACHE_REDIS_URL", "redis://env-host:6379")
    seed(dir_, existing=["cache-redis", "databases"])
    cli = await start_conn(dir_, servers, "cache-redis", cache_redis_entry)
    assert "env-host" in redis_urls[0]
    await admin_creates(cli, dir_, 1)
    redis_urls.clear()
    await restart(servers, lambda: start_conn(dir_, servers, "cache-redis", cache_redis_entry))
    assert "env-host" in redis_urls[0]
    monkeypatch.setenv("QD_RABBITMQ_URL", "amqp://env-host:5672")
    seed(dir_, existing=["events-rabbitmq"])
    rabbit_urls.clear()
    mq = await restart(servers, lambda: start_conn(dir_, servers, "events-rabbitmq", events_rabbitmq_entry))
    assert "env-host" in rabbit_urls[0]
    await admin_creates(mq, dir_, 2)
    rabbit_urls.clear()
    await restart(servers, lambda: start_conn(dir_, servers, "events-rabbitmq", events_rabbitmq_entry))
    assert "env-host" in rabbit_urls[0]


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The databases plugin with nothing stored: no migrations target on the default
# ---------------------------------------------------------------------------------------------------------------------------------------------------


async def test_databases_with_nothing_stored_does_not_run_its_migrations_on_the_connection_an_administrator_creates_later(dir_, servers):
    seed(dir_, existing=["databases"])
    os.makedirs(file(dir_, "mig"), exist_ok=True)
    with open(file(dir_, "mig/001_t.sql"), "w", encoding="utf-8") as f:
        f.write("CREATE TABLE should_not_exist (id INTEGER);")

    def start():
        return boot(dir_, servers, lambda b: b.add_plugin(databases_entry, {}))

    cli = await start()
    await admin_creates(cli, dir_, 0)
    again = await restart(servers, start)
    assert opened(again) == []
    assert stored_settings(dir_, "databases").get("connection") == "none"


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The data explorer's SQLite source
# ---------------------------------------------------------------------------------------------------------------------------------------------------


async def test_data_explorer_sql_the_source_sql_on_data_db_survives_with_nothing_stored_and_a_later_connection_changes_nothing(dir_, servers):
    seed(dir_, existing=["data-explorer", "data-explorer-sql"])

    def start():
        def configure(b):
            b.add_plugin(data_explorer_entry, {})
            b.add_plugin(data_explorer_sql_entry, {})

        return boot(dir_, servers, configure)

    def names(cli):
        listed = cli.builder.plugin_services.get("data-explorer.sources").list()
        return [f"{i.name}->{i.connection}" for i in listed["items"] if i.name == "sql"]

    cli = await start()
    assert names(cli) == ["sql->data-explorer-sql"]
    assert cli.builder.connections.get("data-explorer-sql").settings["file"] == os.path.join(dir_, "plugin-data", "data-explorer-sql", "data.db")
    await admin_creates(cli, dir_, 0)
    cli = await restart(servers, start)
    assert names(cli) == ["sql->data-explorer-sql"]


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# A fresh server and a plugin installed later: empty means the default
# ---------------------------------------------------------------------------------------------------------------------------------------------------


def start_with(dir_, servers, *entries):
    def configure(b):
        b.add_plugin(databases_entry, {})
        for e in entries:
            b.add_plugin(e, {})

    return boot(dir_, servers, configure)


async def test_empty_means_the_default_on_a_fresh_server(dir_, servers):
    with open(file(dir_, "connections.json"), "w", encoding="utf-8") as f:
        json.dump({"format": 1, "items": [sqlite(dir_, "a")], "defaults": {"sql": "a"}, "upgraded": []}, f)
    cli = await start_with(dir_, servers, messaging_entry)
    assert opened(cli) == ["a"]
    assert stored_settings(dir_, "messaging").get("database", "") == ""


async def test_empty_means_the_default_for_a_plugin_installed_after_the_upgrade(dir_, servers):
    seed(dir_, existing=["databases"])
    cli = await start_with(dir_, servers)
    await admin_creates(cli, dir_, 0)
    cli = await restart(servers, lambda: start_with(dir_, servers, messaging_entry))
    assert opened(cli) == ["later-sql"]
    assert stored_settings(dir_, "messaging").get("database", "") == ""
    assert "messaging" in cli.builder.connections.upgraded()


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# A database added in code keeps its name
# ---------------------------------------------------------------------------------------------------------------------------------------------------


async def test_a_plugin_that_resolved_to_a_database_added_in_code_never_moves_when_a_stored_connection_of_the_same_name_is_attempted(dir_, servers):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    seed(dir_, existing=["databases", "messaging"], settings={"messaging": {"database": "app"}})

    def start():
        def configure(b):
            b.add_plugin(databases_entry, {"configure": lambda d: d.add_database("app", QdMigrationDatabaseOptions(sqlite_connection(db)))})
            b.add_plugin(messaging_entry, {})

        return boot(dir_, servers, configure)

    cli = await start()
    connections = cli.builder.connections
    assert connections.get("app").origin == "code"
    with pytest.raises(QdConnectionError) as err:
        await connections.create(QdConnectionInput(name="app", type="sqlite", settings={"file": file(dir_, "other.db")}))
    assert err.value.code == "exists"
    again = await restart(servers, start)
    assert again.builder.connections.get("app").origin == "code"
    assert [c for c in again.builder.connections.list(type="sqlite")["items"] if c.origin == "stored"] == []
    db.close()


async def test_a_database_added_in_code_is_a_connection_also_when_it_is_mounted_from_code_before_any_plugin_of_the_server(dir_, servers):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    cli = create_qd_server(QdServerOptions(data_dir=dir_, allow_anonymous_admin=True))
    servers.append(cli)
    cli.mount_plugin(QdDatabasesBuilder().add_database("app", QdMigrationDatabaseOptions(sqlite_connection(db))).set_console_dir(False).build())
    await cli.server_plugins.ready()
    connections = cli.builder.connections
    assert connections.get("app").origin == "code"
    with pytest.raises(QdConnectionError) as err:
        await connections.create(QdConnectionInput(name="app", type="sqlite", settings={"file": file(dir_, "other.db")}))
    assert err.value.code == "exists"
    db.close()


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# none is a value of every connection setting
# ---------------------------------------------------------------------------------------------------------------------------------------------------


def test_none_is_accepted_by_every_connection_setting_optional_or_not():
    from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition

    for optional in (True, False, None):
        decl = QdConfigConnectionDeclaration(kind="sql", **({} if optional is None else {"optional": optional}))
        assert validate_qd_config_value(QdConfigSettingDefinition(key="x", type="connection", connection=decl), "none") is None
    assert validate_qd_config_value(QdConfigSettingDefinition(key="x", type="connection", connection=QdConfigConnectionDeclaration(kind="sql")), "default") is not None


async def test_the_connections_choice_provider_offers_none_with_the_label_of_the_setting_first(dir_, servers):
    from qodalis_server_abstractions.config import QdConfigChoiceRequest

    cli = create_qd_server(QdServerOptions(data_dir=dir_, allow_anonymous_admin=True))
    servers.append(cli)
    await cli.server_plugins.ready()
    await cli.builder.connections.create(QdConnectionInput(name="a", type="sqlite", settings={"file": file(dir_, "a.db")}))

    class Caller:
        def has_permission(self, _p):
            return True

    async def ask(params):
        items, _total = await cli.builder.choices.list("connections", QdConfigChoiceRequest(params=params, caller=Caller()))
        return items

    plain = await ask({"kind": "sql"})
    assert [i.value for i in plain] == ["a"]
    with_none = await ask({"kind": "sql", "none": "None (in memory)"})
    assert [(i.value, i.label) for i in with_none] == [("none", "None (in memory)"), ("a", "a")]


def test_every_plugin_that_takes_a_connection_offers_none_with_its_own_wording():
    for entry in (content_entry, site_entry, messaging_entry, flows_entry, jobs_entry, reports_entry, tasks_entry, events_database_entry, data_explorer_entry,
                  events_rabbitmq_entry, cache_redis_entry, databases_entry):
        connection_settings = [s for s in entry.settings() if s.type == "connection"]
        assert connection_settings
        for setting in connection_settings:
            assert setting.connection.optional is True, setting.key
            assert (setting.connection.none_label or "").startswith("None"), setting.key


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The upgrade record
# ---------------------------------------------------------------------------------------------------------------------------------------------------


def make_secrets(root: str) -> QdSecrets:
    return QdSecrets(
        store=JsonFileSecretStore(os.path.join(root, "secrets.json")),
        keys=load_secret_keys({"QD_SECRETS_KEY": (bytes([7]) * 32).hex()}, root, allow_generated=False), logger=LOGGER,
    )


class Rig:
    pass


rigs: list[Rig] = []


@pytest.fixture(autouse=True)
def _stop_rigs():
    yield
    for r in rigs:
        r.stop()
    rigs.clear()


async def rig(root: str, stored: dict[str, dict[str, Any]]) -> Rig:
    os.makedirs(root, exist_ok=True)
    secrets = make_secrets(root)
    await secrets.start()
    connections = QdConnections(store=JsonFileConnectionStore(os.path.join(root, "connections.json")), secrets=secrets, logger=LOGGER, data_dir=root)
    await connections.start()
    store = InMemoryConfigStore()
    for id_, values in stored.items():
        if values:
            await store.write(id_, "settings", values)
    r = Rig()
    r.secrets, r.connections, r.store = secrets, connections, store
    r.stop = lambda: (connections.stop(), secrets.stop())
    rigs.append(r)
    return r


async def test_a_record_of_the_first_format_is_read_as_empty_a_development_install_upgrades_again(dir_):
    with open(file(dir_, "connections.json"), "w", encoding="utf-8") as f:
        json.dump({"format": 1, "items": [], "defaults": {}, "upgraded": ["messaging", "databases"]}, f)
    r = await rig(dir_, {})
    assert r.connections.upgraded() == []
    await r.connections.mark_upgraded("messaging")
    assert r.connections.upgraded() == ["messaging"]
    with open(file(dir_, "connections.json"), encoding="utf-8") as f:
        assert json.load(f)["upgraded"][0] == "format:2"
    r.stop()
    again = await rig(dir_, {})
    assert again.connections.upgraded() == ["messaging"]


async def test_the_defaults_are_chosen_once_after_the_upgrade_a_later_connection_is_a_default_only_when_it_is_the_first_of_its_kind(dir_):
    r = await rig(dir_, {})
    await r.connections.create(QdConnectionInput(name="one", type="sqlite", settings={"file": file(dir_, "one.db")}), promote=False)
    assert r.connections.default_of("sql") is None
    await r.connections.settle_upgrade()
    assert r.connections.default_of("sql").name == "one"
    assert r.connections.upgrade_settled() is True
    await r.connections.create(QdConnectionInput(name="two", type="sqlite", settings={"file": file(dir_, "two.db")}), promote=False)
    # settled: the same call now promotes like any create (a plugin installed later converting its old settings)
    assert r.connections.default_of("sql").name == "one"


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# Whether a plugin predates connections is decided for the whole server
# ---------------------------------------------------------------------------------------------------------------------------------------------------


def test_a_data_folder_that_did_not_exist_is_empty_or_holds_only_what_the_feature_writes_is_fresh_any_other_file_means_the_server_existed(dir_):
    d = file(dir_, "snap")
    assert server_existed_before(d) is False
    os.mkdir(d)
    assert server_existed_before(d) is False
    for f in ("connections.json", "secrets.json", "secrets.key", "secrets-usage.json"):
        with open(os.path.join(d, f), "w", encoding="utf-8") as fh:
            fh.write("{}")
    assert server_existed_before(d) is False
    with open(os.path.join(d, "plugin-settings.json"), "w", encoding="utf-8") as fh:
        fh.write("{}")
    assert server_existed_before(d) is True


async def test_a_fresh_server_every_plugin_is_new_and_nothing_the_feature_wrote_can_make_the_next_start_see_an_existing_one(dir_, servers):
    def start():
        def configure(b):
            b.add_plugin(databases_entry, {})
            b.add_plugin(messaging_entry, {})

        return boot(dir_, servers, configure)

    cli = await start()
    await admin_creates(cli, dir_, 0)
    for n in range(2):
        cli = await restart(servers, start)
        assert opened(cli) == ["later-sql"], f"start {n + 2}"
        assert stored_settings(dir_, "messaging").get("database", "") == ""
    assert server_existed_before(dir_) is True


async def test_an_existing_server_an_in_memory_plugin_stays_in_memory_for_good_the_marker_is_written_after_the_settle_step(dir_, servers):
    seed(dir_, settings={"unrelated": {"x": 1}}, connections=[sqlite(dir_, "a")])

    def start():
        def configure(b):
            b.add_plugin(databases_entry, {})
            b.add_plugin(messaging_entry, {})

        return boot(dir_, servers, configure)

    cli = await start()
    assert stored_settings(dir_, "messaging").get("database") == "none"
    with open(file(dir_, "connections.json"), encoding="utf-8") as f:
        assert any(e.startswith("era:") for e in json.load(f)["upgraded"])
    await admin_creates(cli, dir_, 0)
    again = await restart(servers, start)
    assert opened(again) == []
    assert stored_settings(dir_, "messaging").get("database") == "none"


async def test_a_plugin_first_seen_after_the_marker_is_new_empty_recorded(dir_, servers):
    seed(dir_, settings={"unrelated": {"x": 1}})
    cli = await boot(dir_, servers, lambda b: b.add_plugin(databases_entry, {}))
    await admin_creates(cli, dir_, 0)
    cli = await restart(servers, lambda: start_with(dir_, servers, messaging_entry))
    assert opened(cli) == ["later-sql"]
    assert stored_settings(dir_, "messaging").get("database", "") == ""
    assert "messaging" in cli.builder.connections.upgraded()


async def test_a_stop_before_the_marker_repeats_the_decision_and_a_fresh_server_stays_fresh(dir_):
    # existing server: the start wrote the upgrade record of one plugin and stopped before the settle step
    seed(dir_, settings={"unrelated": {"x": 1}})
    first = QdConnections(store=JsonFileConnectionStore(file(dir_, "connections.json")), secrets=None, logger=LOGGER, data_dir=dir_)
    await first.start()
    assert first.decide_era(server_existed_before(dir_)) is True
    await first.mark_upgraded("messaging")
    first.stop()
    assert server_existed_before(dir_) is True
    second = QdConnections(store=JsonFileConnectionStore(file(dir_, "connections.json")), secrets=None, logger=LOGGER, data_dir=dir_)
    await second.start()
    assert second.decide_era(server_existed_before(dir_)) is True
    second.stop()
    # fresh server: the first write carries the marker; what the stopped start wrote of the feature does not matter
    fresh = file(dir_, "fresh-dir")
    os.mkdir(fresh)
    f1 = QdConnections(store=JsonFileConnectionStore(os.path.join(fresh, "connections.json")), secrets=None, logger=LOGGER, data_dir=fresh)
    await f1.start()
    assert f1.decide_era(server_existed_before(fresh)) is False
    await f1.mark_upgraded("messaging")
    f1.stop()
    with open(os.path.join(fresh, "secrets.key"), "w", encoding="utf-8") as fh:
        fh.write("k")
    assert server_existed_before(fresh) is False
    f2 = QdConnections(store=JsonFileConnectionStore(os.path.join(fresh, "connections.json")), secrets=None, logger=LOGGER, data_dir=fresh)
    await f2.start()
    assert f2.decide_era(server_existed_before(fresh)) is False
    f2.stop()


# ---------------------------------------------------------------------------------------------------------------------------------------------------
# The step itself: twice, and a stop after every single write
# ---------------------------------------------------------------------------------------------------------------------------------------------------


def sections_for(entry: Any) -> list[QdConfigSectionDefinition]:
    return [QdConfigSectionDefinition(id="settings", title="s", settings=entry.settings())]


# id, entry, the old stored settings
DECLS = [
    ("databases", databases_entry, {"dialect": "sqlite", "connectionString": "shared.db", "name": "main", "migrationsFolder": "m"}),
    ("cache-redis", cache_redis_entry, {"url": "redis://h:6379/1", "keyPrefix": "p:"}),
    ("messaging", messaging_entry, {}),
    ("tasks", tasks_entry, {"timeZone": "UTC"}),
    ("events-database", events_database_entry, {}),
]


async def run_all(r: Rig, root: str, wrap: Any = None) -> None:
    for id_, entry, _stored in DECLS:
        sections = sections_for(entry)
        provider = QdStoredConfigProvider(id=id_, title=id_, sections=copy.deepcopy(sections))
        await provider.attach_store(r.store)
        connections = r.connections
        originals = {"create": connections.create, "mark_upgraded": connections.mark_upgraded}
        if wrap is not None:
            real_update = provider.update

            async def update(*a, _real=real_update, **k):
                return await wrap(lambda: _real(*a, **k))

            async def create(*a, _real=originals["create"], **k):
                return await wrap(lambda: _real(*a, **k))

            async def mark(i, _real=originals["mark_upgraded"]):
                return await wrap(lambda: _real(i))

            provider.update = update
            connections.create = create
            connections.mark_upgraded = mark
        try:
            await upgrade_plugin_settings(
                plugin_id=id_, provider=provider, sections=sections, code_options={}, connections=connections, secrets=r.secrets,
                data_dir=os.path.join(root, "plugin-data"), logger=LOGGER,
            )
        finally:
            connections.create = originals["create"]
            connections.mark_upgraded = originals["mark_upgraded"]
    await r.connections.settle_upgrade()


async def state_of(r: Rig) -> dict[str, Any]:
    settings = {id_: (await r.store.read(id_, "settings")).values for id_, _e, _s in DECLS}
    return {
        "settings": settings,
        "connections": [[c.name, c.type, c.is_default] for c in r.connections.list()["items"]],
        "upgraded": sorted(r.connections.upgraded()),
    }


async def test_the_step_leaves_an_explicit_value_in_every_connection_setting_of_every_plugin_and_the_old_keys_gone(dir_):
    root = file(dir_, "once")
    r = await rig(root, {id_: s for id_, _e, s in DECLS})
    await run_all(r, root)
    s = await state_of(r)
    assert s["settings"]["databases"] == {"connection": "main", "migrationsFolder": "m"}
    assert s["settings"]["cache-redis"] == {"connection": "cache-redis", "keyPrefix": "p:"}
    assert s["settings"]["messaging"] == {"database": "none"}
    assert s["settings"]["tasks"] == {"timeZone": "UTC", "database": "none"}
    assert s["settings"]["events-database"] == {"database": "main"}
    assert s["upgraded"] == sorted(id_ for id_, _e, _s in DECLS)


async def test_the_step_run_twice_changes_nothing(dir_):
    root = file(dir_, "twice")
    r = await rig(root, {id_: s for id_, _e, s in DECLS})
    await run_all(r, root)
    once = json.dumps(await state_of(r))
    await run_all(r, root)
    assert json.dumps(await state_of(r)) == once


async def test_two_plugins_that_shared_one_old_value_share_one_connection_and_both_keep_it_when_another_one_appears(dir_):
    # Python has no users-postgres plugin: two declarations of the same shape (a connection string moved into one postgres connection) stand for it
    shared = "postgres://u:pw@h:5432/app"
    pg_sections = [QdConfigSectionDefinition(id="settings", title="s", settings=[
        __import__("qodalis_server_abstractions.config", fromlist=["QdConfigSettingDefinition"]).QdConfigSettingDefinition.of({
            "key": "connection", "type": "connection", "connection": {"types": ["postgres"], "optional": True, "legacy": {"from": "connectionString", "type": "postgres"}}})])]
    two = [
        ("databases", sections_for(databases_entry), {"dialect": "postgres", "connectionString": shared, "name": "main"}),
        ("users-postgres", pg_sections, {"connectionString": shared}),
    ]
    r = await rig(dir_, {id_: s for id_, _sec, s in two})
    for id_, sections, _s in two:
        provider = QdStoredConfigProvider(id=id_, title=id_, sections=copy.deepcopy(sections))
        await provider.attach_store(r.store)
        await upgrade_plugin_settings(plugin_id=id_, provider=provider, sections=sections, code_options={}, connections=r.connections, secrets=r.secrets,
                                      data_dir=dir_, logger=LOGGER)
    await r.connections.settle_upgrade()

    async def target(id_: str) -> str:
        return str((await r.store.read(id_, "settings")).values.get("connection"))

    assert await target("databases") == "main"
    assert await target("users-postgres") == "main"
    assert r.connections.resolve("main").connection_string == shared
    await r.connections.create(QdConnectionInput(name="later-pg", type="postgres", settings={"host": "later", "database": "d", "username": "u"}))
    assert await target("databases") == "main"
    assert await target("users-postgres") == "main"


class Stopped(Exception):
    pass


async def test_a_stop_after_any_single_write_then_a_rerun_ends_where_an_uninterrupted_run_ends(dir_):
    stored = {id_: s for id_, _e, s in DECLS}
    ref = await rig(file(dir_, "ref"), stored)
    writes = [0]

    async def count(fn):
        writes[0] += 1
        return await fn()

    await run_all(ref, file(dir_, "ref"), count)
    want = json.dumps(await state_of(ref))
    ref.stop()
    assert writes[0] > 4
    for stop_at in range(1, writes[0] + 1):
        root = file(dir_, f"stop-{stop_at}")
        first = await rig(root, stored)
        snapshot = file(dir_, f"snap-{stop_at}")
        seen = [0]
        kept: list[dict[str, Any]] = []

        async def wrap(fn, seen=seen, kept=kept, root=root, snapshot=snapshot, first=first, stop_at=stop_at):
            if kept:
                raise Stopped("process stopped")
            out = await fn()
            seen[0] += 1
            if seen[0] == stop_at:
                shutil.copytree(root, snapshot)
                kept.append({id_: (await first.store.read(id_, "settings")).values for id_, _e, _s in DECLS})
                raise Stopped("process stopped")
            return out

        try:
            await run_all(first, root, wrap)
        except Exception:  # noqa: BLE001
            pass
        first.stop()
        assert kept, f"write {stop_at} happened"
        # The process is gone: the folder is what the stop left (paths in the records still point at it)
        shutil.rmtree(root)
        shutil.copytree(snapshot, root)
        second = await rig(root, kept[0])
        await run_all(second, root)
        assert json.dumps(await state_of(second)) == want, f"a stop after write {stop_at}"
        second.stop()
