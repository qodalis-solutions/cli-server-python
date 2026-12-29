"""The ``reports`` terminal command: the read commands, the create wizard and its flag-only twin, the scriptable edits, import,
duplicate, rm, preview, export links and schedules."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_reports import QdReportsBuilder
from qodalis_server_abstractions import (
    CliCollectingOutput,
    CliProcessCommand,
    command_matches,
    render_plain_text,
    split_shell_words,
)
from tests.interactive_helpers import run_interactive

_FLAG = re.compile(r"^--?([A-Za-z][\w-]*)$")

SALES_COLUMNS = [{"key": "day", "type": "date", "label": "Day"}, {"key": "amount", "type": "number", "label": "Amount"}]
SALES_ROWS = [["2026-12-01", 10], ["2026-12-02", 20], ["2026-12-03", 30]]


class FakeScheduler:
    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}
        self.calls: list[tuple] = []

    def register(self, job: Any, options: Any) -> str:
        self.registered[options.id] = (job, options)
        return options.id

    async def unregister(self, job_id: str) -> bool:
        self.calls.append(("unregister", job_id))
        return self.registered.pop(job_id, None) is not None

    async def update_options(self, job_id: str, **changes: Any) -> None:
        self.calls.append(("update", job_id, changes))

    async def pause(self, job_id: str) -> None:
        self.calls.append(("pause", job_id))

    async def resume(self, job_id: str) -> None:
        self.calls.append(("resume", job_id))


class FakeExplorer:
    """A data explorer service with one SQLite source, ``db``, over a ``orders`` table."""

    def __init__(self) -> None:
        self.queries: list[Any] = []

    def sources(self) -> list[Any]:
        return [SimpleNamespace(name="db", language="sql", dialect="sqlite", read_only=True, description="Test database")]

    async def schema(self, name: str) -> Any:
        return {"tables": [{"name": "orders", "columns": [{"name": "created_at", "type": "datetime"}, {"name": "amount", "type": "number"}, {"name": "country", "type": "text"}]}]}

    def can_query(self, caller: Any, source: str) -> bool:
        return True

    async def execute(self, request: Any) -> Any:
        self.queries.append(request)
        return SimpleNamespace(success=True, error=None, error_code=None, columns=["day", "total"], rows=[["2026-12-01", 5], ["2026-12-02", 7]], truncated=False)


def build(tmp_path: Any, explorer: Any = None, scheduler: Any = None, base_url: str | None = None) -> Any:
    def sales(params: Any, context: Any) -> Any:
        return {"columns": SALES_COLUMNS, "rows": SALES_ROWS}

    b = (QdReportsBuilder().add_data_source("sales", sales, {"title": "Sales"}).files_dir(str(tmp_path / "files")).link_secret("k")
         .add_report({"id": "code.sales", "title": "Code sales", "category": "Code", "parameters": [],
                      "datasets": [{"id": "sales", "source": {"provider": "code", "source": "sales"}}],
                      "blocks": [{"id": "t", "type": "table", "dataset": "sales"},
                                 {"id": "c", "type": "chart", "dataset": "sales", "title": "Amount", "chart": {"kind": "line", "x": "day", "series": [{"column": "amount"}]}},
                                 {"id": "b", "type": "chart", "dataset": "sales", "chart": {"kind": "bar", "x": "day", "series": [{"column": "amount"}]}},
                                 {"id": "s", "type": "stat", "dataset": "sales", "value": "amount", "aggregate": "sum", "label": "Total"}]}))
    if explorer is not None:
        b.use_data_explorer(explorer)
    if scheduler is not None:
        b.use_jobs(scheduler)
    if base_url:
        b.public_base_url(base_url)
    return b.build()


class Terminal:
    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self.service = plugin.service
        self.processor = plugin.module.processors[0]
        self.result = SimpleNamespace(registry=SimpleNamespace(find_processor=lambda name: self.processor if name == "reports" else None))

    def run(self, line: str, answers: list[Any] | None = None) -> tuple[int, str, list[dict]]:
        """(exit code, plain output, blocks). ``answers``: the prompts' answers (an interactive terminal); ``None``: nobody to ask."""
        if answers is not None:
            r = run_interactive(self.result, line, answers)
            return r.exit_code, r.plain, r.blocks
        command, *words = split_shell_words(line)
        processor = self.processor
        chain: list[str] = []
        positionals: list[str] = []
        args: dict[str, Any] = {}
        i = 0
        while i < len(words):
            w = words[i]
            m = _FLAG.match(w)
            if m:
                nxt = words[i + 1] if i + 1 < len(words) else None
                value: Any = True
                if nxt is not None and not re.match(r"^--?[A-Za-z]", nxt):
                    value = nxt
                    i += 1
                name = m.group(1)
                if name in args:
                    args[name] = [*(args[name] if isinstance(args[name], list) else [args[name]]), value]
                else:
                    args[name] = value
                i += 1
                continue
            sub = None
            if not positionals:
                sub = next((p for p in (processor.processors or []) if command_matches(p, w)), None)
            if sub is not None:
                chain.append(w)
                processor = sub
            else:
                positionals.append(w)
            i += 1
        out = CliCollectingOutput(version=2, args=args)
        cmd = CliProcessCommand(command=command, raw_command=line, value=" ".join(positionals) or None, args=args, chain_commands=chain, positionals=positionals)

        async def go() -> int:
            from qodalis_server_abstractions import CliPromptUnavailableError

            try:
                code = await processor.handle_output(cmd, out)
            except CliPromptUnavailableError as exc:
                out.error(str(exc))
                return 1
            return 0 if code is None else int(code)

        code = asyncio.run(go())
        return code, render_plain_text(out.blocks), out.blocks

    def definition(self, report_id: str) -> dict:
        d = asyncio.run(self.service.store.get_definition(report_id))
        assert d is not None
        return {k: v for k, v in d.items() if k not in ("createdAt", "updatedAt", "updatedBy")}


