"""Fluent builder of the databases plugin."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Sequence

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliModule, CliRoutePermission, IAuditStore, ICliCommandProcessor

from .commands import CliDatabasesCommandProcessor
from .console_page import databases_page
from .controller import create_databases_router
from .databases import DATABASES_READ, DATABASES_MIGRATE, DATABASES_QUERY, CliDatabases
from .runner import CliMigrationDatabaseOptions, CliMigrationRun, CliMigrationRunner, CliMigrationRunOptions
from .sources import CliMigration, CliMigrationSource, code_source, sql_folder_source
from .events import DATABASES_EVENTS

DATABASES_PREFIX = "/api/v1/qcli/databases"

#: The permissions the plugin adds to the server's catalog.
DATABASES_PERMISSION_ENTRIES: list[dict[str, str]] = [
    {"name": DATABASES_READ, "description": "See databases, their stats and migrations", "group": "Databases"},
    {"name": DATABASES_MIGRATE, "description": "Apply and roll back database migrations", "group": "Databases"},
    {"name": DATABASES_QUERY, "description": "Run read-only queries on a connection", "group": "Databases"},
]

_DATABASE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


class _DatabasesModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "databases"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Databases: stats, migrations (status, apply, roll back)"

    @property
    def icon(self) -> str:
        return "🗄️"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


@dataclass
class CliDatabasesPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``."""

    #: The event types the plugin publishes, added to the event catalog when mounted.
    events = DATABASES_EVENTS

    prefix: str
    router: APIRouter
    databases: CliDatabases
    #: The ``databases`` terminal commands, registered when mounted.
    module: CliModule
    #: ``databases:read`` for GET, ``databases:migrate`` for migration runs (enforced on a protected server).
    route_permissions: list[CliRoutePermission] = field(default_factory=list)
    #: ``databases:read`` and ``databases:migrate``, added to the server's permission catalog when mounted.
    permissions: list[dict[str, str]] = field(default_factory=list)
    #: The Console's Databases page (``/qcli/databases``), when its build is there.
    console_pages: list[Any] = field(default_factory=list)
    _startup: list[str] = field(default_factory=list, repr=False)

    @property
    def flow_steps(self) -> Any:
        """The flow steps of this plugin for the flows plugin (shared as ``flows.steps:databases`` when mounted)."""
        from .flow_steps import create_databases_flow_steps

        return {"plugin": "databases", "steps": create_databases_flow_steps(lambda: self.databases)}

    @property
    def dashboard_pages(self) -> list[Any]:
        """Deprecated: use ``console_pages`` (the same list; servers built before the rename read this name)."""
        return self.console_pages

    @dashboard_pages.setter
    def dashboard_pages(self, value: list[Any]) -> None:
        self.console_pages = value

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``databases_*`` and ``migrations_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import DatabasesMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [DatabasesMcpToolProvider(self.databases)]

    @property
    def copy_runs(self) -> dict[str, Any]:
        """What this copy runs of the plugin's background work, for its heartbeat (contract 29.1): the event outbox relays."""
        return {"outbox": self.databases.outbox_running}

    def set_event_relay(self, relay: Any) -> None:
        """Hook called by ``CliServerResult.mount_plugin``: the relay the event outboxes publish through."""
        self.databases.set_event_relay(relay)

    def dispose(self) -> None:
        self.databases.dispose()

    def on_mount(self, server: Any) -> None:
        """Hook called by ``CliServerResult.mount_plugin``: migration runs publish ``databases:migration-run`` on the server's
        event bus, and the shared ``databases`` service is published (as the plugin's own entry does) for the plugins that keep
        their tables in a database of this plugin, e.g. the reports plugin installed from the Plugin store."""
        services = getattr(getattr(server, "builder", None), "plugin_services", None)
        if services is not None and not services.has("databases"):
            services.set("databases", self.databases)
        # The databases added in code are connections under their name, however the set was added (a stored connection of that name is refused); the
        # connections service starts after the first plugins: the set announces itself then
        connections = getattr(getattr(server, "builder", None), "connections", None)
        if connections is not None:
            self.databases.announce_to(connections)
        elif hasattr(server, "code_database_sets"):
            server.code_database_sets.append(self.databases)
        if services is not None:
            # Each database is listed in the health list (``databases:<name>``, contract 37)
            self.databases.set_health_services(services)
        bus = getattr(server, "event_bus", None)
        if self.databases.event_bus is None and bus is not None:
            self.databases.event_bus = bus

    async def apply_on_startup(self) -> list[CliMigrationRun]:
        """Applies the pending migrations of the databases marked ``apply_on_startup``, one after another,
        waiting for another process's run; raises ``RuntimeError`` with the first failure.  Await it before
        the server serves requests (e.g. in the app's lifespan)."""
        runs: list[CliMigrationRun] = []
        for name in self._startup:
            run = await self.databases.run(name, "up", CliMigrationRunOptions(trigger="startup", wait=True))
            runs.append(run)
            if run.status == "failed":
                raise RuntimeError(f"migrations of {name} failed: {run.error}")
        return runs


