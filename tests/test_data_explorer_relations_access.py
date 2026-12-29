"""The relations (diagram) and access (the connection's permissions) operations of the data explorer: the executor's rules
over a fake provider (allowed objects, masked and dropped columns, limits, cache, who sees grants), the two routes over
``create_qd_server`` with the users plugin, and the real SQLite provider on a temp file.  The catalog queries of each engine
are tested in ``test_data_explorer_relations_catalogs.py``.  A port of the Node reference's
``data-explorer-relations-access.test.ts``."""

from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import replace
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import opts as base_opts
from .test_data_explorer_routes import Server, includes

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_data_explorer import (
    ACCESS_CACHE_SECONDS,
    DataExplorerExecutor,
    DataExplorerRegistry,
    DataExplorerRunOptions,
)
from qodalis_server_data_explorer import data_explorer_operations as operations_module
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_abstractions import (
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerAuditEntry,
    DataExplorerCaller,
    DataExplorerObject,
    DataExplorerObjectsPage,
    DataExplorerRateLimit,
    DataExplorerRelation,
    DataExplorerRelationEnd,
    DataExplorerRelationField,
    DataExplorerRelationObject,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
    DataExplorerResult,
    IDataExplorerProvider,
)
from qodalis_server_abstractions import DataExplorerLanguage as L
from qodalis_server_users import QdUsersBuilder

V1 = "/api/v1/qd"
ROOT_PASS = "rootpass1"


def opts(**extra: Any) -> Any:
    values: dict[str, Any] = {"name": "db"}
    values.update(extra)
    return base_opts(**values)


def obj(name: str, fields: list[tuple[str, str | None]], namespace: str | None = None) -> DataExplorerRelationObject:
    return DataExplorerRelationObject(
        name=name, namespace=namespace, type="table",
        fields=[DataExplorerRelationField(name=n, type="int", key=key) for n, key in fields],  # type: ignore[arg-type]
    )


def fk(origin: str, origin_fields: list[str], target: str, target_fields: list[str], **extra: Any) -> DataExplorerRelation:
    return DataExplorerRelation(
        name=f"fk_{origin}_{target}", from_=DataExplorerRelationEnd(origin, origin_fields), to=DataExplorerRelationEnd(target, target_fields), **extra,
    )


CUSTOMERS = obj("customers", [("id", "primary"), ("email", None), ("ssn", None)])
ORDERS = obj("sales.orders", [("id", "primary"), ("customer_id", "foreign")], "sales")
ITEMS = obj("order items", [("order_id", "foreign"), ("line", "primary"), ("sku", None)])
AUDIT = obj("audit", [("id", "primary")])
EMPLOYEES = obj("employees", [("id", "primary"), ("manager_id", "foreign")])


class Log:
    def __init__(self) -> None:
        self.relations: list[DataExplorerRelationsRequest] = []
        self.access = 0
        self.objects_called = 0


def default_relations() -> DataExplorerRelationsResult:
    return DataExplorerRelationsResult(
        objects=[CUSTOMERS, ORDERS, ITEMS, AUDIT, EMPLOYEES],
        relations=[
            fk("sales.orders", ["customer_id"], "customers", ["id"], on_delete="cascade", on_update="no action"),
            fk("order items", ["order_id", "line"], "sales.orders", ["id", "customer_id"]),
            fk("employees", ["manager_id"], "employees", ["id"]),
            fk("audit", ["id"], "customers", ["id"]),
        ],
    )