@pytest.fixture
def term(tmp_path: Any) -> Terminal:
    return Terminal(build(tmp_path))


# --- read commands ----------------------------------------------------------------------------------------------------

def test_list_show_definition(term: Terminal) -> None:
    code, plain, _ = term.run("reports list")
    assert code == 0 and "code.sales" in plain and "Code sales" in plain
    code, plain, _ = term.run("reports list --q nothing-matches")
    assert "No reports" in plain
    code, plain, blocks = term.run("reports list --json")
    assert json.loads(plain)["total"] == 1
    code, plain, _ = term.run("reports show code.sales")
    assert code == 0 and "sales" in plain and "chart" in plain and "stat" in plain
    code, plain, _ = term.run("reports definition code.sales")
    assert json.loads(plain)["id"] == "code.sales"
    code, plain, _ = term.run("reports show nope")
    assert code == 1 and "not_found" in plain


def test_run_shows_stats_tables_and_charts_as_output_v2(term: Terminal) -> None:
    code, plain, blocks = term.run("reports run code.sales")
    assert code == 0
    assert "Total" in plain and "60" in plain and "Showing" not in plain
    charts = [b for b in blocks if b["type"] == "chart"]
    # decision 22: a line chart is a sparkline of its first series, a bar chart a bar chart
    assert [c["kind"] for c in charts] == ["sparkline", "bar"]
    assert charts[0]["values"] == [10, 20, 30]
    assert [i["value"] for i in charts[1]["items"]] == [10, 20, 30]
    assert any(b["type"] == "table" for b in blocks)
    code, plain, _ = term.run("reports run code.sales --json")
    assert json.loads(plain)["status"] == "completed"
    code, plain, _ = term.run("reports run code.sales --tz Nowhere/Land")
    assert code == 1 and "--tz" in plain
    code, plain, _ = term.run("reports run code.sales --param broken")
    assert code == 1 and "key=value" in plain


def test_runs_and_export_link(tmp_path: Any) -> None:
    t = Terminal(build(tmp_path, base_url="https://example.com"))
    t.run("reports run code.sales")
    code, plain, _ = t.run("reports runs code.sales")
    assert code == 0 and "completed" in plain
    code, plain, blocks = t.run("reports export code.sales --format csv")
    assert code == 0 and "Exported" in plain
    link = next(b for b in blocks if b["type"] == "link")
    assert link["url"].startswith("https://example.com/api/qd/reports/files/")
    code, plain, _ = t.run("reports export code.sales")
    assert code == 1 and "--format" in plain
    code, plain, _ = t.run("reports export code.sales --format nope")
    assert code == 1 and "--format" in plain


# --- create: the wizard and the flags give the same report ------------------------------------------------------------

def test_create_with_flags_only(term: Terminal) -> None:
    code, plain, _ = term.run('reports create --id mine --title "Mine" --param-def range:dateRange:last-30-days --provider code --source sales --yes')
    assert code == 0, plain
    assert "reports run mine" in plain
    d = term.definition("mine")
    assert d["parameters"] == [{"key": "range", "label": "range", "type": "dateRange", "default": "last-30-days"}]
    assert d["datasets"] == [{"id": "data", "source": {"provider": "code", "source": "sales"}}]
    assert [b["type"] for b in d["blocks"]] == ["table", "chart"]
    assert d["blocks"][1]["chart"] == {"kind": "line", "x": "day", "series": [{"column": "amount"}]}
    assert d["origin"] == "ui" and d["version"] == 1


def test_create_wizard_gives_the_same_definition(tmp_path: Any) -> None:
    flags = Terminal(build(tmp_path / "a"))
    flags.run('reports create --id mine --title "Mine" --provider code --source sales --yes')
    wizard = Terminal(build(tmp_path / "b"))
    code, plain, _ = wizard.run("reports create", ["mine", "Mine", "(none)", "", "(none)", False, "data", "code", "sales", False, "keep", "keep", True])
    assert code == 0, plain
    assert wizard.definition("mine") == flags.definition("mine")


