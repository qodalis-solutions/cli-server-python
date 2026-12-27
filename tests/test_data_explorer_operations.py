"""The data explorer executor's structured operations (objects, describe, browse, count, explain, export), batches, write
confirmation, running requests and capabilities (spec: web-cli docs/superpowers/specs/2026-12-26-data-explorer-workbench-design.md).
Fake providers record their calls.  A port of the Node reference's data-explorer-operations tests."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime
from typing import Any

import pytest
from .data_explorer_fakes import (
    ALICE, AUDIT, BOB, ORDER_ITEMS, OBJECTS, SALES_ORDERS, USERS,
    ExecuteOnlyProvider, execute_confirmed, FullProvider, Harness, NoExportProvider, SchemaProvider, only, ok_result, opts, result_set,
)

from qodalis_cli_data_explorer import (
    DataExplorerCapabilityExtras,
    DataExplorerExecutor,
    DataExplorerExplainRequest,
    DataExplorerExportRequest,
    DataExplorerRateLimiter,
    DataExplorerRegistry,
    DataExplorerRunningRequests,
    DataExplorerRunOptions,
    capabilities_of,
    is_failure,
    kind_of,
    terms_of,
)
from qodalis_cli_data_explorer import data_explorer_policy_ops as executor_module
from qodalis_cli_server_abstractions import (
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerCaller,
    DataExplorerLanguage as L,
    DataExplorerObject,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerResult,
    DataExplorerTerms,
    IDataExplorerProvider,
)


def code_of(result: Any) -> str | None:
    return getattr(result, "error_code", None)


# ── kind, terms and capabilities ─────────────────────────────────────


class TestKindTermsAndCapabilities:
    def test_derive_kind_and_terms_from_the_language_unless_the_source_sets_them(self) -> None:
        table = [
            (L.SQL, "relational", "table", "column"),
            (L.JSON, "document", "collection", "field"),
            (L.SHELL, "document", "collection", "field"),
            (L.REDIS, "keyvalue", "key", "field"),
            (L.ELASTICSEARCH, "search", "index", "field"),
            (L.GRAPHQL, "other", "object", "field"),
        ]
        for language, kind, obj, field in table:
            assert kind_of(opts(language=language)) == kind
            assert terms_of(opts(language=language)) == DataExplorerTerms(object=obj, field=field)
        assert kind_of(opts(kind="search")) == "search"

    def test_namespace_term_is_schema_for_postgres_and_sql_server_only_and_an_explicit_terms_wins(self) -> None:
        assert terms_of(opts(dialect="postgres")) == DataExplorerTerms("table", "column", "schema")
        assert terms_of(opts(dialect="mssql")) == DataExplorerTerms("table", "column", "schema")
        assert terms_of(opts(dialect="mysql")) == DataExplorerTerms("table", "column")
        assert terms_of(opts(dialect="sqlite")) == DataExplorerTerms("table", "column")
        assert terms_of(opts(dialect="postgres", terms=DataExplorerTerms("table", "column"))) == DataExplorerTerms("table", "column")
        assert terms_of(opts(language=L.JSON, dialect="postgres")) == DataExplorerTerms("collection", "field")
        assert terms_of(opts(terms=DataExplorerTerms("index", "field", "database"))) == DataExplorerTerms("index", "field", "database")

    def test_says_what_each_kind_of_provider_can_do(self) -> None:
        calls: list[dict[str, Any]] = []
        extras = DataExplorerCapabilityExtras(saved_queries=True, manage_saved_queries=False)
        full = capabilities_of(FullProvider(calls), opts(), ALICE, extras)
        assert dataclasses.asdict(full) == {
            "objects": True, "describe": True, "browse": "page", "browse_sort": True, "count": True, "explain": True, "cancel": "database",
            "multiple_results": True, "parameters": True, "export": True, "saved_queries": True, "manage_saved_queries": False,
            "relations": False, "access": False,
        }
        schema_only = capabilities_of(SchemaProvider(calls), opts(), ALICE, extras)
        assert (schema_only.objects, schema_only.describe, schema_only.browse, schema_only.browse_sort, schema_only.count) == (True, True, False, False, False)
        assert (schema_only.explain, schema_only.cancel, schema_only.multiple_results) == (False, "request", False)
        no_access = DataExplorerCaller(has_permission=lambda p: False)
        bare = capabilities_of(ExecuteOnlyProvider(calls), opts(language=L.REDIS, export_permissions=["data:export"]), no_access, extras)
        assert (bare.objects, bare.describe, bare.browse, bare.parameters, bare.export) == (False, False, False, False, False)
        cursor = FullProvider(calls)
        cursor.capabilities = {"browse": "cursor", "parameters": False}
        changed = capabilities_of(cursor, opts(), ALICE, extras)
        assert (changed.browse, changed.browse_sort, changed.parameters) == ("cursor", False, False)

    def test_get_sources_returns_kind_terms_capabilities_and_max_rows(self) -> None:
        h = Harness(FullProvider([]), max_rows=250)
        [source] = h.registry.get_sources(ALICE, DataExplorerCapabilityExtras(True, True))
        assert (source["name"], source["kind"], source["max_rows"]) == ("db", "relational", 250)
        assert source["terms"] == {"object": "table", "field": "column"}
        assert source["capabilities"]["objects"] is True and source["capabilities"]["saved_queries"] is True
        assert source["capabilities"]["manage_saved_queries"] is True
        plain = Harness(ExecuteOnlyProvider([])).registry.get_sources()[0]
        assert plain["max_rows"] == 1000
        assert plain["capabilities"]["saved_queries"] is False and plain["capabilities"]["manage_saved_queries"] is False


# ── running requests ─────────────────────────────────────────────────


class TestRunningRequests:
    async def test_cancels_a_request_of_its_owner_and_removes_it_when_done(self) -> None:
        running = DataExplorerRunningRequests()
        ticket = running.start("r1", ALICE)
        assert not ticket.signal.is_set()
        assert running.cancel("r1", BOB) is False
        assert not ticket.signal.is_set()
        assert running.cancel("nope", ALICE) is False
        assert running.cancel("r1", ALICE) is True
        assert ticket.signal.is_set()
        ticket.done()
        assert running.cancel("r1", ALICE) is False

    async def test_refuses_a_duplicate_id_of_the_same_owner_allows_another_owner_and_a_finished_id(self) -> None:
        running = DataExplorerRunningRequests()
        first = running.start("r1", ALICE)
        again = running.start("r1", ALICE)
        assert again.error
        again.done()
        assert running.cancel("r1", ALICE) is True
        assert first.signal.is_set()
        assert running.start("r1", BOB).error is None
        first.done()
        assert running.start("r1", ALICE).error is None

    async def test_does_not_register_a_request_without_an_id_but_it_follows_the_callers_signal(self) -> None:
        running = DataExplorerRunningRequests()
        caller_signal = asyncio.Event()
        ticket = running.start(None, None, caller_signal)
        assert ticket.error is None and not ticket.signal.is_set()
        caller_signal.set()
        await asyncio.sleep(0.01)
        assert ticket.signal.is_set()

    async def test_owns_a_request_by_user_id_then_remote_address_then_anonymous(self) -> None:
        running = DataExplorerRunningRequests()
        running.start("a", DataExplorerCaller(remote_address="10.0.0.1"))
        assert running.cancel("a", DataExplorerCaller(remote_address="10.0.0.2")) is False
        assert running.cancel("a", DataExplorerCaller(remote_address="10.0.0.1")) is True
        running.start("b", None)
        assert running.cancel("b", DataExplorerCaller()) is True


# ── every operation ──────────────────────────────────────────────────

OPERATIONS = {
    "list_objects": lambda e, c=None: e.list_objects("db", DataExplorerObjectsRequest(), c),
    "describe_object": lambda e, c=None: e.describe_object("db", "users", c),
    "browse_object": lambda e, c=None: e.browse_object("db", DataExplorerBrowseRequest(object="users"), c),
    "count_object": lambda e, c=None: e.count_object("db", "users", c),
    "explain": lambda e, c=None: e.explain(DataExplorerExplainRequest("db", "SELECT 1"), c),
    "export_rows": lambda e, c=None: e.export_rows(DataExplorerExportRequest("db", query="SELECT 1"), c, DataExplorerRunOptions(), _discard),
}


async def _discard(columns: Any, rows: Any) -> None:
    return None


class TestEveryOperation:
    @pytest.mark.parametrize("name", list(OPERATIONS))
    async def test_an_unknown_source_answers_unknown_source(self, name: str) -> None:
        h = Harness(FullProvider([]), name="other")
        result = await OPERATIONS[name](h.executor)
        assert is_failure(result) and code_of(result) == "unknown_source"

    @pytest.mark.parametrize("name", list(OPERATIONS))
    async def test_a_caller_without_the_sources_permission_gets_forbidden_and_the_provider_is_not_called(self, name: str) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), required_permissions=["data:prod"])
        result = await OPERATIONS[name](h.executor, DataExplorerCaller(user_id="x", has_permission=lambda p: False))
        assert is_failure(result) and code_of(result) == "forbidden"
        assert calls == []

    async def test_browse_count_describe_explain_and_export_count_one_query_each_listing_counts_none(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), DataExplorerRateLimiter(), rate_limit=_limit(5))
        for _ in range(20):
            assert not is_failure(await h.executor.list_objects("db", DataExplorerObjectsRequest(), ALICE))
        steps = ["browse_object", "count_object", "describe_object", "explain", "export_rows"]
        for step in steps:
            assert not is_failure(await OPERATIONS[step](h.executor, ALICE))
        for step in steps:
            assert code_of(await OPERATIONS[step](h.executor, ALICE)) == "rate_limited"
        assert (await h.executor.execute_async({"source": "db", "query": "SELECT 1"}, ALICE)).error_code == "rate_limited"
        # Another caller has its own window
        assert not is_failure(await h.executor.count_object("db", "users", BOB))

    async def test_an_execute_of_three_statements_is_one_query_estimates_of_a_confirmation_are_not_counted(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), read_only=False, rate_limit=_limit(3))
        script = "SELECT 1; SELECT 2; SELECT 3"
        assert (await h.executor.execute_async({"source": "db", "query": script}, ALICE)).success
        assert (await h.executor.execute_async({"source": "db", "query": script}, ALICE)).success
        write = {"source": "db", "query": "UPDATE users SET email = 1 WHERE id > 1", "confirm_writes": True}
        assert (await h.executor.execute_async(write, ALICE)).error_code == "confirmation_required"
        assert len(only(calls, "execute")) == 1  # the estimate, run although the window had one query left
        # The window is now full: the confirmation answer counted as the third query
        assert (await h.executor.execute_async({**write, "confirmed": True}, ALICE)).error_code == "rate_limited"


def _limit(n: int) -> Any:
    from qodalis_cli_server_abstractions import DataExplorerRateLimit

    return DataExplorerRateLimit(max_queries=n, window_seconds=60)


# ── listObjects ──────────────────────────────────────────────────────


class TestListObjects:
    async def test_lists_from_the_schema_for_a_provider_that_has_only_a_schema(self) -> None:
        h = Harness(SchemaProvider([]))
        everything = await h.executor.list_objects("db", DataExplorerObjectsRequest(), ALICE)
        assert (everything.source, everything.total) == ("db", 4)
        assert [o.name for o in everything.items] == ["audit", "sales.orders", "users", "v_users"]
        sales = next(o for o in everything.items if o.name == "sales.orders")
        assert dataclasses.asdict(sales) == {"name": "sales.orders", "namespace": "sales", "label": "orders", "type": "table", "subtype": None, "rows": None}
        assert next(o for o in everything.items if o.name == "v_users").type == "view"
        found = await h.executor.list_objects("db", DataExplorerObjectsRequest(q="USER"), ALICE)
        assert [o.name for o in found.items] == ["users", "v_users"]
        page2 = await h.executor.list_objects("db", DataExplorerObjectsRequest(page=2, size=2), ALICE)
        assert [o.name for o in page2.items] == ["users", "v_users"] and page2.total == 4
        ns = await h.executor.list_objects("db", DataExplorerObjectsRequest(namespace="sales"), ALICE)
        assert [o.name for o in ns.items] == ["sales.orders"]

    async def test_hides_what_allowed_objects_hides_in_the_schema_backed_list_and_in_the_provider_list(self) -> None:
        h = Harness(SchemaProvider([]), allowed_objects=["users", "v_*"])
        listed = await h.executor.list_objects("db", DataExplorerObjectsRequest(), ALICE)
        assert [o.name for o in listed.items] == ["users", "v_users"]
        items = await Harness(FullProvider([]), allowed_objects=["users"]).executor.list_objects("db", DataExplorerObjectsRequest(), ALICE)
        assert [o.name for o in items.items] == ["users"] and items.total == 1

    async def test_passes_a_provider_page_through_and_answers_not_supported_without_a_list_or_a_schema(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls))
        page = await h.executor.list_objects("db", DataExplorerObjectsRequest(q="order", page=1, size=10), ALICE)
        assert page.total == 2
        assert (only(calls, "list")[0]["q"], only(calls, "list")[0]["page"], only(calls, "list")[0]["size"]) == ("order", 1, 10)
        refused = await Harness(ExecuteOnlyProvider([])).executor.list_objects("db", DataExplorerObjectsRequest(), ALICE)
        assert code_of(refused) == "not_supported"

    async def test_lets_a_cursor_provider_page_by_cursor_and_filters_its_items(self) -> None:
        provider = FullProvider([])
        provider.capabilities = {"browse": "cursor"}

        async def list_objects(request: Any, context: Any) -> DataExplorerObjectsPage:
            if request.cursor == "2":
                return DataExplorerObjectsPage(source="", items=[DataExplorerObject("k:3", "k:3", "key")])
            return DataExplorerObjectsPage(source="", items=[DataExplorerObject("k:1", "k:1", "key"), DataExplorerObject("hidden:1", "hidden:1", "key")], next_cursor="2")

        provider.list_objects_async = list_objects  # type: ignore[method-assign]
        h = Harness(provider, allowed_objects=["k:*"], language=L.REDIS)
        first = await h.executor.list_objects("db", DataExplorerObjectsRequest(size=10), ALICE)
        assert first.next_cursor == "2" and [o.name for o in first.items] == ["k:1"]
        second = await h.executor.list_objects("db", DataExplorerObjectsRequest(cursor="2"), ALICE)
        assert [o.name for o in second.items] == ["k:3"]


# ── describeObject ───────────────────────────────────────────────────


class TestDescribeObject:
    async def test_answers_the_schema_backed_default_for_a_provider_with_only_a_schema(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(SchemaProvider(calls)).executor.describe_object("db", "users", ALICE)
        assert (result.source, result.object.name, result.object.type) == ("db", "users", "table")
        assert (result.indexes, result.references, result.properties) == ([], [], [])
        assert [(f.name, f.type, f.nullable, f.key) for f in result.fields] == [
            ("id", "int", False, "primary"), ("email", "text", True, None), ("ssn", "text", True, None),
        ]
        assert result.sample is None
        assert only(calls, "execute") == []

    async def test_removes_dropped_fields_marks_masked_fields_and_masks_the_sample(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), drop_columns=["ssn"], mask_columns=["email"])
        result = await h.executor.describe_object("db", "users", ALICE)
        assert not is_failure(result), result
        assert [f.name for f in result.fields] == ["id", "email"]
        assert next(f for f in result.fields if f.name == "email").masked is True
        assert next(f for f in result.fields if f.name == "id").masked is None
        assert [i.name for i in result.indexes] == ["pk"]
        assert result.sample.columns == ["id", "email"] and result.sample.rows == [[1, "***"]]
        # The sample is read through browse with the same fields
        browse = only(calls, "browse")[0]
        assert browse["fields"] == ["id", "email"] and (browse["request"].page, browse["request"].size) == (1, 5)

    async def test_answers_unknown_object_for_a_name_the_listing_does_not_hold_and_does_not_call_describe(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.describe_object("db", "nope", ALICE)
        assert code_of(result) == "unknown_object"
        assert only(calls, "describe") == []


# ── browseObject ─────────────────────────────────────────────────────


HOSTILE = ['x"; DROP TABLE y; --', "a b", "users; DROP TABLE users", "users' OR '1'='1", "USERS", " users", "users\n", "", "u*", "../etc/passwd"]


class TestBrowseObject:
    async def test_only_ever_passes_the_listed_object_to_the_provider(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls))
        for name in HOSTILE:
            assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object=name), ALICE)) == "unknown_object"
        assert only(calls, "browse") == [] and only(calls, "describe") == [] and only(calls, "execute") == []

    async def test_passes_a_listed_object_whose_own_name_is_not_a_plain_identifier_as_the_listing_has_it(self) -> None:
        calls: list[dict[str, Any]] = []
        odd = DataExplorerObject(name='x"; DROP TABLE y; --', label="odd", type="table", subtype="weird")
        provider = FullProvider(calls)

        async def list_objects(request: Any, context: Any) -> DataExplorerObjectsPage:
            calls.append({"op": "list", "q": request.q})
            return DataExplorerObjectsPage(source="", items=[o for o in [USERS, odd, ORDER_ITEMS] if (request.q or "") in o.name], total=3)

        provider.list_objects_async = list_objects  # type: ignore[method-assign]
        h = Harness(provider)
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object='x"; DROP TABLE y; --'), ALICE))
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="order items"), ALICE))
        browses = only(calls, "browse")
        assert browses[0]["object"] == odd and browses[1]["object"] == ORDER_ITEMS
        # The request the provider gets carries the listed name, not a client field
        assert browses[0]["request"].object == 'x"; DROP TABLE y; --'

    async def test_refuses_an_object_the_listing_does_not_hold_even_when_an_allowed_pattern_matches_it(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), allowed_objects=["public_*", "users"])
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="public_secrets"), ALICE)) == "unknown_object"
        assert only(calls, "browse") == []

    async def test_refuses_a_listed_object_that_allowed_objects_hides_as_unknown_object(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), allowed_objects=["users"])
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="audit"), ALICE)) == "unknown_object"
        assert code_of(await h.executor.count_object("db", "audit", ALICE)) == "unknown_object"
        assert code_of(await h.executor.describe_object("db", "audit", ALICE)) == "unknown_object"
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE))
        assert len(only(calls, "browse")) == 1 and only(calls, "count") == [] and only(calls, "describe") == []

    async def test_resolves_an_object_of_a_schema_backed_source_from_the_schema(self) -> None:
        calls: list[dict[str, Any]] = []

        class Schemed(SchemaProvider):
            async def browse_object_async(self, obj: Any, request: Any, fields: Any, ctx: Any) -> DataExplorerBrowseResult:
                calls.append({"op": "browse", "object": obj, "fields": fields})
                return DataExplorerBrowseResult(columns=["id"], rows=[[1]], row_count=1, truncated=False, execution_time=1, size=request.size or 50)

        h = Harness(Schemed(calls))
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="sales.orders"), ALICE))
        assert only(calls, "browse")[0]["object"] == SALES_ORDERS
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="missing"), ALICE)) == "unknown_object"

    async def test_refuses_a_sort_field_that_describe_does_not_list_and_one_that_describe_drops(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), drop_columns=["ssn"])
        for field in ["nope", "ssn", "id; DROP TABLE users", "ID"]:
            result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": field}), ALICE)
            assert code_of(result) == "not_supported" and field in result.error
        assert only(calls, "browse") == []
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "email", "descending": True}), ALICE))
        assert only(calls, "browse")[0]["request"].sort == {"field": "email", "descending": True}

    async def test_gives_the_provider_the_described_fields_minus_dropped_ones_or_none_without_drop_columns(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls), drop_columns=["ssn"]).executor.browse_object(
            "db", DataExplorerBrowseRequest(object="users", page=2, size=25), ALICE,
        )
        assert result.columns == ["id", "email"] and (result.page, result.size) == (2, 25)
        browse = only(calls, "browse")[0]
        assert browse["fields"] == ["id", "email"] and (browse["request"].page, browse["request"].size) == (2, 25)
        calls.clear()
        await Harness(FullProvider(calls)).executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        assert only(calls, "browse")[0]["fields"] is None and only(calls, "describe") == []

    async def test_applies_the_column_policy_to_the_rows_and_clamps_the_size(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), mask_columns=["email"])
        result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", size=5000), ALICE)
        assert result.columns == ["id", "email", "ssn"] and result.rows == [[1, "***", "111-22"]]
        assert only(calls, "browse")[0]["request"].size == 200
        calls.clear()
        await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", size=0, page=-3), ALICE)
        request = only(calls, "browse")[0]["request"]
        assert (request.size, request.page) == (50, 1)

    async def test_is_not_supported_without_browse_object_async_without_calling_the_provider(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(SchemaProvider(calls)).executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        assert code_of(result) == "not_supported" and only(calls, "execute") == []

    async def test_prefers_resolve_object_async_still_checks_allowed_objects_and_requires_the_exact_name(self) -> None:
        calls: list[dict[str, Any]] = []
        key = DataExplorerObject(name="user:1", label="user:1", type="key", subtype="hash")
        provider = FullProvider(calls)

        async def resolve(name: str, context: Any) -> DataExplorerObject | None:
            calls.append({"op": "resolve", "name": name})
            if name == "user:1":
                return key
            if name == "liar":
                return dataclasses.replace(key, name="other:1")
            if name == "secret:1":
                return DataExplorerObject(name, name, "key")
            return None

        provider.resolve_object_async = resolve  # type: ignore[method-assign]
        h = Harness(provider, allowed_objects=["user:*"], language=L.REDIS)
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="user:1"), ALICE))
        assert only(calls, "browse")[0]["object"] == key
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="secret:1"), ALICE)) == "unknown_object"
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="liar"), ALICE)) == "unknown_object"
        assert code_of(await h.executor.count_object("db", "nothing", ALICE)) == "unknown_object"
        assert only(calls, "list") == [] and len(only(calls, "browse")) == 1

    async def test_resolves_a_cursor_source_by_asking_its_list_for_the_exact_name(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls)
        provider.capabilities = {"browse": "cursor"}

        async def list_objects(request: Any, context: Any) -> DataExplorerObjectsPage:
            calls.append({"op": "list", "q": request.q})
            keys = ["user:1", "user:10", "user:1:meta"]
            return DataExplorerObjectsPage(source="", items=[DataExplorerObject(k, k, "key") for k in keys if (request.q or "") in k])

        provider.list_objects_async = list_objects  # type: ignore[method-assign]
        h = Harness(provider, language=L.REDIS)
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="user:1"), ALICE))
        assert only(calls, "list")[0]["q"] == "user:1"
        assert only(calls, "browse")[0]["object"] == DataExplorerObject("user:1", "user:1", "key")
        assert code_of(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="user:"), ALICE)) == "unknown_object"
        assert len(only(calls, "browse")) == 1

    async def test_follows_the_pages_of_the_list_while_looking_for_the_name(self) -> None:
        calls: list[dict[str, Any]] = []
        many = [DataExplorerObject(f"t{i:03d}", f"t{i}", "table") for i in range(450)]
        provider = FullProvider(calls)

        async def list_objects(request: Any, context: Any) -> DataExplorerObjectsPage:
            calls.append({"op": "list", "page": request.page})
            page, size = request.page or 1, request.size or 50
            return DataExplorerObjectsPage(source="", items=many[(page - 1) * size : page * size], total=len(many))

        provider.list_objects_async = list_objects  # type: ignore[method-assign]
        h = Harness(provider)
        assert is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="t450"), ALICE))
        assert not is_failure(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="t449"), ALICE))
        assert only(calls, "browse")[0]["object"].name == "t449"
        assert [c["page"] for c in only(calls, "list")] == [1, 2, 3, 1, 2, 3]

    async def test_answers_cancelled_when_the_provider_is_aborted_and_timeout_when_it_hangs(self) -> None:
        def hang() -> FullProvider:
            provider = FullProvider([])

            async def browse(obj: Any, request: Any, fields: Any, ctx: Any) -> DataExplorerBrowseResult:
                await ctx.signal.wait()
                raise RuntimeError("stopped")

            provider.browse_object_async = browse  # type: ignore[method-assign]
            return provider

        timed = await Harness(hang(), timeout=30).executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        assert (code_of(timed), timed.error) == ("timeout", "Query timed out after 30ms")
        signal = asyncio.Event()
        second = Harness(hang(), timeout=5000)
        pending = asyncio.ensure_future(second.executor.browse_object(
            "db", DataExplorerBrowseCall(object="users", request_id="b1"), ALICE, DataExplorerRunOptions(signal=signal),
        ))
        await asyncio.sleep(0.05)
        signal.set()
        cancelled = await pending
        assert (code_of(cancelled), cancelled.error) == ("cancelled", "Query cancelled")
        # A request the running registry knows
        third = Harness(hang(), timeout=5000)
        pending = asyncio.ensure_future(third.executor.browse_object("db", DataExplorerBrowseCall(object="users", request_id="b2"), ALICE))
        await asyncio.sleep(0.05)
        assert third.executor.running.cancel("b2", BOB) is False
        assert third.executor.running.cancel("b2", ALICE) is True
        assert code_of(await pending) == "cancelled"
        assert third.executor.running.cancel("b2", ALICE) is False


from qodalis_cli_data_explorer import DataExplorerBrowseCall  # noqa: E402


# ── countObject and explain ──────────────────────────────────────────


class TestCountObject:
    async def test_counts_through_the_provider_and_is_not_supported_without_it(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls))
        result = await h.executor.count_object("db", "order items", ALICE)
        assert (result.source, result.object, result.count, result.estimated) == ("db", "order items", 3, False)
        assert only(calls, "count")[0]["object"] == ORDER_ITEMS
        assert code_of(await Harness(SchemaProvider([])).executor.count_object("db", "users", ALICE)) == "not_supported"
        assert code_of(await h.executor.count_object("db", 'x"; DROP TABLE y; --', ALICE)) == "unknown_object"


class TestExplain:
    async def test_explains_a_single_statement_and_never_runs_it(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.explain(DataExplorerExplainRequest("db", "SELECT * FROM users"), ALICE)
        assert (result.source, result.format, result.text) == ("db", "text", "Seq Scan")
        assert only(calls, "explain")[0]["query"] == "SELECT * FROM users" and only(calls, "execute") == []

    async def test_applies_the_statement_checks_read_only_objects_masked_columns_one_statement(self) -> None:
        calls: list[dict[str, Any]] = []
        ro = Harness(FullProvider(calls)).executor
        assert code_of(await ro.explain(DataExplorerExplainRequest("db", "DELETE FROM users"), ALICE)) == "read_only"
        assert code_of(await ro.explain(DataExplorerExplainRequest("db", "SELECT 1; SELECT 2"), ALICE)) == "single_statement"
        writable = Harness(FullProvider(calls), read_only=False).executor
        assert not is_failure(await writable.explain(DataExplorerExplainRequest("db", "DELETE FROM users WHERE id = 1"), ALICE))
        restricted = Harness(FullProvider(calls), allowed_objects=["users"], mask_columns=["ssn"]).executor
        assert code_of(await restricted.explain(DataExplorerExplainRequest("db", "SELECT * FROM audit"), ALICE)) == "object_not_allowed"
        assert code_of(await restricted.explain(DataExplorerExplainRequest("db", "SELECT upper(ssn) FROM users"), ALICE)) == "masked_column"
        assert len(only(calls, "explain")) == 1

    async def test_is_not_supported_without_explain_async(self) -> None:
        result = await Harness(ExecuteOnlyProvider([])).executor.explain(DataExplorerExplainRequest("db", "SELECT 1"), ALICE)
        assert code_of(result) == "not_supported"


# ── executeAsync ─────────────────────────────────────────────────────


class TestExecuteResults:
    async def test_keeps_todays_fields_for_a_plain_request_and_adds_results_and_messages(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.execute_async({"source": "db", "query": "SELECT 1"}, ALICE)
        assert (result.success, result.source, result.columns, result.rows, result.row_count, result.truncated, result.error) == (
            True, "db", ["n"], [[1]], 1, False, None,
        )
        assert len(result.results) == 1
        assert (result.results[0].columns, result.results[0].rows, result.results[0].row_count, result.results[0].truncated) == (["n"], [[1]], 1, False)
        assert result.messages == ["1 rows"]
        assert only(calls, "execute")[0]["query"] == "SELECT 1" and only(calls, "batch") == []

    async def test_passes_the_single_statement_to_the_provider_as_it_was_written_with_the_row_limit_in_the_context(self) -> None:
        calls: list[dict[str, Any]] = []
        await Harness(FullProvider(calls), max_rows=25).executor.execute_async({"source": "db", "query": "  SELECT 1 ;  "}, ALICE)
        assert only(calls, "execute")[0]["query"] == "  SELECT 1 ;  " and only(calls, "execute")[0]["max_rows"] == 25
        calls.clear()
        await Harness(FullProvider(calls)).executor.execute_async({"source": "db", "query": "SELECT 1"})
        assert only(calls, "execute")[0]["max_rows"] == 1000

    async def test_caps_an_untrusted_caller_at_the_sources_limit_and_a_trusted_run_only_by_the_source_or_the_run(self) -> None:
        rows = [[i] for i in range(1500)]
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls, lambda ctx: ok_result(rows=list(rows), row_count=1500))
        # A source whose max_rows is not set (0) is capped at 1000 for an untrusted caller and not at all for a trusted run
        h = Harness(provider, max_rows=0)
        untrusted = await h.executor.execute_async({"source": "db", "query": "SELECT n FROM t"}, ALICE)
        assert (untrusted.row_count, untrusted.truncated) == (1000, True)
        trusted = await h.executor.execute_async({"source": "db", "query": "SELECT n FROM t"}, None, DataExplorerRunOptions(trusted=True))
        assert (trusted.row_count, trusted.truncated, len(trusted.rows)) == (1500, False, 1500)
        assert only(calls, "execute")[1]["max_rows"] > 100000
        by_run = await h.executor.execute_async({"source": "db", "query": "SELECT n FROM t"}, None, DataExplorerRunOptions(trusted=True, max_rows=10))
        assert (by_run.row_count, by_run.truncated) == (10, True)
        by_source = Harness(FullProvider([], lambda ctx: ok_result(rows=list(rows), row_count=1500)), max_rows=20)
        capped = await by_source.executor.execute_async({"source": "db", "query": "SELECT n FROM t"}, None, DataExplorerRunOptions(trusted=True))
        assert (capped.row_count, capped.truncated) == (20, True)

    async def test_cuts_rows_beyond_max_rows_and_says_so(self) -> None:
        rows = [[i] for i in range(11)]
        h = Harness(FullProvider([], lambda ctx: ok_result(rows=rows, row_count=11)), max_rows=10)
        result = await h.executor.execute_async({"source": "db", "query": "SELECT n FROM t"})
        assert (result.row_count, result.truncated, len(result.rows)) == (10, True, 10)
        assert (result.results[0].row_count, result.results[0].truncated) == (10, True)

    async def test_sends_integers_beyond_2_53_and_decimals_as_strings_dates_as_iso_text_and_names_the_column_types(self) -> None:
        big = 9007199254740993
        when = datetime.datetime(2026, 12, 26, 10, 0, 0, tzinfo=datetime.timezone.utc)
        provider = FullProvider([], lambda ctx: ok_result(
            columns=["a", "b", "c", "d", "e"], rows=[[big, "x", when, None, 1], [None, "y", when, None, 2]], row_count=2,
        ))
        result = await Harness(provider).executor.execute_async({"source": "db", "query": "SELECT * FROM t"})
        assert result.rows[0] == ["9007199254740993", "x", "2026-12-26T10:00:00.000Z", None, 1]
        assert result.column_types == ["bigint", "string", "date", None, "number"]
        assert result.results[0].column_types == result.column_types

    async def test_lets_a_provider_supplied_column_type_win_and_drops_the_type_of_a_dropped_column(self) -> None:
        provider = FullProvider([], lambda ctx: ok_result(
            columns=["id", "ssn", "name"], column_types=["int4", "text", "varchar"], rows=[[1, "s", "n"]], row_count=1,
        ))
        result = await Harness(provider, drop_columns=["ssn"]).executor.execute_async({"source": "db", "query": "SELECT id, ssn, name FROM t"})
        assert result.columns == ["id", "name"] and result.column_types == ["int4", "varchar"] and result.rows == [[1, "n"]]

    async def test_normalises_document_rows_and_leaves_column_types_out(self) -> None:
        when = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
        provider = FullProvider([], lambda ctx: ok_result(columns=None, rows=[{"_id": "a", "n": 9007199254740993, "d": when}], row_count=1, language=L.JSON))
        result = await Harness(provider, language=L.JSON).executor.execute_async({"source": "db", "query": "db.users.find({})"})
        assert result.rows == [{"_id": "a", "n": "9007199254740993", "d": "2026-01-01T00:00:00.000Z"}]
        assert result.column_types is None

    async def test_reports_affected_rows(self) -> None:
        provider = FullProvider([], lambda ctx: ok_result(columns=[], rows=[], row_count=0, affected_rows=4))
        result = await execute_confirmed(Harness(provider, read_only=False).executor, {"source": "db", "query": "UPDATE users SET email = 1"})
        assert result.messages == ["4 rows affected"] and result.results[0].affected_rows == 4

    async def test_still_fixes_the_case_of_a_name_once_and_shows_the_executed_query(self) -> None:
        calls: list[dict[str, Any]] = []

        class Casing(SchemaProvider):
            async def execute_async(self, ctx: Any) -> DataExplorerResult:
                calls.append({"op": "execute", "query": ctx.query})
                if '"Users"' in ctx.query:
                    return ok_result()
                return ok_result(success=False, error='relation "users" does not exist', rows=[], row_count=0, columns=None)

            async def get_schema_async(self, options: Any) -> Any:
                from qodalis_cli_server_abstractions import DataExplorerSchemaResult, DataExplorerSchemaTable

                return DataExplorerSchemaResult(source="db", tables=[DataExplorerSchemaTable("Users", "table", [])])

        result = await Harness(Casing(calls)).executor.execute_async({"source": "db", "query": "select * from users"})
        assert result.success and result.executed_query == 'select * from "Users"'
        assert 'Ran as: select * from "Users"' in result.messages

    async def test_answers_cancelled_through_cancel_running_and_the_provider_sees_its_signal_set(self) -> None:
        seen: list[asyncio.Event] = []
        started = asyncio.Event()

        class Waiting(FullProvider):
            async def execute_async(self, ctx: Any) -> DataExplorerResult:
                seen.append(ctx.signal)
                started.set()
                await ctx.signal.wait()
                raise RuntimeError("driver aborted")

        h = Harness(Waiting([]), timeout=5000)
        pending = asyncio.ensure_future(h.executor.execute_async({"source": "db", "query": "SELECT 1", "request_id": "run-1"}, ALICE))
        await started.wait()
        assert h.executor.running.cancel("run-1", BOB) is False
        assert not seen[0].is_set()
        assert h.executor.running.cancel("run-1", ALICE) is True
        result = await pending
        assert (result.success, result.error_code, result.error) == (False, "cancelled", "Query cancelled")
        await asyncio.sleep(0)
        assert seen[0].is_set()
        assert h.executor.running.cancel("run-1", ALICE) is False

    async def test_answers_timeout_when_the_timer_fires_and_cancelled_when_the_caller_aborts(self) -> None:
        class Never(FullProvider):
            async def execute_async(self, ctx: Any) -> DataExplorerResult:
                await asyncio.Event().wait()
                raise AssertionError

        h = Harness(Never([]), timeout=25)
        timed = await h.executor.execute_async({"source": "db", "query": "SELECT 1"})
        assert (timed.error_code, timed.error) == ("timeout", "Query timed out after 25ms")
        signal = asyncio.Event()
        pending = asyncio.ensure_future(h.executor.execute_async({"source": "db", "query": "SELECT 1"}, None, DataExplorerRunOptions(signal=signal, timeout_ms=5000)))
        # The run's own timeout only lowers the source's, so the source's 25 ms would win: use a source without a short one
        await pending
        slow = Harness(Never([]), timeout=5000)
        pending = asyncio.ensure_future(slow.executor.execute_async({"source": "db", "query": "SELECT 1"}, None, DataExplorerRunOptions(signal=signal)))
        await asyncio.sleep(0.03)
        signal.set()
        result = await pending
        assert (result.error_code, result.error) == ("cancelled", "Query cancelled")

    async def test_refuses_a_second_request_with_the_id_of_a_running_one_and_forgets_the_id_when_it_ends(self) -> None:
        gate = asyncio.Event()
        started = asyncio.Event()

        async def hold(ctx: Any) -> None:
            started.set()
            await gate.wait()
            return None

        h = Harness(FullProvider([], hold))
        first = asyncio.ensure_future(h.executor.execute_async({"source": "db", "query": "SELECT 1", "request_id": "same"}, ALICE))
        await started.wait()
        second = await h.executor.execute_async({"source": "db", "query": "SELECT 2", "request_id": "same"}, ALICE)
        assert (second.success, second.error_code) == (False, "duplicate_request") and "same" in second.error
        gate.set()
        assert (await first).success
        assert (await h.executor.execute_async({"source": "db", "query": "SELECT 3", "request_id": "same"}, ALICE)).success

    async def test_answers_duplicate_request_for_the_structured_operations_too(self) -> None:
        gate = asyncio.Event()
        started = asyncio.Event()
        provider = FullProvider([])

        async def explain(ctx: Any) -> Any:
            from qodalis_cli_server_abstractions import DataExplorerPlan

            started.set()
            await gate.wait()
            return DataExplorerPlan(source="", format="text", text="x", raw="x")

        provider.explain_async = explain  # type: ignore[method-assign]
        h = Harness(provider)
        first = asyncio.ensure_future(h.executor.explain(DataExplorerExplainRequest("db", "SELECT 1", request_id="dup"), ALICE))
        await started.wait()
        assert code_of(await h.executor.explain(DataExplorerExplainRequest("db", "SELECT 1", request_id="dup"), ALICE)) == "duplicate_request"
        gate.set()
        assert not is_failure(await first)

    async def test_forgets_the_id_when_the_provider_raises(self) -> None:
        class Exploding(FullProvider):
            async def execute_async(self, ctx: Any) -> DataExplorerResult:
                raise RuntimeError("driver exploded")

        h = Harness(Exploding([]))
        result = await h.executor.execute_async({"source": "db", "query": "SELECT 1", "request_id": "r"}, ALICE)
        assert (result.success, result.error) == (False, "driver exploded")
        assert h.executor.running.cancel("r", ALICE) is False


# ── statements and batches ───────────────────────────────────────────


class TestStatementsAndBatches:
    async def test_runs_several_statements_through_execute_batch_async_and_returns_every_result_set(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2;\nSELECT 3"}, ALICE)
        assert only(calls, "execute") == []
        assert only(calls, "batch")[0]["statements"] == ["SELECT 1", "SELECT 2", "SELECT 3"] and only(calls, "batch")[0]["read_only"] is True
        assert result.success and [s.statement for s in result.results] == ["SELECT 1", "SELECT 2", "SELECT 3"]
        assert result.columns == ["s"] and result.rows == [["SELECT 1"]]
        assert result.messages == ["1 rows", "1 rows", "1 rows"]

    async def test_applies_the_column_policy_to_every_result_set_of_a_batch(self) -> None:
        provider = FullProvider([])

        async def batch(ctx: Any, statements: list[str]) -> list[Any]:
            return [result_set(s, [[1, "a@x"]], columns=["id", "email"]) for s in statements]

        provider.execute_batch_async = batch  # type: ignore[method-assign]
        result = await Harness(provider, mask_columns=["email"]).executor.execute_async(
            {"source": "db", "query": "SELECT id, email FROM users; SELECT id, email FROM users"},
        )
        assert [s.rows for s in result.results] == [[[1, "***"]], [[1, "***"]]]

    async def test_stops_at_the_first_failing_statement_and_returns_the_sets_so_far(self) -> None:
        result = await Harness(FullProvider([])).executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2; SELECT FAIL; SELECT 4"})
        assert (result.success, result.error) == (False, "boom")
        # The failing statement and the one after it are listed: nothing is skipped silently
        assert [(s.statement, s.error) for s in result.results] == [
            ("SELECT 1", None), ("SELECT 2", None), ("SELECT FAIL", "boom"), ("SELECT 4", "Not run: an earlier statement failed"),
        ]
        assert result.columns == ["s"] and result.rows == [["SELECT 1"]]

    async def test_answers_single_statement_for_a_script_when_the_provider_has_no_batch_and_runs_nothing(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(ExecuteOnlyProvider(calls)).executor
        result = await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2"})
        assert (result.success, result.error_code) == (False, "single_statement") and calls == []
        assert (await e.execute_async({"source": "db", "query": "SELECT 1;"})).success
        assert (await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2", "statement": 1})).success
        assert [c["query"] for c in only(calls, "execute")] == ["SELECT 1;", "SELECT 2"]

    async def test_refuses_more_than_20_statements_before_anything_runs_and_accepts_20(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls)).executor

        def script(n: int) -> str:
            return "; ".join(f"SELECT {i}" for i in range(n))

        refused = await e.execute_async({"source": "db", "query": script(21)})
        assert (refused.success, refused.error_code) == (False, "not_supported") and calls == []
        ok = await e.execute_async({"source": "db", "query": script(20)})
        assert ok.success and len(ok.results) == 20

    async def test_runs_only_the_statement_a_request_chooses_through_execute_async_of_the_provider(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls)).executor
        assert (await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2; SELECT 3", "statement": 1})).success
        assert [c["query"] for c in only(calls, "execute")] == ["SELECT 2"] and only(calls, "batch") == []
        assert not (await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2", "statement": 2})).success
        assert not (await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2", "statement": -1})).success
        assert len((await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2", "statement": "all"})).results) == 2

    async def test_splits_with_the_source_dialect_a_semicolon_in_a_string_stays_inside_it(self) -> None:
        calls: list[dict[str, Any]] = []
        await Harness(FullProvider(calls), dialect="postgres").executor.execute_async({"source": "db", "query": "SELECT ';' AS semi"})
        assert only(calls, "batch") == [] and only(calls, "execute")[0]["query"] == "SELECT ';' AS semi"

    async def test_does_not_fix_a_name_case_in_a_batch(self) -> None:
        class Casing(FullProvider):
            async def execute_batch_async(self, ctx: Any, statements: list[str]) -> list[Any]:
                err = RuntimeError('relation "users" does not exist')
                err.results = []  # type: ignore[attr-defined]
                raise err

            async def get_schema_async(self, options: Any) -> Any:
                from qodalis_cli_server_abstractions import DataExplorerSchemaResult, DataExplorerSchemaTable

                return DataExplorerSchemaResult(source="db", tables=[DataExplorerSchemaTable("Users", "table", [])])

        result = await Harness(Casing([])).executor.execute_async({"source": "db", "query": "select 1; select * from users"})
        assert result.success is False and result.executed_query is None

    async def test_checks_every_statement_before_anything_runs(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2; DELETE FROM users"}, ALICE)
        assert (result.success, result.error_code) == (False, "read_only") and calls == []
        restricted = Harness(FullProvider(calls), allowed_objects=["users"]).executor
        assert (await restricted.execute_async({"source": "db", "query": "SELECT * FROM users; SELECT * FROM users; SELECT * FROM audit"})).error_code == "object_not_allowed"
        masked = Harness(FullProvider(calls), mask_columns=["ssn"]).executor
        assert (await masked.execute_async({"source": "db", "query": "SELECT id FROM users; SELECT id FROM users; SELECT upper(ssn) FROM users"})).error_code == "masked_column"
        assert calls == []

    @pytest.mark.parametrize("query", ["SELECT 1; DROP TABLE users", "SELECT 'a'; UPDATE users SET email = 1", "WITH x AS (SELECT 1) SELECT 1; INSERT INTO users VALUES (1)"])
    async def test_a_read_only_source_refuses_a_write_hidden_in_a_later_statement(self, query: str) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.execute_async({"source": "db", "query": query})
        assert result.error_code == "read_only" and calls == []

    async def test_runs_the_outside_the_database_function_check_even_when_the_provider_only_reads(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls)
        provider.read_only_queries = True
        e = Harness(provider).executor
        for query in ["SELECT pg_read_file('/etc/passwd')", "SELECT 1; SELECT load_extension('x')", 'SELECT "pg_ls_dir"(\'.\')']:
            result = await e.execute_async({"source": "db", "query": query})
            assert (result.success, result.error_code) == (False, "read_only")
        assert calls == []
        assert (await e.execute_async({"source": "db", "query": "SELECT 1"})).success
        # A provider that does not declare it is refused by the read-only check itself
        plain = Harness(FullProvider(calls)).executor
        assert (await plain.execute_async({"source": "db", "query": "SELECT pg_read_file('/etc/passwd')"})).error_code == "read_only"
        # On a source that writes the function is the database account's business
        writable = Harness(provider, read_only=False).executor
        assert (await execute_confirmed(writable, {"source": "db", "query": "SELECT pg_read_file('x')"})).success

    async def test_refuses_what_the_policy_lists_as_reaching_outside_on_every_read_only_source(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls)
        provider.read_only_queries = True
        e = Harness(provider).executor
        rows_seen: list[Any] = []

        async def rows(columns: Any, chunk: Any) -> None:
            rows_seen.append(chunk)

        for query in ["SELECT * FROM users INTO OUTFILE '/tmp/x'", "SHUTDOWN", "DBCC CHECKDB", "EXEC xp_cmdshell 1"]:
            assert (await e.execute_async({"source": "db", "query": query})).error_code == "read_only"
            assert code_of(await e.explain(DataExplorerExplainRequest("db", query))) == "read_only"
            assert code_of(await e.export_rows(DataExplorerExportRequest("db", query=query), ALICE, DataExplorerRunOptions(), rows)) == "read_only"
        assert rows_seen == []
        assert (await e.execute_async({"source": "db", "query": "SELECT 1; SHUTDOWN"})).error_code == "read_only"
        assert calls == []
        writable = Harness(provider, read_only=False).executor
        assert (await execute_confirmed(writable, {"source": "db", "query": "SELECT 1; CHECKPOINT"})).success

    @pytest.mark.parametrize("extra", [{"allowed_objects": ["users"]}, {"mask_columns": ["ssn"]}, {"drop_columns": ["ssn"]}])
    @pytest.mark.parametrize("read_only", [True, False])
    async def test_refuses_query_text_functions_on_a_source_with_a_policy_before_the_provider(self, extra: dict[str, Any], read_only: bool) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), read_only=read_only, **extra).executor
        for query in ["SELECT query_to_xml('select * from audit', true, true, '')", "EXEC sp_who", "SELECT * FROM dblink('x', 'select 1') AS t(a int)"]:
            result = await e.execute_async({"source": "db", "query": query})
            assert result.success is False and result.error_code in ("read_only", "object_not_allowed", "masked_column")
            assert is_failure(await e.explain(DataExplorerExplainRequest("db", query)))
        assert calls == []

    async def test_a_source_with_none_of_the_three_keeps_todays_behaviour_for_query_text_functions(self) -> None:
        plain = Harness(FullProvider([]), read_only=False).executor
        assert (await plain.execute_async({"source": "db", "query": "SELECT query_to_xml('select 1', true, true, '')"})).success

    async def test_still_skips_the_read_only_text_check_for_a_provider_that_only_reads(self) -> None:
        provider = FullProvider([])
        provider.read_only_queries = True
        assert (await Harness(provider).executor.execute_async({"source": "db", "query": "CALL something()"})).success


# ── write confirmation ───────────────────────────────────────────────


def write(**extra: Any) -> dict[str, Any]:
    return {"source": "db", "confirm_writes": True, **extra}


class TestWriteConfirmation:
    async def test_answers_confirmation_required_with_an_estimate_per_write_and_runs_nothing_but_the_count(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), read_only=False)
        result = await h.executor.execute_async(write(query="UPDATE users SET email = 1 WHERE id > 1"), ALICE)
        assert (result.success, result.error_code) == (False, "confirmation_required")
        assert result.confirmation["statements"] == [{"statement": "UPDATE users SET email = 1 WHERE id > 1", "kind": "update", "object": "users", "estimatedRows": 7}]
        assert result.confirmation["token"].startswith("v1.")
        ran = only(calls, "execute")
        assert len(ran) == 1 and ran[0]["query"].upper().startswith("SELECT COUNT(*) FROM USERS WHERE")
        assert (ran[0]["read_only"], ran[0]["max_rows"], ran[0]["option_max_rows"]) == (True, 1, 1)
        assert [a.event for a in h.audits] == ["data_query"]

    async def test_runs_the_write_only_with_the_token_of_its_preview_and_ignores_confirmed_and_confirm_writes(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), read_only=False).executor
        for flags in ({"confirmed": True}, {"confirm_writes": True}, {"confirmed": True, "confirm_writes": True}, {}):
            refused = await e.execute_async({"source": "db", "query": "DELETE FROM users WHERE id = 1", **flags}, ALICE)
            assert refused.error_code == "confirmation_required"
        assert not [c for c in only(calls, "execute") if c["query"].startswith("DELETE")]
        token = refused.confirmation["token"]
        ran = await e.execute_async({"source": "db", "query": "DELETE FROM users WHERE id = 1", "confirmation_token": token}, ALICE)
        assert ran.success
        assert [c["query"] for c in only(calls, "execute") if c["query"].startswith("DELETE")] == ["DELETE FROM users WHERE id = 1"]
        # The token is spent
        again = await e.execute_async({"source": "db", "query": "DELETE FROM users WHERE id = 1", "confirmation_token": token}, ALICE)
        assert again.error_code == "confirmation_required"

    async def test_lists_one_entry_per_write_of_a_script_none_for_a_read_and_does_not_run_the_reads_either(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), read_only=False).executor
        result = await e.execute_async(write(query="SELECT 1; DELETE FROM users WHERE id = 1; INSERT INTO users VALUES (1); CREATE TABLE t (a int)"), ALICE)
        assert result.error_code == "confirmation_required"
        assert [(s["statement"], s["kind"]) for s in result.confirmation["statements"]] == [
            ("DELETE FROM users WHERE id = 1", "delete"), ("INSERT INTO users VALUES (1)", "insert"), ("CREATE TABLE t (a int)", "ddl"),
        ]
        assert result.confirmation["statements"][0]["estimatedRows"] == 7
        assert "estimatedRows" not in result.confirmation["statements"][1]
        assert only(calls, "batch") == [] and len(only(calls, "execute")) == 1

    async def test_does_not_ask_for_a_script_of_reads(self) -> None:
        assert (await Harness(FullProvider([]), read_only=False).executor.execute_async(write(query="SELECT 1; SELECT 2"))).success

    async def test_leaves_estimated_rows_out_when_the_count_fails_or_raises(self) -> None:
        failing = FullProvider([], lambda ctx: ok_result(success=False, error="nope", rows=[], row_count=0, columns=None))
        result = await Harness(failing, read_only=False).executor.execute_async(write(query="DELETE FROM users WHERE id = 1"))
        assert result.confirmation["statements"][0] == {"statement": "DELETE FROM users WHERE id = 1", "kind": "delete", "object": "users"}

        class Raising(FullProvider):
            async def execute_async(self, ctx: Any) -> DataExplorerResult:
                raise RuntimeError("x")

        second = await Harness(Raising([]), read_only=False).executor.execute_async(write(query="DELETE FROM users"))
        assert "estimatedRows" not in second.confirmation["statements"][0]

    async def test_does_not_run_an_estimate_whose_count_query_fails_a_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from qodalis_cli_data_explorer import DataExplorerWriteEstimate

        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), read_only=False).executor
        for count_query in ["SELECT COUNT(*) FROM users; DELETE FROM users", "DELETE FROM users", "SELECT pg_read_file('/etc/passwd')"]:
            monkeypatch.setattr(executor_module, "write_estimate_query", lambda *a, q=count_query: DataExplorerWriteEstimate("users", q))
            result = await e.execute_async(write(query="DELETE FROM users WHERE id = 1"))
            assert result.confirmation["statements"][0] == {"statement": "DELETE FROM users WHERE id = 1", "kind": "delete", "object": "users"}
        # An object the source does not show and a masked column are refused the same way
        restricted = Harness(FullProvider(calls), read_only=False, allowed_objects=["users"], mask_columns=["ssn"]).executor
        for count_query in ["SELECT COUNT(*) FROM audit", "SELECT COUNT(ssn) FROM users"]:
            monkeypatch.setattr(executor_module, "write_estimate_query", lambda *a, q=count_query: DataExplorerWriteEstimate("users", q))
            result = await restricted.execute_async(write(query="DELETE FROM users WHERE id = 1"))
            assert "estimatedRows" not in result.confirmation["statements"][0]
        assert calls == []
        monkeypatch.setattr(executor_module, "write_estimate_query", lambda *a: DataExplorerWriteEstimate("users", "SELECT COUNT(*) FROM users"))
        fine = await e.execute_async(write(query="DELETE FROM users WHERE id = 1"))
        assert fine.confirmation["statements"][0]["estimatedRows"] == 7

    async def test_caps_the_estimate_of_a_mongo_update_one_and_delete_one_at_1(self) -> None:
        provider = FullProvider([], lambda ctx: ok_result(language=L.JSON, columns=None, rows=[{"n": 5}], row_count=1))
        e = Harness(provider, read_only=False, language=L.JSON).executor
        one = await e.execute_async(write(query='db.users.deleteOne({"a": 1})'))
        assert (one.confirmation["statements"][0]["kind"], one.confirmation["statements"][0]["object"], one.confirmation["statements"][0]["estimatedRows"]) == ("delete", "users", 1)
        many = await e.execute_async(write(query='db.users.updateMany({"a": 1}, {"$set": {"b": 2}})'))
        assert (many.confirmation["statements"][0]["kind"], many.confirmation["statements"][0]["estimatedRows"]) == ("update", 5)

    async def test_changes_nothing_on_a_read_only_source_the_write_is_refused_as_before(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls)).executor.execute_async(write(query="DELETE FROM users"))
        assert (result.success, result.error_code) == (False, "read_only") and calls == []

    async def test_is_not_asked_for_a_statement_the_checks_refuse(self) -> None:
        calls: list[dict[str, Any]] = []
        result = await Harness(FullProvider(calls), read_only=False, allowed_objects=["users"]).executor.execute_async(write(query="DELETE FROM audit"))
        assert result.error_code == "object_not_allowed" and calls == []


# ── exportRows ───────────────────────────────────────────────────────


class Collect:
    def __init__(self) -> None:
        self.chunks: list[tuple[Any, list[Any]]] = []

    async def __call__(self, columns: Any, rows: Any) -> None:
        self.chunks.append((columns, list(rows)))


class TestExportRows:
    async def test_needs_the_export_permissions_and_answers_forbidden_without_them(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), export_permissions=["data:export"]).executor
        collect = Collect()
        denied = await e.export_rows(DataExplorerExportRequest("db", query="SELECT 1"), DataExplorerCaller(user_id="a", has_permission=lambda p: False), DataExplorerRunOptions(), collect)
        assert code_of(denied) == "forbidden"
        allowed = await e.export_rows(DataExplorerExportRequest("db", query="SELECT 1"), DataExplorerCaller(user_id="a", has_permission=lambda p: True), DataExplorerRunOptions(), collect)
        assert not is_failure(allowed)
        assert len(only(calls, "export")) == 1 and collect.chunks

    async def test_streams_the_chunks_of_a_query_through_the_column_policy_and_counts_the_rows(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls)

        async def export(ctx: Any, on_rows: Any) -> None:
            calls.append({"op": "export", "query": ctx.query, "max_rows": ctx.max_rows})
            await on_rows(["id", "email", "ssn"], [[1, "a", "s"], [2**60, "b", "t"]])
            await on_rows(["id", "email", "ssn"], [[3, "c", "u"]])

        provider.export_rows_async = export  # type: ignore[method-assign]
        h = Harness(provider, mask_columns=["email"], drop_columns=["ssn"])
        collect = Collect()
        result = await h.executor.export_rows(DataExplorerExportRequest("db", query="SELECT id, email FROM users"), ALICE, DataExplorerRunOptions(), collect)
        assert (result.source, result.rows, result.truncated) == ("db", 3, False)
        assert collect.chunks == [
            (["id", "email"], [[1, "***"], ["1152921504606846976", "***"]]),
            (["id", "email"], [[3, "***"]]),
        ]
        assert only(calls, "export")[0]["query"] == "SELECT id, email FROM users" and only(calls, "export")[0]["max_rows"] == 100000
        assert [a.event for a in h.audits] == ["data_export"]
        assert h.audits[0].metadata["source"] == "db" and h.audits[0].metadata["success"] is True and h.audits[0].metadata["rowCount"] == 3

    async def test_stops_after_export_max_rows_rows_and_says_it_was_cut(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), export_max_rows=3).executor
        collect = Collect()
        result = await e.export_rows(DataExplorerExportRequest("db", query="SELECT n FROM t"), ALICE, DataExplorerRunOptions(), collect)
        assert (result.rows, result.truncated) == (3, True)
        assert [row for _, rows in collect.chunks for row in rows] == [[1], [2], [3]]
        assert only(calls, "export")[0]["max_rows"] == 3
        # Exactly the limit and no more is not cut
        exact = await Harness(FullProvider(calls), export_max_rows=4).executor.export_rows(DataExplorerExportRequest("db", query="SELECT n FROM t"), ALICE, DataExplorerRunOptions(), Collect())
        assert (exact.rows, exact.truncated) == (4, False)

    async def test_reads_with_one_execute_async_of_export_max_rows_rows_when_the_provider_cannot_stream(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = NoExportProvider(calls, lambda ctx: ok_result(columns=["n"], rows=[[1], [2], [3], [4]], row_count=4))
        collect = Collect()
        result = await Harness(provider, export_max_rows=3).executor.export_rows(DataExplorerExportRequest("db", query="SELECT n FROM t"), ALICE, DataExplorerRunOptions(), collect)
        assert (result.rows, result.truncated) == (3, True)
        assert collect.chunks == [(["n"], [[1], [2], [3]])]
        assert (only(calls, "execute")[0]["max_rows"], only(calls, "execute")[0]["option_max_rows"]) == (3, 3)
        failing = Harness(NoExportProvider([], lambda ctx: ok_result(success=False, error="bad", rows=[], row_count=0)))
        failed = await failing.executor.export_rows(DataExplorerExportRequest("db", query="SELECT n FROM t"), ALICE, DataExplorerRunOptions(), collect)
        assert is_failure(failed) and failed.error == "bad"

    async def test_applies_the_statement_checks_to_a_query(self) -> None:
        calls: list[dict[str, Any]] = []
        e = Harness(FullProvider(calls), allowed_objects=["users"]).executor
        run = DataExplorerRunOptions()
        assert code_of(await e.export_rows(DataExplorerExportRequest("db", query="DELETE FROM users"), ALICE, run, Collect())) == "read_only"
        assert code_of(await e.export_rows(DataExplorerExportRequest("db", query="SELECT * FROM audit"), ALICE, run, Collect())) == "object_not_allowed"
        assert code_of(await e.export_rows(DataExplorerExportRequest("db", query="SELECT 1; SELECT 2"), ALICE, run, Collect())) == "single_statement"
        assert is_failure(await e.export_rows(DataExplorerExportRequest("db"), ALICE, run, Collect()))
        assert calls == []

    async def test_exports_an_object_the_way_browse_reads_it_page_after_page_up_to_the_limit(self) -> None:
        calls: list[dict[str, Any]] = []
        provider = FullProvider(calls)

        async def browse(obj: Any, request: Any, fields: Any, ctx: Any) -> DataExplorerBrowseResult:
            calls.append({"op": "browse", "object": obj, "request": request, "fields": fields, "max_rows": ctx.max_rows})
            page = request.page or 1
            rows = [[(page - 1) * 200 + i] for i in range(200)]
            return DataExplorerBrowseResult(columns=["id"], rows=rows, row_count=200, truncated=False, execution_time=1, page=page, size=200, total=1000)

        provider.browse_object_async = browse  # type: ignore[method-assign]
        e = Harness(provider, export_max_rows=450).executor
        collect = Collect()
        result = await e.export_rows(DataExplorerExportRequest("db", object="users"), ALICE, DataExplorerRunOptions(), collect)
        assert (result.rows, result.truncated) == (450, True)
        assert [len(rows) for _, rows in collect.chunks] == [200, 200, 50]
        assert [c["request"].page for c in only(calls, "browse")] == [1, 2, 3] and only(calls, "browse")[0]["object"] == USERS
        assert code_of(await e.export_rows(DataExplorerExportRequest("db", object='x"; DROP TABLE y; --'), ALICE, DataExplorerRunOptions(), collect)) == "unknown_object"
        assert len(only(calls, "browse")) == 3

    async def test_is_not_supported_for_an_object_export_without_browse(self) -> None:
        result = await Harness(SchemaProvider([])).executor.export_rows(DataExplorerExportRequest("db", object="users"), ALICE, DataExplorerRunOptions(), Collect())
        assert code_of(result) == "not_supported"


# ── audit and schema_of ──────────────────────────────────────────────


class TestAuditOfOperations:
    async def test_writes_data_browse_count_describe_and_explain_with_the_object_outcome_and_duration(self) -> None:
        h = Harness(FullProvider([]))
        await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users"), ALICE)
        await h.executor.count_object("db", "users", ALICE)
        await h.executor.describe_object("db", "users", ALICE)
        await h.executor.explain(DataExplorerExplainRequest("db", "SELECT 1"), ALICE)
        await h.executor.browse_object("db", DataExplorerBrowseRequest(object="nope"), ALICE)
        await h.executor.list_objects("db", DataExplorerObjectsRequest(), ALICE)
        assert [a.event for a in h.audits] == ["data_browse", "data_count", "data_describe", "data_explain", "data_browse"]
        first = h.audits[0]
        assert (first.user_id, first.user_name) == ("alice", "Alice")
        assert (first.metadata["source"], first.metadata["object"], first.metadata["success"], first.metadata["rowCount"]) == ("db", "users", True, 1)
        assert isinstance(first.metadata["durationMs"], int)
        assert h.audits[1].metadata["object"] == "users" and h.audits[1].metadata["success"] is True
        assert "object" not in h.audits[3].metadata
        assert h.audits[4].metadata["success"] is False and "nope" in h.audits[4].metadata["error"]

    async def test_writes_nothing_when_the_source_has_audit_off(self) -> None:
        h = Harness(FullProvider([]), audit=False)
        await h.executor.count_object("db", "users", ALICE)
        assert h.audits == []


class TestSchemaOf:
    async def test_reads_the_provider_schema_filtered_by_the_source_policy_and_answers_none_without_a_schema(self) -> None:
        h = Harness(SchemaProvider([]), allowed_objects=["users"], drop_columns=["ssn"])
        schema = await h.registry.schema_of(h.registry.get("db"))
        assert [t.name for t in schema.tables] == ["users"]
        assert [c.name for c in schema.tables[0].columns] == ["id", "email"]
        bare = Harness(ExecuteOnlyProvider([]))
        assert await bare.registry.schema_of(bare.registry.get("db")) is None
