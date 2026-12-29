"""The names the first start of 3.1.0 rewrites in stored rows, and what it leaves alone: every case of the fixture shared by the three servers
(``fixtures/upgrade/stored-names.json``), through the pure functions and through the real row rewrite."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from qodalis_server_abstractions import previous_names
from qodalis_server_databases import QdMigrationRunOptions

from .test_upgrade_tables import database, runner_for, written_by_3_0_0

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures" / "upgrade" / "stored-names.json").read_text(encoding="utf-8"))


def cases(name: str) -> list[tuple[str, str]]:
    return [(c["input"], c["expected"]) for c in FIXTURE[name]]


@pytest.mark.parametrize(("value", "expected"), cases("source"))
def test_source(value, expected):
    assert previous_names.source(value) == expected


@pytest.mark.parametrize(("value", "expected"), cases("originSource"))
def test_origin_source(value, expected):
    assert previous_names.origin_source(value) == expected


@pytest.mark.parametrize(("value", "expected"), cases("eventType"))
def test_event_type(value, expected):
    assert previous_names.event_type(value) == expected


@pytest.mark.parametrize(("value", "expected"), cases("permission"))
def test_permission(value, expected):
    assert previous_names.permission(value) == expected


@pytest.mark.parametrize(("value", "expected"), cases("configProvider"))
def test_config_provider(value, expected):
    assert previous_names.config_provider(value) == expected


@pytest.mark.parametrize("case", FIXTURE["document"], ids=lambda c: c["name"])
def test_document(case):
    node = json.loads(json.dumps(case["input"]))
    assert previous_names.rewrite_document(node) is True
    assert node == case["expected"]
    assert json.loads(previous_names.rewrite_document_text(json.dumps(case["input"]))) == case["expected"]
    assert previous_names.rewrite_document_text("not json {") == "not json {"
    assert previous_names.rewrite_document_text(json.dumps(case["expected"])) == json.dumps(case["expected"])


NOW = "2026-12-28T10:00:00.000Z"


def put_rows(conn: sqlite3.Connection, value: str, doc: str) -> None:
    """One row per column the rewrite reads; ``value`` goes to the fields that hold a whole name, ``doc`` to the JSON ones."""
    conn.execute(
        'INSERT INTO "QcliFlows" ("Id","Name","Title","Description","Enabled","DraftJson","DraftRevision","DraftChanged","TriggerType","TriggerEvent","TriggerFilter",'
        '"MaxConcurrentRuns","Overlap","MaxQueued","Origin","OriginSource","Missing","EnabledBySource","CreatedAt","UpdatedAt","RunnersJson") '
        "VALUES ('f1','f','F','',1,?,1,0,'event',?,?,1,'skip',0,'code',?,0,0,?,?,?)", (doc, value, doc, value, NOW, NOW, doc),
    )
    conn.execute('INSERT INTO "QcliFlowVersions" ("FlowId","Version","DefinitionJson","PublishedAt") VALUES (\'f1\',1,?,?)', (doc, NOW))
    conn.execute('INSERT INTO "QcliScheduledEvents" ("Id","Type","Source","DataJson","AudienceJson","Hops","NotBefore","RequestedAt","CreatedAt") VALUES (\'s1\',\'t\',?,?,\'{}\',0,?,?,?)',
                 (value, doc, NOW, NOW, NOW))
    conn.execute('INSERT INTO "QcliEventOutbox" ("Id","Type","DataJson","AudienceJson","OptionsJson","CreatedAt") VALUES (\'o1\',\'t\',?,\'{}\',?,?)', (doc, doc, NOW))


async def migrate(tmp_path, value: str, doc: str) -> sqlite3.Connection:
    tmp_path.mkdir(parents=True, exist_ok=True)
    conn = database(written_by_3_0_0(tmp_path))
    put_rows(conn, value, doc)
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    return conn


@pytest.mark.parametrize("raw", FIXTURE["untouched"]["values"])
async def test_untouched_values_stay_exactly_as_they_were_through_the_row_rewrite(tmp_path, raw):
    conn = await migrate(tmp_path, "unchanged", raw)
    one = lambda sql: conn.execute(sql).fetchone()[0]  # noqa: E731
    assert one('SELECT "TriggerFilter" FROM "QdFlows"') == raw
    assert one('SELECT "DataJson" FROM "QdScheduledEvents"') == raw
    assert one('SELECT "DataJson" FROM "QdEventOutbox"') == raw
    assert one('SELECT "OptionsJson" FROM "QdEventOutbox"') == raw
    conn.close()


async def test_every_fixture_case_through_the_row_rewrite(tmp_path):
    for i, (old, new) in enumerate(cases("source")):
        conn = await migrate(tmp_path / f"s{i}", old, "{}")
        assert conn.execute('SELECT "Source" FROM "QdScheduledEvents"').fetchone()[0] == new, old
        conn.close()
    for i, (old, new) in enumerate(cases("eventType")):
        conn = await migrate(tmp_path / f"e{i}", old, "{}")
        assert conn.execute('SELECT "TriggerEvent" FROM "QdFlows"').fetchone()[0] == new, old
        conn.close()
    for i, (old, new) in enumerate(cases("originSource")):
        conn = await migrate(tmp_path / f"o{i}", old, "{}")
        assert conn.execute('SELECT "OriginSource" FROM "QdFlows"').fetchone()[0] == new, old
        conn.close()


async def test_documents_are_rewritten_by_key_in_flows_versions_runners_and_actions(tmp_path):
    case = FIXTURE["document"][0]
    conn = database(written_by_3_0_0(tmp_path))
    put_rows(conn, "x", json.dumps(case["input"]))
    conn.execute('INSERT INTO "QcliFlowActions" VALUES (\'a1\',\'a\',\'A\',\'g\',?,1,?,NULL,?,NULL)', (json.dumps(case["input"]), NOW, NOW))
    conn.execute('INSERT INTO "QcliFlowActions" VALUES (\'a2\',\'b\',\'B\',\'g\',\'not json {"event":"dashboard:x"}\',1,?,NULL,?,NULL)', (NOW, NOW))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    for sql in ('SELECT "DraftJson" FROM "QdFlows"', 'SELECT "RunnersJson" FROM "QdFlows"', 'SELECT "DefinitionJson" FROM "QdFlowVersions"',
                'SELECT "DefinitionJson" FROM "QdFlowActions" WHERE "Id" = \'a1\''):
        assert json.loads(conn.execute(sql).fetchone()[0]) == case["expected"], sql
    assert conn.execute('SELECT "TriggerFilter" FROM "QdFlows"').fetchone()[0] == json.dumps(case["input"])
    assert conn.execute('SELECT "DefinitionJson" FROM "QdFlowActions" WHERE "Id" = \'a2\'').fetchone()[0] == 'not json {"event":"dashboard:x"}'
    conn.close()


async def test_a_flow_event_wait_keeps_its_place_under_the_new_event_type(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    put_rows(conn, "x", "{}")
    conn.execute('INSERT INTO "QcliFlowRuns" ("Id","FlowId","FlowName","FlowVersion","Status","TriggerJson","InputJson","StateJson","CorrelationId","Hops","CancelRequested","CreatedAt") VALUES (\'r1\',\'f1\',\'f\',1,\'waiting\',\'{}\',\'{}\',\'{}\',\'c\',0,0,?)', (NOW,))
    conn.execute('INSERT INTO "QcliFlowEventWaits" ("Id","RunId","StepId","TokenId","Type","MatchJson","CreatedAt") VALUES (\'w1\',\'r1\',\'s\',\'t\',\'dashboard:x\',\'{}\',?)', (NOW,))
    conn.execute('INSERT INTO "QcliFlowEventWaits" ("Id","RunId","StepId","TokenId","Type","MatchJson","CreatedAt") VALUES (\'w2\',\'r1\',\'s\',\'u\',\'job:failed\',\'{"event":"dashboard:x"}\',?)', (NOW,))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    assert [r[0] for r in conn.execute('SELECT "Type" FROM "QdFlowEventWaits" ORDER BY "Id"')] == ["console:x", "job:failed"]
    assert conn.execute('SELECT "MatchJson" FROM "QdFlowEventWaits" WHERE "Id" = \'w2\'').fetchone()[0] == '{"event":"dashboard:x"}'
    conn.close()


async def test_config_providers_and_settings_documents_follow_the_rule(tmp_path):
    conn = database(written_by_3_0_0(tmp_path))
    for provider, section, data in (("qcli.connections", "main", '{"values":{"permissions":["dashboard:*"],"installers":["dashboard:install"]}}'), ("acme.qcli.secrets", "main", "{}")):
        conn.execute('INSERT INTO "QcliConfig" ("Provider","Section","Version","Data","UpdatedAt") VALUES (?,?,1,?,?)', (provider, section, data, NOW))
    await runner_for(conn).up(QdMigrationRunOptions(trigger="startup", wait=True))
    rows = dict(((r[0], r[1]) for r in conn.execute('SELECT "Provider","Data" FROM "QdConfig"')))
    assert {"qd.connections", "acme.qcli.secrets"} <= set(rows) and "qcli.connections" not in rows
    assert json.loads(rows["qd.connections"]) == {"values": {"permissions": ["console:*"], "installers": ["dashboard:install"]}}
    conn.close()


#: Inputs for the abstractions packages and the prefix rule of the Node server's ``previousSource`` (not in the shared fixture): the same output for the same input.
NODE_SOURCE_CASES = [
    ("qodalis-cli-server-abstractions", "qodalis-server-abstractions"),
    ("@qodalis/cli-server-abstractions", "@qodalis/server-abstractions"),
    ("@qodalis/cli-server-abstractions-extra", "@qodalis/server-abstractions-extra"),
    ("@qodalis/cli-server-node", "@qodalis/server-node"),
    ("@qodalis/cli-server-node-extra", "@qodalis/server-node-extra"),
    ("qodalis-cli-server-extra", "qodalis-server-extra"),
    ("@qodalis/cli-server-jobs", "@qodalis/cli-server-jobs"),
    ("qodalis-cli-serverless", "qodalis-serverless"),
    ("Qodalis.Cli", "Qodalis.Server"),
    ("Qodalis.Cli.Plugins.Jobs", "Qodalis.Server.Plugins.Jobs"),
    ("Qodalis.Client", "Qodalis.Client"),
    ("x qcli/users", "x qcli/users"),
]


@pytest.mark.parametrize(("value", "expected"), NODE_SOURCE_CASES)
def test_source_rule_matches_the_node_server(value, expected):
    assert previous_names.source(value) == expected
