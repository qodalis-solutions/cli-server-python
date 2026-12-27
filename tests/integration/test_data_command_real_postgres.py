"""The ``data`` server command against a real PostgreSQL, through ``POST /api/v1/qcli/execute``: ``data query`` (typed exact
parameters, the confirmation of a write), ``data browse``, ``data relations`` and ``data access``.  Runs only when
``DX_IT_POSTGRES`` holds a connection string (for example ``postgres://postgres:<password>@127.0.0.1:15433/postgres``).  Creates
``it_cmdp_*`` objects and drops them at the end.  A port of the Node reference's ``data-explorer-real-command.test.ts``,
case for case."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Iterator

import asyncpg
import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_data_explorer_postgres import PostgresDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage, DataExplorerOutputFormat, DataExplorerProviderOptions

from ..command_helpers import CommandResult, run_command

URL = os.environ.get("DX_IT_POSTGRES")
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_POSTGRES is not set")


def sql(text: str, *values: Any) -> list[dict[str, Any]]:
    """Runs SQL on the database directly (setup, read-back and inspection; never through the explorer)."""

    async def go() -> list[dict[str, Any]]:
        conn = await asyncpg.connect(URL)
        try:
            return [dict(r) for r in await conn.fetch(text, *values)]
        finally:
            await conn.close()

    return asyncio.run(go())


def script(*statements: str) -> None:
    async def go() -> None:
        conn = await asyncpg.connect(URL)
        try:
            for statement in statements:
                await conn.execute(statement)
        finally:
            await conn.close()

    asyncio.run(go())


class Cli:
    def __init__(self, client: TestClient, result: Any) -> None:
        self.client = client
        self.result = result

    def run(self, line: str) -> CommandResult:
        return run_command(self.client, self.result, line, None, 2)

    def json(self, line: str) -> Any:
        return json.loads(run_command(self.client, self.result, line).text)


def tables(r: CommandResult) -> list[dict[str, Any]]:
    return [o for o in r.body["outputs"] if o["type"] == "table"]


def text(r: CommandResult) -> str:
    return json.dumps(r.body["outputs"])


@pytest.fixture(scope="module")
def cli(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Cli]:
    script(
        "DROP TABLE IF EXISTS public.it_cmdp_items",
        "DROP TABLE IF EXISTS public.it_cmdp_owners",
        "CREATE TABLE public.it_cmdp_owners (id serial PRIMARY KEY, name text NOT NULL)",
        "CREATE TABLE public.it_cmdp_items (id serial PRIMARY KEY, owner_id int REFERENCES public.it_cmdp_owners(id), big bigint, price numeric(30,2))",
        "INSERT INTO public.it_cmdp_owners (name) VALUES ('ann'), ('bob')",
        "INSERT INTO public.it_cmdp_items (owner_id, big, price) VALUES (1, 9007199254740992, 12345678901234567890.12), "
        "(1, 9007199254740993, 12345678901234567890.13), (2, 9007199254740994, 1.50)",
    )
    provider = PostgresDataExplorerProvider(URL or "")

    def configure(b: Any) -> None:
        b.add_plugin(data_explorer_entry)
        b.add_data_explorer_provider(provider, DataExplorerProviderOptions(
            name="pg", description="pg", language=DataExplorerLanguage.SQL, dialect="postgres",
            default_output_format=DataExplorerOutputFormat.JSON, timeout=20000, max_rows=1000, read_only=False,
        ))

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path_factory.mktemp("qcli-dx-command-pg"))))
    try:
        with TestClient(result.app) as client:
            yield Cli(client, result)
    finally:
        script("DROP TABLE IF EXISTS public.it_cmdp_items", "DROP TABLE IF EXISTS public.it_cmdp_owners")


def test_data_query_typed_parameters_match_only_the_exact_row(cli: Cli) -> None:
    exact = cli.json(
        'data query pg "SELECT big::text AS big, price::text AS price FROM public.it_cmdp_items WHERE big = @big AND price = @price" '
        "--param big:integer=9007199254740993 --param price:decimal=12345678901234567890.13 --json"
    )
    assert exact["success"] is True, exact
    assert exact["rows"] == [["9007199254740993", "12345678901234567890.13"]]
    neighbour = cli.json(
        'data query pg "SELECT id FROM public.it_cmdp_items WHERE big = @big AND price = @price" '
        "--param big:integer=9007199254740993 --param price:decimal=12345678901234567890.12 --json"
    )
    assert neighbour["rows"] == []
    table = cli.run('data query pg "SELECT id, big FROM public.it_cmdp_items ORDER BY id"')
    assert table.exit_code == 0
    assert tables(table)[0]["headers"][0].startswith("id")


def test_data_query_a_write_needs_its_token_exit_code_2_then_runs_once_with_confirm(cli: Cli) -> None:
    statement = "UPDATE public.it_cmdp_items SET price = 2 WHERE owner_id = 2"
    first = run_command(cli.client, cli.result, f'data query pg "{statement}" --json')
    assert first.exit_code == 2
    token = json.loads(first.text)["confirmation"]["token"]
    assert sql("SELECT price::text AS price FROM public.it_cmdp_items WHERE owner_id = 2")[0]["price"] == "1.50"
    ran = cli.run(f'data query pg "{statement}" --confirm {token}')
    assert ran.exit_code == 0
    assert "1 row affected" in text(ran)
    assert sql("SELECT price::text AS price FROM public.it_cmdp_items WHERE owner_id = 2")[0]["price"] == "2.00"
    assert cli.run(f'data query pg "{statement}" --confirm {token}').exit_code != 0


def test_data_browse_a_page_sorted_by_a_field_equal_to_the_rest_answer(cli: Cli) -> None:
    r = cli.run("data browse pg it_cmdp_items --sort id --desc --size 2")
    assert r.exit_code == 0
    assert [row[0] for row in tables(r)[0]["rows"]] == [3, 2]
    as_json = cli.json("data browse pg it_cmdp_items --sort id --size 2 --json")
    assert [row[0] for row in as_json["rows"]] == [1, 2]
    assert as_json["size"] == 2
    rest = cli.client.post("/api/qcli/data-explorer/objects/browse", json={"source": "pg", "object": "it_cmdp_items", "size": 2, "sort": {"field": "id"}}).json()
    assert {k: v for k, v in rest.items() if k != "executionTime"} == {k: v for k, v in as_json.items() if k != "executionTime"}


def test_data_relations_the_foreign_key_between_the_two_objects(cli: Cli) -> None:
    body = cli.json("data relations pg --search it_cmdp_ --json")
    assert sorted(o["name"] for o in body["objects"]) == ["it_cmdp_items", "it_cmdp_owners"]
    assert any(
        "it_cmdp_items" in r["from"]["object"] and r["from"]["fields"] == ["owner_id"] and "it_cmdp_owners" in r["to"]["object"] and r["to"]["fields"] == ["id"]
        for r in body["relations"]
    )
    shown = cli.run("data relations pg --search it_cmdp_")
    assert shown.exit_code == 0
    assert "Relations" in text(shown)


def test_data_access_who_the_source_connects_as_and_what_it_may_do(cli: Cli) -> None:
    body = cli.json("data access pg --search it_cmdp_ --json")
    assert body["account"]["name"]
    assert isinstance(body["summary"]["read"], str) and isinstance(body["summary"]["write"], str)
    assert "postgres://" not in json.dumps(body)
    shown = cli.run("data access pg --search it_cmdp_")
    assert shown.exit_code == 0
    assert "Account" in text(shown)
