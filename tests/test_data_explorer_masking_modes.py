"""The masking mode of a source (``masking``: ``"off"``, ``"results"`` or ``"strict"``), on a real SQLite file, through the executor, on execute, browse,
export, describe and the source list (REST wire shape and the MCP ``data_sources`` list).  ``strict`` (the default) refuses what the text checks cannot
follow and masks result columns; ``results`` never refuses text for a mask and masks result columns by name only (an alias returns the real value: a
convenience, not protection); ``off`` ignores the rules.  ``allowed_objects`` is unaffected by the mode.  A port of the Node reference's
``data-explorer-masking-modes.test.ts`` (Follow-up 6)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator

import pytest

from qodalis_server_data_explorer import DataExplorerExecutor, DataExplorerRegistry, DataExplorerRunOptions
from qodalis_server_data_explorer.data_explorer_controller import source_to_wire
from qodalis_server_data_explorer.data_explorer_operations import DataExplorerExportRequest, is_failure
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import DataExplorerBrowseRequest, DataExplorerLanguage as L, DataExplorerProviderOptions

REAL = "alice@x.io"


@pytest.fixture
def db_file(tmp_path: Path) -> Iterator[str]:
    file = str(tmp_path / "m.sqlite")
    db = sqlite3.connect(file)
    db.executescript(
        f"""CREATE TABLE people (id integer, name text, email text, ssn text);
        INSERT INTO people VALUES (1, 'alice', '{REAL}', '111'), (2, 'bob', 'bob@y.io', '222');
        CREATE TABLE other (id integer);"""
    )
    db.commit()
    db.close()
    yield file


def build(file: str, masking: Any = None, **extra: Any) -> tuple[DataExplorerRegistry, DataExplorerExecutor]:
    registry = DataExplorerRegistry()
    values: dict[str, Any] = {
        "name": "s", "description": "s", "language": L.SQL, "dialect": "sqlite", "default_output_format": "json",
        "mask_columns": ["email"], "drop_columns": ["ssn"],
    }
    if masking is not None:
        values["masking"] = masking
    values.update(extra)
    registry.register(SqlDataExplorerProvider(file), DataExplorerProviderOptions(**values))
    return registry, DataExplorerExecutor(registry)


def text(value: Any) -> str:
    return json.dumps(value, default=str)


class TestExecute:
    @pytest.mark.parametrize("masking", [None, "strict"])
    async def test_strict_the_default_set_or_not_a_plain_mention_is_masked_the_dropped_column_is_gone_an_alias_or_a_filter_is_refused(
        self, db_file: str, masking: str | None,
    ) -> None:
        _, executor = build(db_file, masking)
        plain = await executor.execute_async({"source": "s", "query": "SELECT id, email, ssn FROM people ORDER BY id"})
        assert plain.success and plain.columns == ["id", "email"]
        assert plain.rows == [[1, "***"], [2, "***"]]
        for query in (
            "SELECT email AS e FROM people", "SELECT email 'x', * FROM people", "SELECT id FROM people WHERE email = 'bob@y.io'",
            "SELECT * FROM people ORDER BY email",
        ):
            refused = await executor.execute_async({"source": "s", "query": query})
            assert (refused.success, refused.error_code) == (False, "masked_column"), query

    async def test_results_the_text_is_never_refused_for_a_mask_a_column_is_masked_or_dropped_by_its_name(self, db_file: str) -> None:
        _, executor = build(db_file, "results")
        plain = await executor.execute_async({"source": "s", "query": "SELECT id, email, ssn FROM people ORDER BY id"})
        assert plain.success and plain.columns == ["id", "email"]
        assert plain.rows == [[1, "***"], [2, "***"]]
        filtered = await executor.execute_async({"source": "s", "query": "SELECT email FROM people WHERE email = 'bob@y.io'"})
        assert filtered.success and filtered.rows == [["***"]]
        star = await executor.execute_async({"source": "s", "query": "SELECT * FROM people ORDER BY email"})
        assert star.success and star.columns == ["id", "name", "email"]
        assert REAL not in text(star.rows)
        # The honest cost: an alias is another name
        alias = await executor.execute_async({"source": "s", "query": "SELECT email AS e FROM people ORDER BY id"})
        assert alias.success and alias.rows == [[REAL], ["bob@y.io"]]
        dropped = await executor.execute_async({"source": "s", "query": "SELECT ssn AS s FROM people ORDER BY id"})
        assert dropped.success and dropped.rows == [["111"], ["222"]]

    async def test_off_the_rules_are_ignored(self, db_file: str) -> None:
        _, executor = build(db_file, "off")
        result = await executor.execute_async({"source": "s", "query": "SELECT id, email, ssn FROM people ORDER BY id"})
        assert result.success and result.columns == ["id", "email", "ssn"]
        assert result.rows == [[1, REAL, "111"], [2, "bob@y.io", "222"]]
        alias = await executor.execute_async({"source": "s", "query": "SELECT email AS e FROM people WHERE email LIKE 'a%'"})
        assert alias.success and alias.rows == [[REAL]]

    @pytest.mark.parametrize("masking", ["off", "results", "strict"])
    async def test_allowed_objects_is_unaffected_by_the_mode(self, db_file: str, masking: str) -> None:
        _, executor = build(db_file, masking, allowed_objects=["people"])
        refused = await executor.execute_async({"source": "s", "query": "SELECT * FROM other"})
        assert (refused.success, refused.error_code) == (False, "object_not_allowed")


class TestBrowse:
    async def test_strict_refuses_a_sort_by_a_masked_column_results_and_off_sort_by_it(self, db_file: str) -> None:
        strict = await build(db_file, "strict")[1].browse_object("s", DataExplorerBrowseRequest(object="people", sort={"field": "email"}))
        assert is_failure(strict) and strict.error_code == "masked_column"
        results = await build(db_file, "results")[1].browse_object(
            "s", DataExplorerBrowseRequest(object="people", sort={"field": "email", "descending": True}),
        )
        assert not is_failure(results) and results.columns == ["id", "name", "email"]
        assert results.rows == [[2, "bob", "***"], [1, "alice", "***"]]
        off = await build(db_file, "off")[1].browse_object("s", DataExplorerBrowseRequest(object="people", sort={"field": "email"}))
        assert not is_failure(off) and off.columns == ["id", "name", "email", "ssn"]
        assert off.rows == [[1, "alice", REAL, "111"], [2, "bob", "bob@y.io", "222"]]


class TestDescribe:
    async def test_marks_the_masked_field_and_hides_the_dropped_one_in_strict_and_results_off_shows_both_as_they_are(self, db_file: str) -> None:
        for masking in ("strict", "results"):
            described = await build(db_file, masking)[1].describe_object("s", "people")
            assert not is_failure(described) and [(f.name, bool(f.masked)) for f in described.fields] == [("id", False), ("name", False), ("email", True)]
        off = await build(db_file, "off")[1].describe_object("s", "people")
        assert not is_failure(off) and [(f.name, bool(f.masked)) for f in off.fields] == [("id", False), ("name", False), ("email", False), ("ssn", False)]


class TestExport:
    @staticmethod
    async def rows_of(file: str, masking: str, **request: Any) -> tuple[list[str], list[Any]]:
        out: list[Any] = []
        columns: list[str] = []

        async def on_rows(c: Any, rows: Any) -> None:
            if c:
                columns[:] = c
            out.extend(rows)

        result = await build(file, masking)[1].export_rows(DataExplorerExportRequest("s", **request), None, DataExplorerRunOptions(), on_rows)
        assert not is_failure(result)
        return columns, out

    @pytest.mark.parametrize("request_", [{"query": "SELECT id, email, ssn FROM people ORDER BY id"}, {"object": "people"}])
    async def test_masks_and_drops_by_name_in_strict_and_results_nothing_in_off_a_query_and_an_object(
        self, db_file: str, request_: dict[str, Any],
    ) -> None:
        for masking in ("strict", "results"):
            columns, rows = await self.rows_of(db_file, masking, **request_)
            assert "ssn" not in columns
            assert REAL not in text(rows)
            assert "111" not in text(rows)
        columns, rows = await self.rows_of(db_file, "off", **request_)
        assert "ssn" in columns
        assert REAL in text(rows)

    async def test_strict_refuses_an_export_text_it_cannot_follow(self, db_file: str) -> None:
        async def sink(c: Any, r: Any) -> None:
            return None

        strict = await build(db_file, "strict")[1].export_rows(
            DataExplorerExportRequest("s", query="SELECT email AS e FROM people"), None, DataExplorerRunOptions(), sink,
        )
        assert is_failure(strict) and strict.error_code == "masked_column"


class TestTheSourceList:
    def test_reports_the_effective_mode_only_for_a_source_that_has_rules(self, db_file: str) -> None:
        assert build(db_file)[0].get_sources()[0]["masking"] == "strict"
        for masking in ("off", "results", "strict"):
            assert build(db_file, masking)[0].get_sources()[0]["masking"] == masking
        assert "masking" not in build(db_file, mask_columns=None, drop_columns=None)[0].get_sources()[0]
        assert "masking" not in build(db_file, "off", mask_columns=None, drop_columns=None)[0].get_sources()[0]

    def test_is_on_the_wire_of_get_sources_and_the_mcp_data_sources_list_only_with_rules(self, db_file: str) -> None:
        assert source_to_wire(build(db_file, "results")[0].get_sources()[0])["masking"] == "results"
        assert "masking" not in source_to_wire(build(db_file, "results", mask_columns=None, drop_columns=None)[0].get_sources()[0])

    def test_an_unknown_mode_is_a_configuration_error(self, db_file: str) -> None:
        with pytest.raises(ValueError, match="masking must be one of off, results, strict"):
            build(db_file, "loose")