def test_wizard_prompts_every_choice_from_a_list(tmp_path: Any) -> None:
    t = Terminal(build(tmp_path))
    r = run_interactive(t.result, "reports create", ["mine", "Mine", "Code", "A description", "reports:read", True, "range", "dateRange", "", "last-7-days", False, "data", "code", "sales", False, "drop", "drop", True])
    assert r.exit_code == 0, r.plain
    kinds = [(p["kind"], p["message"]) for p in r.prompts]
    assert ("select", "Category") in kinds
    perm = next(p for p in r.prompts if p["message"].startswith("Required permission"))
    assert perm["kind"] == "select" and any(o["value"] == "reports:admin" for o in perm["options"])
    provider = next(p for p in r.prompts if p["message"] == "Data provider")
    assert [o["value"] for o in provider["options"]] == ["data-explorer", "code"]
    d = t.definition("mine")
    assert d["category"] == "Code" and d["description"] == "A description" and d["requiredPermission"] == "reports:read"
    assert d["parameters"][0]["default"] == "last-7-days" and d["blocks"] == []


def test_missing_required_flags_without_a_prompt_are_usage_errors(term: Terminal) -> None:
    code, plain, _ = term.run('reports create --title "T" --provider code --source sales --yes')
    assert code == 1 and "--id" in plain
    code, plain, _ = term.run("reports create --id x --title T --yes")
    assert code == 1 and "--provider" in plain
    code, plain, _ = term.run("reports create --id x --title T --provider code --source sales")
    assert code == 1 and "--yes" in plain
    code, plain, _ = term.run("reports create --id x --title T --provider code --source nope --yes")
    assert code == 1 and "--source" in plain
    assert asyncio.run(term.service.store.get_definition("x")) is None


def test_create_declines_the_confirmation(term: Terminal) -> None:
    code, plain, _ = term.run("reports create", ["x", "X", "(none)", "", "(none)", False, "data", "code", "sales", False, "keep", "keep", False])
    assert code == 1 and "Not saved" in plain
    assert asyncio.run(term.service.store.get_definition("x")) is None


def test_visual_dataset_from_flags_and_the_wizard(tmp_path: Any) -> None:
    explorer = FakeExplorer()
    t = Terminal(build(tmp_path / "a", explorer))
    code, plain, _ = t.run('reports create --id v --title V --param-def range:dateRange:last-30-days --provider data-explorer --source db --table orders '
                           '--columns "day(created_at)=day,sum(amount)=total" --where "created_at inRange @range" --where "country in RO,MD" --order day:desc --limit 10 --yes')
    assert code == 0, plain
    ds = t.definition("v")["datasets"][0]
    assert ds["source"]["model"] == {
        "from": {"table": "orders"},
        "columns": [{"column": "created_at", "bucket": "day", "as": "day"}, {"column": "amount", "aggregate": "sum", "as": "total"}],
        "where": [{"column": "created_at", "op": "inRange", "value": {"param": "range"}}, {"column": "country", "op": "in", "value": ["RO", "MD"]}],
        "orderBy": [{"column": "day", "desc": True}], "limit": 10,
    }
    assert explorer.queries, "the preview ran the compiled query"
    # the wizard: table, columns, aggregate/bucket per column, conditions, order, limit
    w = Terminal(build(tmp_path / "b", FakeExplorer()))
    r = run_interactive(w.result, "reports create", [
        "v", "V", "(none)", "", "(none)", True, "range", "dateRange", "", "last-30-days", False,
        "data", "data-explorer", "db", "visual", "orders", ["created_at", "amount"], "(none)", "day", "sum",
        True, "country", "in", "RO,MD", False, "created_at", True, "10", False, "drop", "drop", True])
    assert r.exit_code == 0, r.plain
    visual = w.definition("v")["datasets"][0]["source"]["model"]
    assert visual["columns"] == [{"column": "created_at", "bucket": "day"}, {"column": "amount", "aggregate": "sum"}]
    assert visual["where"] == [{"column": "country", "op": "in", "value": ["RO", "MD"]}]
    assert visual["orderBy"] == [{"column": "created_at", "desc": True}]
    assert visual["limit"] == 10


class FakeStorage:
    """The filesystem plugin's provider: ``read_file`` only."""

    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    async def read_file(self, path: str) -> str:
        if path not in self.files:
            raise FileNotFoundError(f"{path} is not allowed")
        return self.files[path]


