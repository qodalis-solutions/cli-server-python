"""The databases plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): the server's SQL connections, shown with
their size, load, largest tables and migrations on the Console, in the terminal (``databases``), over MCP and at
``/api/v1/qcli/databases``.  It loads before the plugins that use it (``CLI_PLUGIN_LOAD_ORDER.CORE``) and is shared as the ``databases``
service (``CliDatabases``: ``database(name=None)`` gives the migration runner of any SQL connection, opened on first use).  The setting
``connection`` is the database the migrations folder and "apply on startup" apply to.  In code, ``configure(builder)`` adds the host's
own databases (connections, migration sources); they are listed as opaque connections.  The driver (``asyncpg``, ``aiomysql``,
``pymssql``; ``sqlite3`` comes with Python) comes from the server's environment or the plugins folder.  A host that loads it before the
connections service exists gets the single database of the old settings."""

from __future__ import annotations

import os
import re
import sqlite3
import ssl
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from qodalis_cli_server_abstractions import CLI_PLUGIN_LOAD_ORDER, CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import CliConnectionTesterResult, CliResolvedConnection
from qodalis_cli_server_abstractions.connection_errors import connection_target, describe_connection_error, preflight_connection

from ._ado import mssql_connect_args
from .builder import CliDatabasesBuilder
from .connection import cli_database_name, mssql_connection, mysql_connection, postgres_connection, sqlite_connection
from .lazy_connection import LazySqlConnection
from .runner import CliMigrationDatabaseOptions, CliMigrationRunOptions
from .sources import sql_folder_source

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(id="databases", package="qodalis-cli-server-plugin-databases", title="Databases", icon="🗄️")

#: Before the plugins that keep their data in it.
order = CLI_PLUGIN_LOAD_ORDER.CORE

DIALECTS = ["postgres", "mysql", "mssql", "sqlite"]


def _settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server with connections (code options of the same keys are their defaults; ``configure`` and ``audit_store`` are read from code only)."""
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(
            key="connection", label="Database", type="connection", requires_restart=True,
            description='The database the migrations folder and "apply on startup" apply to; empty: the default SQL connection',
            connection=CliConfigConnectionDeclaration(
                kind="sql", optional=True, none_label="None (needs a connection)", legacy={"from": "connectionString", "typeFrom": "dialect", "typeDefault": "postgres", "nameFrom": "name", "nameDefault": "main"},
            ),
        ),
        CliConfigSettingDefinition(key="migrationsFolder", label="Migrations folder",
                                   description="NNNN_name.up.sql / .down.sql files (relative: the plugin data folder); empty: none",
                                   type="string", default="", validation=CliConfigValidation(max=500), **restart),
        CliConfigSettingDefinition(key="applyOnStartup", label="Apply on startup", description="Pending migrations run when the server starts",
                                   type="boolean", default=False, **restart),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "migrationsFolder": {"placeholder": "migrations"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): one database."""
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="name", label="Name", description="The database in the API, the terminal and the Console",
                                   type="string", default="main",
                                   validation=CliConfigValidation(required=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"), **restart),
        CliConfigSettingDefinition(key="dialect", label="Dialect", type="enum", default="postgres",
                                   validation=CliConfigValidation(options=list(DIALECTS)), **restart),
        CliConfigSettingDefinition(
            key="connectionString", label="Connection",
            description="A connection string (postgres://, mysql://, mssql: Server=...), or the SQLite file "
                        "(relative: the plugin data folder); kept as a secret",
            type="secret", required=True, **restart,
        ),
        CliConfigSettingDefinition(key="migrationsFolder", label="Migrations folder",
                                   description="NNNN_name.up.sql / .down.sql files (relative: the plugin data folder); empty: none",
                                   type="string", default="", validation=CliConfigValidation(max=500), **restart),
        CliConfigSettingDefinition(key="applyOnStartup", label="Apply on startup", description="Pending migrations run when the server starts",
                                   type="boolean", default=False, **restart),
    ]




class CliDriverMissingError(RuntimeError):
    """A database driver package that is not installed."""

    def __init__(self, package: str) -> None:
        super().__init__(f"the {package} driver is not installed (pip install {package} next to the server)")
        #: The package to install (``asyncpg``, ``aiomysql``, ``pymssql``).
        self.package_name = package


def _driver(name: str) -> Any:
    try:
        return __import__(name)
    except ImportError as exc:
        raise CliDriverMissingError(name) from exc


def _sqlite_connection(connection: str, data_dir: str) -> tuple[Any, Callable[[], Any]]:
    path = connection if connection == ":memory:" or os.path.isabs(connection) else os.path.join(data_dir, connection)
    # A SQLite connection's file may sit in a folder nobody made yet (the connections folder of the data folder)
    if path != ":memory:":
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    adapter = sqlite_connection(conn)

    async def close_sqlite() -> None:
        # A statement may still run on the adapter's thread: closing the connection under it would crash the process
        await adapter.drain()
        conn.close()

    return adapter, close_sqlite


