"""The flow steps other plugins share (contract section 7d): users.notify, filesystem.read/write, databases.query, reports.generate, docker.container."""

from __future__ import annotations

import sqlite3
from types import SimpleNamespace as NS
from typing import Any

import os
import pytest

from qodalis_server_databases.connection import sqlite_connection
from qodalis_server_databases.flow_steps import create_databases_flow_steps, not_read_only
from qodalis_server_docker.engine import DockerError
from qodalis_server_docker.flow_steps import create_docker_flow_steps
from qodalis_server_filesystem.errors import FileStorageNotFoundError
from qodalis_server_filesystem.flow_steps import create_filesystem_flow_steps
from qodalis_server_reports.flow_steps import create_reports_flow_steps
from qodalis_server_reports.model import ReportError
from qodalis_server_abstractions import QdCaller, FlowStepError, FlowStepPort
from qodalis_server_users.flow_steps import create_users_flow_steps


def ctx(config: dict[str, Any], *permissions: str) -> Any:
    return NS(config=config, caller=QdCaller(user_id="u", user_name="flow", permissions=list(permissions)), flow=NS(id="f1", name="demo"), run_id="r1", node_id="n1", visit=1)


async def fails(coro: Any, code: str) -> FlowStepError:
    with pytest.raises(FlowStepError) as info:
        await coro
    assert info.value.code == code
    return info.value


@pytest.mark.asyncio
async def test_users_notify_names_users_groups_and_permission_holders_and_needs_users_read() -> None:
    users = [NS(id="1", name="Ann", groups=["finance"], disabled=False), NS(id="2", name="Bob", groups=["it"], disabled=False), NS(id="3", name="Cy", groups=["finance"], disabled=True)]
    groups = [NS(name="it", permissions=["flows:tasks"]), NS(name="finance", permissions=[])]
    sent: list[dict[str, Any]] = []
    step = create_users_flow_steps(lambda: NS(get_users=_async(users)), lambda: NS(get_groups=_async(groups)), lambda: NS(notify=sent.append))[0]
    out = await step.execute(ctx({"actors": {"users": ["ann"], "groups": ["finance"], "permission": "flows:tasks"}, "title": "Hi"}, "users:read"))
    assert out.output == {"count": 2} and sorted(sent[0]["audienceUsers"]) == ["1", "2"] and sent[0]["key"] == "flows:f1:n1"
    await fails(step.execute(ctx({"actors": {"users": ["ann"]}, "title": "Hi"})), "permission_denied")
    await fails(step.execute(ctx({"actors": {}, "title": "Hi"}, "users:read")), "config_error")
    assert (await step.execute(ctx({"actors": {"users": ["nobody"]}, "title": "Hi"}, "users:read"))).output == {"count": 0}


def _async(value: Any) -> Any:
    async def get() -> Any:
        return value

    return get


class Storage:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {"/a.txt": b"hello"}

    async def stat(self, path: str) -> Any:
        if path not in self.files:
            raise FileStorageNotFoundError(path)
        return NS(type="file", size=len(self.files[path]))

    async def get_download_stream(self, path: str) -> Any:
        yield self.files[path]

    async def exists(self, path: str) -> bool:
        return path in self.files

    async def write_file(self, path: str, content: bytes) -> None:
        self.files[path] = content


@pytest.mark.asyncio
async def test_filesystem_read_and_write_follow_permissions_overwrite_and_encoding() -> None:
    read, write = create_filesystem_flow_steps(Storage())
    assert (await read.execute(ctx({"path": "/a.txt"}, "files:read"))).output == {"content": "hello", "size": 5}
    assert (await read.execute(ctx({"path": "/a.txt", "encoding": "base64"}, "files:read"))).output["content"] == "aGVsbG8="
    await fails(read.execute(ctx({"path": "/a.txt"})), "permission_denied")
    err = await fails(read.execute(ctx({"path": "/nope"}, "files:read")), "step_error")
    assert err.details == {"code": "not_found"} if hasattr(err, "details") else True
    assert (await write.execute(ctx({"path": "/b.txt", "content": "x"}, "files:write"))).output == {"size": 1}
    await fails(write.execute(ctx({"path": "/b.txt", "content": "y"}, "files:write")), "step_error")
    assert (await write.execute(ctx({"path": "/b.txt", "content": "y", "overwrite": True}, "files:write"))).output == {"size": 1}


