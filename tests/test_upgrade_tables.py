"""The 3.1.0 first start renames the ``Qcli<Base>`` tables of a database written by 3.0.0 (``tests/fixtures/upgrade/sqlite-3.0.0.sql``: the
real sources of every plugin applied by 3.0.0's runner, plus a few rows) with their indexes, rewrites the migration history, the config provider ids
and the stored event sources, and does it once."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from qodalis_server_content.migrations import content_migrations, table_names as content_names
from qodalis_server_data_explorer.saved_queries.sql_store import saved_queries_migrations
from qodalis_server_databases import (
    QdMigrationDatabaseOptions,
    QdMigrationRunner,
    QdMigrationRunOptions,
    QdTableRenameConflict,
    sqlite_connection,
)
from qodalis_server_databases.config_store import config_store_migrations
from qodalis_server_databases.outbox import outbox_migrations
from qodalis_server_databases.scheduled_events import scheduled_events_migrations
from qodalis_server_events_database.transport import events_migrations, table_names as events_names
from qodalis_server_flows.sql_store import flows_migrations, table_names as flows_names
from qodalis_server_jobs.definitions.sql_store import jobs_migrations, table_names as jobs_names
from qodalis_server_messaging.migrations import messaging_migrations, table_names as messaging_names
from qodalis_server_reports.migrations import reports_migrations, table_names as reports_names
from qodalis_server_tasks.sql_store import tasks_migrations

DUMP = Path(__file__).parent / "fixtures" / "upgrade" / "sqlite-3.0.0.sql"


def database(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.isolation_level = None
    return conn


def written_by_3_0_0(tmp_path: Path) -> Path:
    path = tmp_path / "server.db"
    conn = database(path)
    conn.executescript(DUMP.read_text(encoding="utf-8"))
    conn.close()
    return path


def runner_for(conn: sqlite3.Connection, **options) -> QdMigrationRunner:
    opts = QdMigrationDatabaseOptions(sqlite_connection(conn), **options)
    r = QdMigrationRunner("main", opts)
    r.add_source(config_store_migrations("QdConfig"))
    r.add_source(outbox_migrations(opts))
    r.add_source(scheduled_events_migrations())
    r.add_source(jobs_migrations(jobs_names()))
    r.add_source(flows_migrations(flows_names()))
    r.add_source(tasks_migrations())
    r.add_source(content_migrations(content_names()))
    r.add_source(messaging_migrations(messaging_names()))
    r.add_source(reports_migrations(reports_names()))
    r.add_source(events_migrations(events_names()))
    r.add_source(saved_queries_migrations())
    return r


def tables(conn: sqlite3.Connection) -> list[str]:
    return sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))


async def test_a_3_0_0_database_is_renamed_with_its_rows_indexes_and_history_and_no_migration_runs_again(tmp_path):
    path = written_by_3_0_0(tmp_path)
    conn = database(path)
    before = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables(conn)}
    old_indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert any("Qcli" in t for t in before) and not any(t.startswith("Qd") for t in before)

    run = await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))

    # the rename carried the history over, so no migration of 3.0.0 ran again; what came after 3.0.0 runs once: the flows steps 12 (the scope of a flow) and 13 (recipe)
    assert run.status == "succeeded" and [(a["source"], a["id"]) for a in run.applied] == [("qd-flows", "12"), ("qd-flows", "13")]
    after = tables(conn)
    assert not [t for t in after if t.startswith("Qcli")]
    counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in after}
    renamed = {t.replace("Qcli", "Qd", 1): n for t, n in before.items()}
    renamed["QdMigrationRuns"] += 1  # the start itself is a run
    renamed["QdMigrations"] += 2  # the two flows steps it applied
    assert renamed == counts
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert not [i for i in indexes if "Qcli" in i] and "IX_QdEvents_CreatedAt" in indexes
    assert {i.replace("Qcli", "Qd") for i in old_indexes} <= indexes
    sources = {r[0] for r in conn.execute('SELECT DISTINCT "Source" FROM "QdMigrations"')}
    assert sources and all(s.startswith("qd-") for s in sources)
    # the flows of a 3.0.0 database end at step 13, and a second start finds nothing to do
    flows_steps = {r[0] for r in conn.execute('SELECT "Id" FROM "QdMigrations" WHERE "Source" = ?', ("qd-flows",))}
    assert {"12", "13"} <= flows_steps
    again = await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert again.status == "succeeded" and again.applied == []
    conn.close()


async def test_the_stored_names_inside_rows_follow(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))

    config = {(r[0], r[1]) for r in conn.execute('SELECT "Provider", "Section" FROM "QdConfig"')}
    assert config == {("qd.secrets", "items"), ("qd.data-sources", "items"), ("app", "general")}
    assert dict(conn.execute('SELECT "Id", "Source" FROM "QdEvents"').fetchall()) == {
        "e1": "qd/core", "e2": "qodalis-server-plugin-flows", "e3": "third-party",
    }
    assert conn.execute('SELECT "Source" FROM "QdEventGroups"').fetchone()[0] == "qodalis-server-plugin-jobs"
    runs = conn.execute('SELECT "Applied" FROM "QdMigrationRuns"').fetchall()
    assert runs and not any("qcli-" in (r[0] or "") for r in runs)
    conn.close()


async def test_a_second_start_changes_nothing(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    def snapshot() -> list[str]:  # every table but the log of runs, which gains the run itself
        return [line for line in conn.iterdump() if "QdMigrationRuns" not in line]

    first = snapshot()
    run = await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert run.applied == [] and snapshot() == first
    conn.close()


async def test_a_custom_table_prefix_is_left_alone(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    before = tables(conn)
    r = QdMigrationRunner("main", QdMigrationDatabaseOptions(sqlite_connection(conn), table_prefix="Acme"))
    r.add_source(jobs_migrations(jobs_names("Acme")))
    await r.up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert [t for t in tables(conn) if t in before] == before  # every Qcli table is still there
    assert "AcmeJobDefinitions" in tables(conn) and "QdJobDefinitions" not in tables(conn)
    conn.close()


async def test_a_host_that_owns_the_schema_renames_nothing(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    before = tables(conn)
    r = QdMigrationRunner("main", QdMigrationDatabaseOptions(sqlite_connection(conn), owns_schema=True))
    r.add_source(jobs_migrations(jobs_names()))
    await r.status()
    assert tables(conn) == before
    conn.close()


async def test_both_tables_present_stops_and_names_both(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    conn.execute('CREATE TABLE "QdJobDefinitions" ("Id" TEXT)')
    with pytest.raises(QdTableRenameConflict) as err:
        await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert "QcliJobDefinitions" in str(err.value) and "QdJobDefinitions" in str(err.value)
    assert "QcliJobDefinitions" in tables(conn)  # nothing was renamed
    assert not [t for t in tables(conn) if t == "QdEvents"]
    conn.close()


async def test_a_rename_interrupted_halfway_resumes_at_the_next_start(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    conn.execute('ALTER TABLE "QcliMigrations" RENAME TO "QdMigrations"')  # as if the first start died after one table
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert not [t for t in tables(conn) if t.startswith("Qcli")]
    conn.close()


def put_3_0_0_rows(conn: sqlite3.Connection) -> None:
    """Rows 3.0.0 wrote that hold a renamed name: a flow (trigger filter on an event source, a runner grant of ``dashboard:install``, a definition), a scheduled
    event, a queued event and settings that grant ``dashboard:install``."""
    now = "2026-12-28T10:00:00.000Z"
    conn.execute(
        'INSERT INTO "QcliFlows" ("Id","Name","Title","Description","Enabled","DraftJson","DraftRevision","DraftChanged","TriggerType","TriggerEvent","TriggerFilter",'
        '"MaxConcurrentRuns","Overlap","MaxQueued","Origin","OriginSource","Missing","EnabledBySource","CreatedAt","UpdatedAt","RunnersJson") '
        "VALUES ('f1','on-flows','On flows','',1,?,1,0,'event','a:b',?,1,'skip',0,'code','qodalis-cli-server-plugin-flows',0,0,?,?,?)",
        ('{"filter":"event.source == \'qcli/flows\'"}', "event.source == 'qcli/core'", now, now, '{"permissions":["dashboard:install","jobs:read"]}'),
    )
    conn.execute('INSERT INTO "QcliFlowVersions" ("FlowId","Version","DefinitionJson","PublishedAt") VALUES (\'f1\',1,?,?)',
                 ('{"nodes":[{"filter":"event.source.startsWith(\'qodalis-cli-server-plugin-\')"}],"runners":{"permissions":["dashboard:*"]}}', now))
    conn.execute('INSERT INTO "QcliScheduledEvents" ("Id","Type","Source","DataJson","AudienceJson","Hops","NotBefore","RequestedAt","CreatedAt") VALUES (\'s1\',\'t\',\'qcli/core\',\'{}\',\'{}\',0,?,?,?)',
                 (now, now, now))
    conn.execute('INSERT INTO "QcliEventOutbox" ("Id","Type","DataJson","AudienceJson","OptionsJson","CreatedAt") VALUES (\'o1\',\'t\',\'{}\',\'{}\',?,?)',
                 ('{"source":"qodalis-cli-server-plugin-jobs"}', now))
    conn.execute('INSERT INTO "QcliConfig" ("Provider","Section","Version","Data","UpdatedAt") VALUES (\'custom\',\'perms\',1,?,?)',
                 ('{"values":{"permissions":["dashboard:install","logs:read"]}}', now))


async def test_flows_events_and_grants_that_hold_an_old_name_are_rewritten_once(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    put_3_0_0_rows(conn)
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))

    flow = conn.execute('SELECT "TriggerFilter","DraftJson","OriginSource","RunnersJson" FROM "QdFlows"').fetchone()
    # the trigger filter and the draft's text are what an author wrote: they stay; the runners' grants and the origin follow
    assert flow == ("event.source == 'qcli/core'", '{"filter":"event.source == \'qcli/flows\'"}', "qodalis-server-plugin-flows", '{"permissions":["console:install","jobs:read"]}')
    version = conn.execute('SELECT "DefinitionJson" FROM "QdFlowVersions"').fetchone()[0]
    assert "qodalis-cli-server-plugin-" in version and '"console:*"' in version  # a filter inside the definition is author text
    assert conn.execute('SELECT "Source" FROM "QdScheduledEvents"').fetchone()[0] == "qd/core"
    assert conn.execute('SELECT "OptionsJson" FROM "QdEventOutbox"').fetchone()[0] == '{"source":"qodalis-server-plugin-jobs"}'  # only the source key follows
    assert '"console:install"' in conn.execute('SELECT "Data" FROM "QdConfig" WHERE "Provider" = \'custom\'').fetchone()[0]
    first = [line for line in conn.iterdump() if "QdMigrationRuns" not in line]
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert [line for line in conn.iterdump() if "QdMigrationRuns" not in line] == first
    conn.close()


async def test_status_and_runs_only_read_and_do_not_rename_a_3_0_0_database(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    before = [line for line in conn.iterdump()]
    runner = runner_for(conn)
    await runner.status()
    await runner.runs()
    assert [line for line in conn.iterdump()] == before
    assert any(t.startswith("Qcli") for t in tables(conn)) and not any(t.startswith("Qd") for t in tables(conn))
    await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert not any(t.startswith("Qcli") for t in tables(conn))
    conn.close()


async def test_a_waiting_outbox_row_keeps_everything_but_its_source_key(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    now = "2026-12-28T10:00:00.000Z"
    options = '{"delayMs":5,"source":"qcli/users","note":"qcli/users","nested":{"source":"qcli/x"}}'
    conn.execute('INSERT INTO "QcliEventOutbox" ("Id","Type","DataJson","AudienceJson","OptionsJson","CreatedAt") VALUES (\'o2\',\'t\',\'{"source":"qcli/users"}\',\'{}\',?,?)', (options, now))
    conn.execute('INSERT INTO "QcliEventOutbox" ("Id","Type","DataJson","AudienceJson","OptionsJson","CreatedAt") VALUES (\'o3\',\'t\',\'{}\',\'{}\',?,?)', ('not json "source" qcli/', now))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    rows = dict(conn.execute('SELECT "Id", "OptionsJson" FROM "QdEventOutbox"').fetchall())
    assert rows["o2"] == '{"delayMs":5,"source":"qd/users","note":"qcli/users","nested":{"source":"qcli/x"}}'
    assert rows["o3"] == 'not json "source" qcli/'
    assert conn.execute('SELECT "DataJson" FROM "QdEventOutbox" WHERE "Id" = \'o2\'').fetchone()[0] == '{"source":"qcli/users"}'
    conn.close()


async def test_a_config_section_under_both_provider_ids_keeps_the_new_one_and_drops_the_old(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    now = "2026-12-28T10:00:00.000Z"
    conn.execute('INSERT INTO "QcliConfig" VALUES (\'qd.secrets\',\'items\',9,\'{"new":"1"}\',?)', (now,))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    rows = conn.execute('SELECT "Provider","Section","Version","Data" FROM "QdConfig" WHERE "Section" = \'items\' ORDER BY "Provider"').fetchall()
    assert rows == [("qd.data-sources", "items", 1, '{"item.main":"{}"}'), ("qd.secrets", "items", 9, '{"new":"1"}')]
    assert not conn.execute('SELECT 1 FROM "QdConfig" WHERE "Provider" LIKE \'qcli.%\'').fetchall()
    conn.close()


async def test_job_definitions_and_versions_get_new_permission_names_by_key_only_and_once(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    now = "2026-12-28T10:00:00.000Z"
    definition = '{"name":"j","permission":"dashboard:install","permissions":["dashboard:*","jobs:read"],"event":"dashboard:x","command":"echo dashboard:install"}'
    conn.execute('INSERT INTO "QcliJobDefinitions" ("Name","DefinitionJson","Revision","Version","CreatedAt","UpdatedAt") VALUES (\'j\',?,1,1,?,?)', (definition, now, now))
    conn.execute('INSERT INTO "QcliJobDefinitionVersions" ("Name","Version","DefinitionJson","SavedAt") VALUES (\'j\',1,?,?)', (definition, now))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    expected = '{"name":"j","permission":"console:install","permissions":["console:*","jobs:read"],"event":"dashboard:x","command":"echo dashboard:install"}'
    assert conn.execute('SELECT "DefinitionJson" FROM "QdJobDefinitions"').fetchone()[0] == expected
    assert conn.execute('SELECT "DefinitionJson" FROM "QdJobDefinitionVersions"').fetchone()[0] == expected
    first = [line for line in conn.iterdump() if "QdMigrationRuns" not in line]
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert [line for line in conn.iterdump() if "QdMigrationRuns" not in line] == first
    conn.close()