def test_query_dataset_from_flag_and_file_through_the_file_storage(tmp_path: Any) -> None:
    t = Terminal(build(tmp_path, FakeExplorer()))
    q = tmp_path / "q.sql"
    q.write_text("select 1 as day, 2 as total\n")
    # decision 30: no file storage on the server: refused, and the local path is never opened
    code, plain, _ = t.run(f"reports create --id q --title Q --provider data-explorer --source db --query-file {q} --yes --no-preview")
    assert code == 1 and "file storage" in plain
    t.service.file_storage = FakeStorage({"/data/q.sql": "select 1 as day, 2 as total\n"})
    code, plain, _ = t.run(f"reports create --id q --title Q --provider data-explorer --source db --query-file {q} --yes --no-preview")
    assert code == 1 and "--query-file" in plain  # the storage does not know that path
    code, plain, _ = t.run("reports create --id q --title Q --provider data-explorer --source db --query-file /data/q.sql --yes --no-preview")
    assert code == 0, plain
    d = t.definition("q")
    assert d["datasets"][0]["source"]["query"] == "select 1 as day, 2 as total"
    assert [b["type"] for b in d["blocks"]] == ["table"]  # no preview: only the table


def test_file_storage_from_the_plugin_services(tmp_path: Any) -> None:
    from qodalis_server_reports.commands_common import file_storage_of

    t = Terminal(build(tmp_path))
    assert file_storage_of(t.service) is None
    storage = FakeStorage({})
    t.service.services = lambda: SimpleNamespace(has=lambda n: n == "file-storage", get=lambda n: storage)  # type: ignore[method-assign]
    assert file_storage_of(t.service) is storage


def two_sources(tmp_path: Any) -> Terminal:
    b = (QdReportsBuilder().add_data_source("app.sales", lambda p, c: {"columns": SALES_COLUMNS, "rows": SALES_ROWS}, {"title": "Sales"})
         .add_data_source("app.users", lambda p, c: {"columns": [{"key": "name", "type": "string"}, {"key": "n", "type": "number"}], "rows": [["a", 1], ["b", 2]]}, {"title": "Users"})
         .files_dir(str(tmp_path / "files")).link_secret("k"))
    return Terminal(b.build())


def test_repeated_dataset_and_block_groups_in_one_create(tmp_path: Any) -> None:
    t = two_sources(tmp_path)
    code, plain, _ = t.run("reports create --id multi --title Multi --yes --no-preview --blocks none "
                           "--dataset sales --provider code --source app.sales "
                           "--dataset users --provider code --source app.users "
                           "--block trend --type chart --dataset sales --kind line --x day --series amount --title Trend "
                           "--block who --type table --dataset users --title People")
    assert code == 0, plain
    d = t.definition("multi")
    assert d["title"] == "Multi"
    assert [(x["id"], x["source"]["source"]) for x in d["datasets"]] == [("sales", "app.sales"), ("users", "app.users")]
    assert [(b["id"], b["type"], b["dataset"], b["title"]) for b in d["blocks"]] == [("trend", "chart", "sales", "Trend"), ("who", "table", "users", "People")]
    assert d["blocks"][0]["chart"] == {"kind": "line", "x": "day", "series": [{"column": "amount"}]}


def test_two_dataset_groups_without_blocks_get_suggested_blocks(tmp_path: Any) -> None:
    t = two_sources(tmp_path)
    code, plain, _ = t.run("reports create --id two --title Two --yes --dataset a --provider code --source app.sales --dataset b --provider code --source app.users")
    assert code == 0, plain
    d = t.definition("two")
    assert [x["id"] for x in d["datasets"]] == ["a", "b"]
    assert {b["dataset"] for b in d["blocks"]} == {"a", "b"}


def test_a_flag_of_one_group_does_not_leak_into_the_next(tmp_path: Any) -> None:
    t = two_sources(tmp_path)
    code, plain, _ = t.run("reports create --id leak --title L --yes --no-preview --blocks none --dataset a --provider code --source app.sales --dataset b")
    assert code == 1 and "provider" in plain  # the second group has no --provider and nobody to ask


def test_bad_dataset_flags(tmp_path: Any) -> None:
    t = Terminal(build(tmp_path, FakeExplorer()))
    code, plain, _ = t.run("reports create --id q --title Q --provider data-explorer --source db --table orders --yes")
    assert code == 1 and "--columns" in plain
    code, plain, _ = t.run('reports create --id q --title Q --provider data-explorer --source db --table orders --columns "median(amount)" --yes')
    assert code == 1 and "median" in plain
    code, plain, _ = t.run('reports create --id q --title Q --provider data-explorer --source db --table orders --columns amount --where "amount ~~ 3" --yes')
    assert code == 1 and "--where" in plain
    code, plain, _ = t.run("reports create --id q --title Q --provider code --source sales --query 'select 1' --yes")
    assert code == 1


# --- the scriptable edits ---------------------------------------------------------------------------------------------

def make_mine(t: Terminal) -> None:
    code, plain, _ = t.run('reports create --id mine --title Mine --provider code --source sales --yes --blocks none')
    assert code == 0, plain