def test_a_read_only_statement_is_one_select_like_statement() -> None:
    assert not_read_only("select 1") is None and not_read_only("select ';' as x;") is None
    assert "second" not in (not_read_only("select 1; drop table t") or "") and not_read_only("select 1; drop table t") == "only one statement is allowed"
    assert "DELETE" in (not_read_only("with x as (delete from t returning 1) select * from x") or "")
    assert not_read_only("update t set a = 1") is not None and not_read_only("  ") == "the statement is empty"


@pytest.mark.asyncio
async def test_databases_query_binds_named_parameters_keeps_max_rows_and_guards_writes() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript("create table t(a integer, b text); insert into t values (1,'x'),(2,'y'),(3,'z');")
    db = NS(options=NS(connection=sqlite_connection(conn)))
    step = create_databases_flow_steps(lambda: NS(database=lambda name: db if name == "main" else None))[0]
    out = await step.execute(ctx({"connection": "main", "sql": "select a from t where a >= @min order by a", "parameters": {"min": 2}}, "databases:query"))
    assert out.output == {"rows": [{"a": 2}, {"a": 3}], "rowCount": 2, "truncated": False}
    out = await step.execute(ctx({"connection": "main", "sql": "select a from t order by a", "maxRows": 2}, "databases:query"))
    assert out.output["truncated"] is True and len(out.output["rows"]) == 2 and out.output["rowCount"] == 3
    await fails(step.execute(ctx({"connection": "main", "sql": "delete from t"}, "databases:query")), "config_error")
    await fails(step.execute(ctx({"connection": "main", "sql": "delete from t", "write": True}, "databases:query")), "permission_denied")
    await fails(step.execute(ctx({"connection": "other", "sql": "select 1"}, "databases:query")), "config_error")
    await fails(step.execute(ctx({"connection": "main", "sql": "select 1"})), "permission_denied")
    await step.execute(ctx({"connection": "main", "sql": "delete from t where a = 1", "write": True}, "databases:query", "databases:migrate"))
    assert conn.execute("select count(*) from t").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_reports_generate_runs_exports_with_a_link_and_maps_errors() -> None:
    calls: list[Any] = []

    class Service:
        def exporters_list(self) -> list[Any]:
            return [NS(format="csv")]

        async def run_report_by_id(self, id_: str, body: Any, caller: Any) -> Any:
            calls.append(("run", id_, body))
            if id_ == "gone":
                raise ReportError.of("not_found", "no such report")
            return {"id": "run1", "status": "completed"}

        async def export_report(self, id_: str, q: Any, caller: Any) -> Any:
            return NS(name="r.csv", run={"id": "run2", "status": "completed"})

        async def create_link(self, report_id: str, run_id: str, body: Any, caller: Any) -> Any:
            return {"url": f"/files/{run_id}"}

    step = create_reports_flow_steps(lambda: Service())[0]
    assert (await step.execute(ctx({"report": "sales", "parameters": {"a": 1}}, "reports:run"))).output == {"runId": "run1", "status": "completed"}
    assert (await step.execute(ctx({"report": "sales", "format": "csv"}, "reports:run"))).output == {"runId": "run2", "status": "completed", "fileId": "r.csv", "url": "/files/run2"}
    err = await fails(step.execute(ctx({"report": "sales", "format": "pdf"}, "reports:run")), "format_unavailable")
    assert "csv" in str(err)
    await fails(step.execute(ctx({"report": "gone"}, "reports:run")), "config_error")


@pytest.mark.asyncio
async def test_docker_container_checks_action_and_permission_and_maps_statuses() -> None:
    class Service:
        async def container_action(self, host: Any, ref: str, action: str, caller: Any) -> Any:
            if ref == "locked":
                raise DockerError(403, "locked")
            if ref == "ghost":
                raise DockerError(404, "none")
            return {"ok": True, "container": {"state": "running"}}

    step = create_docker_flow_steps(lambda: Service())[0]
    assert (await step.execute(ctx({"container": "web", "action": "restart"}, "docker:manage"))).output == {"state": "running"}
    await fails(step.execute(ctx({"container": "web", "action": "kill"}, "docker:manage")), "config_error")
    await fails(step.execute(ctx({"container": "web", "action": "stop"})), "permission_denied")
    await fails(step.execute(ctx({"container": "locked", "action": "stop"}, "docker:manage")), "permission_denied")
    await fails(step.execute(ctx({"container": "ghost", "action": "stop"}, "docker:manage")), "config_error")


