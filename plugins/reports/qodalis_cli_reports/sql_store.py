"""The reports store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's connection:
tables ``QcliReport*`` created by the migration source ``qcli-reports``."""

from __future__ import annotations

import asyncio
import json
from typing import Any, List, Optional, Sequence, Tuple

from qodalis_cli_databases import quote_ident, quote_table
from qodalis_cli_databases.connection import CliSqlConnection, CliSqlSession
from qodalis_cli_databases.dialects import TRANSACTION
from qodalis_cli_databases.runner import CliMigrationDatabaseOptions, CliMigrationRunner, CliMigrationRunOptions

from .migrations import reports_migrations, table_names
from .model import ReportError
from .store import Record, ReportsStore

_DEADLOCK_WORDS = ("deadlock", "could not serialize", "serialization failure", "lock wait timeout")
_CONFLICT_WORDS = ("unique", "duplicate", "primary key") + _DEADLOCK_WORDS
_CHUNK = 200


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _load(text: Any, default: Any = None) -> Any:
    if text is None:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class SqlReportsStore(ReportsStore):
    """Needs the schema first: :meth:`ready` applies the migration source ``qcli-reports`` (or let the databases plugin apply
    it: ``store.migration_source``)."""

    kind = "database"

    def __init__(self, connection: CliSqlConnection, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                 tables: Optional[dict[str, str]] = None, runner: Optional[CliMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        #: The tables' migrations, to add to the databases plugin's runner for the database.
        self.migration_source = reports_migrations(self.names, schema)
        self._runner = runner
        self._table_prefix = table_prefix
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            runner = self._runner
            if runner is None:
                runner = CliMigrationRunner("reports", CliMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema))
                runner.add_source(self.migration_source)
            else:
                runner = CliMigrationRunner(runner.name, runner.options)
                runner.add_source(self.migration_source)
            run = await runner.up(CliMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"reports schema: {getattr(run, 'error', '')}")
            self._ready = True

    # -- helpers ----------------------------------------------------------------------------------------------------

    def _t(self, d: str, base: str) -> str:
        return quote_table(d, self.names[base], self.schema)

    @staticmethod
    def _in(values: Sequence[Any]) -> str:
        return ", ".join("?" for _ in values)

    async def _tx(self, fn: Any) -> Any:
        """Runs ``fn`` in a transaction; a deadlock is retried once, a lost race on a key is a 409."""
        for attempt in (1, 2):
            try:
                return await self._tx_once(fn)
            except ReportError:
                raise
            except Exception as exc:  # noqa: BLE001
                message = str(exc).lower()
                if attempt == 1 and any(w in message for w in _DEADLOCK_WORDS):
                    continue
                if any(w in message for w in _CONFLICT_WORDS):
                    raise ReportError(409, "conflict", "the data changed meanwhile, try again") from exc
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _tx_once(self, fn: Any) -> Any:
        async with self.connection.session() as db:
            tx = TRANSACTION[db.dialect]
            await db.exec(tx["begin"])
            try:
                result = await fn(db)
                await db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

    # -- shared settings --------------------------------------------------------------------------------------------

    async def shared_setting(self, key: str, candidate: str) -> Optional[str]:
        """Insert-if-absent, then read back: the unique key makes two processes starting together agree (the loser's insert is ignored)."""
        async def read(db: CliSqlSession) -> Optional[str]:
            d = db.dialect
            rows = await db.query(f"SELECT {quote_ident(d, 'Value')} FROM {self._t(d, 'ReportSettings')} WHERE {quote_ident(d, 'Name')} = ?", [key])
            return rows[0]["Value"] if rows else None

        async with self.connection.session() as db:
            existing = await read(db)
            if existing:
                return existing
            d = db.dialect
            t, k, v = self._t(d, "ReportSettings"), quote_ident(d, "Name"), quote_ident(d, "Value")
            try:
                await db.query(f"INSERT INTO {t} ({k}, {v}) VALUES (?, ?)", [key, candidate])
            except Exception as exc:  # noqa: BLE001 - a lost race on the key: the other process's row wins
                if not any(w in str(exc).lower() for w in ("unique", "duplicate", "primary key")):
                    raise
            return await read(db)

    # -- definitions ------------------------------------------------------------------------------------------------

    @staticmethod
    def _definition(row: Record) -> Record:
        return _load(row["Definition"], {})

    async def list_definitions(self) -> List[Record]:
        async with self.connection.session() as db:
            rows = await db.query(f"SELECT {quote_ident(db.dialect, 'Definition')} FROM {self._t(db.dialect, 'Reports')}")
        return [self._definition(r) for r in rows]

    async def get_definition(self, id_: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT {quote_ident(d, 'Definition')} FROM {self._t(d, 'Reports')} WHERE {quote_ident(d, 'Id')} = ?", [id_])
        return self._definition(rows[0]) if rows else None

    async def save_definition(self, definition: Record, expected_version: Optional[int] = None) -> bool:
        async def run(db: CliSqlSession) -> bool:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "Reports")
            current = await db.query(f"SELECT {q('Version')} FROM {t} WHERE {q('Id')} = ?", [definition["id"]])
            if expected_version is None:
                if current:
                    return False
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in ['Id', 'Title', 'Category', 'Definition', 'Version', 'CreatedAt', 'UpdatedAt', 'UpdatedBy'])}) VALUES ({self._in(range(8))})", [
                    definition["id"], definition["title"], definition.get("category"), _j(definition), int(definition["version"]),
                    definition.get("createdAt"), definition.get("updatedAt"), definition.get("updatedBy")])
                return True
            if not current or int(current[0]["Version"]) != expected_version:
                return False
            await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c in ['Title', 'Category', 'Definition', 'Version', 'CreatedAt', 'UpdatedAt', 'UpdatedBy'])} "
                           f"WHERE {q('Id')} = ? AND {q('Version')} = ?", [
                definition["title"], definition.get("category"), _j(definition), int(definition["version"]), definition.get("createdAt"),
                definition.get("updatedAt"), definition.get("updatedBy"), definition["id"], expected_version])
            return True

        return await self._tx(run)

    async def delete_definition(self, id_: str) -> bool:
        async with self.connection.session() as db:
            d = db.dialect
            t, k = self._t(d, "Reports"), quote_ident(d, "Id")
            exists = await db.query(f"SELECT {k} FROM {t} WHERE {k} = ?", [id_])
            if exists:
                await db.query(f"DELETE FROM {t} WHERE {k} = ?", [id_])
            return bool(exists)

    # -- runs -------------------------------------------------------------------------------------------------------

    @staticmethod
    def _run(row: Record) -> Record:
        return {
            "id": row["Id"], "reportId": row["ReportId"], "reportVersion": int(row["ReportVersion"]), "status": row["Status"],
            "trigger": row["Trigger"], "user": row.get("User"), "params": _load(row["Params"], {}), "timeZone": row["TimeZone"],
            "startedAt": row["StartedAt"], "duration": int(row["Duration"]), "summary": _load(row["Summary"], {}),
            "data": _load(row.get("Data")), "files": _load(row["Files"], []),
        }

    async def save_run(self, run: Record) -> None:
        async def go(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            cols = ["Id", "ReportId", "ReportVersion", "Status", "Trigger", "User", "Params", "TimeZone", "StartedAt", "Duration", "Summary", "Data", "Files"]
            values = [run["id"], run["reportId"], int(run["reportVersion"]), run["status"], run["trigger"], run.get("user"), _j(run["params"]),
                      run["timeZone"], run["startedAt"], int(round(run["duration"])), _j(run["summary"]),
                      None if run.get("data") is None else _j(run["data"]), _j(run["files"])]
            t = self._t(d, "ReportRuns")
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [run["id"]]):
                await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c in cols[1:])} WHERE {q('Id')} = ?", values[1:] + [run["id"]])
            else:
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in cols)}) VALUES ({self._in(cols)})", values)

        await self._tx(go)

    async def update_run(self, id_: str, files: Optional[List[Record]] = None, data: Any = ...) -> None:
        sets: list[str] = []
        values: list[Any] = []
        if files is not None:
            sets.append("Files")
            values.append(_j(files))
        if data is not ...:
            sets.append("Data")
            values.append(None if data is None else _j(data))
        if not sets:
            return
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            await db.query(f"UPDATE {self._t(d, 'ReportRuns')} SET {', '.join(q(c) + ' = ?' for c in sets)} WHERE {q('Id')} = ?", values + [id_])

    async def replace_run(self, run: Record) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            cols = ["ReportVersion", "Status", "Trigger", "User", "Params", "TimeZone", "StartedAt", "Duration", "Summary", "Data", "Files"]
            values = [int(run["reportVersion"]), run["status"], run["trigger"], run.get("user"), _j(run["params"]), run["timeZone"], run["startedAt"],
                      int(round(run["duration"])), _j(run["summary"]), None if run.get("data") is None else _j(run["data"]), _j(run["files"])]
            await db.query(f"UPDATE {self._t(d, 'ReportRuns')} SET {', '.join(q(c) + ' = ?' for c in cols)} WHERE {q('Id')} = ?", values + [run["id"]])

    async def list_work(self, statuses: List[str], limit: int) -> List[Record]:
        if not statuses:
            return []
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ReportRuns')} WHERE {q('Status')} IN ({self._in(statuses)}) ORDER BY {q('StartedAt')}, {q('Id')}", list(statuses))
        # Every dialect pages in Python after a bounded read (the queue stays small)
        return [self._run(r) for r in rows[:limit]]

    async def claim_run(self, id_: str, worker: str) -> bool:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportRuns")
            # One UPDATE decides the winner (the others find the status changed); the row says who it was
            await db.query(f"UPDATE {t} SET {q('Status')} = ?, {q('Worker')} = ? WHERE {q('Id')} = ? AND {q('Status')} = ?", ["running", worker, id_, "queued"])
            rows = await db.query(f"SELECT {q('Status')}, {q('Worker')} FROM {t} WHERE {q('Id')} = ?", [id_])
        return bool(rows) and rows[0]["Status"] == "running" and rows[0].get("Worker") == worker

    async def save_worker(self, worker: Record) -> None:
        async def go(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportWorkers")
            await db.query(f"DELETE FROM {t} WHERE {q('Id')} = ?", [worker["id"]])
            await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in ['Id', 'Formats', 'At'])}) VALUES ({self._in(range(3))})", [worker["id"], _j(worker["formats"]), worker["at"]])

        await self._tx(go)

    async def delete_worker(self, id_: str) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            await db.query(f"DELETE FROM {self._t(d, 'ReportWorkers')} WHERE {quote_ident(d, 'Id')} = ?", [id_])

    async def list_workers(self) -> List[Record]:
        async with self.connection.session() as db:
            rows = await db.query(f"SELECT * FROM {self._t(db.dialect, 'ReportWorkers')}")
        return [{"id": r["Id"], "formats": _load(r["Formats"], []), "at": r["At"]} for r in rows]

    async def get_run(self, id_: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ReportRuns')} WHERE {quote_ident(d, 'Id')} = ?", [id_])
        return self._run(rows[0]) if rows else None

    async def list_runs(self, report_id: str, skip: int, take: int) -> Tuple[List[Record], int]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportRuns")
            total = int((await db.query(f"SELECT COUNT(*) AS n FROM {t} WHERE {q('ReportId')} = ?", [report_id]))[0]["n"])
            # Newest first; the id breaks ties. Every dialect pages in Python after a bounded read (runs per report stay small).
            rows = await db.query(f"SELECT * FROM {t} WHERE {q('ReportId')} = ? ORDER BY {q('StartedAt')} DESC, {q('Id')} DESC", [report_id])
        return [self._run(r) for r in rows[skip:skip + take]], total

    async def delete_runs(self, before: Optional[str] = None, report_id: Optional[str] = None) -> List[str]:
        if before is None and report_id is None:
            return []
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportRuns")
            conds: list[str] = []
            args: list[Any] = []
            if before is not None:
                conds.append(f"{q('StartedAt')} < ?")
                args.append(before)
            if report_id is not None:
                conds.append(f"{q('ReportId')} = ?")
                args.append(report_id)
            where = " OR ".join(conds)
            ids = [r["Id"] for r in await db.query(f"SELECT {q('Id')} FROM {t} WHERE {where}", args)]
            for i in range(0, len(ids), _CHUNK):
                chunk = ids[i:i + _CHUNK]
                await db.query(f"DELETE FROM {t} WHERE {q('Id')} IN ({self._in(chunk)})", chunk)
        return ids

    # -- schedules --------------------------------------------------------------------------------------------------

    @staticmethod
    def _schedule(row: Record) -> Record:
        return {
            "id": row["Id"], "reportId": row["ReportId"], "name": row["Name"], "cron": row["Cron"], "timeZone": row["TimeZone"],
            "params": _load(row["Params"], {}), "formats": _load(row["Formats"], []), "delivery": _load(row.get("Delivery")),
            "enabled": bool(int(row["Enabled"])), "lastRunAt": row.get("LastRunAt"), "lastRunId": row.get("LastRunId"),
            "lastStatus": row.get("LastStatus"), "createdAt": row["CreatedAt"], "updatedAt": row["UpdatedAt"],
        }

    async def list_schedules(self, report_id: Optional[str] = None) -> List[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            t = self._t(d, "ReportSchedules")
            if report_id is None:
                rows = await db.query(f"SELECT * FROM {t}")
            else:
                rows = await db.query(f"SELECT * FROM {t} WHERE {quote_ident(d, 'ReportId')} = ?", [report_id])
        return sorted((self._schedule(r) for r in rows), key=lambda s: (s["createdAt"], s["id"]))

    async def get_schedule(self, id_: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ReportSchedules')} WHERE {quote_ident(d, 'Id')} = ?", [id_])
        return self._schedule(rows[0]) if rows else None

    async def save_schedule(self, schedule: Record) -> None:
        async def go(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportSchedules")
            cols = ["ReportId", "Name", "Cron", "TimeZone", "Params", "Formats", "Delivery", "Enabled", "LastRunAt", "LastRunId", "LastStatus", "CreatedAt", "UpdatedAt"]
            values = [schedule["reportId"], schedule["name"], schedule["cron"], schedule["timeZone"], _j(schedule.get("params") or {}),
                      _j(schedule.get("formats") or []), None if schedule.get("delivery") is None else _j(schedule["delivery"]),
                      int(bool(schedule.get("enabled", True))), schedule.get("lastRunAt"), schedule.get("lastRunId"), schedule.get("lastStatus"),
                      schedule["createdAt"], schedule["updatedAt"]]
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [schedule["id"]]):
                await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c in cols)} WHERE {q('Id')} = ?", values + [schedule["id"]])
            else:
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in ['Id'] + cols)}) VALUES ({self._in(['x'] * (len(cols) + 1))})", [schedule["id"]] + values)

        await self._tx(go)

    async def delete_schedule(self, id_: str) -> bool:
        async with self.connection.session() as db:
            d = db.dialect
            t, k = self._t(d, "ReportSchedules"), quote_ident(d, "Id")
            exists = await db.query(f"SELECT {k} FROM {t} WHERE {k} = ?", [id_])
            if exists:
                await db.query(f"DELETE FROM {t} WHERE {k} = ?", [id_])
            return bool(exists)

    # -- favorites --------------------------------------------------------------------------------------------------

    async def list_favorites(self, user_id: str) -> List[str]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT {quote_ident(d, 'ReportId')} FROM {self._t(d, 'ReportFavorites')} WHERE {quote_ident(d, 'UserId')} = ?", [user_id])
        return [r["ReportId"] for r in rows]

    async def set_favorite(self, user_id: str, report_id: str, favorite: bool) -> None:
        async def go(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ReportFavorites")
            exists = await db.query(f"SELECT {q('UserId')} FROM {t} WHERE {q('UserId')} = ? AND {q('ReportId')} = ?", [user_id, report_id])
            if favorite and not exists:
                await db.query(f"INSERT INTO {t} ({q('UserId')}, {q('ReportId')}) VALUES (?, ?)", [user_id, report_id])
            elif not favorite and exists:
                await db.query(f"DELETE FROM {t} WHERE {q('UserId')} = ? AND {q('ReportId')} = ?", [user_id, report_id])

        await self._tx(go)

    async def delete_favorites(self, report_id: str) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            await db.query(f"DELETE FROM {self._t(d, 'ReportFavorites')} WHERE {quote_ident(d, 'ReportId')} = ?", [report_id])