def test_set_params_datasets_blocks(term: Terminal) -> None:
    make_mine(term)
    code, plain, _ = term.run('reports set mine --title "New title" --category Ops --permission reports:read')
    assert code == 0, plain
    d = term.definition("mine")
    assert (d["title"], d["category"], d["requiredPermission"], d["version"]) == ("New title", "Ops", "reports:read", 2)
    term.run("reports set mine --category none --permission none")
    d = term.definition("mine")
    assert "category" not in d and "requiredPermission" not in d
    code, plain, _ = term.run("reports set mine")
    assert code == 1 and "nothing to change" in plain

    assert term.run("reports params add mine --key status --type enum --options open,closed --default open --required")[0] == 0
    assert term.run("reports params add mine --key n --type integer --default 5")[0] == 0
    ps = term.definition("mine")["parameters"]
    assert ps[0]["options"] == [{"value": "open", "label": "open"}, {"value": "closed", "label": "closed"}] and ps[0]["required"] is True and ps[1]["default"] == 5
    code, plain, _ = term.run("reports params add mine --key status --type string")
    assert code == 1 and "exists" in plain
    code, plain, _ = term.run("reports params add mine --key z --type nope")
    assert code == 1 and "--type" in plain
    assert term.run("reports params rm mine --key n")[0] == 0
    assert [p["key"] for p in term.definition("mine")["parameters"]] == ["status"]

    assert term.run("reports datasets add mine --dataset second --provider code --source sales")[0] == 0
    assert [x["id"] for x in term.definition("mine")["datasets"]] == ["data", "second"]
    assert term.run("reports datasets edit mine --dataset second --provider code --source sales")[0] == 0
    code, plain, _ = term.run("reports datasets add mine --dataset second --provider code --source sales")
    assert code == 1 and "exists" in plain

    assert term.run("reports blocks add mine --type table --dataset data --title Rows")[0] == 0
    assert term.run("reports blocks add mine --type stat --dataset data --value amount --aggregate sum --label Total --width 3")[0] == 0
    assert term.run("reports blocks add mine --type chart --dataset data --kind bar --x day --series amount:sum --split day --stacked")[0] == 0
    assert term.run('reports blocks add mine --type text --markdown "Hello {{ params.status }}" --block note')[0] == 0
    blocks = term.definition("mine")["blocks"]
    assert [b["type"] for b in blocks] == ["table", "stat", "chart", "text"] and blocks[3]["id"] == "note"
    assert blocks[2]["chart"] == {"kind": "bar", "x": "day", "series": [{"column": "amount", "aggregate": "sum"}], "splitBy": "day", "stacked": True}
    assert blocks[1]["width"] == 3
    assert term.run("reports blocks edit mine --block note --markdown Bye --title T")[0] == 0
    assert term.run("reports blocks move mine --block note --to 1")[0] == 0
    assert term.run("reports blocks move mine --block note --down")[0] == 0
    blocks = term.definition("mine")["blocks"]
    assert [b["id"] for b in blocks][:2] == [blocks[0]["id"], "note"] and blocks[1]["markdown"] == "Bye" and blocks[1]["title"] == "T"
    assert term.run("reports blocks rm mine --block note")[0] == 0
    assert "note" not in [b["id"] for b in term.definition("mine")["blocks"]]
    code, plain, _ = term.run("reports blocks add mine --type table --dataset ghost")
    assert code == 1 and "ghost" in plain
    code, plain, _ = term.run("reports datasets rm mine --dataset second")
    assert code == 0
    code, plain, _ = term.run("reports datasets rm mine --dataset data")
    assert code == 1  # blocks still use it


def test_code_reports_cannot_be_edited(term: Terminal) -> None:
    code, plain, _ = term.run("reports set code.sales --title X")
    assert code == 1 and "code_report" in plain


def test_edit_needs_a_terminal(term: Terminal) -> None:
    make_mine(term)
    code, plain, _ = term.run("reports edit mine")
    assert code == 1 and "interactive" in plain


def test_edit_menu_details_and_blocks_layout(term: Terminal) -> None:
    assert term.run("reports create --id mine --title Mine --provider code --source sales --yes")[0] == 0
    r = run_interactive(term.result, "reports edit mine", [
        "details", "Renamed", "Ops", "", "", "keep",
        "layout", "data_table", "width", "6",
        "done"])
    assert r.exit_code == 0, r.plain
    d = term.definition("mine")
    assert d["title"] == "Renamed" and d["category"] == "Ops"
    assert d["blocks"][0]["width"] == 6


# --- import, duplicate, rm, preview -----------------------------------------------------------------------------------

DEF = {"id": "imp", "title": "Imported", "parameters": [], "datasets": [{"id": "d", "source": {"provider": "code", "source": "sales"}}], "blocks": [{"id": "t", "type": "table", "dataset": "d"}]}