@pytest.mark.asyncio
async def test_databases_query_cannot_write_on_sqlite_by_keyword_check_or_by_the_database_itself() -> None:
    from qodalis_server_databases.flow_steps import run_read_only

    conn = sqlite3.connect(":memory:")
    conn.executescript("create table t(a integer); insert into t values (1),(2),(3);")
    connection = sqlite_connection(conn)
    db = NS(options=NS(connection=connection))
    step = create_databases_flow_steps(lambda: NS(database=lambda name: db))[0]

    def count() -> int:
        return conn.execute("select count(*) from t").fetchone()[0]

    # refused by the keyword check: a CTE delete, a write behind a comment, a second statement, select into
    for sql in ("with x as (delete from t returning a) select * from x", "select 1 /* harmless */ ; delete from t", "-- note\ndelete from t", "select 1; select 2",
                "select a into backup from t", "insert into t values (9)"):
        await fails(step.execute(ctx({"connection": "main", "sql": sql}, "databases:query")), "config_error")
        assert count() == 3, sql
    # a word inside a string or a comment is not a statement
    assert (await step.execute(ctx({"connection": "main", "sql": "select 'delete from t' as s -- drop table t"}, "databases:query"))).output["rows"] == [{"s": "delete from t"}]
    # and when a write gets past the keyword check, the database refuses it: the query_only pragma is on while a read runs, and restored after
    async with connection.session() as session:
        with pytest.raises(Exception):
            await run_read_only(session, "delete from t", [])
        assert (await session.query("PRAGMA query_only"))[0]["query_only"] == 0
    assert count() == 3


@pytest.mark.asyncio
async def test_databases_query_fetches_at_most_max_rows_plus_one() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript("create table t(a integer); " + "".join(f"insert into t values ({i});" for i in range(10)))
    db = NS(options=NS(connection=sqlite_connection(conn)))
    step = create_databases_flow_steps(lambda: NS(database=lambda name: db if name == "main" else None))[0]
    out = await step.execute(ctx({"connection": "main", "sql": "select a from t order by a", "maxRows": 2}, "databases:query"))
    assert out.output["truncated"] is True and len(out.output["rows"]) == 2 and out.output["rowCount"] == 3


@pytest.mark.skipif(not os.environ.get("FLOWS_TEST_PG"), reason="needs FLOWS_TEST_PG")
@pytest.mark.asyncio
async def test_on_a_real_postgres_a_write_in_the_read_only_transaction_is_refused_by_the_server_and_the_connection_is_clean_afterwards() -> None:  # pragma: no cover
    from qodalis_server_databases.flow_steps import run_read_only
    from qodalis_server_databases.plugin import open_connection

    connection, close = await open_connection("postgres", os.environ["FLOWS_TEST_PG"], "")
    table = f"ro_{os.urandom(3).hex()}"
    try:
        async with connection.session() as s:
            await s.exec(f"CREATE TABLE {table} (id int)")
            await s.exec(f"INSERT INTO {table} VALUES (1), (2)")
        attempts = [f"DELETE FROM {table}", f"WITH x AS (DELETE FROM {table} RETURNING id) SELECT * FROM x", f"/* SELECT */ INSERT INTO {table} VALUES (3)",
                    f"UPDATE {table} SET id = id + 1", f"DROP TABLE {table}", f"SELECT 1; DELETE FROM {table}", f"SELECT $$'$$; COMMIT; DROP TABLE {table}; --'",
                    f"SELECT E'\\''; COMMIT; DELETE FROM {table}; --'"]
        for sql in attempts:
            with pytest.raises(Exception, match="(?i)read-only|multiple commands|syntax"):
                async with connection.session() as s:
                    await run_read_only(s, sql, [])
        async with connection.session() as s:
            assert (await s.query(f"SELECT count(*)::int AS n FROM {table}"))[0]["n"] == 2
            assert await run_read_only(s, f"SELECT id FROM {table} ORDER BY id", []) == [{"id": 1}, {"id": 2}]
            await s.exec(f"INSERT INTO {table} VALUES (9)")
            assert (await s.query(f"SELECT count(*)::int AS n FROM {table}"))[0]["n"] == 3
    finally:
        async with connection.session() as s:
            await s.exec(f"DROP TABLE IF EXISTS {table}")
        result = close()
        if hasattr(result, "__await__"):
            await result