def _mssql_connection(connection: str) -> tuple[Any, Callable[[], Any]]:
    """SQL Server from either form of the string (``Server=h,1433;Database=...`` or ``mssql://...``); each session connects on its own."""
    pymssql = _driver("pymssql")
    args = mssql_connect_args(connection)
    return mssql_connection(lambda: pymssql.connect(**args), args["database"] or None), lambda: None


def _mysql_kwargs(connection: str) -> dict[str, Any]:
    url = urlparse(connection)
    from pymysql.constants import CLIENT  # aiomysql's dependency

    kwargs: dict[str, Any] = dict(
        host=url.hostname or "localhost", port=url.port or 3306, user=unquote(url.username or "root"),
        password=unquote(url.password or ""), db=unquote(url.path.lstrip("/")) or None, autocommit=True, client_flag=CLIENT.MULTI_STATEMENTS,
    )
    if (parse_qs(url.query).get("ssl") or [""])[0].lower() in ("true", "1", "require"):
        kwargs["ssl"] = ssl.create_default_context()
    return kwargs


async def open_connection(dialect: str, connection: str, data_dir: str) -> tuple[Any, Callable[[], Any]]:
    """A connection from a dialect and its connection string (or SQLite file), with its close."""
    if dialect == "sqlite":
        return _sqlite_connection(connection, data_dir)
    if dialect == "postgres":
        pool = await _driver("asyncpg").create_pool(connection)
        return postgres_connection(pool, cli_database_name(connection)), pool.close
    if dialect == "mysql":
        aiomysql = _driver("aiomysql")
        pool = await aiomysql.create_pool(**_mysql_kwargs(connection))

        async def close_mysql() -> None:
            pool.close()
            await pool.wait_closed()

        return mysql_connection(pool, cli_database_name(connection)), close_mysql
    if dialect == "mssql":
        return _mssql_connection(connection)
    raise ValueError(f"unknown dialect: {dialect}")


def open_resolved(resolved: CliResolvedConnection, data_dir: str) -> tuple[Any, Callable[[], Any]]:
    """A stored connection opened from the RESOLVED connection (its type and its composed string, whatever dialect form the composer made), without waiting
    for the server: a SQLite file is opened at once, PostgreSQL and MySQL create their pool at the first session, SQL Server connects per session."""
    dialect, connection = resolved.type, resolved.connection_string or ""
    if dialect == "sqlite":
        return _sqlite_connection(connection, data_dir)
    if dialect == "mssql":
        return _mssql_connection(connection)
    if dialect == "postgres":
        _driver("asyncpg")  # not installed: say so now, not at the first session
    elif dialect == "mysql":
        _driver("aiomysql")
        _mysql_kwargs(connection)
    else:
        raise ValueError(f"unknown dialect: {dialect}")
    database = resolved.settings.get("database") if isinstance(resolved.settings.get("database"), str) else cli_database_name(connection)
    lazy = LazySqlConnection(dialect, lambda: open_connection(dialect, connection, data_dir), database or None)
    return lazy, lazy.close


_VERSION_QUERIES = {
    "postgres": "SELECT version() AS v",
    "mysql": "SELECT VERSION() AS v",
    "mssql": "SELECT @@VERSION AS v",
    "sqlite": "SELECT sqlite_version() AS v",
}

_SECRET_KEY = re.compile(r"pass|key|secret|token|connectionstring", re.IGNORECASE)


def sql_connection_tester(dialect: str, data_dir: str) -> Callable[[CliResolvedConnection], Any]:
    """What tries a SQL connection: opens it with the driver, runs ``SELECT 1`` and the dialect's version query, closes it."""

    async def tester(resolved: CliResolvedConnection) -> CliConnectionTesterResult:
        secrets = [
            v for v in (
                resolved.connection_string,
                *(v for k, v in resolved.settings.items() if isinstance(v, str) and len(v) >= 4 and _SECRET_KEY.search(k)),
            ) if v
        ]

        def scrub(text: str) -> str:
            for secret in sorted(secrets, key=len, reverse=True):
                text = text.replace(secret, "••••")
            return text

        if not resolved.connection_string:
            return CliConnectionTesterResult(ok=False, message="this connection has no connection string to open")
        opened: Any = None
        try:
            connection, close = await open_connection(dialect, resolved.connection_string, data_dir)
            opened = close
            version: str | None = None
            async with connection.session() as session:
                await session.query("SELECT 1")
                rows = await session.query(_VERSION_QUERIES[dialect])
                value = rows[0].get("v") if rows else None
                if value is not None:
                    version = str(value).split("\n")[0][:200]
            return CliConnectionTesterResult(ok=True, server_version=version)
        except CliDriverMissingError as exc:
            return CliConnectionTesterResult(ok=False, message=f"the {exc.package_name} package is not installed")
        except Exception as exc:  # noqa: BLE001 - a failure is a result
            # The driver's own error can be empty (a refused connection to localhost): when the host does not answer, say that
            return CliConnectionTesterResult(ok=False, message=scrub(await preflight_connection(resolved) or describe_connection_error(exc, connection_target(resolved), 10)))
        finally:
            if opened is not None:
                try:
                    result = opened()
                    if hasattr(result, "__await__"):
                        await result
                except Exception:  # noqa: BLE001 - the test result is what counts
                    pass

    return tester