class FakeProvider(IDataExplorerProvider):
    """A provider with a relations answer of its own and an access answer that asks the server for the objects."""

    def __init__(self, log: Log, relations: DataExplorerRelationsResult | None = None, access: Any = None) -> None:
        self.log = log
        self.relations = relations or default_relations()
        self.access = access

    async def execute_async(self, ctx: Any) -> DataExplorerResult:
        return DataExplorerResult(
            success=True, source=ctx.options.name, language=L.SQL, default_output_format="table", execution_time=1,
            columns=["n"], rows=[[1]], row_count=1, truncated=False, error=None,
        )

    async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
        every = [
            DataExplorerObject(name=o.name, namespace=o.namespace, label=o.name.split(".")[-1] if o.namespace else o.name, type=o.type)
            for o in self.relations.objects
        ]
        size, page = request.size or 50, request.page or 1
        return DataExplorerObjectsPage(source="", items=every[(page - 1) * size : page * size], total=len(every))

    async def list_relations_async(self, request: DataExplorerRelationsRequest, context: Any) -> DataExplorerRelationsResult:
        self.log.relations.append(request)
        return self.relations

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: Any) -> DataExplorerAccessResult:
        if self.access is not None:
            return await self.access(request)  # type: ignore[no-any-return]
        self.log.access += 1
        listed = await request.objects()
        self.log.objects_called += 1
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name="app_ro", host="10.0.0.1", database="shop", superuser=False),
            roles=["readers"],
            server=DataExplorerAccessServer(product="Fake", version="1.0"),
            summary=DataExplorerAccessSummary(read="some", write="none", ddl="no", admin="no"),
            objects=[
                *(DataExplorerAccessObject(object=o.name, namespace=o.namespace, privileges=["select"]) for o in listed),
                DataExplorerAccessObject(object="hidden_by_provider_mistake", privileges=["select"]),
            ],
            grants=["GRANT SELECT ON shop.* TO app_ro"],
            notes=["from the provider"],
        )


class BareProvider(IDataExplorerProvider):
    """A provider without the two members (and with a schema, so it lists objects)."""

    async def execute_async(self, ctx: Any) -> DataExplorerResult:
        raise NotImplementedError

    async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
        return DataExplorerObjectsPage(source="", items=[], total=0)


class Harness:
    def __init__(self, provider: IDataExplorerProvider, **extra: Any) -> None:
        self.registry = DataExplorerRegistry()
        self.registry.register(provider, opts(**extra))
        self.audits: list[DataExplorerAuditEntry] = []

        async def sink(entry: DataExplorerAuditEntry) -> None:
            self.audits.append(entry)

        self.executor = DataExplorerExecutor(self.registry, audit=lambda: sink)


ALICE = DataExplorerCaller(user_id="alice", user_name="Alice", has_permission=lambda p: p == "data:query")
MANAGER = DataExplorerCaller(user_id="mary", user_name="Mary", has_permission=lambda p: p in ("data:query", "data:manage"))


def failure_of(result: Any) -> Any:
    from qodalis_server_data_explorer import is_failure

    assert is_failure(result), result
    return result


# ── The executor ─────────────────────────────────────────────────────