def test_import_duplicate_rm_preview(term: Terminal, monkeypatch: Any) -> None:
    code, plain, _ = term.run(f"reports import --json '{json.dumps(DEF)}'")
    assert code == 0, plain
    assert term.run(f"reports import --json '{json.dumps(DEF)}'")[0] == 1
    assert term.run(f"reports import --json '{json.dumps({**DEF, 'title': 'Again'})}' --overwrite")[0] == 0
    assert term.definition("imp")["title"] == "Again" and term.definition("imp")["version"] == 2
    assert term.run("reports import --json '{broken'")[0] == 1
    code, plain, _ = term.run("reports import")
    assert code == 1 and "--json" in plain

    from qodalis_server_reports import commands_author

    monkeypatch.setattr(commands_author, "fetch_url", lambda url: json.dumps({**DEF, "id": "viaurl"}))
    assert term.run("reports import --url https://example.com/r.json")[0] == 0
    assert term.definition("viaurl")["title"] == "Imported"
    monkeypatch.undo()
    code, plain, _ = term.run("reports import --url http://example.com/r.json")
    assert code == 1 and "https" in plain

    code, plain, _ = term.run('reports duplicate imp --id copy1 --title "Copy"')
    assert code == 0 and term.definition("copy1")["title"] == "Copy"
    assert term.run("reports duplicate code.sales --id from-code")[0] == 0
    assert term.definition("from-code")["origin"] == "ui"

    code, plain, _ = term.run("reports preview imp")
    assert code == 0 and "Again" in plain
    assert asyncio.run(term.service.list_runs("imp", {}, __import__("qodalis_server_reports").SYSTEM_CALLER))["total"] == 0  # not stored

    code, plain, _ = term.run("reports rm imp")
    assert code == 1 and "--yes" in plain
    assert term.definition("imp")
    assert term.run("reports rm imp --yes")[0] == 0
    assert asyncio.run(term.service.store.get_definition("imp")) is None
    code, plain, _ = term.run("reports rm", [])
    assert code == 1
    r = run_interactive(term.result, "reports rm copy1", [False])
    assert r.exit_code == 1 and asyncio.run(term.service.store.get_definition("copy1")) is not None
    r = run_interactive(term.result, "reports rm copy1", [True])
    assert r.exit_code == 0 and asyncio.run(term.service.store.get_definition("copy1")) is None


def test_param_options_one_syntax_as_the_node_plugin(term: Terminal) -> None:
    from qodalis_server_reports.commands_author import parse_options

    # `key=a,b=Label`: comma separated values, each optionally value=Label
    assert parse_options("a,b=Label B, c = Label C ") == [{"value": "a", "label": "a"}, {"value": "b", "label": "Label B"}, {"value": "c", "label": "Label C"}]
    assert parse_options("") == [] and parse_options("=x") == [{"value": "=x", "label": "=x"}]
    code, plain, _ = term.run('reports create --id po --title PO --param-def status:enum:open --param-options "status=open=Open,closed=Closed,archived" '
                              '--provider code --source sales --yes')
    assert code == 0, plain
    assert term.definition("po")["parameters"][0]["options"] == [
        {"value": "open", "label": "Open"}, {"value": "closed", "label": "Closed"}, {"value": "archived", "label": "archived"}]
    code, plain, _ = term.run('reports create --id po2 --title PO --param-def status:enum --param-options "status" --provider code --source sales --yes')
    assert code == 1 and "--param-options" in plain
    code, plain, _ = term.run('reports create --id po2 --title PO --param-def status:enum --provider code --source sales --yes')
    assert code == 1 and "--param-options" in plain
    assert term.run("reports params add po --key kind --type enum --options x=Ex,y")[0] == 0
    assert term.definition("po")["parameters"][1]["options"] == [{"value": "x", "label": "Ex"}, {"value": "y", "label": "y"}]


def test_import_file_reads_through_the_file_storage(term: Terminal) -> None:
    code, plain, _ = term.run("reports import --file /data/r.json")
    assert code == 1 and "--file needs the server's file storage" in plain
    term.service.file_storage = FakeStorage({"/data/r.json": json.dumps({**DEF, "id": "fromfile"}), "/data/bad.json": "{broken"})
    code, plain, _ = term.run("reports import --file /data/r.json")
    assert code == 0, plain
    assert term.definition("fromfile")["title"] == "Imported"
    assert term.run("reports import --file /data/r.json")[0] == 1  # exists, no --overwrite
    assert term.run("reports import --file /data/r.json --overwrite")[0] == 0
    code, plain, _ = term.run("reports import --file /data/bad.json")
    assert code == 1 and "not valid JSON" in plain
    code, plain, _ = term.run("reports import --file /etc/passwd")
    assert code == 1 and '--file: cannot read "/etc/passwd"' in plain
    # a local path is never opened: the file exists on disk but the storage does not know it
    code, plain, _ = term.run(f"reports import --file {__file__}")
    assert code == 1 and "--file" in plain

    class WithExists(FakeStorage):
        async def exists(self, path: str) -> bool:
            return path in self.files

    term.service.file_storage = WithExists({})
    code, plain, _ = term.run("reports import --file /data/none.json")
    assert code == 1 and 'the file "/data/none.json" does not exist in the file storage' in plain
    code, plain, _ = term.run("reports import")
    assert code == 1 and "--file" in plain


