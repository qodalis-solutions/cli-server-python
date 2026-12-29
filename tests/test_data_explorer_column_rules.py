"""Follow-up 4, V1 for documents and quoted rules (ported from the Node server's ``data-explorer-column-rules.test.ts``): a
document field name is a dotted path, covered when a rule hits it or any parent of it; a rule written with the quotes of SQL is
the rule unquoted; ``column_types`` follow the same rule as the columns."""

from __future__ import annotations

from typing import Any

import pytest

from .data_explorer_fakes import ALICE, FullProvider, Harness, ok_result
from qodalis_server_data_explorer.policy.results import apply_column_policy
from qodalis_server_data_explorer.data_explorer_sets import finish_set
from qodalis_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerField,
    DataExplorerLanguage as L,
    DataExplorerObjectDetails,
    DataExplorerProviderOptions,
    DataExplorerResultSet,
)

NAMES = ["id", "address", "address.city", "address.geo.lat", "addressbook.x", "a.b.c", "a.b.c.d", "a.b", "x.a.b.c"]


class Docs(FullProvider):
    def __init__(self, calls: list[dict[str, Any]], names: list[str]) -> None:
        super().__init__(calls)
        self.names = names

    async def describe_object_async(self, obj: Any, context: Any) -> Any:
        return DataExplorerObjectDetails(
            source="", object=obj, fields=[DataExplorerField(n, "text") for n in self.names], indexes=[], references=[], properties=[],
        )


    async def browse_object_async(self, obj: Any, request: Any, fields: Any, ctx: Any) -> Any:
        self.calls.append({"op": "browse", "object": obj, "request": request, "fields": fields})
        columns = list(fields if fields is not None else self.names)
        return DataExplorerBrowseResult(
            columns=columns, rows=[[f"v-{c}" for c in columns]], row_count=1, truncated=False, execution_time=1,
            page=request.page, size=request.size or 50, total=1,
        )


class TestDocumentRules:
    @pytest.mark.parametrize(
        ("rules", "field", "covered"),
        [
            (["address"], "address.city", True),
            (["address"], "address.geo.lat", True),
            (["address"], "addressbook.x", False),
            (["b.c"], "a.b.c", True),
            (["b.c"], "a.b.c.d", True),
            (["b.c"], "a.b", False),
            (["c"], "a.b.c", True),
            (["*.city"], "address.city", True),
            (["a.b"], "x.a.b.c", True),
        ],
    )
    async def test_a_rule_covers_the_path_and_every_sub_field(self, rules: list[str], field: str, covered: bool) -> None:
        calls: list[dict[str, Any]] = []
        masked = Harness(Docs(calls, NAMES), language=L.JSON, mask_columns=rules)
        described = await masked.executor.describe_object("db", "users", ALICE)
        assert bool(next(f for f in described.fields if f.name == field).masked) is covered
        sorted_ = await masked.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": field}), ALICE)
        if covered:
            assert getattr(sorted_, "error_code", None) is not None

        calls2: list[dict[str, Any]] = []
        dropped = Harness(Docs(calls2, NAMES), language=L.JSON, drop_columns=rules)
        d2 = await dropped.executor.describe_object("db", "users", ALICE)
        assert any(f.name == field for f in d2.fields) is (not covered)
        browsed = await dropped.executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        assert getattr(browsed, "success", True) is not False
        browse_calls = [c for c in calls2 if c["op"] == "browse"]
        assert (field in (browse_calls[-1]["fields"] or [])) is (not covered)


class TestQuotedRules:
    @pytest.mark.parametrize("rule", ['"salary"', "[salary]", "`salary`", "'salary'", 'emp."salary"', '"emp"."salary"', "emp.[salary]", '*."salary"'])
    async def test_a_quoted_sql_rule_is_the_same_as_the_unquoted_one(self, rule: str) -> None:
        options = DataExplorerProviderOptions(name="db", description="", language=L.SQL, mask_columns=[rule])
        probe = apply_column_policy(ok_result(columns=["salary"], rows=[[900]]), options)
        assert probe.rows[0][0] == "***"

        calls: list[dict[str, Any]] = []
        h = Harness(Docs(calls, ["id", "salary"]), mask_columns=[rule])
        result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "salary"}), ALICE)
        assert getattr(result, "error_code", None) == "masked_column"

    async def test_a_rule_that_is_nothing_once_unquoted_is_dropped(self) -> None:
        options = DataExplorerProviderOptions(name="db", description="", language=L.SQL, mask_columns=['""'])
        probe = apply_column_policy(ok_result(columns=["salary"], rows=[[900]]), options)
        assert probe.rows == [[900]]


class TestColumnTypes:
    def test_the_types_of_the_dropped_columns_leave_with_them_by_the_same_rule_as_the_columns(self) -> None:
        # `drop_columns: ['users.ssn']` drops `ssn` by its last part: a whole-name match left `name` with `ssn`'s type
        options = DataExplorerProviderOptions(name="db", description="", language=L.SQL, drop_columns=["users.ssn"])
        result_set = DataExplorerResultSet(
            columns=["id", "ssn", "name"], rows=[[1, "x", "n"]], row_count=1, truncated=False, execution_time=1, statement="s",
            column_types=["int", "text-ssn", "text"],
        )
        assert finish_set(result_set, options, 100) is None
        assert result_set.columns == ["id", "name"]
        assert result_set.column_types == ["int", "text"]

    def test_a_quoted_drop_rule_filters_the_types_too(self) -> None:
        options = DataExplorerProviderOptions(name="db", description="", language=L.SQL, drop_columns=['"ssn"'])
        result_set = DataExplorerResultSet(
            columns=["id", "ssn"], rows=[[1, "x"]], row_count=1, truncated=False, execution_time=1, statement="s", column_types=["int", "text"],
        )
        assert finish_set(result_set, options, 100) is None
        assert result_set.columns == ["id"] and result_set.column_types == ["int"]
