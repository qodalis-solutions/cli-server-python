"""The registered databases: summaries, stats and what happens around a migration run (event, audit entry)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, Literal, Optional

from qodalis_cli_server_abstractions import AuditEntry, CliEventAudience, IAuditStore, ICliEventBus, register_plugin_health

from .config_store import SQL_DIALECT_TITLES

from .runner import CliMigrationDatabaseOptions, CliMigrationError, CliMigrationRun, CliMigrationRunner, CliMigrationRunOptions
from .sources import CliMigrationSource
from .stats import collect_size, collect_stats

logger = logging.getLogger(__name__)

#: The event published after every migration run (audience ``databases:read``).
MIGRATION_RUN_EVENT = "databases:migration-run"

DATABASES_READ = "databases:read"
DATABASES_MIGRATE = "databases:migrate"
DATABASES_QUERY = "databases:query"


class _Opening:
    """The session of a watched connection: opening it tells the health list (ok, or failing when it could not be opened).
    An error inside the ``async with`` body (a bad query) is the caller's and changes nothing."""

    def __init__(self, inner: Any, handle: Any) -> None:
        self._inner = inner
        self._handle = handle

    async def __aenter__(self) -> Any:
        try:
            session = await self._inner.__aenter__()
        except BaseException as exc:
            if self._handle() is not None and isinstance(exc, Exception):
                self._handle().failing(exc)
            raise
        if self._handle() is not None:
            self._handle().ok()
        return session

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._inner.__aexit__(*exc)


class _WatchedConnection:
    """A database's connection as the health list watches it (contract 37): every user of it (the stores of the jobs, flows,
    reports, content and messaging plugins, the events transport, the outbox) is seen, whenever they took the connection:
    the health handle is looked up per session."""

    def __init__(self, connection: Any, handle: Any) -> None:
        self._connection = connection
        self._handle = handle

    def session(self) -> Any:
        return _Opening(self._connection.session(), self._handle)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


@dataclass
class CliSqlConnectionListing:
    """A SQL connection as the list shows it."""

    name: str
    dialect: str
    #: Registered as a live object in code.
    opaque: bool
    #: A runner exists (registered, or opened by a first call).
    opened: bool
    is_default: bool