# --- schedules --------------------------------------------------------------------------------------------------------

def test_schedule_run_in_both_forms(tmp_path: Any) -> None:
    t = Terminal(build(tmp_path, scheduler=FakeScheduler()))
    make_mine(t)
    assert t.run('reports schedules add mine --name Weekly --cron weekly --formats json --delivery none')[0] == 0
    sid = asyncio.run(t.service.store.list_schedules("mine"))[0]["id"]
    code, plain, _ = t.run(f"reports schedules run {sid}")
    assert code == 0 and "completed" in plain
    code, plain, _ = t.run(f"reports schedule run mine {sid}")
    assert code == 0 and "completed" in plain, plain
    code, plain, _ = t.run("reports schedule run mine nope")
    assert code == 1 and "not_found" in plain


def test_schedules_lifecycle(tmp_path: Any) -> None:
    scheduler = FakeScheduler()
    t = Terminal(build(tmp_path, scheduler=scheduler))
    make_mine(t)
    code, plain, _ = t.run("reports schedules mine")
    assert code == 0 and "No schedules" in plain
    code, plain, _ = t.run('reports schedules add mine --name Weekly --cron weekly --tz Europe/Chisinau --formats json,csv --delivery none')
    assert code == 0, plain
    s = asyncio.run(t.service.store.list_schedules("mine"))[0]
    assert (s["cron"], s["timeZone"], s["formats"], s["delivery"]) == ("0 8 * * 1", "Europe/Chisinau", ["json", "csv"], None)
    job_id = f"reports:schedule:{s['id']}"
    job, options = scheduler.registered[job_id]
    assert options.schedule == "0 8 * * 1" and options.time_zone == "Europe/Chisinau" and options.group == "reports"
    code, plain, _ = t.run("reports schedules mine")
    assert s["id"] in plain and "Weekly" in plain

    assert t.run(f"reports schedules disable {s['id']}")[0] == 0
    assert ("pause", job_id) in scheduler.calls
    assert t.run(f"reports schedules enable mine {s['id']}")[0] == 0
    assert ("resume", job_id) in scheduler.calls
    code, plain, _ = t.run(f"reports schedules run {s['id']}")
    assert code == 0 and "completed" in plain
    assert asyncio.run(t.service.store.get_schedule(s["id"]))["lastStatus"] == "completed"
    code, plain, _ = t.run(f"reports schedules rm {s['id']}")
    assert code == 1 and "--yes" in plain
    assert t.run(f"reports schedules rm {s['id']} --yes")[0] == 0
    assert job_id not in scheduler.registered and not asyncio.run(t.service.store.list_schedules("mine"))
    code, plain, _ = t.run("reports schedules run nope")
    assert code == 1 and "not_found" in plain


def test_schedule_wizard_and_flag_errors(tmp_path: Any) -> None:
    scheduler = FakeScheduler()
    t = Terminal(build(tmp_path, scheduler=scheduler))
    make_mine(t)
    r = run_interactive(t.result, "reports schedules add mine", ["Daily", "0 8 * * *", "Europe/Chisinau", ["json"], "email", "a@example.com,user:7", True])
    assert r.exit_code == 0, r.plain
    s = asyncio.run(t.service.store.list_schedules("mine"))[0]
    assert s["delivery"] == {"kind": "messaging", "channel": "email", "to": ["a@example.com", "user:7"], "attach": True}
    assert any(p["message"] == "Formats" and {"json", "csv", "html"} <= {o["value"] for o in p["options"]} for p in r.prompts)
    assert any(p["message"] == "Time zone" and any(o["value"] == "UTC" for o in p["options"]) for p in r.prompts)
    code, plain, _ = t.run("reports schedules add mine --cron weekly")
    assert code == 1 and "--name" in plain
    code, plain, _ = t.run("reports schedules add mine --name X")
    assert code == 1 and "--cron" in plain
    code, plain, _ = t.run("reports schedules add mine --name X --cron weekly --formats nope")
    assert code == 1 and "--formats" in plain
    code, plain, _ = t.run("reports schedules add mine --name X --cron weekly --formats json --delivery email")
    assert code == 1 and "--to" in plain


def test_schedules_without_the_jobs_plugin(term: Terminal) -> None:
    make_mine(term)
    code, plain, _ = term.run("reports schedules add mine --name X --cron daily --formats json")
    assert code == 1 and "jobs_unavailable" in plain


