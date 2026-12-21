"""The reports plugin's schema as migrations (source ``qcli-reports``), the same tables in every dialect: ``QcliReports``,
``QcliReportRuns``, ``QcliReportSchedules``, ``QcliReportFavorites``, ``QcliReportWorkers`` and ``QcliReportSettings`` (key/value: the link secret shared by every process) (prefix and names are options). Times are kept as the
API's ISO text (fixed width, ``yyyy-MM-ddTHH:mm:ss.fffZ``), so they sort as text and round-trip unchanged."""

from __future__ import annotations

from typing import Optional

from qodalis_cli_databases import CliMigration, CodeSource, code_source, column_exists, quote_ident, quote_table, table_exists
from qodalis_cli_databases.connection import CliSqlSession
from qodalis_cli_server_abstractions import CliTableNameOptions, qcli_table_name

REPORTS_MIGRATION_SOURCE = "qcli-reports"

#: The base name of every table (``Qcli`` + base is the default name).
TABLE_BASES = ("Reports", "ReportRuns", "ReportSchedules", "ReportFavorites", "ReportWorkers", "ReportSettings")

_TYPES = {
    "postgres": {"id": "varchar(64)", "s": "varchar(200)", "title": "varchar(500)", "long": "text", "time": "varchar(32)", "int": "integer", "bool": "integer"},
    "mysql": {"id": "varchar(64)", "s": "varchar(200)", "title": "varchar(500)", "long": "longtext", "time": "varchar(32)", "int": "int", "bool": "int"},
    "mssql": {"id": "nvarchar(64)", "s": "nvarchar(200)", "title": "nvarchar(500)", "long": "nvarchar(max)", "time": "nvarchar(32)", "int": "int", "bool": "int"},
    "sqlite": {"id": "TEXT", "s": "TEXT", "title": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER", "bool": "INTEGER"},
}


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = CliTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qcli_table_name(base, options) for base in TABLE_BASES}


def reports_migrations(names: dict[str, str], schema: Optional[str] = None) -> CodeSource:
    """The plugin's tables as migrations (source ``qcli-reports``)."""

    async def up(db: CliSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def tab(base: str) -> str:
            return quote_table(d, names[base], schema)

        async def create(base: str, columns: list[str], key: list[str]) -> None:
            if await table_exists(db, names[base], schema):
                return
            pk = f"CONSTRAINT {q('PK_' + names[base])} PRIMARY KEY ({', '.join(q(k) for k in key)})"
            await db.exec(f"CREATE TABLE {tab(base)} ({', '.join(columns + [pk])})")

        async def index(base: str, name: str, columns: str) -> None:
            await db.exec(f"CREATE INDEX {q(name + '_' + names[base])} ON {tab(base)} ({columns})")

        def col(name: str, kind: str, null: bool = False) -> str:
            return f"{q(name)} {t[kind]} {'NULL' if null else 'NOT NULL'}"

        await create("Reports", [
            col("Id", "id"), col("Title", "title"), col("Category", "s", True), col("Definition", "long"), col("Version", "int"),
            col("CreatedAt", "time", True), col("UpdatedAt", "time", True), col("UpdatedBy", "s", True),
        ], ["Id"])
        await create("ReportRuns", [
            col("Id", "id"), col("ReportId", "id"), col("ReportVersion", "int"), col("Status", "s"), col("Trigger", "s"), col("User", "s", True),
            col("Params", "long"), col("TimeZone", "s"), col("StartedAt", "time"), col("Duration", "int"), col("Summary", "long"),
            col("Data", "long", True), col("Files", "long"),
        ], ["Id"])
        await index("ReportRuns", "IX_ReportId", q("ReportId"))
        await index("ReportRuns", "IX_StartedAt", q("StartedAt"))
        await create("ReportSchedules", [
            col("Id", "id"), col("ReportId", "id"), col("Name", "title"), col("Cron", "s"), col("TimeZone", "s"), col("Params", "long"),
            col("Formats", "long"), col("Delivery", "long", True), col("Enabled", "bool"), col("LastRunAt", "time", True),
            col("LastRunId", "id", True), col("LastStatus", "s", True), col("CreatedAt", "time"), col("UpdatedAt", "time"),
        ], ["Id"])
        await index("ReportSchedules", "IX_ReportId", q("ReportId"))
        await create("ReportFavorites", [col("UserId", "id"), col("ReportId", "id")], ["UserId", "ReportId"])

    async def down(db: CliSqlSession) -> None:
        for base in reversed(TABLE_BASES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    async def up2(db: CliSqlSession) -> None:
        """Work handed to workers (contract section 18): the claiming process of a run, and the workers' heartbeat."""
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        if not await column_exists(db, names["ReportRuns"], "Worker", schema):
            await db.exec(f"ALTER TABLE {quote_table(d, names['ReportRuns'], schema)} ADD {'' if d == 'mssql' else 'COLUMN '}{q('Worker')} {t['id']} NULL")
        if not await table_exists(db, names["ReportWorkers"], schema):
            await db.exec(f"CREATE TABLE {quote_table(d, names['ReportWorkers'], schema)} ({q('Id')} {t['id']} NOT NULL, {q('Formats')} {t['long']} NOT NULL, "
                          f"{q('At')} {t['time']} NOT NULL, CONSTRAINT {q('PK_' + names['ReportWorkers'])} PRIMARY KEY ({q('Id')}))")

    async def down2(db: CliSqlSession) -> None:
        if await table_exists(db, names["ReportWorkers"], schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, names['ReportWorkers'], schema)}")

    async def up3(db: CliSqlSession) -> None:
        """Settings shared by every process on the database (the link secret): a key/value table."""
        d = db.dialect
        t = _TYPES[d]
        q = lambda name: quote_ident(d, name)  # noqa: E731
        if not await table_exists(db, names["ReportSettings"], schema):
            await db.exec(f"CREATE TABLE {quote_table(d, names['ReportSettings'], schema)} ({q('Name')} {t['id']} NOT NULL, {q('Value')} {t['long']} NOT NULL, "
                          f"CONSTRAINT {q('PK_' + names['ReportSettings'])} PRIMARY KEY ({q('Name')}))")

    async def down3(db: CliSqlSession) -> None:
        if await table_exists(db, names["ReportSettings"], schema):
            await db.exec(f"DROP TABLE {quote_table(db.dialect, names['ReportSettings'], schema)}")

    return code_source(REPORTS_MIGRATION_SOURCE, [CliMigration("1", "reports tables", up, down), CliMigration("2", "work handed to workers", up2, down2),
                                                  CliMigration("3", "shared settings", up3, down3)])