class CliDatabases:
    """The registered databases: overview, stats, and migration runs with their event and audit entry.

    With the server's connections (:meth:`use_connections`) every SQL connection is a database: :meth:`database` opens a stored one on first use and keeps it,
    a change of the connection closes it, and the databases added in code are listed as opaque connections."""

    def __init__(self) -> None:
        self._runners: dict[str, CliMigrationRunner] = {}
        self._health_handles: dict[str, Any] = {}
        self.event_bus: ICliEventBus | None = None
        self.audit_store: IAuditStore | None = None
        self._event_relay: Any = None
        self._outboxes: dict[str, Any] = {}
        self._connections: Any = None
        self._opener: Optional[Callable[[Any], tuple[Any, Callable[[], Any]]]] = None
        self._health_services: Any = None
        #: The runners opened from stored connections: how to close them.
        self._opened: dict[str, Callable[[], Any]] = {}
        #: The connections service a mounted set announces its databases to (a set mounted from code has no opener: it only lists its databases).
        self._announcer: Any = None
        #: Migration sources a stored connection's runner gets whenever it is (re)opened.
        self._pending_sources: dict[str, list[CliMigrationSource]] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._closing: set["asyncio.Task[None]"] = set()

    # --- the server's connections ---------------------------------------------------------------------------------------------------------------------

    def use_connections(self, connections: Any, open: Callable[[Any], tuple[Any, Callable[[], Any]]]) -> None:  # noqa: A002
        """Opens the server's SQL connections through this service: ``database(name)`` opens a stored one on first use with ``open(resolved)`` (it returns the
        connection and how to close it; it must not wait for the server: a pool connects when first used) and keeps it, a change of the connection closes it
        (the next call opens it again), and the databases added in code are announced as opaque connections."""
        if self._unsubscribe is not None:
            self._unsubscribe()
        self._connections = connections
        self._opener = open
        for runner in self._runners.values():
            self._announce(runner)

        def changed(name: str, change: str) -> None:
            if change in ("updated", "deleted") and name in self._opened:
                self._close_opened(name)

        self._unsubscribe = connections.on_change(changed)

    def announce_to(self, connections: Any) -> None:
        """Lists the databases added in code as connections without opening stored ones (the set was mounted from code, not loaded as the plugin): a stored
        connection of the same name is refused, so a plugin that resolved to the database never moves."""
        self._announcer = connections
        for runner in self._runners.values():
            self._announce(runner)

    def _announce(self, runner: CliMigrationRunner) -> None:
        """A database added in code is listed as an opaque ``sql`` connection of its dialect (no fields: it is a live object)."""
        target = self._connections if self._connections is not None else self._announcer
        if target is None or runner.name in self._opened:
            return
        try:
            target.register_external(runner.name, runner.dialect, "sql", "code", opaque=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("the database %s could not be listed as a connection: %s", runner.name, exc)

    def set_sources(self, name: str, sources: list[CliMigrationSource]) -> None:
        """Sources a stored connection's runner gets when it is opened (and now, when it already is)."""
        self._pending_sources[name] = list(sources)
        runner = self._runners.get(name) if name in self._opened else None
        if runner is not None:
            for source in sources:
                if source.name not in runner.source_names:
                    runner.add_source(source)

    def _close_opened(self, name: str) -> None:
        """Drops the runner opened for a stored connection that changed or went away (its pool is closed in the background)."""
        close = self._opened.pop(name, None)
        self._runners.pop(name, None)
        handle = self._health_handles.pop(name, None)
        if handle is not None:
            handle.unregister()
        outbox = self._outboxes.pop(name, None)
        if outbox is not None:
            outbox.stop()
        if close is None:
            return

        async def run() -> None:
            try:
                result = close()
                if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                    await result
            except Exception as exc:  # noqa: BLE001
                logger.warning("closing the database %s failed: %s", name, exc)

        try:
            task = asyncio.get_running_loop().create_task(run())
        except RuntimeError:  # no loop: a synchronous close
            try:
                result = close()
                if asyncio.iscoroutine(result):
                    result.close()
            except Exception:  # noqa: BLE001
                pass
            return
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _open(self, name: str) -> CliMigrationRunner | None:
        """The runner of a stored connection, opened now.  ``None`` when the connection is not a stored SQL one; raises when the driver fails to open it."""
        if self._connections is None or self._opener is None:
            return None
        resolved = self._connections.resolve(name, kind="sql")
        if resolved is None or resolved.opaque:
            return None
        if not resolved.connection_string:
            raise CliMigrationError(f"the connection {name} has no connection string to open", 500)
        try:
            connection, close = self._opener(resolved)
        except Exception as exc:  # noqa: BLE001
            raise CliMigrationError(f"could not open the database {name}: {exc}", 500) from exc
        runner = CliMigrationRunner(name, CliMigrationDatabaseOptions(connection))
        for source in self._pending_sources.get(name, []):
            runner.add_source(source)
        self._runners[name] = runner
        self._opened[name] = close
        self._watch(runner)
        self._register_health(runner)
        return runner

    def default_name(self) -> str | None:
        """The name of the default SQL connection; without one, the only database there is."""
        if self._connections is not None:
            record = self._connections.default_of("sql")
            if record is not None:
                return record.name
        names = [c.name for c in self.sql_connections()]
        return names[0] if len(names) == 1 else None

    def sql_connections(self) -> list[CliSqlConnectionListing]:
        """Every SQL connection by name, without opening any: the ones registered in code and the runners added directly first, then the stored ones by name."""
        records = {r.name: r for r in (self._connections.list(kind="sql")["items"] if self._connections is not None else [])}
        out: dict[str, CliSqlConnectionListing] = {}
        for runner in self._runners.values():
            if runner.name in self._opened:
                continue
            rec = records.get(runner.name)
            out[runner.name] = CliSqlConnectionListing(runner.name, runner.dialect, True, True, rec is not None and rec.is_default is True)
        for rec in records.values():
            if rec.name not in out:
                out[rec.name] = CliSqlConnectionListing(rec.name, rec.type, rec.opaque is True, rec.name in self._runners, rec.is_default)
        return list(out.values())

    # --- the registered databases ----------------------------------------------------------------------------------------------------------------------

    def set_event_relay(self, relay: Any) -> None:
        """Where the outboxes publish (the server's relay, which raises when the transport refuses); set when the plugin is mounted."""
        self._event_relay = relay

    def outbox_running(self) -> Optional[bool]:
        """Whether this copy relays the event outboxes: ``None`` when there is none, else whether they all run (contract 29.1)."""
        return all(o.is_running for o in self._outboxes.values()) if self._outboxes else None

    def outbox(self, name: str, **options: Any) -> Any:
        """The event outbox of a database (contract section 7): ``enqueue(session, type, data, audience, options)`` writes the event in the caller's transaction and a
        relay publishes it afterwards, in order, from one copy at a time.  The first call adds the migration source ``qcli-events-outbox`` to the database and
        starts the relay."""
        known = self._outboxes.get(name)
        if known is not None:
            return known
        from .outbox import CliEventOutbox

        runner = self.require(name)
        outbox = CliEventOutbox(name, runner, lambda: self._event_relay, on_error=lambda message, *_e: logger.warning("%s", message), **options)
        self._outboxes[name] = outbox
        outbox.start()
        return outbox

    def set_health_services(self, services: Any) -> None:
        """Lists every database as ``databases:<name>`` in the health list (contract 37): ``unknown`` until a session was opened, ``ok``
        after a session was opened, ``failing`` when opening one failed (the connection, not a query that went wrong inside a session)."""
        self._health_services = services
        for runner in self._runners.values():
            self._register_health(runner)

    def _register_health(self, runner: CliMigrationRunner) -> None:
        if runner.name in self._health_handles or self._health_services is None:
            return
        self._health_handles[runner.name] = register_plugin_health(
            self._health_services, f"databases:{runner.name}", f"Database: {runner.name}", SQL_DIALECT_TITLES.get(runner.dialect, runner.dialect),
        )

    def clear_health(self) -> None:
        """Takes the entries out of the health list (the plugin stops)."""
        for handle in self._health_handles.values():
            handle.unregister()
        self._health_handles.clear()

    def dispose(self) -> None:
        """Stops the relays (the server is shutting down)."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self.clear_health()
        for outbox in self._outboxes.values():
            outbox.stop()
        for name in list(self._opened):
            self._close_opened(name)

    def add(self, runner: CliMigrationRunner) -> None:
        if runner.name in self._runners:
            raise ValueError(f"migration database already added: {runner.name}")
        self._runners[runner.name] = runner
        self._watch(runner)
        self._register_health(runner)
        self._announce(runner)

    def _watch(self, runner: CliMigrationRunner) -> None:
        # Every user of the connection is seen, whenever they took it: the handle is looked up per session
        runner.options.connection = _WatchedConnection(runner.options.connection, lambda name=runner.name: self._health_handles.get(name))

    def database(self, name: str | None = None) -> CliMigrationRunner | None:
        """The migration runner of a database: one added in code, or a stored SQL connection opened now (on first call, then kept).  No name: the default
        SQL connection.  ``None`` for an unknown name; raises when the connection's driver cannot open it."""
        target = name or self.default_name()
        if not target:
            return None
        return self._runners.get(target) or self._open(target)

    def require(self, name: str | None = None) -> CliMigrationRunner:
        runner = self.database(name)
        if runner is None:
            raise CliMigrationError(f"unknown database: {name}" if name else "name the database", 404 if name else 400)
        return runner

    @property
    def databases(self) -> list[CliMigrationRunner]:
        return list(self._runners.values())

    async def _summary(self, db: CliMigrationRunner) -> dict[str, Any]:
        base: dict[str, Any] = {"name": db.name, "dialect": db.dialect, "sources": db.source_names}
        try:
            states = await db.status()
            runs, _ = await db.runs(1, 0)
        except Exception as exc:  # noqa: BLE001 - shown on the database
            return {**base, "applied": 0, "pending": 0, "problems": 0, "error": str(exc)}
        summary: dict[str, Any] = {
            **base,
            "applied": sum(1 for s in states if s.status == "applied"),
            "pending": sum(1 for s in states if s.status in ("pending", "failed")),
            "problems": sum(1 for s in states if s.status in ("changed", "missing", "failed")),
        }
        if runs:
            last = runs[0].to_dict()
            summary["lastRun"] = {
                k: last[k] for k in ("id", "direction", "status", "startedAt", "trigger", "finishedAt", "actor", "error")
                if k in last
            }
        size = await collect_size(db.options.connection)
        if size is not None:
            summary["sizeBytes"] = size
        return summary

    async def summary(self, name: str) -> dict[str, Any]:
        """One database's summary (``GET /api/v1/qcli/databases/{db}``)."""
        return await self._summary(self.require(name))

    async def stats(self, name: str) -> dict[str, Any]:
        """Size, connections, load counters and largest tables of a database (``GET /{db}/stats``)."""
        db = self.require(name)
        return await collect_stats(db.name, db.options.connection)

    async def overview(self) -> list[dict[str, Any]]:
        """Every database: applied, pending, problems, the last run and the size (``GET /api/v1/qcli/databases``)."""
        async def one(c: CliSqlConnectionListing) -> dict[str, Any]:
            runner = self._runners.get(c.name)
            if runner is not None:
                return await self._summary(runner)
            return {"name": c.name, "dialect": c.dialect, "sources": [], "applied": 0, "pending": 0, "problems": 0, "opened": False}

        return list(await asyncio.gather(*(one(c) for c in self.sql_connections())))

    async def run(self, name: str, direction: Literal["up", "down"], options: CliMigrationRunOptions) -> CliMigrationRun:
        """Runs up or down on a database, then publishes the event and writes the audit entry."""
        db = self.require(name)
        result = await (db.up(options) if direction == "up" else db.down(options))
        assert isinstance(result, CliMigrationRun)
        run = result
        summary = ", ".join(f"{a['source']}:{a['id']}" for a in run.applied) or "nothing to do"
        if self.event_bus is not None:
            data: dict[str, Any] = {
                "database": name, "run": run.id, "direction": direction, "status": run.status, "count": len(run.applied),
            }
            if run.error:
                data["error"] = run.error
            await self.event_bus.publish(MIGRATION_RUN_EVENT, data, CliEventAudience(permission=DATABASES_READ))
        if self.audit_store is not None:
            try:
                await self.audit_store.log(AuditEntry(
                    event=f"migrations.{direction}",
                    username=run.actor or run.trigger,
                    actor=run.actor,
                    target=f"database:{name}",
                    details=f"{summary}; failed: {run.error}" if run.status == "failed" else summary,
                    properties={"run": run.id, "status": run.status, "trigger": run.trigger, "applied": len(run.applied)},
                ))
            except Exception:  # noqa: BLE001 - the run happened; the audit log is best effort
                logger.exception("could not audit the migration run %s", run.id)
        return run