def _on_shutdown(context: Any, name: str, fn: Callable[[], Any]) -> None:
    if context.restart is not None and hasattr(context.restart, "on_shutdown"):
        context.restart.on_shutdown(name, fn)


async def create_plugin(context: Any) -> Any:
    connections = context.connections
    if connections is None or not callable(getattr(connections, "list", None)) or not callable(getattr(connections, "register_external", None)):
        return await _create_legacy_plugin(context)
    provider = await context.settings(title="Databases", description="The database the databases plugin migrates", settings=settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    configure = context.options.get("configure")
    add_tester = getattr(context.builder, "add_connection_tester", None)
    if callable(add_tester):
        for dialect in DIALECTS:
            add_tester(dialect, sql_connection_tester(dialect, context.data_dir))

    builder = CliDatabasesBuilder()
    audit_store = context.options.get("audit_store") or context.options.get("auditStore")
    if audit_store is not None:
        builder.set_audit_store(audit_store)

    # An upgrade that failed leaves the old settings stored: the old single database then runs as it did
    legacy_string = str(provider.legacy_value("connectionString") or "").strip()
    legacy_name: str | None = None
    if legacy_string:
        dialect = str(provider.legacy_value("dialect") or "postgres").strip()
        opened, close = await open_connection(dialect, legacy_string, context.data_dir)
        _on_shutdown(context, "databases connection", close)
        legacy_name = str(provider.legacy_value("name") or "main").strip() or "main"
        builder.add_database(legacy_name, CliMigrationDatabaseOptions(opened, apply_on_startup=provider.value("settings", "applyOnStartup") is True))
        folder = text("migrationsFolder")
        if folder:
            builder.add_sql_folder(legacy_name, folder if os.path.isabs(folder) else os.path.join(context.data_dir, folder))
    # ``none`` (or empty with no default): no database to migrate; the plugin still hosts the stored connections the other plugins name
    if callable(configure):
        configure(builder)
    result = builder.build()
    result.databases.use_connections(connections, lambda resolved: open_resolved(resolved, context.data_dir))

    # The migrations folder and "apply on startup" apply to the database the setting names (the default SQL connection when empty)
    target = None if legacy_name else connections.for_setting("connection")
    folder = text("migrationsFolder")
    apply = provider.value("settings", "applyOnStartup") is True
    await result.apply_on_startup()
    if target is not None and (folder or apply):
        source = sql_folder_source(folder if os.path.isabs(folder) else os.path.join(context.data_dir, folder), "app") if folder else None
        if target.opaque:
            # A database added in code: its runner exists already
            runner = result.databases.database(target.name)
            if runner is not None and source is not None and source.name not in runner.source_names:
                runner.add_source(source)
        elif source is not None:
            result.databases.set_sources(target.name, [source])
        if apply:
            run = await result.databases.run(target.name, "up", CliMigrationRunOptions(trigger="startup", wait=True))
            if run.status == "failed":
                raise RuntimeError(f"migrations of {target.name} failed: {run.error}")
    _register(context, result)
    return result


def _register(context: Any, result: Any) -> None:
    context.services.set("databases", result.databases)
    # The flow step databases.query, for the flows plugin (read when it mounts and on server:plugins-changed)
    from .flow_steps import create_databases_flow_steps

    context.services.set("flows.steps:databases", create_databases_flow_steps(lambda: result.databases))
    _on_shutdown(context, "databases", result.databases.dispose)


async def _create_legacy_plugin(context: Any) -> Any:
    """The plugin of a server without the connections service: one database from the old settings (name, dialect, connection string)."""
    provider = await context.settings(title="Databases", description="The database the databases plugin shows and migrates", settings=legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    configure = context.options.get("configure")
    connection = text("connectionString")
    if not connection and not callable(configure):
        return context.needs_configuration(provider.missing_required())
    builder = CliDatabasesBuilder()
    audit_store = context.options.get("audit_store") or context.options.get("auditStore")
    if audit_store is not None:
        builder.set_audit_store(audit_store)
    if connection:
        opened, close = await open_connection(text("dialect") or "postgres", connection, context.data_dir)
        _on_shutdown(context, "databases connection", close)
        name = text("name") or "main"
        builder.add_database(name, CliMigrationDatabaseOptions(opened, apply_on_startup=provider.value("settings", "applyOnStartup") is True))
        folder = text("migrationsFolder")
        if folder:
            builder.add_sql_folder(name, folder if os.path.isabs(folder) else os.path.join(context.data_dir, folder))
    if callable(configure):
        configure(builder)
    result = builder.build()
    await result.apply_on_startup()
    _register(context, result)
    return result