class TestRelationsThroughTheExecutor:
    async def test_lists_objects_named_as_objects_names_them_with_their_keys_and_the_relations_among_them(self) -> None:
        h = Harness(FakeProvider(Log()))
        result = await h.executor.list_relations("db", _call(), ALICE)
        assert result.truncated is False and result.total == 5
        # in the order `/objects` lists them, whatever order the catalog answered
        assert [o.name for o in result.objects] == ["audit", "customers", "employees", "order items", "sales.orders"]
        sales = next(o for o in result.objects if o.name == "sales.orders")
        assert (sales.name, sales.namespace, sales.label, sales.type) == ("sales.orders", "sales", "orders", "table")
        assert len(result.relations) == 4
        # composite foreign key: both fields in key order; a self reference stays; rules are kept
        composite = next(r for r in result.relations if r.from_.object == "order items")
        assert composite.from_.fields == ["order_id", "line"]
        assert (composite.to.object, composite.to.fields) == ("sales.orders", ["id", "customer_id"])
        self_reference = next(r for r in result.relations if r.from_.object == "employees")
        assert (self_reference.to.object, self_reference.to.fields) == ("employees", ["id"])
        ruled = next(r for r in result.relations if r.from_.object == "sales.orders")
        assert (ruled.on_delete, ruled.on_update) == ("cascade", "no action")

    async def test_leaves_out_objects_that_allowed_objects_does_not_allow_and_the_relations_with_an_end_among_them(self) -> None:
        h = Harness(FakeProvider(Log()), allowed_objects=["customers", "sales.*", "order items", "employees"])
        result = await h.executor.list_relations("db", _call(), ALICE)
        assert [o.name for o in result.objects] == ["customers", "employees", "order items", "sales.orders"]
        # audit is not allowed: its relation to customers is gone, the others stay
        assert [r.from_.object for r in result.relations] == ["sales.orders", "order items", "employees"]

    async def test_leaves_masked_and_dropped_columns_out_of_fields_and_a_relation_over_one_out_of_the_relations(self) -> None:
        h = Harness(FakeProvider(Log()), drop_columns=["customer_id"], mask_columns=["ssn"])
        result = await h.executor.list_relations("db", _call(), ALICE)

        def fields_of(name: str) -> list[str]:
            return [f.name for f in next(o for o in result.objects if o.name == name).fields]

        assert fields_of("customers") == ["id", "email"]
        assert fields_of("sales.orders") == ["id"]
        # the composite key of order items touches the dropped customer_id on its other end
        assert [r.from_.object for r in result.relations] == ["employees", "audit"]

    async def test_lists_at_most_limit_objects_says_truncated_and_drops_the_relations_to_the_ones_left_out(self) -> None:
        h = Harness(FakeProvider(Log()))
        result = await h.executor.list_relations("db", _call(limit=2), ALICE)
        assert [o.name for o in result.objects] == ["audit", "customers"]
        assert result.truncated is True and result.total == 5
        assert [r.from_.object for r in result.relations] == ["audit"]
        assert (await h.executor.list_relations("db", _call(q="zzz"), ALICE)).total == 0
        same = await h.executor.list_relations("db", _call(limit=5), ALICE)
        assert same.truncated is False
        # default 200, maximum 500
        big = DataExplorerRelationsResult(objects=[obj(f"t{i}", []) for i in range(600)], relations=[])
        many = Harness(FakeProvider(Log(), relations=big))
        assert len((await many.executor.list_relations("db", _call(), ALICE)).objects) == 200
        biggest = await many.executor.list_relations("db", _call(limit=9999), ALICE)
        assert len(biggest.objects) == 500 and biggest.truncated is True and biggest.total == 600

    async def test_caps_the_fields_of_an_object_at_60_keeps_its_key_fields_and_counts_the_rest_in_more_fields(self) -> None:
        fields: list[tuple[str, str | None]] = [(f"f{i}", "primary" if i == 65 else "foreign" if i == 66 else None) for i in range(70)]
        h = Harness(FakeProvider(Log(), relations=DataExplorerRelationsResult(objects=[obj("wide", fields), obj("narrow", [("id", None)])], relations=[])))
        narrow, wide = (await h.executor.list_relations("db", _call(), ALICE)).objects
        assert len(wide.fields) == 60 and wide.more_fields == 10
        assert "f65" in [f.name for f in wide.fields] and "f66" in [f.name for f in wide.fields]
        # column order is kept
        assert wide.fields[0].name == "f0"
        assert narrow.more_fields is None

    async def test_narrows_by_namespace_and_by_q(self) -> None:
        log = Log()
        h = Harness(FakeProvider(log))
        by_schema = await h.executor.list_relations("db", _call(namespace="sales"), ALICE)
        assert [o.name for o in by_schema.objects] == ["sales.orders"]
        assert log.relations[0] == DataExplorerRelationsRequest(namespace="sales")
        by_text = await h.executor.list_relations("db", _call(q="ORDER"), ALICE)
        assert [o.name for o in by_text.objects] == ["order items", "sales.orders"]
        assert len(by_text.relations) == 1

    async def test_answers_not_supported_without_the_member_it_does_not_describe_every_object_and_when_the_source_switches_it_off(self) -> None:
        log = Log()
        bare = Harness(BareProvider())
        refused = failure_of(await bare.executor.list_relations("db", _call(), ALICE))
        assert refused.error_code == "not_supported"
        caps = bare.registry.get_sources(ALICE)[0]["capabilities"]
        assert (caps["relations"], caps["access"]) == (False, False)
        off = Harness(FakeProvider(log), relations=False, access=False)
        assert failure_of(await off.executor.list_relations("db", _call(), ALICE)).error_code == "not_supported"
        assert failure_of(await off.executor.describe_access("db", _access_call(), ALICE)).error_code == "not_supported"
        caps = off.registry.get_sources(ALICE)[0]["capabilities"]
        assert (caps["relations"], caps["access"]) == (False, False)
        caps = Harness(FakeProvider(log)).registry.get_sources(ALICE)[0]["capabilities"]
        assert (caps["relations"], caps["access"]) == (True, True)
        assert log.relations == []

    async def test_applies_the_unknown_source_the_source_permissions_the_audit_and_a_failing_provider(self) -> None:
        h = Harness(FakeProvider(Log()), required_permissions=["data:billing"])
        assert failure_of(await h.executor.list_relations("zzz", _call(), ALICE)).error_code == "unknown_source"
        assert failure_of(await h.executor.list_relations("db", _call(), ALICE)).error_code == "forbidden"

        class Failing(FakeProvider):
            async def list_relations_async(self, request: Any, context: Any) -> Any:
                raise RuntimeError("catalog down")

        failing = Harness(Failing(Log()))
        assert failure_of(await failing.executor.list_relations("db", _call(), ALICE)).error == "catalog down"
        ok = Harness(FakeProvider(Log()))
        await ok.executor.list_relations("db", _call(), ALICE)
        assert len(ok.audits) == 1
        assert ok.audits[0].event == "data_relations"
        assert includes(ok.audits[0].metadata, {"source": "db", "success": True, "rowCount": 5})
        # refusals are audited too
        assert len(h.audits) == 1

    async def test_stops_at_the_source_timeout(self) -> None:
        import asyncio

        class Slow(FakeProvider):
            async def list_relations_async(self, request: Any, context: Any) -> Any:
                await asyncio.sleep(5)

        h = Harness(Slow(Log()), timeout=30)
        assert failure_of(await h.executor.list_relations("db", _call(), ALICE)).error_code == "timeout"


