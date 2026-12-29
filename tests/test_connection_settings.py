"""The ``connection`` setting type with the service: resolution of ``''`` and ``none``, the config API's existence and kind checks, ``resolved``,
``context.connections.for_setting``, the ``connections`` choice provider and the usage a setting reports.

Ported from cli-server-node ``src/__tests__/connection-settings.test.ts``."""

from __future__ import annotations

import pytest

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.connections import CliConnections  # noqa: F401
from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigError, CliConfigSectionDefinition, CliConfigSettingDefinition, cli_config_context
from qodalis_cli_server_abstractions.connections import CliConnectionInput

ADMIN = cli_config_context(None, "api")


@pytest.fixture
async def rig(tmp_path):
    servers = []
    seen: dict = {}

    async def make():
        async def create_plugin(context):
            seen["connections"] = context.connections
            await context.settings(
                id="probe", title="Probe",
                sections=[CliConfigSectionDefinition(id="main", title="Main", settings=[
                    CliConfigSettingDefinition.of({"key": "db", "type": "connection", "connection": {"kind": "sql"}, "requires_restart": True}),
                    CliConfigSettingDefinition.of({"key": "cache", "type": "connection", "connection": {"types": ["redis"], "optional": True}}),
                    CliConfigSettingDefinition.of({"key": "plain", "type": "string"}),
                ])],
            )

        create_plugin.plugin = CliPluginEntryInfo(id="probe", package="acme-probe")
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path), configure=lambda b: b.add_plugin(create_plugin, {})))
        servers.append(cli)
        await cli.server_plugins.ready()
        return cli, seen, cli.builder.connections

    yield make
    for cli in servers:
        if cli.builder.secrets is not None:
            cli.builder.secrets.stop()
        if cli.builder.connections is not None:
            cli.builder.connections.stop()


async def entry_of(cli, key):
    view = await cli.builder.config.get("probe", ADMIN)
    return next(e for e in view["sections"][0]["entries"] if e["key"] == key)


async def set_(cli, changes):
    return await cli.builder.config.update("probe", "main", {"changes": changes}, ADMIN)


def make(name, type_, settings):
    return CliConnectionInput(name=name, type=type_, settings=settings)


async def test_empty_resolves_to_the_default_of_the_declared_kind_and_none_to_nothing(rig):
    cli, seen, connections = await rig()
    assert seen["connections"].for_setting("db") is None
    await connections.create(make("main", "postgres", {"host": "h", "database": "d"}))
    got = seen["connections"].for_setting("db")
    assert (got.name, got.kind) == ("main", "sql")
    assert seen["connections"].for_setting("cache") is None
    await set_(cli, {"cache": "none"})
    assert seen["connections"].for_setting("cache") is None
    # ``none`` is a value of every connection setting, not only the optional ones
    await set_(cli, {"db": "none"})
    assert seen["connections"].for_setting("db") is None


async def test_for_setting_returns_the_named_connection_and_nothing_for_an_unknown_setting(rig):
    cli, seen, connections = await rig()
    await connections.create(make("one", "postgres", {"host": "h", "database": "d"}))
    await connections.create(make("two", "mysql", {"host": "h", "database": "d"}))
    await set_(cli, {"db": "two"})
    got = seen["connections"].for_setting("db")
    assert (got.name, got.type, got.connection_string) == ("two", "mysql", "mysql://h:3306/d")
    assert seen["connections"].for_setting("plain") is None
    assert seen["connections"].for_setting("ghost") is None
    assert seen["connections"].for_setting("db", "nosuchsection") is None


async def test_the_config_api_refuses_an_unknown_name_and_a_connection_of_another_kind(rig):
    cli, _, connections = await rig()
    await connections.create(make("cache", "redis", {"host": "r"}))
    await connections.create(make("main", "postgres", {"host": "h", "database": "d"}))
    with pytest.raises(CliConfigError) as unknown:
        await set_(cli, {"db": "ghost"})
    assert unknown.value.status == 400 and "ghost" in unknown.value.errors["db"]
    with pytest.raises(CliConfigError) as wrong_kind:
        await set_(cli, {"db": "cache"})
    assert wrong_kind.value.status == 400 and ("redis" in wrong_kind.value.errors["db"] or "sql" in wrong_kind.value.errors["db"])
    with pytest.raises(CliConfigError) as wrong_type:
        await set_(cli, {"cache": "main"})
    assert "redis" in wrong_type.value.errors["cache"]
    assert (await set_(cli, {"db": "main"}))["applied"] == ["db"]
    assert (await set_(cli, {"db": ""}))["applied"] == ["db"]


async def test_the_entry_carries_resolved_name_type_is_default(rig):
    cli, _, connections = await rig()
    assert (await entry_of(cli, "db"))["resolved"] is None
    await connections.create(make("a", "postgres", {"host": "h", "database": "d"}))
    await connections.create(make("b", "mysql", {"host": "h", "database": "d"}))
    assert (await entry_of(cli, "db"))["resolved"] == {"name": "a", "type": "postgres", "isDefault": True}
    await set_(cli, {"db": "b"})
    assert (await entry_of(cli, "db"))["resolved"] == {"name": "b", "type": "mysql", "isDefault": False}


async def test_the_choice_provider_connections_honours_kind_and_types_and_marks_the_default(rig):
    cli, _, connections = await rig()
    await connections.create(make("a", "postgres", {"host": "h", "database": "d"}))
    await connections.create(make("b", "mysql", {"host": "h", "database": "d"}))
    await connections.create(make("r", "redis", {"host": "r"}))
    values = lambda out: sorted(c["value"] for c in out["items"])  # noqa: E731
    assert values(await cli.builder.config.choices("connections", {"params": {}}, ADMIN)) == ["a", "b", "r"]
    sql = await cli.builder.config.choices("connections", {"params": {"kind": "sql"}}, ADMIN)
    assert values(sql) == ["a", "b"]
    assert next(c for c in sql["items"] if c["value"] == "a")["badge"] == "default"
    assert "badge" not in next(c for c in sql["items"] if c["value"] == "b")
    assert values(await cli.builder.config.choices("connections", {"params": {"types": "mysql,redis"}}, ADMIN)) == ["b", "r"]


async def test_used_by_lists_the_setting_with_its_requires_restart_for_a_named_use_and_for_the_default(rig):
    cli, _, connections = await rig()
    await connections.create(make("a", "postgres", {"host": "h", "database": "d"}))
    await connections.create(make("b", "postgres", {"host": "h", "database": "d"}))
    use = {"kind": "setting", "provider": "probe", "section": "main", "key": "db", "requiresRestart": True, "implicit": True}
    assert [u.to_json() for u in connections.used_by("a")] == [use]
    assert connections.used_by("b") == []
    await set_(cli, {"db": "b"})
    assert connections.used_by("a") == []
    # a setting that names the connection is an explicit use
    assert [u.to_json() for u in connections.used_by("b")] == [{k: v for k, v in use.items() if k != "implicit"}]


async def test_the_usage_of_a_secret_includes_the_connections_that_point_at_it_or_hold_it(rig):
    cli, _, connections = await rig()
    secrets = cli.builder.secrets
    await secrets.set("shared:pw", "shared-password-1")
    await connections.create(make("a", "postgres", {"host": "h", "database": "d", "password": {"secretRef": "shared:pw"}}))
    await connections.create(make("b", "postgres", {"host": "h", "database": "d", "password": "own-password-12"}))
    assert secrets.usages("shared:pw") == [{"kind": "connection", "connection": "a"}]
    assert secrets.usages("connection:b:password") == [{"kind": "connection", "connection": "b"}]