def test_permissions_are_declared() -> None:
    from qodalis_server_reports.commands import CliReportsCommandProcessor

    p = CliReportsCommandProcessor(SimpleNamespace())
    needs = {c.command: c.required_permissions for c in p.processors}
    assert needs["list"] == ["reports:read"] and needs["run"] == ["reports:run"] and needs["create"] == ["reports:write"]
    assert needs["schedules"] == ["reports:schedule"]
    by = {c.command: {s.command: s.required_permissions for s in c.processors} for c in p.processors if c.command in ("schedules", "blocks")}
    assert all(v == ["reports:schedule"] for v in by["schedules"].values()) and all(v == ["reports:write"] for v in by["blocks"].values())


# --- import --url (decision 30) ---------------------------------------------------------------------------------------

DEFINITION = {"id": "imp", "title": "Imported", "parameters": [], "blocks": [{"id": "t", "type": "table", "dataset": "sales"}],
              "datasets": [{"id": "sales", "source": {"provider": "code", "source": "sales"}}]}


def test_import_url_refusals(term: Terminal, monkeypatch: Any) -> None:
    from qodalis_server_reports import commands_author as ca

    seen: list[str] = []
    monkeypatch.setattr(ca, "_http_get", lambda url, *a, **k: seen.append(url) or json.dumps(DEFINITION).encode())
    hosts = {"example.com": ["93.184.216.34"], "rebind.example": ["93.184.216.34", "10.0.0.5"], "intranet": ["192.168.1.4"], "v6.example": ["::1"],
             "mapped.example": ["::ffff:127.0.0.1"], "meta.example": ["169.254.169.254"]}
    monkeypatch.setattr(ca, "_resolve", lambda host, port: hosts[host])
    for url in ("http://example.com/r.json", "https://localhost/r.json", "https://app.localhost/r.json", "https://127.0.0.1/r.json", "https://[::1]/r.json",
                "https://10.1.2.3/r.json", "https://169.254.169.254/x", "https://rebind.example/r.json", "https://intranet/r.json", "https://v6.example/r.json",
                "https://mapped.example/r.json", "https://meta.example/r.json", "ftp://example.com/r.json"):
        code, plain, _ = term.run(f"reports import --url {url}")
        assert code == 1 and "--url" in plain, url
    assert seen == []
    code, plain, _ = term.run("reports import --url https://example.com/r.json")
    assert code == 0 and "Imported imp" in plain and seen == ["https://example.com/r.json"]


def test_import_url_redirect_and_size_limits(term: Terminal, monkeypatch: Any) -> None:
    import http.server
    import threading
    import urllib.request

    from qodalis_server_reports import commands_author as ca

    monkeypatch.setattr(ca, "_resolve", lambda host, port: ["93.184.216.34"])
    # the real fetcher: a redirect is refused, a body over 1 MB is cut off (a local server, https is not checked below the resolver)
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1/x")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"x" * 1_200_000)

        def log_message(self, *a: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), H)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        with pytest.raises(Exception, match="redirect"):
            ca._http_get(base + "/redirect")
        data = ca._http_get(base + "/big")
        assert len(data) == ca.MAX_IMPORT_BYTES + 1  # one byte past the limit is enough to refuse
        monkeypatch.setattr(ca, "_http_get", lambda url, *a, **k: data)
        code, plain, _ = term.run("reports import --url https://example.com/big")
        assert code == 1 and "1 MB" in plain
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_edit_without_a_terminal_points_to_the_scriptable_commands(term: Terminal) -> None:
    make_mine(term)
    code, plain, _ = term.run("reports edit mine")
    assert code == 1 and "set|params|datasets|blocks" in plain


# --- the permission select --------------------------------------------------------------------------------------------

def test_required_permission_is_fed_by_the_catalog_and_a_free_value_only_by_the_flag(tmp_path: Any) -> None:
    from qodalis_server_reports.commands_common import permission_options

    t = Terminal(build(tmp_path))
    t.service.permission_catalog = lambda: [{"name": "jobs:read", "description": "Read jobs", "group": "Jobs"}, {"name": "audit:read", "description": "", "group": "Audit"}]  # type: ignore[attr-defined]
    opts = permission_options(t.service)
    assert [o["value"] for o in opts] == ["audit:read", "jobs:read"] and "Read jobs" in opts[1]["label"]
    r = run_interactive(t.result, "reports create", ["mine", "Mine", "(none)", "", "jobs:read", False, "data", "code", "sales", False, "keep", "keep", True])
    assert r.exit_code == 0, r.plain
    perm = next(p for p in r.prompts if p["message"].startswith("Required permission"))
    assert [o["value"] for o in perm["options"]] == ["(none)", "audit:read", "jobs:read"]
    assert t.definition("mine")["requiredPermission"] == "jobs:read"
    # a value outside the catalog is taken from --permission only (the select offers the catalog's names)
    code, plain, _ = t.run("reports create --id p2 --title P --provider code --source sales --no-preview --blocks none --permission custom:thing --yes")
    assert code == 0, plain
    assert t.definition("p2")["requiredPermission"] == "custom:thing"