class CliDatabasesBuilder:
    """The databases plugin: the server's relational databases (PostgreSQL, MySQL, SQL Server, SQLite), their
    stats (size, connections, load, largest tables) and their migrations: versioned schema changes applied under
    a lock, recorded in ``QcliMigrations`` / ``QcliMigrationRuns``, and shown, run and rolled back from the
    Console, the terminal (``databases``), MCP and the API at ``/api/v1/qcli/databases``.

    Example::

        databases = (
            CliDatabasesBuilder()
            .add_database("main", CliMigrationDatabaseOptions(postgres_connection(pool), apply_on_startup=True))
            .add_sql_folder("main", "./migrations")
            .build()
        )
        await databases.apply_on_startup()
        result.mount_plugin(databases)
    """

    def __init__(self) -> None:
        self._databases: list[tuple[str, CliMigrationDatabaseOptions, list[CliMigrationSource]]] = []
        self._audit_store: IAuditStore | None = None
        self._console_dir: str | bool | None = None

    def add_database(self, name: str, options: CliMigrationDatabaseOptions) -> "CliDatabasesBuilder":
        """Registers a database (its name is used in the API, the terminal and the Console)."""
        if not _DATABASE_NAME.match(name or ""):
            raise ValueError(f"invalid database name: {name}")
        if any(n == name for n, _, _ in self._databases):
            raise ValueError(f"migration database already added: {name}")
        self._databases.append((name, options, []))
        return self

    def add_source(self, database: str, source: CliMigrationSource) -> "CliDatabasesBuilder":
        """Adds a source of migrations to a database; sources apply in the order they were added."""
        for name, _, sources in self._databases:
            if name == database:
                sources.append(source)
                return self
        raise ValueError(f"unknown migration database: {database}")

    def add_sql_folder(self, database: str, directory: str, source_name: str = "app") -> "CliDatabasesBuilder":
        """Migrations from ``NNNN_name.up.sql`` / ``.down.sql`` files in ``directory``."""
        return self.add_source(database, sql_folder_source(directory, source_name))

    def add_migrations(self, database: str, source_name: str, migrations: Sequence[CliMigration]) -> "CliDatabasesBuilder":
        """Migrations given in code, as source ``source_name`` (how plugins ship their schema)."""
        return self.add_source(database, code_source(source_name, migrations))

    def set_audit_store(self, store: IAuditStore) -> "CliDatabasesBuilder":
        """Writes every run to the audit log (``migrations.up`` / ``migrations.down``)."""
        self._audit_store = store
        return self

    def set_console_dir(self, directory: str | bool) -> "CliDatabasesBuilder":
        """Where the Console's Databases page is (``@qodalis/console-module-databases``'s build); by default the
        copy inside the package (``console/``).  ``False`` leaves the page out."""
        self._console_dir = directory
        return self

    def set_dashboard_dir(self, directory: str | bool) -> "CliDatabasesBuilder":
        """Deprecated: use :meth:`set_console_dir`."""
        return self.set_console_dir(directory)

    def build(self) -> CliDatabasesPlugin:
        databases = CliDatabases()
        for name, options, sources in self._databases:
            runner = CliMigrationRunner(name, options)
            for source in sources:
                runner.add_source(source)
            databases.add(runner)
        databases.audit_store = self._audit_store
        page = databases_page(self._console_dir)
        return CliDatabasesPlugin(
            prefix=DATABASES_PREFIX,
            router=create_databases_router(databases),
            databases=databases,
            module=_DatabasesModule(CliDatabasesCommandProcessor(databases)),
            route_permissions=[CliRoutePermission(DATABASES_PREFIX, DATABASES_READ, DATABASES_MIGRATE)],
            permissions=list(DATABASES_PERMISSION_ENTRIES),
            console_pages=[page] if page else [],
            _startup=[name for name, options, _ in self._databases if options.apply_on_startup],
        )
