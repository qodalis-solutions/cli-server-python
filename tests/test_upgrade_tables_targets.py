"""The table rename on every database the suite has: SQLite always, PostgreSQL and MySQL when ``QD_TEST_POSTGRES`` / ``QD_TEST_MYSQL`` are set (SQL
Server: ``QD_TEST_MSSQL``).  A 3.0.0 database is made the way 3.0.0 made it: the jobs, events and config sources under the old prefix and the old
source ids, with a row each."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from qodalis_server_databases import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions, table_exists
from qodalis_server_databases.config_store import config_store_migrations
from qodalis_server_events_database.transport import events_migrations, table_names as events_names
from qodalis_server_jobs.definitions.sql_store import jobs_migrations, table_names as jobs_names

from tests.migrations_targets import TARGETS, drop_prefixed


@pytest.fixture(params=[name for name, _ in TARGETS])
async def target(request):
    connection, close = await dict(TARGETS)[request.param]()
    for prefix in ("Qcli", "Qd"):
        await drop_prefixed(connection, prefix)
    yield connection
    for prefix in ("Qcli", "Qd"):
        await drop_prefixed(connection, prefix)
    await close()


def sources(prefix: str | None):
    jobs, events = jobs_names(prefix), events_names(prefix)
    return [config_store_migrations(f"{prefix or 'Qd'}Config"), jobs_migrations(jobs), events_migrations(events, table_prefix=prefix)]


async def make_3_0_0(connection) -> None:
    """The old prefix, the old source ids; a row in the config, events and event groups tables."""
    runner = QdMigrationRunner("main", QdMigrationDatabaseOptions(connection, table_prefix="Qcli"))
    for s in sources("Qcli"):
        s.name = s.name.replace("qd-", "qcli-", 1)
        runner.add_source(s)
    await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
    async with connection.session() as db:
        now = datetime(2026, 12, 28, 10, 0, 0) if db.dialect == "mysql" else datetime(2026, 12, 28, 10, 0, 0, tzinfo=timezone.utc)
        q = lambda n: {"mysql": f"`{n}`", "mssql": f"[{n}]"}.get(db.dialect, f'"{n}"')  # noqa: E731
        await db.query(f"INSERT INTO {q('QcliConfig')} ({q('Provider')}, {q('Section')}, {q('Version')}, {q('Data')}, {q('UpdatedAt')}) VALUES (?, ?, ?, ?, ?)",
                       ["qcli.secrets", "items", 1, "{}", now])
        await db.query(
            f"INSERT INTO {q('QcliEvents')} ({q('Id')}, {q('Type')}, {q('Source')}, {q('Timestamp')}, {q('DataJson')}, {q('AudienceJson')}, {q('Hops')}, {q('CreatedAt')}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", ["e1", "a:b", "qodalis-cli-server-plugin-flows", "2026-12-28T10:00:00.000Z", "{}", "{}", 0, "2026-12-28T10:00:00.000Z"])


async def test_the_old_prefix_becomes_the_new_one_with_rows_keys_and_indexes(target):
    await make_3_0_0(target)
    runner = QdMigrationRunner("main", QdMigrationDatabaseOptions(target))
    for s in sources(None):
        runner.add_source(s)

    run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))

    assert run.status == "succeeded" and run.applied == []
    async with target.session() as db:
        for old, new in (("QcliJobDefinitions", "QdJobDefinitions"), ("QcliEvents", "QdEvents"), ("QcliConfig", "QdConfig"), ("QcliMigrations", "QdMigrations")):
            assert not await table_exists(db, old) and await table_exists(db, new)
        qd = {"mysql": "`", "mssql": "["}.get(db.dialect, '"')
        end = {"mssql": "]"}.get(db.dialect, qd)
        assert (await db.query(f"SELECT {qd}Source{end} AS s FROM {qd}QdEvents{end}"))[0]["s"] == "qodalis-server-plugin-flows"
        assert (await db.query(f"SELECT {qd}Provider{end} AS p FROM {qd}QdConfig{end}"))[0]["p"] == "qd.secrets"
        assert {r["s"] for r in await db.query(f"SELECT {qd}Source{end} AS s FROM {qd}QdMigrations{end}")} == {"qd-config", "qd-jobs", "qd-events"}
        names = await _key_names(db)
        assert names and not [n for n in names if "Qcli" in n], names


async def _key_names(db) -> list[str]:
    """The names of the constraints and indexes of the ``Qd`` tables."""
    if db.dialect == "postgres":
        rows = await db.query("SELECT indexname AS n FROM pg_indexes WHERE tablename LIKE 'Qd%' AND schemaname = current_schema() "
                              "UNION SELECT conname FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid WHERE t.relname LIKE 'Qd%'")
    elif db.dialect == "mysql":
        rows = await db.query("SELECT DISTINCT INDEX_NAME AS n FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE 'Qd%'")
    elif db.dialect == "mssql":
        rows = await db.query("SELECT i.name AS n FROM sys.indexes i JOIN sys.tables t ON t.object_id = i.object_id WHERE t.name LIKE 'Qd%' AND i.name IS NOT NULL")
    else:
        rows = await db.query("SELECT name AS n FROM sqlite_master WHERE type = 'index' AND tbl_name LIKE 'Qd%' AND sql IS NOT NULL")
    return [r["n"] for r in rows if r["n"] != "PRIMARY"]
