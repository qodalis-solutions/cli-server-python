"""Saved queries of the data explorer: the three stores (memory, JSON file, database on SQLite) against one suite, the
service rules through the routes with the users plugin (private by default, shared for the people who may use the source,
``data:manage`` for everything shared), an open server, and the plugin entry's choice of store (spec: web-cli
docs/superpowers/specs/2026-12-26-data-explorer-workbench-design.md, "Saved queries").  A port of the Node reference's
data-explorer-saved-queries tests."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import ok_result

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_audit import InMemoryAuditStore
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_data_explorer.saved_queries.json_store import JsonSavedQueryStore
from qodalis_cli_data_explorer.saved_queries.memory_store import MemorySavedQueryStore
from qodalis_cli_data_explorer.saved_queries.service import (
    SAVED_QUERY_LIMITS,
    SavedQueryAuditEntry,
    SavedQueryListRequest,
    SavedQueryService,
    SavedQuerySourceView,
)
from qodalis_cli_data_explorer.saved_queries.sql_store import SqlSavedQueryStore
from qodalis_cli_data_explorer.saved_queries.store import (
    DataExplorerSavedQueryStore,
    SavedQuery,
    SavedQueryFilter,
    SavedQueryInput,
    SavedQueryOwner,
)
from qodalis_cli_databases import plugin as databases_entry
from qodalis_cli_databases import sqlite_connection
from qodalis_cli_server_abstractions import DataExplorerCaller, DataExplorerProviderOptions, IDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage as L
from qodalis_cli_users import CliUsersBuilder

V1 = "/api/v1/qcli"
DE = "/api/qcli/data-explorer"
SQ = f"{DE}/saved-queries"
ROOT_PASS = "rootpass1"
SERVICE = "data-explorer.saved-queries"


def new_input(**over: Any) -> SavedQueryInput:
    values: dict[str, Any] = {"name": "q", "description": "", "source": "pg", "language": "sql", "query": "select 1", "shared": False}
    values.update(over)
    return SavedQueryInput(**values)


def new_filter(**over: Any) -> SavedQueryFilter:
    values: dict[str, Any] = {
        "user_id": "u1", "manage": False, "sources": ["pg", "lite"], "known_sources": ["pg", "lite", "secret"], "languages": ["sql"],
        "scope": "all", "page": 1, "size": 20,
    }
    values.update(over)
    return SavedQueryFilter(**values)


async def names(store: DataExplorerSavedQueryStore, **over: Any) -> list[str]:
    return [q.name for q in (await store.list(new_filter(**over)))[0]]


def owner(id: str) -> SavedQueryOwner:
    return SavedQueryOwner(id=id, name=f"name-{id}")


# ── The stores ──────────────────────────────────────────────────────

KINDS = ["memory", "json", "database"]


def make_store(kind: str, directory: Path) -> tuple[DataExplorerSavedQueryStore, Callable[[], None]]:
    if kind == "memory":
        return MemorySavedQueryStore(), lambda: None
    if kind == "json":
        return JsonSavedQueryStore(str(directory / "saved-queries.json")), lambda: None
    db = sqlite3.connect(str(directory / "sq.db"), check_same_thread=False)
    return SqlSavedQueryStore(sqlite_connection(db)), db.close


@pytest.fixture(params=KINDS)
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture()
def store(kind: str, tmp_path: Path) -> Iterator[DataExplorerSavedQueryStore]:
    made, close = make_store(kind, tmp_path)
    yield made
    close()


class TestSavedQueryStore:
    async def test_reports_its_kind_and_becomes_ready(self, store: DataExplorerSavedQueryStore, kind: str) -> None:
        assert store.kind == kind
        await store.ready()

    async def test_creates_gets_and_answers_none_for_an_unknown_id(self, store: DataExplorerSavedQueryStore) -> None:
        before = time.time() * 1000
        created = await store.create(new_input(name="first", description="d", parameters={"a": 1, "b": ["x"]}), owner("u1"))
        assert (created.name, created.description, created.source, created.language, created.query) == ("first", "d", "pg", "sql", "select 1")
        assert created.parameters == {"a": 1, "b": ["x"]}
        assert (created.shared, created.owner_id, created.owner_name, created.version) == (False, "u1", "name-u1", 1)
        assert re.fullmatch(r"[0-9a-f-]{36}", created.id)
        assert created.created_at == created.updated_at
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", created.created_at)
        assert datetime.fromisoformat(created.created_at.replace("Z", "+00:00")).timestamp() * 1000 >= before - 1
        assert await store.get(created.id) == created
        assert await store.get("nope") is None
        assert created.parameters is not None
        created.parameters["a"] = 99
        stored = await store.get(created.id)
        assert stored is not None and stored.parameters == {"a": 1, "b": ["x"]}
        assert await store.delete(created.id) is True
        assert await store.delete(created.id) is False

    async def test_stores_hostile_text_as_data(self, store: DataExplorerSavedQueryStore) -> None:
        name = "x'); DROP TABLE y; -- \"é\" 日本 % _"
        created = await store.create(new_input(name=name, query=f"select '{name}'", parameters={"k'": "v'"}), owner("u1"))
        stored = await store.get(created.id)
        assert stored is not None
        assert (stored.name, stored.query, stored.parameters) == (name, f"select '{name}'", {"k'": "v'"})
        await store.delete(created.id)


@pytest.fixture()
async def listed(store: DataExplorerSavedQueryStore) -> DataExplorerSavedQueryStore:
    async def mk(name: str, who: str, **over: Any) -> SavedQuery:
        return await store.create(new_input(name=name, **over), owner(who))

    await mk("alpha", "u1")
    await mk("Beta", "u1", shared=True)
    await mk("gamma", "u2", description="the Quick fox")
    await mk("delta", "u2", shared=True)
    await mk("epsilon", "u2", shared=True, source="secret")
    await mk("zeta", "u2", shared=True, source=None)
    await mk("eta", "u2", shared=True, source=None, language="json")
    await mk("theta", "u2", shared=True, source="gone")
    await mk("iota", "u1", source="gone")
    return store


class TestSavedQueryStoreListing:
    async def test_shows_a_caller_their_own_queries_and_the_shared_ones_of_the_sources_and_languages_they_may_use(self, listed: Any) -> None:
        assert await names(listed) == ["alpha", "Beta", "delta", "iota", "zeta"]

    async def test_scope_mine_is_their_own_only_scope_shared_is_the_shared_ones_their_own_included(self, listed: Any) -> None:
        assert await names(listed, scope="mine") == ["alpha", "Beta", "iota"]
        assert await names(listed, scope="shared") == ["Beta", "delta", "zeta"]
        assert await names(listed, scope="mine", user_id="nobody") == []

    async def test_a_manager_also_sees_shared_queries_of_sources_that_no_longer_exist_never_those_of_sources_they_may_not_use(self, listed: Any) -> None:
        assert await names(listed, manage=True) == ["alpha", "Beta", "delta", "iota", "theta", "zeta"]
        assert await names(listed, manage=True, scope="shared") == ["Beta", "delta", "theta", "zeta"]
        assert await names(listed, manage=True, sources=["pg", "lite", "secret"], languages=["sql", "json"]) == [
            "alpha", "Beta", "delta", "epsilon", "eta", "iota", "theta", "zeta",
        ]

    async def test_a_language_the_caller_may_use_makes_the_any_source_queries_of_that_language_visible(self, listed: Any) -> None:
        assert await names(listed, languages=["json"], sources=[]) == ["alpha", "Beta", "eta", "iota"]

    async def test_source_narrows_to_that_source_plus_the_any_source_queries_of_its_language(self, listed: Any) -> None:
        assert await names(listed, source="pg", source_language="sql") == ["alpha", "Beta", "delta", "zeta"]
        assert await names(listed, source="pg") == ["alpha", "Beta", "delta"]
        assert await names(listed, source="gone") == ["iota"]

    async def test_q_is_a_case_insensitive_substring_of_the_name_or_the_description(self, listed: Any) -> None:
        assert await names(listed, q="ETA") == ["Beta", "zeta"]
        assert await names(listed, q="quick FOX", user_id="u2") == ["gamma"]
        assert await names(listed, q="nothing") == []

    async def test_q_takes_percent_and_underscore_literally(self, listed: Any) -> None:
        await listed.create(new_input(name="50% off_now!"), owner("u1"))
        await listed.create(new_input(name="plain"), owner("u1"))
        assert await names(listed, q="%") == ["50% off_now!"]
        assert await names(listed, q="_") == ["50% off_now!"]
        assert await names(listed, q="!") == ["50% off_now!"]
        assert await names(listed, q="[") == []
        assert await names(listed, q="off_now") == ["50% off_now!"]

    async def test_pages_the_ordered_list_and_counts_the_total(self, listed: Any) -> None:
        items, total = await listed.list(new_filter(size=2))
        assert [q.name for q in items] == ["alpha", "Beta"]
        assert total == 5
        assert [q.name for q in (await listed.list(new_filter(size=2, page=2)))[0]] == ["delta", "iota"]
        assert [q.name for q in (await listed.list(new_filter(size=2, page=3)))[0]] == ["zeta"]
        assert (await listed.list(new_filter(size=2, page=4)))[0] == []

    async def test_orders_by_name_without_regard_to_case_then_by_the_last_change_first(self, listed: Any) -> None:
        older = await listed.create(new_input(name="same"), owner("u1"))
        await asyncio.sleep(0.005)
        newer = await listed.create(new_input(name="SAME"), owner("u1"))
        assert [q.id for q in (await listed.list(new_filter(q="same")))[0]] == [newer.id, older.id]
        await asyncio.sleep(0.005)
        updated = await listed.update(older.id, new_input(name="same"), 1)
        assert updated.ok is True
        assert [q.id for q in (await listed.list(new_filter(q="same")))[0]] == [older.id, newer.id]


class TestSavedQueryStoreUpdateDeleteCount:
    async def test_updates_with_the_right_version(self, store: DataExplorerSavedQueryStore) -> None:
        created = await store.create(new_input(name="u", parameters={"a": 1}), owner("u1"))
        await asyncio.sleep(0.005)
        result = await store.update(created.id, new_input(name="renamed", description="dd", source=None, language="json", query="{}", shared=True), 1)
        assert result.ok is True and result.query is not None
        q = result.query
        assert (q.id, q.name, q.description, q.source, q.language, q.query, q.shared) == (created.id, "renamed", "dd", None, "json", "{}", True)
        assert (q.owner_id, q.owner_name, q.created_at, q.version) == ("u1", "name-u1", created.created_at, 2)
        assert q.parameters is None and "parameters" not in q.to_wire()
        assert q.updated_at > created.updated_at
        assert await store.get(created.id) == q

    async def test_a_wrong_version_is_a_conflict_that_carries_the_stored_query_and_changes_nothing_a_missing_id_is_missing(self, store: DataExplorerSavedQueryStore) -> None:
        created = await store.create(new_input(name="v"), owner("u1"))
        first = await store.update(created.id, new_input(name="v2"), 1)
        assert first.ok is True
        stale = await store.update(created.id, new_input(name="v3"), 1)
        assert (stale.ok, stale.reason) == (False, "conflict")
        assert stale.current is not None and (stale.current.name, stale.current.version) == ("v2", 2)
        stored = await store.get(created.id)
        assert stored is not None and stored.name == "v2"
        missing = await store.update("nope", new_input(), 1)
        assert (missing.ok, missing.reason, missing.current, missing.query) == (False, "missing", None, None)

    async def test_of_two_concurrent_updates_with_the_same_version_exactly_one_wins(self, store: DataExplorerSavedQueryStore) -> None:
        created = await store.create(new_input(name="race"), owner("u1"))
        results = await asyncio.gather(*(store.update(created.id, new_input(name=f"race-{i}"), 1) for i in range(6)))
        assert len([r for r in results if r.ok]) == 1
        assert len([r for r in results if not r.ok and r.reason == "conflict"]) == 5
        winner = next(r for r in results if r.ok)
        stored = await store.get(created.id)
        assert stored is not None and winner.query is not None
        assert (stored.version, stored.name) == (2, winner.query.name)

    async def test_counts_the_queries_of_an_owner(self, store: DataExplorerSavedQueryStore) -> None:
        base = await store.count_by_owner("counted")
        a = await store.create(new_input(), owner("counted"))
        b = await store.create(new_input(shared=True), owner("counted"))
        assert await store.count_by_owner("counted") == base + 2
        assert await store.count_by_owner("nobody-at-all") == 0
        await store.delete(a.id)
        await store.delete(b.id)
        assert await store.count_by_owner("counted") == base


class TestTheJsonFileStore:
    async def test_survives_a_restart(self, tmp_path: Path) -> None:
        file = str(tmp_path / "nested" / "saved-queries.json")
        first = JsonSavedQueryStore(file)
        a = await first.create(new_input(name="a", parameters={"p": 1}), owner("u1"))
        await first.create(new_input(name="b", shared=True), owner("u2"))
        await first.update(a.id, new_input(name="a2"), 1)
        second = JsonSavedQueryStore(file)
        assert await names(second, user_id="u1") == ["a2", "b"]
        stored = await second.get(a.id)
        assert stored is not None and (stored.name, stored.version) == ("a2", 2)
        assert stored.parameters is None and "parameters" not in stored.to_wire()
        assert await second.count_by_owner("u1") == 1
        await second.delete(a.id)
        assert await names(JsonSavedQueryStore(file), user_id="u1") == ["b"]
        # the folder holds no leftover temp file and the file is valid JSON
        assert sorted(os.listdir(os.path.dirname(file))) == ["saved-queries.json"]
        with open(file, encoding="utf-8") as handle:
            assert len(json.load(handle)["items"]) == 1

    async def test_starts_empty_from_a_missing_file_and_does_not_create_it_until_something_is_written(self, tmp_path: Path) -> None:
        file = str(tmp_path / "saved-queries.json")
        store = JsonSavedQueryStore(file)
        assert (await store.list(new_filter()))[1] == 0
        assert os.path.exists(file) is False

    async def test_recovers_from_a_corrupt_file(self, tmp_path: Path) -> None:
        file = tmp_path / "saved-queries.json"
        file.write_text('{ "items": [ {"id": ', encoding="utf-8")
        warnings: list[str] = []
        store = JsonSavedQueryStore(str(file), warn=warnings.append)
        assert (await store.list(new_filter()))[1] == 0
        assert len(warnings) == 1
        moved = [f for f in os.listdir(tmp_path) if re.fullmatch(r"saved-queries\.corrupt-\d+\.json", f)]
        assert len(moved) == 1
        assert '"items"' in (tmp_path / moved[0]).read_text(encoding="utf-8")
        assert file.exists() is False
        await store.create(new_input(name="fresh"), owner("u1"))
        assert len(json.loads(file.read_text(encoding="utf-8"))["items"]) == 1

    async def test_treats_a_file_of_the_wrong_shape_as_corrupt_and_drops_a_damaged_entry(self, tmp_path: Path) -> None:
        file = tmp_path / "saved-queries.json"
        file.write_text("[1, 2]", encoding="utf-8")
        warnings: list[str] = []
        assert (await JsonSavedQueryStore(str(file), warn=warnings.append).list(new_filter()))[1] == 0
        assert len(warnings) == 1

        good = {
            "id": "g", "name": "good", "description": "", "source": "pg", "language": "sql", "query": "select 1", "shared": False,
            "ownerId": "u1", "ownerName": "", "createdAt": "2026-01-01T00:00:00.000Z", "updatedAt": "2026-01-01T00:00:00.000Z", "version": 1,
        }
        file2 = tmp_path / "two.json"
        file2.write_text(json.dumps({"format": 1, "items": [good, {"id": 5}, "x"]}), encoding="utf-8")
        assert await names(JsonSavedQueryStore(str(file2))) == ["good"]

    async def test_undoes_a_change_whose_write_failed(self, tmp_path: Path) -> None:
        file = str(tmp_path / "saved-queries.json")
        store = JsonSavedQueryStore(file)
        a = await store.create(new_input(name="a"), owner("u1"))
        # a directory where the temp file goes makes the write fail
        blocker = f"{file}.{os.getpid()}.tmp"
        os.mkdir(blocker)
        with pytest.raises(OSError):
            await store.create(new_input(name="b"), owner("u1"))
        with pytest.raises(OSError):
            await store.update(a.id, new_input(name="a2"), 1)
        with pytest.raises(OSError):
            await store.delete(a.id)
        assert await names(store, user_id="u1") == ["a"]
        stored = await store.get(a.id)
        assert stored is not None and stored.version == 1
        os.rmdir(blocker)
        assert (await store.update(a.id, new_input(name="a2"), 1)).ok is True


class TestTheDatabaseStore:
    async def test_makes_its_table_through_the_migrations_and_honours_a_table_prefix(self, tmp_path: Path) -> None:
        db = sqlite3.connect(str(tmp_path / "sq.db"), check_same_thread=False)
        store = SqlSavedQueryStore(sqlite_connection(db), table_prefix="Zz")
        await store.ready()
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()]
        assert "ZzDataExplorerSavedQueries" in tables
        indexes = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'ZzDataExplorerSavedQueries'").fetchall()]
        assert {"IX_ZzDataExplorerSavedQueries_OwnerId", "IX_ZzDataExplorerSavedQueries_Source"} <= set(indexes)
        columns = [r[1] for r in db.execute("PRAGMA table_info(ZzDataExplorerSavedQueries)").fetchall()]
        assert {"Id", "Name", "Description", "Source", "Language", "Query", "Parameters", "Shared", "OwnerId", "OwnerName", "CreatedAt", "UpdatedAt", "Version"} <= set(columns)
        db.close()

    async def test_survives_a_restart_on_the_same_database(self, tmp_path: Path) -> None:
        file = str(tmp_path / "sq.db")
        db1 = sqlite3.connect(file, check_same_thread=False)
        first = SqlSavedQueryStore(sqlite_connection(db1))
        created = await first.create(new_input(name="kept"), owner("u1"))
        db1.close()
        db2 = sqlite3.connect(file, check_same_thread=False)
        second = SqlSavedQueryStore(sqlite_connection(db2))
        assert await second.get(created.id) == created
        db2.close()


# ── The service and the routes ──────────────────────────────────────


class FakeProvider(IDataExplorerProvider):
    async def execute_async(self, context: Any) -> Any:
        return ok_result(source="")


def source_opts(name: str, language: L, **extra: Any) -> DataExplorerProviderOptions:
    return DataExplorerProviderOptions(name=name, description=name, language=language, default_output_format="table", **extra)  # type: ignore[arg-type]


def add_sources(b: Any) -> None:
    b.add_data_explorer_provider(FakeProvider(), source_opts("main", L.SQL))
    b.add_data_explorer_provider(FakeProvider(), source_opts("secret", L.SQL, required_permissions=["data:secret"]))
    b.add_data_explorer_provider(FakeProvider(), source_opts("docs", L.JSON, required_permissions=["data:docs"]))


def body(**over: Any) -> dict[str, Any]:
    values: dict[str, Any] = {"name": "My query", "description": "about it", "source": "main", "query": "SELECT 1"}
    values.update(over)
    return {k: v for k, v in values.items() if v is not ...}


class Api:
    """The saved query routes as one user at a time."""

    def __init__(self, client: TestClient, tokens: dict[str, str], ids: dict[str, str], store: MemorySavedQueryStore, audit: InMemoryAuditStore) -> None:
        self.client = client
        self.tokens = tokens
        self.ids = ids
        self.store = store
        self.audit = audit

    def auth(self, who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    def get(self, url: str = "", who: str = "owner") -> Any:
        return self.client.get(SQ + url, headers=self.auth(who))

    def post(self, data: Any, who: str = "owner") -> Any:
        return self.client.post(SQ, headers=self.auth(who), json=data)

    def put(self, id: str, data: Any, who: str = "owner") -> Any:
        return self.client.put(f"{SQ}/{id}", headers=self.auth(who), json=data)

    def delete(self, id: str, who: str = "owner") -> Any:
        return self.client.delete(f"{SQ}/{id}", headers=self.auth(who))

    def created(self, data: Any, who: str = "owner") -> dict[str, Any]:
        res = self.post(data, who)
        assert res.status_code == 201, res.text
        return dict(res.json())

    def name_list(self, who: str, qs: str = "") -> list[str]:
        res = self.get(qs, who)
        assert res.status_code == 200, res.text
        return [q["name"] for q in res.json()["items"]]

    def seed(self, who: str, **over: Any) -> SavedQuery:
        """A query written straight into the store as the user ``who``."""
        return asyncio.run(self.store.create(new_input(**over), SavedQueryOwner(id=self.ids[who], name=who)))

    def audited(self) -> list[Any]:
        return [e for e in asyncio.run(self.audit.get_entries()) if e.event == "data_saved_query"]


@pytest.fixture(scope="module")
def protected(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Api]:
    store = MemorySavedQueryStore()

    def configure(b: Any) -> None:
        add_sources(b)
        b.plugin_services.set(SERVICE, store)

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path_factory.mktemp("qcli-sq-routes"))))
    audit = InMemoryAuditStore()
    result.mount_plugin(
        CliUsersBuilder().set_default_admin_password(ROOT_PASS).set_rate_limit(10_000).set_protect_server(True).set_audit_store(audit).build()
    )
    with TestClient(result.app) as client:
        def login(name: str, password: str) -> str:
            res = client.post(V1 + "/sessions", json={"username": name, "password": password})
            assert res.status_code == 201, res.text
            return str(res.json()["token"])

        root = login("root", ROOT_PASS)
        root_headers = {"Authorization": f"Bearer {root}"}
        for group, permissions in (
            ("queriers", ["data:query"]),
            ("managers", ["data:query", "data:manage"]),
            ("secretusers", ["data:query", "data:secret"]),
            ("secretmanagers", ["data:query", "data:secret", "data:manage"]),
            ("docsusers", ["data:query", "data:docs"]),
            ("nodata", ["commands:execute"]),
            ("dataall", ["data:*"]),
        ):
            assert client.post(V1 + "/groups", headers=root_headers, json={"name": group, "permissions": permissions}).status_code == 201
        tokens: dict[str, str] = {"root": root}
        ids: dict[str, str] = {}
        for name, group in (
            ("owner", "queriers"), ("other", "queriers"), ("manager", "managers"), ("secretuser", "secretusers"),
            ("secretmgr", "secretmanagers"), ("docsuser", "docsusers"), ("nodata", "nodata"), ("wild", "dataall"),
        ):
            res = client.post(V1 + "/users", headers=root_headers, json={"name": name, "email": f"{name}@x.io", "password": f"{name}-pass1", "groups": [group]})
            assert res.status_code == 201, res.text
            tokens[name] = login(name, f"{name}-pass1")
            ids[name] = client.get(V1 + "/sessions/current", headers={"Authorization": f"Bearer {tokens[name]}"}).json()["user"]["id"]
        yield Api(client, tokens, ids, store, audit)


@pytest.fixture()
def api(protected: Api) -> Iterator[Api]:
    # every test starts from an empty store
    protected.store._items.clear()
    yield protected
    protected.store._items.clear()


class TestSavedQueriesOverTheRoutes:
    def test_creates_a_private_query_201_with_the_whole_saved_query_the_owner_and_language_from_the_server(self, api: Api) -> None:
        res = api.post(body(parameters={"id": 7}, language="json"))
        assert res.status_code == 201
        made = res.json()
        expected = {
            "name": "My query", "description": "about it", "source": "main", "language": "sql", "query": "SELECT 1", "parameters": {"id": 7},
            "shared": False, "ownerId": api.ids["owner"], "ownerName": "owner", "version": 1,
        }
        assert {k: made[k] for k in expected} == expected
        assert sorted(made) == ["createdAt", "description", "id", "language", "name", "ownerId", "ownerName", "parameters", "query", "shared", "source", "updatedAt", "version"]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", made["createdAt"])
        fetched = api.get(f"/{made['id']}")
        assert fetched.status_code == 200 and fetched.json() == made

    def test_get_answers_exactly_the_stored_record_with_parameters_only_when_the_query_has_any(self, api: Api) -> None:
        plain = api.created(body())
        fetched = api.get(f"/{plain['id']}").json()
        assert sorted(fetched) == ["createdAt", "description", "id", "language", "name", "ownerId", "ownerName", "query", "shared", "source", "updatedAt", "version"]
        any_source = api.created(body(source=None, language="sql"))
        assert api.get(f"/{any_source['id']}").json()["source"] is None

    def test_trims_the_name_defaults_the_description_and_ignores_client_sent_owner_version_id_and_timestamps(self, api: Api) -> None:
        res = api.post(body(
            name="  spaced  ", description=..., ownerId="someone-else", ownerName="Mallory", version=41, id="chosen",
            createdAt="2000-01-01T00:00:00.000Z", updatedAt="2000-01-01T00:00:00.000Z",
        ))
        assert res.status_code == 201
        made = res.json()
        assert (made["name"], made["description"], made["ownerId"], made["ownerName"], made["version"]) == ("spaced", "", api.ids["owner"], "owner", 1)
        assert made["id"] != "chosen"
        assert not made["createdAt"].startswith("2000")

    def test_a_private_query_is_invisible_to_another_user(self, api: Api) -> None:
        created = api.created(body(name="secret plan"))
        assert api.get(f"/{created['id']}", "other").status_code == 404
        assert api.put(created["id"], {**body(name="hijack"), "version": 1}, "other").status_code == 404
        assert api.delete(created["id"], "other").status_code == 404
        assert api.get(f"/{created['id']}", "manager").status_code == 404
        assert api.delete(created["id"], "manager").status_code == 404
        assert api.get(f"/{created['id']}", "wild").status_code == 404
        for scope in ("all", "shared", "mine"):
            assert api.name_list("other", f"?scope={scope}") == []
        assert api.name_list("manager", "?scope=all") == []
        assert api.name_list("owner", "?scope=mine") == ["secret plan"]
        # untouched
        untouched = api.get(f"/{created['id']}").json()
        assert (untouched["name"], untouched["version"]) == ("secret plan", 1)

    def test_answers_404_for_an_unknown_id_on_get_put_and_delete(self, api: Api) -> None:
        missing = api.get("/nope")
        assert missing.status_code == 404 and isinstance(missing.json()["error"], str)
        assert api.put("nope", {**body(), "version": 1}).status_code == 404
        assert api.delete("nope").status_code == 404

    def test_lists_with_paging_q_scope_and_source_default_page_1_size_20_bad_paging_is_400(self, api: Api) -> None:
        for n in ("c", "A", "b"):
            api.created(body(name=n, description="needle inside" if n == "b" else ""))
        every = api.get("").json()
        assert [q["name"] for q in every["items"]] == ["A", "b", "c"]
        assert every["total"] == 3
        page2 = api.get("?page=2&size=2").json()
        assert [q["name"] for q in page2["items"]] == ["c"]
        assert page2["total"] == 3
        assert api.name_list("owner", "?size=2") == ["A", "b"]
        assert api.name_list("owner", "?q=NEEDLE") == ["b"]
        assert api.name_list("owner", "?source=main") == ["A", "b", "c"]
        assert api.name_list("owner", "?source=docs") == []
        assert api.name_list("owner", "?scope=shared") == []
        for bad in ("?page=0", "?page=x", "?size=0", "?size=101", "?scope=weird", "?size=1.5"):
            assert api.get(bad).status_code == 400, bad

    def test_a_shared_query_is_listed_only_for_callers_who_may_use_its_source(self, api: Api) -> None:
        shared = api.created(body(name="for secret", source="secret", shared=True), "secretmgr")
        assert api.name_list("secretuser") == ["for secret"]
        assert api.name_list("secretmgr", "?scope=mine") == ["for secret"]
        for who in ("owner", "other", "manager", "docsuser"):
            assert api.name_list(who) == [], who
            assert api.get(f"/{shared['id']}", who).status_code == 404
        assert api.get(f"/{shared['id']}", "secretuser").status_code == 200
        # the caller may not name a source they may not use
        assert api.post(body(source="secret"), "owner").status_code == 400
        assert api.post(body(source="secret"), "manager").status_code == 400

    def test_an_any_source_shared_query_follows_the_language_rule(self, api: Api) -> None:
        sql = api.created(body(name="any sql", source=None, language="sql", shared=True), "manager")
        as_json = api.created(body(name="any json", source=None, language="json", shared=True), "manager")
        assert (sql["source"], sql["language"]) == (None, "sql")
        assert api.name_list("owner") == ["any sql"]
        assert api.name_list("docsuser") == ["any json", "any sql"]
        assert api.get(f"/{as_json['id']}", "owner").status_code == 404
        assert api.get(f"/{as_json['id']}", "docsuser").status_code == 200
        # for a source: its own queries plus the any-source ones of its language
        api.created(body(name="on main"), "manager")
        assert api.name_list("owner", "?source=main") == ["any sql"]
        assert api.name_list("manager", "?source=main") == ["any sql", "on main"]
        assert api.name_list("docsuser", "?source=docs") == ["any json"]

    def test_sharing_editing_unsharing_and_deleting_a_shared_query_need_data_manage(self, api: Api) -> None:
        refused = api.post(body(shared=True), "owner")
        assert refused.status_code == 403 and refused.json()["errorCode"] == "forbidden"
        mine = api.created(body(name="private mine"))
        # an owner cannot share their own private query without the permission
        assert api.put(mine["id"], {**body(name="private mine", shared=True), "version": 1}).status_code == 403
        # the manager shares someone's: a manager cannot see a private one, so the owner's stays 404 to them
        assert api.put(mine["id"], {**body(name="private mine", shared=True), "version": 1}, "manager").status_code == 404

        shared = api.created(body(name="team query", shared=True), "manager")
        assert shared["shared"] is True
        assert api.name_list("owner") == ["private mine", "team query"]
        assert api.get(f"/{shared['id']}", "owner").status_code == 200
        # another holder of data:query changes nothing
        assert api.put(shared["id"], {**body(name="team query v2", shared=True), "version": 1}, "owner").status_code == 403
        assert api.put(shared["id"], {**body(name="team query", shared=False), "version": 1}, "owner").status_code == 403
        assert api.delete(shared["id"], "owner").status_code == 403
        assert api.delete(shared["id"], "other").status_code == 403
        still = api.get(f"/{shared['id']}", "owner").json()
        assert (still["name"], still["version"]) == ("team query", 1)
        # any manager (not only the owner) edits, unshares, and deletes
        edited = api.put(shared["id"], {**body(name="team query v2", shared=True), "version": 1}, "wild")
        assert edited.status_code == 200
        assert (edited.json()["name"], edited.json()["version"], edited.json()["ownerId"], edited.json()["ownerName"]) == ("team query v2", 2, api.ids["manager"], "manager")
        unshared = api.put(shared["id"], {**body(name="team query v2", shared=False), "version": 2}, "manager")
        assert unshared.status_code == 200
        assert (unshared.json()["shared"], unshared.json()["version"]) == (False, 3)
        assert api.get(f"/{shared['id']}", "owner").status_code == 404
        again = api.put(shared["id"], {**body(name="team query v2", shared=True), "version": 3}, "manager")
        assert again.status_code == 200 and again.json()["shared"] is True
        deleted = api.delete(again.json()["id"], "manager")
        assert deleted.status_code == 204 and deleted.text == ""
        assert api.get(f"/{again.json()['id']}", "manager").status_code == 404

    def test_an_owner_without_data_manage_can_read_their_own_shared_query_but_not_change_it(self, api: Api) -> None:
        created = api.seed("owner", name="shared by owner", source="main", shared=True)
        assert api.get(f"/{created.id}", "owner").json()["ownerId"] == api.ids["owner"]
        assert api.name_list("owner", "?scope=mine") == ["shared by owner"]
        assert api.put(created.id, {**body(name="x", shared=True), "version": 1}, "owner").status_code == 403
        assert api.delete(created.id, "owner").status_code == 403
        res = api.put(created.id, {**body(name="edited by manager", shared=True), "version": 1}, "manager")
        assert res.status_code == 200
        edited = res.json()
        assert (edited["name"], edited["ownerId"], edited["ownerName"], edited["createdAt"]) == ("edited by manager", api.ids["owner"], "owner", created.created_at)

    def test_a_private_query_can_be_changed_and_deleted_by_its_owner_alone_and_the_owner_never_changes(self, api: Api) -> None:
        created = api.created(body(name="p"))
        res = api.put(created["id"], {**body(name="p2", query="SELECT 2", description=""), "version": 1, "ownerId": "someone", "ownerName": "x"})
        assert res.status_code == 200
        changed = res.json()
        assert (changed["name"], changed["query"], changed["version"], changed["ownerId"], changed["ownerName"]) == ("p2", "SELECT 2", 2, api.ids["owner"], "owner")
        assert api.delete(created["id"], "other").status_code == 404
        assert api.delete(created["id"]).status_code == 204
        assert api.get(f"/{created['id']}").status_code == 404

    def test_a_version_that_is_not_the_stored_one_answers_409_with_the_current_query(self, api: Api) -> None:
        created = api.created(body(name="v"))
        v2 = api.put(created["id"], {**body(name="v-two"), "version": 1})
        assert v2.status_code == 200 and v2.json()["version"] == 2
        conflict = api.put(created["id"], {**body(name="v-late"), "version": 1})
        assert conflict.status_code == 409
        assert isinstance(conflict.json()["error"], str) and conflict.json()["current"] == v2.json()
        ahead = api.put(created["id"], {**body(name="v-ahead"), "version": 5})
        assert ahead.status_code == 409 and ahead.json()["current"]["version"] == 2
        assert api.get(f"/{created['id']}").json()["name"] == "v-two"
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda i: api.put(created["id"], {**body(name=f"v-{i}"), "version": 2}), [1, 2, 3, 4]))
        assert sorted(r.status_code for r in results) == [200, 409, 409, 409]

    def test_does_not_hand_a_conflicting_query_to_a_caller_who_may_no_longer_see_it(self, api: Api) -> None:
        shared = api.created(body(name="s", shared=True), "manager")
        # the manager makes it private in between: a stale update by another manager cannot read it
        assert api.put(shared["id"], {**body(name="s", shared=False), "version": 1}, "manager").status_code == 200
        assert api.put(shared["id"], {**body(name="s2", shared=True), "version": 1}, "wild").status_code == 404

    def test_validates_every_field_400_with_a_message(self, api: Api) -> None:
        def bad(who: str = "owner", **over: Any) -> None:
            res = api.post(body(**over), who)
            assert res.status_code == 400, json.dumps({k: str(v)[:40] for k, v in over.items()})
            assert isinstance(res.json()["error"], str) and "detail" not in res.json()

        bad(name=...)
        bad(name="")
        bad(name="   ")
        bad(name=5)
        bad(name="n" * 121)
        api.created(body(name="n" * 120))
        api.created(body(name=f" {'n' * 120} "))
        bad(description=5)
        bad(description="d" * 501)
        api.created(body(description="d" * 500))
        bad(query=...)
        bad(query="")
        bad(query="  \n ")
        bad(query=7)
        bad(query="q" * 100_001)
        api.created(body(query="q" * 100_000))
        bad(parameters=[1])
        bad(parameters="x")
        bad(parameters={"big": "x" * 20_000})
        api.created(body(parameters={"ok": "x" * 19_000}))
        bad(shared="yes")
        bad(source=5)
        bad(source="unknown")
        bad(source="secret")
        bad(source=None, language=...)
        bad(source=None, language="")
        bad(source=None, language="cobol")
        bad(source=None, language=5)
        no_body = api.client.post(SQ, headers={**api.auth("owner"), "Content-Type": "application/json"}, content="[1]")
        assert no_body.status_code == 400
        not_json = api.client.post(SQ, headers={**api.auth("owner"), "Content-Type": "application/json"}, content="{nope")
        assert not_json.status_code == 400 and "detail" not in not_json.json()
        assert api.put(api.created(body())["id"], {**body(), "version": "x"}).status_code == 400
        assert api.put(api.created(body())["id"], body()).status_code == 400
        assert api.put(api.created(body())["id"], {**body(name=""), "version": 1}).status_code == 400

    def test_takes_the_language_from_the_source_and_ignores_a_different_one_from_the_client(self, api: Api) -> None:
        made = api.created(body(source="main", language="json"))
        assert made["language"] == "sql"
        upd = api.put(made["id"], {**body(source="main", language="json"), "version": 1})
        assert upd.status_code == 200 and upd.json()["language"] == "sql"

    def test_an_any_source_query_needs_a_language_the_servers_source_languages_are_the_choices(self, api: Api) -> None:
        made = api.created(body(source=None, language="json"))
        assert (made["source"], made["language"]) == (None, "json")
        moved = api.put(made["id"], {**body(source="main"), "version": 1})
        assert moved.status_code == 200
        assert (moved.json()["source"], moved.json()["language"]) == ("main", "sql")

    def test_limits_an_owner_to_500_saved_queries(self, api: Api) -> None:
        async def fill() -> None:
            for i in range(SAVED_QUERY_LIMITS["max_per_owner"]):
                await api.store.create(new_input(name=f"bulk {i}"), SavedQueryOwner(id=api.ids["owner"], name="owner"))

        asyncio.run(fill())
        res = api.post(body(name="one too many"))
        assert res.status_code == 400
        assert "500" in res.json()["error"]
        assert api.post(body(name="other can"), "other").status_code == 201
        first = api.get("?size=1").json()["items"][0]
        assert api.delete(first["id"]).status_code == 204
        assert api.post(body(name="room again")).status_code == 201

    def test_a_saved_query_whose_source_no_longer_exists_stays(self, api: Api) -> None:
        mine = api.seed("owner", name="orphan mine", source="removed-source")
        shared = api.seed("other", name="orphan shared", source="removed-source", shared=True)
        assert api.name_list("owner") == ["orphan mine"]
        assert api.get(f"/{mine.id}").json()["source"] == "removed-source"
        assert api.name_list("other") == ["orphan shared"]
        assert api.name_list("manager") == ["orphan shared"]
        assert api.get(f"/{shared.id}", "owner").status_code == 404
        seen = api.get(f"/{shared.id}", "manager")
        assert seen.status_code == 200 and seen.json()["source"] == "removed-source"
        # a manager can still edit the orphan, keeping its source; naming another removed source is refused
        edited = api.put(shared.id, {"name": "orphan shared 2", "query": "SELECT 9", "source": "removed-source", "shared": True, "version": 1}, "manager")
        assert edited.status_code == 200
        assert (edited.json()["source"], edited.json()["language"], edited.json()["name"]) == ("removed-source", "sql", "orphan shared 2")
        assert api.put(shared.id, {"name": "x", "query": "SELECT 9", "source": "other-gone", "shared": True, "version": 2}, "manager").status_code == 400
        assert api.delete(shared.id, "manager").status_code == 204

    def test_the_gate_still_requires_data_query_for_every_saved_query_route(self, api: Api) -> None:
        assert api.get("", "nodata").status_code == 403
        assert api.post(body(), "nodata").status_code == 403
        assert api.get("/x", "nodata").status_code == 403
        assert api.put("x", {**body(), "version": 1}, "nodata").status_code == 403
        assert api.delete("x", "nodata").status_code == 403
        assert api.client.get(SQ).status_code == 401

    def test_get_sources_reports_saved_queries_and_manage_saved_queries_for_each_user(self, api: Api) -> None:
        def caps(who: str) -> list[list[Any]]:
            res = api.client.get(f"{DE}/sources", headers=api.auth(who))
            assert res.status_code == 200
            return [[s["name"], s["capabilities"]["savedQueries"], s["capabilities"]["manageSavedQueries"]] for s in res.json()]

        assert caps("owner") == [["main", True, False]]
        assert caps("manager") == [["main", True, True]]
        assert caps("docsuser") == [["main", True, False], ["docs", True, False]]
        assert caps("secretmgr") == [["main", True, True], ["secret", True, True]]
        # a wildcard grant (data:*) and the administrator group (*) hold data:manage
        assert caps("wild") == [["main", True, True], ["secret", True, True], ["docs", True, True]]
        assert all(row[2] for row in caps("root"))

    def test_audits_create_update_and_delete_as_data_saved_query_and_never_the_query_text(self, api: Api) -> None:
        marker = "SELECT secret_marker_text FROM t"
        created = api.created(body(name="audited", query=marker), "manager")
        updated = api.put(created["id"], {**body(name="audited 2", query=f"{marker} WHERE 1", shared=True), "version": 1}, "manager")
        assert updated.status_code == 200
        assert api.delete(created["id"], "manager").status_code == 204
        entries = api.audited()
        assert {"create", "update", "delete"} <= {e.metadata["action"] for e in entries}
        for_id = [e for e in entries if e.metadata["id"] == created["id"]]
        assert len(for_id) == 3
        by_action = {e.metadata["action"]: e for e in for_id}
        assert (by_action["create"].username, by_action["create"].details) == ("manager", "audited")
        assert by_action["create"].metadata == {"id": created["id"], "name": "audited", "shared": False, "action": "create"}
        assert by_action["update"].metadata == {"id": created["id"], "name": "audited 2", "shared": True, "action": "update"}
        assert by_action["delete"].metadata == {"id": created["id"], "name": "audited 2", "shared": True, "action": "delete"}
        assert updated.json()["version"] == 2
        assert "secret_marker_text" not in repr(entries)
        # a refused write is not audited
        before = len(api.audited())
        assert api.post(body(shared=True), "owner").status_code == 403
        assert len(api.audited()) == before


class TestTheServiceApartFromHttp:
    VIEWS = [SavedQuerySourceView(name="main", language="sql", usable=True), SavedQuerySourceView(name="secret", language="sql", usable=False)]

    @staticmethod
    def caller(user_id: str, permissions: tuple[str, ...] = ()) -> DataExplorerCaller:
        return DataExplorerCaller(user_id=user_id, user_name=user_id, has_permission=lambda p: p in permissions)

    async def test_writes_audit_entries_without_the_query_text_and_a_failing_audit_sink_does_not_fail_the_write(self) -> None:
        entries: list[SavedQueryAuditEntry] = []
        mode = {"value": "ok"}

        def sink_factory() -> Any:
            if mode["value"] == "throw":
                def throwing(entry: SavedQueryAuditEntry) -> Any:
                    raise RuntimeError("sink down")

                return throwing

            async def sink(entry: SavedQueryAuditEntry) -> None:
                if mode["value"] == "reject":
                    raise RuntimeError("sink down")
                entries.append(entry)

            return sink

        service = SavedQueryService(MemorySavedQueryStore(), lambda who: self.VIEWS, sink_factory)
        created = await service.create(self.caller("a"), {"name": "n", "source": "main", "query": "SELECT private_text"})
        assert entries == [SavedQueryAuditEntry(
            event="data_saved_query", user_id="a", user_name="a", metadata={"id": created.id, "name": "n", "shared": False, "action": "create"},
        )]
        mode["value"] = "reject"
        await service.update(self.caller("a"), created.id, {"name": "n2", "source": "main", "query": "SELECT 2", "version": 1})
        mode["value"] = "throw"
        await service.remove(self.caller("a"), created.id)
        assert len(entries) == 1

    async def test_an_open_server_everything_is_allowed_and_the_owner_is_anonymous(self) -> None:
        views = [SavedQuerySourceView(name=v.name, language=v.language, usable=True) for v in self.VIEWS]
        service = SavedQueryService(MemorySavedQueryStore(), lambda who: views)
        created = await service.create(None, {"name": "open", "source": "main", "query": "SELECT 1", "shared": True})
        assert (created.owner_id, created.owner_name, created.shared) == ("anonymous", "", True)
        assert len((await service.list(None, SavedQueryListRequest(scope="mine", page=1, size=10)))[0]) == 1
        updated = await service.update(None, created.id, {"name": "open", "source": "main", "query": "SELECT 2", "shared": False, "version": 1})
        assert (updated.shared, updated.version, updated.owner_id) == (False, 2, "anonymous")
        await service.remove(None, created.id)


# ── An open server and the plugin entry ─────────────────────────────


def capabilities(client: TestClient) -> list[list[Any]]:
    res = client.get(f"{DE}/sources")
    assert res.status_code == 200
    return [[s["name"], s["capabilities"]["savedQueries"], s["capabilities"]["manageSavedQueries"]] for s in res.json()]


class TestAnOpenServer:
    def test_allows_everything_and_uses_the_owner_anonymous_the_source_says_it_may_manage(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.plugin_services.set(SERVICE, MemorySavedQueryStore())

        result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path)))
        with TestClient(result.app) as client:
            assert capabilities(client) == [["main", True, True], ["secret", True, True], ["docs", True, True]]
            made = client.post(SQ, json={"name": "open one", "source": "secret", "query": "SELECT 1", "shared": True})
            assert made.status_code == 201
            shared = made.json()
            assert (shared["ownerId"], shared["ownerName"], shared["shared"], shared["language"]) == ("anonymous", "", True, "sql")
            edited = client.put(f"{SQ}/{shared['id']}", json={"name": "open two", "source": "secret", "query": "SELECT 2", "shared": False, "version": 1})
            assert edited.status_code == 200
            assert (edited.json()["shared"], edited.json()["version"], edited.json()["ownerId"]) == (False, 2, "anonymous")
            assert client.get(f"{SQ}?scope=mine").json()["total"] == 1
            assert client.delete(f"{SQ}/{shared['id']}").status_code == 204


class TestWithoutAStore:
    def test_the_engine_without_the_plugin_entry_capability_false_and_every_saved_query_route_404(self, tmp_path: Path) -> None:
        result = create_cli_server(CliServerOptions(configure=add_sources, data_dir=str(tmp_path)))
        with TestClient(result.app) as client:
            assert all(row[1] is False and row[2] is False for row in capabilities(client))
            answers = [
                client.get(SQ),
                client.post(SQ, json={"name": "x", "source": "main", "query": "SELECT 1"}),
                client.get(f"{SQ}/x"),
                client.put(f"{SQ}/x", json={}),
                client.delete(f"{SQ}/x"),
            ]
            for res in answers:
                assert res.status_code == 404
                assert isinstance(res.json()["error"], str)


class TestThePluginEntryChoosesTheStore:
    @staticmethod
    def start(directory: Path, configure: Callable[[Any], None]) -> Any:
        return create_cli_server(CliServerOptions(data_dir=str(directory), allow_anonymous_admin=True, configure=configure))

    @staticmethod
    def make(client: TestClient, name: str = "kept") -> Any:
        return client.post(SQ, json={"name": name, "source": "main", "query": "SELECT 1"})

    def test_auto_without_a_database_a_json_file_in_the_plugin_data_directory_read_again_after_a_restart(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.add_plugin(data_explorer_entry)

        first = self.start(tmp_path, configure)
        with TestClient(first.app) as client:
            state = next(s for s in first.server_plugins.states() if s.name == "data-explorer")
            assert state.to_dict()["status"] == "loaded"
            assert first.builder.plugin_services.get(SERVICE).kind == "json"
            made = self.make(client)
            assert made.status_code == 201
            file = tmp_path / "plugin-data" / "data-explorer" / "saved-queries.json"
            assert len(json.loads(file.read_text(encoding="utf-8"))["items"]) == 1
            caps = client.get(f"{DE}/sources").json()[0]["capabilities"]
            assert (caps["savedQueries"], caps["manageSavedQueries"]) == (True, True)
        second = self.start(tmp_path, configure)
        with TestClient(second.app) as client:
            again = client.get(f"{SQ}/{made.json()['id']}")
            assert again.status_code == 200 and again.json()["name"] == "kept"

    def test_memory_kept_in_memory_only(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.add_plugin(data_explorer_entry, {"savedQueries": "memory"})

        result = self.start(tmp_path, configure)
        with TestClient(result.app) as client:
            assert result.builder.plugin_services.get(SERVICE).kind == "memory"
            assert self.make(client).status_code == 201
            assert (tmp_path / "plugin-data" / "data-explorer" / "saved-queries.json").exists() is False

    def test_off_no_routes_404_and_capabilities_saved_queries_is_false(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.add_plugin(data_explorer_entry, {"savedQueries": "off"})

        result = self.start(tmp_path, configure)
        with TestClient(result.app) as client:
            assert result.builder.plugin_services.get(SERVICE) is None
            assert all(row[1] is False for row in capabilities(client))
            assert client.get(SQ).status_code == 404
            assert self.make(client).status_code == 404

    def test_database_a_table_of_the_databases_plugin_made_by_its_migrations_rows_kept_across_a_restart(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.add_plugin(databases_entry, {"dialect": "sqlite", "connectionString": "qcli-sq.db", "name": "local"})
            b.add_plugin(data_explorer_entry, {"database": "local"})

        first = self.start(tmp_path, configure)
        with TestClient(first.app) as client:
            assert first.builder.plugin_services.get(SERVICE).kind == "database"
            made = self.make(client, "in the database")
            assert made.status_code == 201, made.text
            migrations = client.get(f"{V1}/databases/local/migrations").json()
            assert "qcli-data-explorer" in migrations["sources"]
            applied = next(m for m in migrations["migrations"] if m["source"] == "qcli-data-explorer")
            assert (applied["id"], applied["status"]) == ("1", "applied")
        found = [p for p in tmp_path.rglob("qcli-sq.db")]
        assert len(found) == 1
        second = self.start(tmp_path, configure)
        with TestClient(second.app) as client:
            again = client.get(f"{SQ}/{made.json()['id']}")
            assert again.status_code == 200 and again.json()["name"] == "in the database"
        # the data is in the table, as rows
        db = sqlite3.connect(found[0].as_uri() + "?mode=ro", uri=True)
        rows = db.execute("SELECT Name, OwnerId, Shared, Version FROM QcliDataExplorerSavedQueries").fetchall()
        db.close()
        assert rows == [("in the database", "anonymous", 0, 1)]

    def test_a_named_database_that_is_not_loaded_saved_queries_answer_500_with_the_reason(self, tmp_path: Path) -> None:
        def configure(b: Any) -> None:
            add_sources(b)
            b.add_plugin(data_explorer_entry, {"database": "missing"})

        result = self.start(tmp_path, configure)
        with TestClient(result.app) as client:
            res = self.make(client)
            assert res.status_code == 500
            assert re.search(r"databases plugin is not loaded", res.json()["error"])
