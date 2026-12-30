"""The consumers of connections: the SQL consumers (``database`` is a ``connection`` setting of kind sql), cache-redis and events-rabbitmq (a new
``connection`` setting, then the environment variable, then the default), their upgrade from the old settings, and each plugin without the connections service.

Ported from server-node ``src/__tests__/plugin-connections.test.ts``.  Node's users-postgres rows are not ported: Python has no users-postgres plugin."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_cache_redis import plugin as cache_redis_entry
from qodalis_server_content import plugin as content_entry
from qodalis_server_site import plugin as site_entry
from qodalis_server_data_explorer import plugin as data_explorer_entry
from qodalis_server_databases import plugin as databases_entry
from qodalis_server_events_database import plugin as events_database_entry
from qodalis_server_events_rabbitmq import plugin as events_rabbitmq_entry
from qodalis_server_flows import plugin as flows_entry
from qodalis_server_jobs import plugin as jobs_entry
from qodalis_server_messaging import plugin as messaging_entry
from qodalis_server_reports import plugin as reports_entry
from qodalis_server_abstractions import InMemoryConfigStore
from qodalis_server_abstractions.config import QdConfigSectionDefinition, QdStoredConfigProvider
from qodalis_server_tasks import plugin as tasks_entry
from qodalis_server_users import plugin as users_entry

NOW = "2026-12-28T00:00:00.000Z"


class Log:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    def error(self, *a: Any) -> None: ...


@pytest.fixture
def dir_(tmp_path, monkeypatch):
    monkeypatch.delenv("QD_CACHE_REDIS_URL", raising=False)
    monkeypatch.delenv("QD_RABBITMQ_URL", raising=False)
    monkeypatch.delenv("QD_CACHE_BACKEND", raising=False)
    return str(tmp_path)


@pytest.fixture
def servers():
    made: list[Any] = []
    yield made
    for cli in made:
        try:
            for conn in cli.builder.plugin_services.get("databases").sql_connections() if cli.builder.plugin_services.has("databases") else []:
                pass
            if cli.builder.plugin_services.has("databases"):
                cli.builder.plugin_services.get("databases").dispose()
        except Exception:  # noqa: BLE001
            pass
        if cli.builder.secrets is not None:
            cli.builder.secrets.stop()
        if cli.builder.connections is not None:
            cli.builder.connections.stop()


def file(dir_: str, name: str) -> str:
    return os.path.join(dir_, name)


def sqlite(dir_: str, name: str) -> dict[str, Any]:
    return {"name": name, "type": "sqlite", "kind": "sql", "settings": {"file": file(dir_, f"{name}.db")}, "secrets": {}, "version": 1, "createdAt": NOW, "updatedAt": NOW}


def plain(name: str, type_: str, settings: dict[str, Any]) -> dict[str, Any]:
    return {"name": name, "type": type_, "kind": "sql" if type_ == "postgres" else type_, "settings": settings, "secrets": {}, "version": 1, "createdAt": NOW, "updatedAt": NOW}


def seed(dir_: str, connections: dict[str, Any] | None = None, settings: dict[str, dict[str, Any]] | None = None, existing: list[str] | None = None) -> None:
    """``existing``: the server existed before connections (no era marker yet): an empty setting of every plugin becomes an explicit value.  Without it the
    era marker is recorded: the plugins are new."""
    if connections is not None:
        upgraded = connections.get("upgraded", [] if existing else ["format:2", "era:2026-12-29T00:00:00.000Z"])
        with open(file(dir_, "connections.json"), "w", encoding="utf-8") as f:
            json.dump({"format": 1, "items": connections["items"], "defaults": connections.get("defaults", {}), "upgraded": upgraded}, f)
    for id_ in existing or []:
        os.makedirs(file(dir_, f"plugin-data/{id_}"), exist_ok=True)
    if settings:
        with open(file(dir_, "plugin-settings.json"), "w", encoding="utf-8") as f:
            json.dump({id_: {"settings": {"values": values, "version": 1}} for id_, values in settings.items()}, f)


def stored_settings(dir_: str, id_: str) -> dict[str, Any]:
    with open(file(dir_, "plugin-settings.json"), encoding="utf-8") as f:
        return json.load(f).get(id_, {}).get("settings", {}).get("values", {})


async def boot(dir_: str, servers: list[Any], configure: Any, **extra: Any) -> Any:
    cli = create_qd_server(QdServerOptions(data_dir=dir_, allow_anonymous_admin=True, configure=configure, **extra))
    servers.append(cli)
    await cli.server_plugins.ready()
    return cli


def opened(cli: Any) -> list[str]:
    return [c.name for c in cli.builder.plugin_services.get("databases").sql_connections() if c.opened]


def status(cli: Any, name: str) -> str | None:
    return next((s.to_dict()["status"] for s in cli.server_plugins.states() if s.name == name), None)


# --- the SQL consumers ------------------------------------------------------------------------------------------------------------------------------

SQL = [
    # id, provider, entry, optional, what an empty setting meant, the plugins that come first
    ("content", "content", content_entry, True, "none", [databases_entry, jobs_entry]),
    ("site", "site", site_entry, True, "none", [databases_entry, jobs_entry]),
    ("messaging", "messaging", messaging_entry, True, "none", [databases_entry, jobs_entry]),
    ("jobs", "jobs-definitions", jobs_entry, True, "none", [databases_entry]),
    ("flows", "flows", flows_entry, True, "none", [databases_entry, jobs_entry]),
    ("reports", "reports", reports_entry, True, "none", [databases_entry, jobs_entry]),
    ("tasks", "tasks", tasks_entry, True, "none", [users_entry, databases_entry, jobs_entry]),
    ("events-database", "events-database", events_database_entry, False, "main", [databases_entry]),
]
IDS = [row[0] for row in SQL]


def sql_server(dir_, servers, row, seeded: dict[str, Any]):
    id_, provider, entry, _optional, _empty, before = row
    # The jobs plugin next to it would take the default connection too: it is kept out of the probe
    others = {"jobs-definitions": {"database": "none"}} if jobs_entry in before and id_ != "jobs" else {}
    seed(dir_, seeded.get("connections"), {**others, **seeded.get("settings", {})}, seeded.get("existing"))

    def configure(b):
        for e in before:
            b.add_plugin(e, {"defaultAdminPassword": "rootpass1"} if e is users_entry else {})
        b.add_plugin(entry, {})

    return boot(dir_, servers, configure)


def two(dir_):
    return {"items": [sqlite(dir_, "a"), sqlite(dir_, "b")], "defaults": {"sql": "a"}}


@pytest.mark.parametrize("row", SQL, ids=IDS)
async def test_a_fresh_install_with_a_default_sql_connection_uses_it(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_)})
    assert status(cli, row[0]) == "loaded"
    assert opened(cli) == ["a"]


@pytest.mark.parametrize("row", SQL, ids=IDS)
async def test_a_name_picks_that_connection(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "settings": {row[1]: {"database": "b"}}})
    assert opened(cli) == ["b"]


@pytest.mark.parametrize("row", [r for r in SQL if r[3]], ids=[r[0] for r in SQL if r[3]])
async def test_none_keeps_the_storage_the_plugin_has_without_a_database(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "settings": {row[1]: {"database": "none"}}})
    assert status(cli, row[0]) == "loaded"
    assert opened(cli) == []


@pytest.mark.parametrize("row", [r for r in SQL if r[3]], ids=[r[0] for r in SQL if r[3]])
async def test_an_install_upgraded_from_an_empty_setting_stays_without_a_database_the_value_becomes_none(dir_, servers, row):
    cli = await sql_server(dir_, servers, row, {"connections": two(dir_), "existing": [row[0]], "settings": {row[1]: {"database": ""}}})
    assert opened(cli) == []
    assert stored_settings(dir_, row[1])["database"] == "none"
    assert row[0] in cli.builder.connections.upgraded()


@pytest.mark.parametrize("row", [r for r in SQL if not r[3]], ids=[r[0] for r in SQL if not r[3]])
async def test_upgraded_from_an_empty_setting_it_uses_the_connection_main_its_old_default_name(dir_, servers, row):
    with_main = {"items": [sqlite(dir_, "other"), sqlite(dir_, "main")], "defaults": {"sql": "other"}}
    cli = await sql_server(dir_, servers, row, {"connections": with_main, "existing": [row[0]], "settings": {row[1]: {"database": ""}}})
    assert opened(cli) == ["main"]
    assert stored_settings(dir_, row[1])["database"] == "main"


@pytest.mark.parametrize("row", SQL, ids=IDS)
def test_the_setting_is_a_connection_of_kind_sql_no_longer_a_string(row):
    _id, _provider, entry, optional, empty, _before = row
    setting = next(s for s in entry.settings() if s.key == "database")
    assert setting.type == "connection"
    assert setting.connection.kind == "sql"
    # ``none`` is a value of every connection setting: every one of them is offered by the form
    assert setting.connection.optional is True
    assert setting.connection.legacy["emptyMeans"] == empty
    assert setting.default is None


# --- data explorer saved queries --------------------------------------------------------------------------------------------------------------------


async def explorer(dir_, servers, settings=None, existing=None):
    seed(dir_, two(dir_), {"data-explorer": settings} if settings else None, existing)

    def configure(b):
        b.add_plugin(databases_entry, {})
        b.add_plugin(data_explorer_entry, {})

    cli = await boot(dir_, servers, configure)
    return cli, cli.builder.plugin_services.get("data-explorer.saved-queries")


async def test_data_explorer_a_fresh_install_keeps_saved_queries_in_the_default_database(dir_, servers):
    cli, store = await explorer(dir_, servers)
    assert store.kind == "database"
    await store.ready()
    assert opened(cli) == ["a"]


async def test_data_explorer_a_name_picks_that_connection(dir_, servers):
    cli, store = await explorer(dir_, servers, {"database": "b"})
    await store.ready()
    assert opened(cli) == ["b"]


async def test_data_explorer_none_keeps_them_in_a_file(dir_, servers):
    cli, store = await explorer(dir_, servers, {"database": "none"})
    assert store.kind != "database"
    assert opened(cli) == []


async def test_data_explorer_upgraded_from_an_empty_setting_stays_in_the_file_the_value_becomes_none(dir_, servers):
    _cli, store = await explorer(dir_, servers, {"database": ""}, ["data-explorer"])
    assert store.kind != "database"
    assert stored_settings(dir_, "data-explorer")["database"] == "none"


def test_data_explorer_database_is_a_connection_of_kind_sql_optional():
    setting = next(s for s in data_explorer_entry.settings() if s.key == "database")
    assert setting.type == "connection"
    assert setting.connection.kind == "sql" and setting.connection.optional
    assert setting.connection.legacy["emptyMeans"] == "none"


# --- events-rabbitmq --------------------------------------------------------------------------------------------------------------------------------

SECRET = "a-secret-that-is-at-least-32-characters-long"


class Broker:
    async def connect_robust(self, url):
        raise RuntimeError("not a broker")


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


def rabbit(host: str) -> dict[str, Any]:
    return plain("mq", "rabbitmq", {"host": host})


async def rabbit_server(dir_, servers, connections, settings=None, options=None):
    seed(dir_, connections, settings)

    def configure(b):
        b.add_plugin(databases_entry, {})
        b.add_plugin(events_rabbitmq_entry, {"secret": SECRET, "driver": Broker(), **(options or {})})

    return await boot(dir_, servers, configure, events={"transport": "rabbitmq"})


async def test_rabbitmq_uses_the_connection_the_setting_names_before_the_environment_variable_and_the_default(dir_, servers, rabbit_urls, monkeypatch):
    monkeypatch.setenv("QD_RABBITMQ_URL", "amqp://env-host:5672")
    await rabbit_server(dir_, servers, {"items": [rabbit("default-host"), {**rabbit("chosen-host"), "name": "chosen"}], "defaults": {"rabbitmq": "mq"}},
                        {"events-rabbitmq": {"connection": "chosen"}})
    assert "chosen-host" in rabbit_urls[0]


async def test_rabbitmq_with_no_name_the_environment_variable_wins_over_the_default_connection(dir_, servers, rabbit_urls, monkeypatch):
    monkeypatch.setenv("QD_RABBITMQ_URL", "amqp://env-host:5672")
    await rabbit_server(dir_, servers, {"items": [rabbit("default-host")], "defaults": {"rabbitmq": "mq"}})
    assert "env-host" in rabbit_urls[0]


async def test_rabbitmq_with_no_name_and_no_variable_the_default_connection_is_used(dir_, servers, rabbit_urls):
    await rabbit_server(dir_, servers, {"items": [rabbit("default-host")], "defaults": {"rabbitmq": "mq"}})
    assert "default-host" in rabbit_urls[0]


async def test_rabbitmq_the_old_url_is_moved_into_the_connection_events_rabbitmq_and_the_plugin_connects_to_the_same_broker(dir_, servers, rabbit_urls):
    cli = await rabbit_server(dir_, servers, {"items": []}, {"events-rabbitmq": {"url": "amqp://old-user:old-pass@old-host:5672", "exchange": "x"}})
    record = cli.builder.connections.get("events-rabbitmq")
    assert (record.type, record.kind) == ("rabbitmq", "rabbitmq")
    assert stored_settings(dir_, "events-rabbitmq")["connection"] == "events-rabbitmq"
    assert "url" not in stored_settings(dir_, "events-rabbitmq")
    assert "old-host" in rabbit_urls[0] and "old-user" in rabbit_urls[0]


async def test_rabbitmq_without_a_connection_a_variable_or_a_default_it_is_needs_configuration(dir_, servers, rabbit_urls):
    cli = await rabbit_server(dir_, servers, {"items": []})
    assert status(cli, "events-rabbitmq") == "needs-configuration"
    assert rabbit_urls == []


async def test_rabbitmq_the_delayed_events_database_is_a_sql_connection_setting(dir_, servers, rabbit_urls):
    setting = next(s for s in events_rabbitmq_entry.settings() if s.key == "scheduleDatabase")
    assert setting.type == "connection" and setting.connection.kind == "sql" and setting.connection.optional
    assert setting.connection.legacy["emptyMeans"] == "none"
    cli = await rabbit_server(dir_, servers, {"items": [rabbit("h"), sqlite(dir_, "a"), sqlite(dir_, "b")], "defaults": {"rabbitmq": "mq", "sql": "a"}},
                              {"events-rabbitmq": {"scheduleDatabase": "b"}})
    assert opened(cli) == ["b"]


async def test_rabbitmq_a_fresh_install_with_a_default_sql_connection_keeps_delayed_events_there(dir_, servers, rabbit_urls):
    cli = await rabbit_server(dir_, servers, {"items": [rabbit("h"), sqlite(dir_, "a")], "defaults": {"rabbitmq": "mq", "sql": "a"}})
    assert opened(cli) == ["a"]


async def test_rabbitmq_the_tester_connects_and_closes_scrubs_the_password_and_names_a_missing_driver():
    ok = await events_rabbitmq_entry.rabbitmq_connection_tester(driver=_Pika(None))(
        SimpleNamespace(name="m", type="rabbitmq", kind="rabbitmq", settings={}, connection_string="amqp://u:p@h"))
    assert ok.ok is True
    failed = await events_rabbitmq_entry.rabbitmq_connection_tester(driver=_Pika(RuntimeError("connect ECONNREFUSED amqp://u:hunter2pw@h:5672")))(
        SimpleNamespace(name="m", type="rabbitmq", kind="rabbitmq", settings={"password": "hunter2pw"}, connection_string="amqp://u:hunter2pw@h:5672"))
    assert failed.ok is False and "hunter2pw" not in failed.message

    def missing():
        raise ImportError("No module named 'aio_pika'")

    absent = await events_rabbitmq_entry.rabbitmq_connection_tester(load=missing)(
        SimpleNamespace(name="m", type="rabbitmq", kind="rabbitmq", settings={}, connection_string="amqp://h"))
    assert (absent.ok, absent.message) == (False, "the aio-pika package is not installed")


class _Pika:
    def __init__(self, error):
        self.error = error

    async def connect(self, url, **_kw):
        if self.error:
            raise self.error

        class Conn:
            async def close(self):
                return None

        return Conn()


# --- cache-redis ------------------------------------------------------------------------------------------------------------------------------------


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


def redis_record(name: str, host: str) -> dict[str, Any]:
    return plain(name, "redis", {"host": host})


async def redis_server(dir_, servers, connections, settings=None, options=None):
    seed(dir_, connections, settings)
    return await boot(dir_, servers, lambda b: b.add_plugin(cache_redis_entry, options or {}))


async def test_redis_a_connection_the_setting_names_wins_over_the_variable_and_the_variable_wins_over_the_default(dir_, servers, redis_urls, monkeypatch):
    monkeypatch.setenv("QD_CACHE_REDIS_URL", "redis://env-host:6379")
    await redis_server(dir_, servers, {"items": [redis_record("r1", "default-host"), redis_record("r2", "chosen-host")], "defaults": {"redis": "r1"}},
                       {"cache-redis": {"connection": "r2"}})
    assert "chosen-host" in redis_urls[0]
    redis_urls.clear()
    os.remove(file(dir_, "plugin-settings.json"))
    await redis_server(dir_, servers, {"items": [redis_record("r1", "default-host")], "defaults": {"redis": "r1"}})
    assert "env-host" in redis_urls[0]


async def test_redis_without_a_name_or_a_variable_the_default_redis_connection_is_used(dir_, servers, redis_urls):
    await redis_server(dir_, servers, {"items": [redis_record("r1", "default-host")], "defaults": {"redis": "r1"}})
    assert "default-host" in redis_urls[0]


async def test_redis_the_old_url_is_moved_into_a_connection_named_cache_redis_and_the_plugin_connects_to_the_same_server(dir_, servers, redis_urls):
    cli = await redis_server(dir_, servers, {"items": []}, {"cache-redis": {"url": "redis://:oldpass@old-host:6379/2", "keyPrefix": "p:"}})
    record = cli.builder.connections.get("cache-redis")
    assert (record.type, record.kind, record.is_default) == ("redis", "redis", True)
    stored = stored_settings(dir_, "cache-redis")
    assert stored["connection"] == "cache-redis" and stored["keyPrefix"] == "p:" and "url" not in stored
    assert "old-host:6379" in redis_urls[0] and "oldpass" in redis_urls[0]
    assert status(cli, "cache-redis") == "loaded"


async def test_redis_with_nothing_it_is_needs_configuration(dir_, servers, redis_urls):
    cli = await redis_server(dir_, servers, {"items": []})
    assert status(cli, "cache-redis") == "needs-configuration"
    assert redis_urls == []


async def test_redis_a_live_client_in_code_wins(dir_, servers, redis_urls):
    cli = await redis_server(dir_, servers, {"items": []}, options={"client": object()})
    assert redis_urls == [""]
    assert status(cli, "cache-redis") == "loaded"


async def test_redis_the_tester_sends_ping_gives_the_server_version_scrubs_the_password_and_names_a_missing_driver():
    class Client:
        def __init__(self, fail):
            self.fail = fail

        async def ping(self):
            if self.fail:
                raise RuntimeError("connect ECONNREFUSED redis://:s3cr3t-pass@127.0.0.1:1")
            return True

        async def info(self, section=None):
            return {"redis_version": "7.2.4"}

        async def aclose(self):
            return None

    ok = await cache_redis_entry.redis_connection_tester(lambda url: Client(False))(SimpleNamespace(name="r", type="redis", kind="redis", settings={}, connection_string="redis://h:6379"))
    assert ok.ok is True and ok.server_version == "7.2.4"
    failed = await cache_redis_entry.redis_connection_tester(lambda url: Client(True))(
        SimpleNamespace(name="r", type="redis", kind="redis", settings={"password": "s3cr3t-pass"}, connection_string="redis://:s3cr3t-pass@127.0.0.1:1"))
    assert failed.ok is False and failed.message and "s3cr3t-pass" not in failed.message

    def missing(url):
        raise ImportError("No module named 'redis'")

    absent = await cache_redis_entry.redis_connection_tester(missing)(SimpleNamespace(name="r", type="redis", kind="redis", settings={}, connection_string="redis://h"))
    assert (absent.ok, absent.message) == (False, "the redis package is not installed")


# --- without the connections service ----------------------------------------------------------------------------------------------------------------


async def legacy_context(dir_, id_, stored, options=None, services=None):
    store = InMemoryConfigStore()
    if stored:
        await store.write(id_, "settings", stored)
    known = dict(services or {})
    seen: dict[str, Any] = {"keys": [], "missing": None}

    async def settings(*, settings=None, **_kw):
        seen["keys"] = [s.key for s in settings or []]
        provider = QdStoredConfigProvider(id=id_, title=id_, sections=[QdConfigSectionDefinition(id="settings", title="Settings", settings=settings)])
        await provider.attach_store(store)
        return provider

    def needs_configuration(reason):
        seen["missing"] = list(reason) if isinstance(reason, (list, tuple)) else [reason]
        return None

    ctx = SimpleNamespace(
        plugin_id=id_, options=options or {}, data_dir=dir_, server_data_dir=dir_, logger=Log(), audit=lambda *a, **k: None, notifications=None,
        services=SimpleNamespace(set=lambda k, v: known.__setitem__(k, v), get=known.get, has=lambda k: k in known),
        event_bus=None, restart=SimpleNamespace(), builder=SimpleNamespace(installed_plugins=[]), settings=settings, needs_configuration=needs_configuration, connections=None,
    )
    return ctx, seen


class NoDatabases:
    def database(self, name=None):
        return None


@pytest.mark.parametrize("id_, provider, entry", [("content", "content", content_entry), ("messaging", "messaging", messaging_entry), ("jobs", "jobs-definitions", jobs_entry)],
                         ids=["content", "messaging", "jobs"])
async def test_without_the_service_a_string_database_setting_and_the_old_rule(dir_, id_, provider, entry):
    named, seen = await legacy_context(dir_, provider, {"database": "nope"}, services={"databases": NoDatabases()})
    try:
        result = await entry.create_plugin(named)
    except Exception:  # noqa: BLE001
        result = "raised"
    assert "database" in seen["keys"]
    assert result == "raised" or seen["missing"] is not None or result is None
    empty, _seen = await legacy_context(dir_, provider, {})
    await entry.create_plugin(empty)


async def test_without_the_service_events_database_keeps_its_string_setting_named_database_default_main(dir_):
    ctx, seen = await legacy_context(dir_, "events-database", {}, services={"databases": NoDatabases()})
    await events_database_entry.create_plugin(ctx)
    assert seen["keys"] == ["database", "pollMs", "retentionHours"]
    assert seen["missing"] is not None


async def test_without_the_service_cache_redis_keeps_the_url_setting(dir_, redis_urls):
    ctx, seen = await legacy_context(dir_, "cache-redis", {"url": "redis://legacy-host:6379"})
    await cache_redis_entry.create_plugin(ctx)
    assert seen["keys"] == ["url", "keyPrefix", "mode"]
    assert "legacy-host" in redis_urls[0]


async def test_without_the_service_events_rabbitmq_keeps_the_url_setting(dir_, rabbit_urls):
    ctx, seen = await legacy_context(dir_, "events-rabbitmq", {"url": "amqp://legacy-host:5672", "secret": SECRET})
    await events_rabbitmq_entry.create_plugin(ctx)
    assert seen["keys"] == ["url", "secret", "exchange", "scheduleDatabase", "prefetch"]
    assert "legacy-host" in rabbit_urls[0]