def _call(**values: Any) -> Any:
    from qodalis_server_data_explorer import DataExplorerRelationsCall

    return DataExplorerRelationsCall(**values)


def _access_call(**values: Any) -> Any:
    from qodalis_server_data_explorer import DataExplorerAccessCall

    return DataExplorerAccessCall(**values)


class TestAccessThroughTheExecutor:
    async def test_reports_the_account_hides_grants_and_roles_from_a_caller_without_data_manage_and_shows_them_to_one_with_it(self) -> None:
        h = Harness(FakeProvider(Log()), read_only=True)
        plain = await h.executor.describe_access("db", _access_call(), ALICE)
        assert plain.account.name == "app_ro" and plain.account.host == "10.0.0.1" and plain.account.database == "shop" and plain.account.superuser is False
        assert plain.server.product == "Fake" and plain.read_only_source is True
        assert (plain.summary.read, plain.summary.write, plain.summary.ddl, plain.summary.admin) == ("some", "none", "no", "no")
        assert plain.grants is None and plain.roles is None and plain.grants_hidden is True
        manager = await h.executor.describe_access("db", _access_call(), MANAGER)
        assert manager.grants == ["GRANT SELECT ON shop.* TO app_ro"] and manager.roles == ["readers"] and manager.grants_hidden is None
        # a trusted in-process caller (none) gets everything
        trusted = await h.executor.describe_access("db", _access_call(), None, DataExplorerRunOptions(trusted=True))
        assert trusted.grants is not None and trusted.grants_hidden is None
        # an open server (a caller without permission checks) too
        open_server = await h.executor.describe_access("db", _access_call(), DataExplorerCaller(user_id="x"))
        assert open_server.roles == ["readers"]

    async def test_lists_only_the_objects_allowed_objects_allows_and_gives_the_provider_only_those_paged_and_searchable(self) -> None:
        seen: list[list[str]] = []

        class Watching(FakeProvider):
            async def describe_access_async(self, request: DataExplorerAccessRequest, context: Any) -> Any:
                async def objects() -> list[DataExplorerObject]:
                    found = await request.objects()
                    seen.append([o.name for o in found])
                    return found

                return await super().describe_access_async(DataExplorerAccessRequest(objects=objects, allowed=request.allowed), context)

        h = Harness(Watching(Log()), allowed_objects=["customers", "sales.*", "order items"])
        result = await h.executor.describe_access("db", _access_call(), ALICE)
        assert seen == [["customers", "sales.orders", "order items"]]
        # the provider's own mistake (an object outside the list) is filtered by the server as well
        assert [o.object for o in result.objects.items] == ["customers", "sales.orders", "order items"]
        assert result.objects.total == 3
        page = await h.executor.describe_access("db", _access_call(page=2, size=2), ALICE)
        assert [(o.object, o.privileges) for o in page.objects.items] == [("order items", ["select"])] and page.objects.total == 3
        search = await h.executor.describe_access("db", _access_call(q="ORD"), ALICE)
        assert [o.object for o in search.objects.items] == ["sales.orders", "order items"]
        # the summary is about all objects, not about the search
        assert search.summary.read == "some"

    async def test_keeps_the_answer_60_seconds_per_source_and_reads_again_on_refresh(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = [1000.0]
        monkeypatch.setattr(operations_module.time, "monotonic", lambda: now[0])
        log = Log()
        h = Harness(FakeProvider(log))
        await h.executor.describe_access("db", _access_call(), ALICE)
        await h.executor.describe_access("db", _access_call(page=1), MANAGER)
        assert log.access == 1
        now[0] += ACCESS_CACHE_SECONDS - 1
        await h.executor.describe_access("db", _access_call(), ALICE)
        assert log.access == 1
        await h.executor.describe_access("db", _access_call(refresh=True), ALICE)
        assert log.access == 2
        now[0] += ACCESS_CACHE_SECONDS
        await h.executor.describe_access("db", _access_call(), ALICE)
        assert log.access == 3
        # the cache holds one answer for every caller: the grants are still hidden from the one without data:manage
        again = await h.executor.describe_access("db", _access_call(), ALICE)
        assert again.grants is None

    async def test_does_not_keep_a_failed_answer_and_says_the_source_is_read_only_although_the_account_may_write(self) -> None:
        failing = [True]

        async def access(request: DataExplorerAccessRequest) -> DataExplorerAccessResult:
            if failing[0]:
                raise RuntimeError("connection refused")
            return DataExplorerAccessResult(
                account=DataExplorerAccessAccount(name="root"), server=DataExplorerAccessServer("Fake", "2"),
                summary=DataExplorerAccessSummary("all", "all", "yes", "yes"), objects=[], notes=[],
            )

        h = Harness(FakeProvider(Log(), access=access), read_only=True)
        assert failure_of(await h.executor.describe_access("db", _access_call(), ALICE)).error == "connection refused"
        failing[0] = False
        result = await h.executor.describe_access("db", _access_call(), ALICE)
        assert result.read_only_source is True
        assert "The source is read-only here although the account may write." in result.notes
        writable = Harness(FakeProvider(Log(), access=access), read_only=False)
        assert (await writable.executor.describe_access("db", _access_call(), ALICE)).notes == []

    async def test_does_not_list_the_objects_when_the_provider_does_not_ask_for_them(self) -> None:
        listed: list[int] = []

        async def access(request: DataExplorerAccessRequest) -> DataExplorerAccessResult:
            return DataExplorerAccessResult(
                account=DataExplorerAccessAccount(name="default"), server=DataExplorerAccessServer("Redis", "7"),
                summary=DataExplorerAccessSummary("all", "all", "no", "yes"), objects=[], notes=[],
            )

        class Counting(FakeProvider):
            async def list_objects_async(self, request: Any, context: Any) -> DataExplorerObjectsPage:
                listed.append(1)
                return DataExplorerObjectsPage(source="", items=[], total=0)

        h = Harness(Counting(Log(), access=access))
        result = await h.executor.describe_access("db", _access_call(), ALICE)
        assert result.objects.items == [] and result.objects.total == 0
        assert listed == []

    async def test_applies_unknown_source_permissions_and_the_audit(self) -> None:
        h = Harness(FakeProvider(Log()))
        assert failure_of(await h.executor.describe_access("zzz", _access_call(), ALICE)).error_code == "unknown_source"
        await h.executor.describe_access("db", _access_call(), ALICE)
        assert [a.event for a in h.audits] == ["data_access"]
        hidden = Harness(FakeProvider(Log()), required_permissions=["data:billing"])
        assert failure_of(await hidden.executor.describe_access("db", _access_call(), ALICE)).error_code == "forbidden"

    async def test_leaves_out_of_the_per_object_list_the_objects_the_account_has_no_privilege_on(self) -> None:
        async def access(request: DataExplorerAccessRequest) -> DataExplorerAccessResult:
            return DataExplorerAccessResult(
                account=DataExplorerAccessAccount(name="a"), server=DataExplorerAccessServer("Fake", "1"),
                summary=DataExplorerAccessSummary("some", "none", "no", "no"),
                objects=[DataExplorerAccessObject("customers", ["select"]), DataExplorerAccessObject("audit", [])], notes=[],
            )

        result = await Harness(FakeProvider(Log(), access=access)).executor.describe_access("db", _access_call(), ALICE)
        assert [(o.object, o.privileges) for o in result.objects.items] == [("customers", ["select"])] and result.objects.total == 1


# ── Routes ───────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    directory = tmp_path_factory.mktemp("dx-relacc")
    file = str(directory / "shop.db")
    db = sqlite3.connect(file)
    db.executescript(
        """PRAGMA foreign_keys = ON;
        CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT UNIQUE, name TEXT NOT NULL);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id) ON DELETE CASCADE ON UPDATE SET NULL, total NUMERIC);
        CREATE TABLE "order items" (order_id INTEGER NOT NULL REFERENCES orders(id), line INTEGER NOT NULL, sku TEXT, PRIMARY KEY (order_id, line));
        CREATE TABLE "line notes" (order_id INTEGER, line INTEGER, note TEXT, FOREIGN KEY (order_id, line) REFERENCES "order items" (order_id, line));
        CREATE TABLE employees (id INTEGER PRIMARY KEY, manager_id INTEGER REFERENCES employees);
        CREATE VIEW big_orders AS SELECT * FROM orders WHERE total > 100;"""
    )
    db.commit()
    db.close()
    log = Log()

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(FakeProvider(log), opts(name="fake"))
        b.add_data_explorer_provider(BareProvider(), opts(name="bare"))
        b.add_data_explorer_provider(FakeProvider(log), opts(name="billing", required_permissions=["data:billing"]))
        b.add_data_explorer_provider(FakeProvider(log), opts(name="limited", rate_limit=DataExplorerRateLimit(max_queries=2, window_seconds=60)))
        b.add_data_explorer_provider(SqlDataExplorerProvider(file), opts(name="lite", dialect="sqlite", read_only=True))

    result = create_qd_server(QdServerOptions(configure=configure, mcp=True, data_dir=str(directory / "data")))
    result.mount_plugin(QdUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_protect_server(True).build())
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> str:
            res = client.post(V1 + "/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return str(res.json()["token"])

        root = {"Authorization": f"Bearer {login('root', ROOT_PASS)}"}
        for group, permissions in (
            ("queriers", ["data:query", "commands:execute"]),
            ("managers", ["data:query", "data:manage", "commands:execute"]),
            ("nodata", ["data:billing", "commands:execute"]),
        ):
            assert client.post(V1 + "/groups", headers=root, json={"name": group, "permissions": permissions}).status_code == 201
        tokens: dict[str, str] = {}
        for name, group in (("querier", "queriers"), ("manager", "managers"), ("nodata", "nodata")):
            res = client.post(V1 + "/users", headers=root, json={"name": name, "email": f"{name}@x.io", "password": f"{name}-pass1", "groups": [group]})
            assert res.status_code == 201, res.text
            tokens[name] = login(name, f"{name}-pass1")
        yield Server(client, tokens)


class TestRelationsRoute:
    def test_answers_the_objects_and_relations_of_a_source(self, server: Server) -> None:
        res = server.get("/relations?source=fake")
        assert res.status_code == 200
        body = res.json()
        assert includes(body, {"source": "fake", "truncated": False}) and body["total"] == len(body["objects"])
        assert "success" not in body
        assert len(body["objects"]) == 5 and len(body["relations"]) == 4
        limited = server.get("/relations?source=fake&limit=2&namespace=sales").json()
        assert [o["name"] for o in limited["objects"]] == ["sales.orders"]

    def test_uses_the_contract_status_codes(self, server: Server) -> None:
        assert server.get("/relations").status_code == 400
        for bad in ("limit=0", "limit=501", "limit=abc"):
            assert server.get(f"/relations?source=fake&{bad}").status_code == 400, bad
        unknown = server.get("/relations?source=zzz")
        assert unknown.status_code == 404 and unknown.json()["errorCode"] == "unknown_source"
        unsupported = server.get("/relations?source=bare")
        assert unsupported.status_code == 400 and includes(unsupported.json(), {"errorCode": "not_supported"})
        assert server.get("/relations?source=billing").status_code == 403
        assert server.get("/relations?source=fake", "nodata").status_code == 403
        assert server.client.get("/api/qd/data-explorer/relations?source=fake").status_code == 401

    def test_is_rate_limited_like_the_neighbouring_read_routes(self, server: Server) -> None:
        assert server.get("/relations?source=limited").status_code == 200
        assert server.get("/relations?source=limited").status_code == 200
        third = server.get("/relations?source=limited")
        assert third.status_code == 429 and third.json()["errorCode"] == "rate_limited"

    def test_reads_a_real_sqlite_database_keys_composite_foreign_keys_a_self_reference_and_the_rules(self, server: Server) -> None:
        res = server.get("/relations?source=lite").json()
        assert [o["name"] for o in res["objects"]] == ["big_orders", "customers", "employees", "line notes", "order items", "orders"]

        def fields_of(name: str) -> list[dict[str, Any]]:
            return next(o for o in res["objects"] if o["name"] == name)["fields"]

        assert fields_of("customers") == [
            {"name": "id", "type": "INTEGER", "nullable": False, "key": "primary"},
            {"name": "email", "type": "TEXT", "nullable": True, "key": "unique"},
            {"name": "name", "type": "TEXT", "nullable": False},
        ]
        assert next(f for f in fields_of("orders") if f["name"] == "customer_id")["key"] == "foreign"
        assert [(f["name"], f.get("key")) for f in fields_of("order items")] == [("order_id", "primary"), ("line", "primary"), ("sku", None)]
        assert next(o for o in res["objects"] if o["name"] == "big_orders")["type"] == "view"
        relations = res["relations"]
        assert len(relations) == 4
        assert next(r for r in relations if r["from"]["object"] == "orders") == {
            "from": {"object": "orders", "fields": ["customer_id"]}, "to": {"object": "customers", "fields": ["id"]}, "onDelete": "cascade", "onUpdate": "set null",
        }
        assert includes(next(r for r in relations if r["from"]["object"] == "line notes"), {"from": {"fields": ["order_id", "line"]}, "to": {"object": "order items", "fields": ["order_id", "line"]}})
        # written without a target column: the parent's primary key
        assert includes(next(r for r in relations if r["from"]["object"] == "employees"), {"to": {"object": "employees", "fields": ["id"]}})
        assert includes(next(r for r in relations if r["from"]["object"] == "order items"), {"onDelete": "no action", "onUpdate": "no action"})


class TestAccessRoute:
    def test_hides_grants_and_roles_without_data_manage_and_shows_them_with_it(self, server: Server) -> None:
        plain = server.get("/access?source=fake").json()
        assert includes(plain, {"source": "fake", "account": {"name": "app_ro"}, "readOnlySource": True, "summary": {"read": "some", "write": "none", "ddl": "no", "admin": "no"}})
        assert "grants" not in plain and "roles" not in plain and plain["grantsHidden"] is True
        manager = server.get("/access?source=fake&refresh=true", "manager").json()
        assert "grantsHidden" not in manager
        assert manager["grants"] == ["GRANT SELECT ON shop.* TO app_ro"]
        assert manager["roles"] == ["readers"]

    def test_pages_and_searches_the_objects_and_uses_the_contract_status_codes(self, server: Server) -> None:
        page = server.get("/access?source=fake&page=2&size=2").json()
        # the five objects and the provider's own extra one (without allowed_objects nothing filters it)
        assert page["objects"]["total"] == 6 and len(page["objects"]["items"]) == 2
        search = server.get("/access?source=fake&q=order").json()
        assert [o["object"] for o in search["objects"]["items"]] == ["sales.orders", "order items"]
        assert server.get("/access").status_code == 400
        assert server.get("/access?source=fake&page=0").status_code == 400
        assert server.get("/access?source=fake&refresh=maybe").status_code == 400
        assert server.get("/access?source=zzz").status_code == 404
        unsupported = server.get("/access?source=bare")
        assert unsupported.status_code == 400 and unsupported.json()["errorCode"] == "not_supported"
        assert server.get("/access?source=billing").status_code == 403
        assert server.get("/access?source=fake", "nodata").status_code == 403

    def test_describes_a_real_sqlite_file_no_account_the_file_is_the_account(self, server: Server) -> None:
        res = server.get("/access?source=lite").json()
        assert includes(res, {"account": {"name": "shop.db"}, "server": {"product": "SQLite"}, "readOnlySource": True, "summary": {"read": "all", "write": "all", "ddl": "yes", "admin": "no"}})
        assert "grants" not in res
        assert "The source is read-only here although the account may write." in res["notes"]
        assert next(o for o in res["objects"]["items"] if o["object"] == "customers")["privileges"] == ["select", "insert", "update", "delete"]
        assert next(o for o in res["objects"]["items"] if o["object"] == "big_orders")["privileges"] == ["select"]

    def test_lists_the_capabilities_in_sources(self, server: Server) -> None:
        sources = {s["name"]: s for s in server.get("/sources").json()}
        assert includes(sources["fake"]["capabilities"], {"relations": True, "access": True})
        assert includes(sources["bare"]["capabilities"], {"relations": False, "access": False})
        assert includes(sources["lite"]["capabilities"], {"relations": True, "access": True})


# ── The SQLite provider on files ─────────────────────────────────────


class TestSqliteAccess:
    async def test_reports_write_none_and_ddl_no_for_a_file_that_cannot_be_written(self, tmp_path: Any) -> None:
        file = tmp_path / "ro.db"
        db = sqlite3.connect(str(file))
        db.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY); CREATE VIEW v AS SELECT * FROM t;")
        db.commit()
        db.close()
        os.chmod(file, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        try:
            h = Harness(SqlDataExplorerProvider(str(file)), dialect="sqlite", read_only=False)
            result = await h.executor.describe_access("db", _access_call(), ALICE)
            # a root user can write to a 0444 file: only assert what holds for the user running the tests
            writable = os.access(file, os.W_OK)
            assert (result.summary.read, result.summary.write, result.summary.ddl, result.summary.admin) == ("all", "all" if writable else "none", "yes" if writable else "no", "no")
            assert next(o for o in result.objects.items if o.object == "t").privileges == (["select", "insert", "update", "delete"] if writable else ["select"])
            assert result.account.name == "ro.db"
        finally:
            os.chmod(file, stat.S_IRUSR | stat.S_IWUSR)

    async def test_reports_a_memory_database_as_writable(self) -> None:
        h = Harness(SqlDataExplorerProvider(), dialect="sqlite")
        result = await h.executor.describe_access("db", _access_call(), ALICE)
        assert result.account.name == ":memory:" and result.summary.write == "all"


class TestWhatEachEngineOffers:
    def test_lists_the_relations_of_the_sql_engines_only_and_describes_the_account_of_every_engine(self) -> None:
        import qodalis_server_data_explorer_elasticsearch as es
        import qodalis_server_data_explorer_mongo as mongo
        import qodalis_server_data_explorer_mssql as mssql
        import qodalis_server_data_explorer_mysql as mysql
        import qodalis_server_data_explorer_postgres as pg
        import qodalis_server_data_explorer_redis as redis
        from qodalis_server_abstractions import provider_implements

        sql = [
            SqlDataExplorerProvider(),
            pg.PostgresDataExplorerProvider("postgresql://x@localhost/x"),
            mysql.MysqlDataExplorerProvider("mysql://x@localhost/x"),
            mssql.MssqlDataExplorerProvider("Server=localhost;Database=x"),
        ]
        other = [
            mongo.MongoDataExplorerProvider("mongodb://localhost", "x"),
            redis.RedisDataExplorerProvider("redis://localhost"),
            es.ElasticsearchDataExplorerProvider("http://localhost:9200"),
        ]
        for p in sql:
            assert provider_implements(p, "list_relations_async"), type(p).__name__
        for p in other:
            assert not provider_implements(p, "list_relations_async"), type(p).__name__
        for p in [*sql, *other]:
            assert provider_implements(p, "describe_access_async"), type(p).__name__


def test_a_relation_travels_with_from_and_to_and_leaves_out_what_is_absent() -> None:
    from qodalis_server_abstractions import to_wire

    wire = to_wire(replace(fk("a", ["x"], "b", ["y"]), name=None))
    assert wire == {"from": {"object": "a", "fields": ["x"]}, "to": {"object": "b", "fields": ["y"]}}
