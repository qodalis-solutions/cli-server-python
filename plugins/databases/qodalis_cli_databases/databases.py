"""The registered databases: summaries, stats and what happens around a migration run (event, audit entry)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, Optional

from qodalis_cli_server_abstractions import AuditEntry, CliEventAudience, IAuditStore, ICliEventBus

from .runner import CliMigrationError, CliMigrationRun, CliMigrationRunner, CliMigrationRunOptions
from .stats import collect_size, collect_stats

logger = logging.getLogger(__name__)

#: The event published after every migration run (audience ``databases:read``).
MIGRATION_RUN_EVENT = "databases:migration-run"

DATABASES_READ = "databases:read"
DATABASES_MIGRATE = "databases:migrate"
DATABASES_QUERY = "databases:query"


class CliDatabases:
    """The registered databases: overview, stats, and migration runs with their event and audit entry."""

    def __init__(self) -> None:
        self._runners: dict[str, CliMigrationRunner] = {}
        self.event_bus: ICliEventBus | None = None
        self.audit_store: IAuditStore | None = None
        self._event_relay: Any = None
        self._outboxes: dict[str, Any] = {}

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

    def dispose(self) -> None:
        """Stops the relays (the server is shutting down)."""
        for outbox in self._outboxes.values():
            outbox.stop()

    def add(self, runner: CliMigrationRunner) -> None:
        if runner.name in self._runners:
            raise ValueError(f"migration database already added: {runner.name}")
        self._runners[runner.name] = runner

    def database(self, name: str) -> CliMigrationRunner | None:
        return self._runners.get(name)

    def require(self, name: str) -> CliMigrationRunner:
        runner = self._runners.get(name)
        if runner is None:
            raise CliMigrationError(f"unknown database: {name}", 404)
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
        return list(await asyncio.gather(*(self._summary(db) for db in self.databases)))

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
