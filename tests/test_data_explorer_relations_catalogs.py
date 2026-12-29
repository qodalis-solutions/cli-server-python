"""The relations and access reads of each data explorer provider with fakes in place of the drivers: the catalog queries each
provider runs (one per kind of thing, names bound and never spliced), the shaping of the catalog rows, and how the summary
of each engine is decided.  A port of the relations and access tests of the Node reference's provider test files.  The
same code against real databases is in ``tests/integration``."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import pytest

for _plugin in ("data-explorer-postgres", "data-explorer-mysql", "data-explorer-mssql", "data-explorer-mongo", "data-explorer-redis", "data-explorer-elasticsearch", "data-explorer-sql"):
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", _plugin))

import qodalis_server_data_explorer_elasticsearch.elasticsearch_provider as es  # noqa: E402
import qodalis_server_data_explorer_mongo.mongo_provider as mongo  # noqa: E402
import qodalis_server_data_explorer_mssql.mssql_provider as mssql  # noqa: E402
import qodalis_server_data_explorer_mysql.mysql_provider as mysql  # noqa: E402
import qodalis_server_data_explorer_postgres.postgres_provider as pg  # noqa: E402
import qodalis_server_data_explorer_redis.redis_provider as redis_provider  # noqa: E402
from qodalis_server_data_explorer_elasticsearch.elasticsearch_support import EngineError  # noqa: E402
from qodalis_server_data_explorer_mongo.mongo_support import access_of as mongo_access_of  # noqa: E402
from qodalis_server_data_explorer_mssql.mssql_catalog import access_of as mssql_access_of  # noqa: E402
from qodalis_server_data_explorer_mssql.mssql_catalog import relations_of as mssql_relations_of  # noqa: E402
from qodalis_server_data_explorer_mysql.mysql_catalog import access_of as mysql_access_of  # noqa: E402
from qodalis_server_data_explorer_mysql.mysql_catalog import parse_grant, relations_of as mysql_relations_of, roles_of_grant  # noqa: E402
from qodalis_server_data_explorer_postgres.postgres_catalog import access_of as pg_access_of  # noqa: E402
from qodalis_server_data_explorer_postgres.postgres_catalog import relations_of as pg_relations_of  # noqa: E402
from qodalis_server_data_explorer_redis.redis_support import acl_access_of, acl_user_of  # noqa: E402
from qodalis_server_abstractions import (  # noqa: E402
    DataExplorerAccessRequest,
    DataExplorerLanguage,
    DataExplorerObject,
    DataExplorerOperationContext,
    DataExplorerProviderOptions,
    DataExplorerRelationsRequest,
    access_levels_of,
    attempt_access,
    referential_rule_of,
    to_wire,
)
from qodalis_server_abstractions import DataExplorerAccessObject  # noqa: E402


def options() -> DataExplorerProviderOptions:
    return DataExplorerProviderOptions(name="x", description="d", language=DataExplorerLanguage.SQL)


def operation() -> DataExplorerOperationContext:
    return DataExplorerOperationContext(options=options(), max_rows=100)


def listed(*names: str) -> list[DataExplorerObject]:
    return [DataExplorerObject(name=n, label=n, type="table") for n in names]


def request(*names: str, allowed: Any = None) -> DataExplorerAccessRequest:
    async def objects() -> list[DataExplorerObject]:
        return listed(*names)

    return DataExplorerAccessRequest(objects=objects, allowed=allowed or (lambda o: True))


# ── The shared helpers ───────────────────────────────────────────────


class TestHelpers:
    def test_rules_are_lower_case_text_with_spaces(self) -> None:
        assert referential_rule_of("SET_NULL") == "set null"
        assert referential_rule_of("NO ACTION") == "no action"
        assert referential_rule_of(" Cascade ") == "cascade"
        assert referential_rule_of(None) is None
        assert referential_rule_of("") is None

    def test_levels_come_from_the_privileges_of_the_objects(self) -> None:
        def obj(*verbs: str) -> DataExplorerAccessObject:
            return DataExplorerAccessObject(object="o", privileges=list(verbs))

        assert access_levels_of([obj("select"), obj("select", "insert", "update", "delete")]) == {"read": "all", "write": "some"}
        assert access_levels_of([obj("select", "insert", "update", "delete")]) == {"read": "all", "write": "all"}
        assert access_levels_of([obj(), obj("select")]) == {"read": "some", "write": "none"}
        assert access_levels_of([]) == {"read": "unknown", "write": "unknown"}
        assert access_levels_of([], {"read": "all", "write": "all"}) == {"read": "all", "write": "all"}
        # a write needs insert, update and delete all to count as all
        assert access_levels_of([obj("select", "insert")])["write"] == "some"

    async def test_a_failing_catalog_call_becomes_a_note_but_a_cancel_is_raised(self) -> None:
        import asyncio

        notes: list[str] = []

        async def boom() -> int:
            raise RuntimeError("denied")

        assert await attempt_access(notes, "the grants", None, boom) is None
        assert notes == ["Could not read the grants: denied"]
        signal = asyncio.Event()
        signal.set()
        with pytest.raises(RuntimeError):
            await attempt_access(notes, "the grants", signal, boom)
        assert len(notes) == 1


# ── PostgreSQL ───────────────────────────────────────────────────────


class ScriptedConn:
    """An asyncpg connection that answers a query by the first matching pattern and logs what it was asked."""

    def __init__(self, script: list[tuple[str, Any]]) -> None:
        self.script = script
        self.log: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, text: str, *values: Any) -> list[dict[str, Any]]:
        self.log.append((text, values))
        for needle, answer in self.script:
            if needle in text:
                if isinstance(answer, Exception):
                    raise answer
                return list(answer)
        return []

    async def fetchval(self, text: str, *values: Any) -> Any:
        self.log.append((text, values))
        return None

    def transaction(self, readonly: bool = False) -> Any:
        conn = self

        class Transaction:
            async def start(self) -> None:
                conn.log.append(("BEGIN READ ONLY" if readonly else "BEGIN", ()))

            async def rollback(self) -> None:
                conn.log.append(("ROLLBACK", ()))

            async def commit(self) -> None:
                conn.log.append(("COMMIT", ()))

        return Transaction()


def pg_provider(conn: ScriptedConn) -> Any:
    provider = pg.PostgresDataExplorerProvider("postgresql://x@localhost/x")

    async def with_connection(signal: Any, work: Any) -> Any:
        return await work(conn)

    provider._with_connection = with_connection
    return provider


PG_COLUMNS = [
    {"schema_name": "public", "table_name": "customers", "kind": "r", "column_name": "id", "data_type": "integer", "nullable": False},
    {"schema_name": "public", "table_name": "customers", "kind": "r", "column_name": "email", "data_type": "text", "nullable": True},
    {"schema_name": "public", "table_name": "order items", "kind": "r", "column_name": "order_id", "data_type": "bigint", "nullable": False},
    {"schema_name": "public", "table_name": "order items", "kind": "r", "column_name": "line", "data_type": "integer", "nullable": False},
    {"schema_name": "public", "table_name": "order items", "kind": "r", "column_name": "sku", "data_type": "text", "nullable": True},
    {"schema_name": "sales", "table_name": "orders", "kind": "r", "column_name": "id", "data_type": "bigint", "nullable": False},
    {"schema_name": "sales", "table_name": "orders", "kind": "r", "column_name": "customer_id", "data_type": "integer", "nullable": True},
    {"schema_name": "sales", "table_name": "orders", "kind": "r", "column_name": "parent_id", "data_type": "bigint", "nullable": True},
    {"schema_name": "sales", "table_name": "big_orders", "kind": "v", "column_name": "id", "data_type": "bigint", "nullable": True},
]
PG_KEYS = [
    {"schema_name": "public", "table_name": "customers", "name": "customers_pkey", "kind": "p", "columns": ["id"]},
    {"schema_name": "public", "table_name": "customers", "name": "customers_email_key", "kind": "u", "columns": ["email"]},
    {"schema_name": "public", "table_name": "order items", "name": "order items_pkey", "kind": "p", "columns": ["order_id", "line"]},
    {"schema_name": "sales", "table_name": "orders", "name": "orders_pkey", "kind": "p", "columns": ["id"]},
    {"schema_name": "sales", "table_name": "orders", "name": "orders_pair_key", "kind": "u", "columns": ["customer_id", "parent_id"]},
]
PG_FOREIGN_KEYS = [
    {"schema_name": "public", "table_name": "order items", "name": "items_order_fk", "columns": ["order_id"], "ref_schema": "sales", "ref_table": "orders", "ref_columns": ["id"], "on_delete": "c", "on_update": "a"},
    {"schema_name": "sales", "table_name": "orders", "name": "orders_customer_fk", "columns": ["customer_id"], "ref_schema": "public", "ref_table": "customers", "ref_columns": ["id"], "on_delete": "n", "on_update": "r"},
    {"schema_name": "sales", "table_name": "orders", "name": "orders_parent_fk", "columns": ["parent_id"], "ref_schema": "sales", "ref_table": "orders", "ref_columns": ["id"], "on_delete": "d", "on_update": "a"},
]


class TestPostgresRelations:
    async def test_reads_three_catalog_queries_one_per_kind_of_thing_with_the_schema_bound(self) -> None:
        conn = ScriptedConn([("has_any_column_privilege", PG_COLUMNS), ("con.contype IN ('p', 'u')", PG_KEYS), ("con.contype = 'f'", PG_FOREIGN_KEYS)])
        result = await pg_provider(conn).list_relations_async(DataExplorerRelationsRequest(), operation())
        queries = [entry for entry in conn.log if entry[1] and "set_config" not in entry[0]]
        assert len(queries) == 3
        for text, values in queries:
            assert values == (None,)
            assert "orders" not in text and "customers" not in text
        assert "has_any_column_privilege" in queries[0][0]
        assert "con.confdeltype" in queries[2][0]
        assert conn.log[0][0] == "BEGIN READ ONLY" and conn.log[-1][0] == "ROLLBACK"
        assert [(o.name, o.namespace, o.type) for o in result.objects] == [
            ("customers", "public", "table"), ("order items", "public", "table"), ("sales.orders", "sales", "table"), ("sales.big_orders", "sales", "view"),
        ]

    async def test_binds_the_namespace_asked_for(self) -> None:
        conn = ScriptedConn([])
        await pg_provider(conn).list_relations_async(DataExplorerRelationsRequest(namespace="sales"), operation())
        assert [values for text, values in conn.log if values and "set_config" not in text] == [("sales",)] * 3

    def test_marks_primary_unique_single_column_only_and_foreign_keys_keeps_composite_keys_and_a_self_reference(self) -> None:
        result = pg_relations_of(PG_COLUMNS, PG_KEYS, PG_FOREIGN_KEYS)

        def key_of(obj: str, field: str) -> str | None:
            return next(f for f in next(o for o in result.objects if o.name == obj).fields if f.name == field).key

        assert key_of("customers", "id") == "primary"
        assert key_of("customers", "email") == "unique"
        assert key_of("order items", "order_id") == "primary" and key_of("order items", "line") == "primary"
        # a composite unique key marks no column; a foreign key column is foreign
        assert key_of("sales.orders", "customer_id") == "foreign"
        assert key_of("sales.orders", "parent_id") == "foreign"
        assert to_wire(result.objects[0].fields[1]) == {"name": "email", "type": "text", "nullable": True, "key": "unique"}
        # a primary key is never nullable
        assert next(o for o in result.objects if o.name == "order items").fields[0].nullable is False
        assert to_wire(result.relations) == [
            {"name": "items_order_fk", "from": {"object": "order items", "fields": ["order_id"]}, "to": {"object": "sales.orders", "fields": ["id"]}, "onDelete": "cascade", "onUpdate": "no action"},
            {"name": "orders_customer_fk", "from": {"object": "sales.orders", "fields": ["customer_id"]}, "to": {"object": "customers", "fields": ["id"]}, "onDelete": "set null", "onUpdate": "restrict"},
            {"name": "orders_parent_fk", "from": {"object": "sales.orders", "fields": ["parent_id"]}, "to": {"object": "sales.orders", "fields": ["id"]}, "onDelete": "set default", "onUpdate": "no action"},
        ]

    def test_keeps_the_fields_of_a_composite_foreign_key_in_constraint_order(self) -> None:
        result = pg_relations_of(
            [{"schema_name": "public", "table_name": "a", "kind": "r", "column_name": "x", "data_type": "integer", "nullable": False}],
            [],
            [{"schema_name": "public", "table_name": "a", "name": "fk", "columns": ["y", "x"], "ref_schema": "public", "ref_table": "b", "ref_columns": ["q", "p"], "on_delete": "a", "on_update": "a"}],
        )
        assert result.relations[0].from_.fields == ["y", "x"]
        assert result.relations[0].to.fields == ["q", "p"]


PG_IDENTITY = {"name": "it_rel_ro", "superuser": False, "create_role": False, "create_db": False, "replication": False, "bypass_rls": False, "database": "shop", "version": "16.4", "can_create_in_database": False, "can_create_in_schema": False}


def priv(schema: str, table: str, *verbs: str) -> dict[str, Any]:
    row: dict[str, Any] = {"schema_name": schema, "table_name": table}
    for verb in ("select", "insert", "update", "delete", "truncate", "references", "trigger"):
        row[f"can_{verb}"] = verb in verbs
    return row


def pg_access_script(identity: Any = None, objects: Any = None, roles: Any = None, grants: Any = None) -> ScriptedConn:
    return ScriptedConn([
        ("WITH RECURSIVE member_of", roles or []),
        ("FROM pg_catalog.pg_roles r\n", [identity or PG_IDENTITY] if not isinstance(identity, Exception) else identity),
        ("pg_catalog.has_table_privilege", objects if objects is not None else []),
        ("aclexplode", grants or []),
    ])


class TestPostgresAccess:
    async def test_reads_the_role_its_memberships_the_effective_privileges_and_the_grants_each_in_a_read_only_transaction(self) -> None:
        conn = pg_access_script(
            roles=[{"role_name": "readers"}],
            objects=[priv("public", "customers", "select"), priv("sales", "orders", "select")],
            grants=[
                {"schema_name": "public", "table_name": "customers", "grantee": "it_rel_ro", "privileges": ["SELECT"]},
                {"schema_name": "sales", "table_name": "orders", "grantee": "PUBLIC", "privileges": ["INSERT", "SELECT"]},
            ],
        )
        result = await pg_provider(conn).describe_access_async(request(), operation())
        objects_query = next(entry for entry in conn.log if "has_table_privilege" in entry[0])
        # one query over every table, with no value to bind and no name spliced
        assert objects_query[1] == ()
        assert "customers" not in objects_query[0] and "orders" not in objects_query[0]
        assert "has_schema_privilege(n.oid, 'USAGE')" in objects_query[0]
        wire = to_wire(result)
        assert wire["account"] == {"name": "it_rel_ro", "database": "shop", "superuser": False}
        assert wire["roles"] == ["readers"]
        assert wire["server"] == {"product": "PostgreSQL", "version": "16.4"}
        assert wire["objects"] == [
            {"object": "customers", "namespace": "public", "privileges": ["select"]},
            {"object": "sales.orders", "namespace": "sales", "privileges": ["select"]},
        ]
        assert wire["summary"]["read"] == "all"
        assert wire["grants"] == ['GRANT SELECT ON "public"."customers" TO "it_rel_ro"', 'GRANT INSERT, SELECT ON "sales"."orders" TO PUBLIC']
        assert wire["notes"] == []
        assert [e[0] for e in conn.log].count("BEGIN READ ONLY") == 4

    async def test_says_read_some_and_write_none_for_a_read_only_account_with_mixed_grants_and_narrows_to_allowed_objects(self) -> None:
        conn = pg_access_script(objects=[priv("public", "customers", "select"), priv("public", "orders"), priv("sales", "orders")])
        result = await pg_provider(conn).describe_access_async(request(), operation())
        assert to_wire(result.summary) == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}
        # the objects the account cannot use are part of the summary
        assert [(o.object, o.privileges) for o in result.objects] == [("customers", ["select"]), ("orders", []), ("sales.orders", [])]
        narrowed = await pg_provider(conn).describe_access_async(request(allowed=lambda o: o.name == "customers"), operation())
        assert narrowed.summary.read == "all" and narrowed.summary.write == "none"

    async def test_says_read_all_and_write_some_for_an_account_that_writes_one_table(self) -> None:
        conn = pg_access_script(objects=[priv("public", "customers", "select", "insert", "update", "delete"), priv("public", "orders", "select")])
        result = await pg_provider(conn).describe_access_async(request(), operation())
        assert (result.summary.read, result.summary.write) == ("all", "some")

    async def test_says_everything_for_a_superuser_also_when_no_object_is_listed(self) -> None:
        conn = pg_access_script(identity={**PG_IDENTITY, "name": "postgres", "superuser": True, "can_create_in_database": True, "can_create_in_schema": True})
        result = await pg_provider(conn).describe_access_async(request(), operation())
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert result.account.superuser is True

    async def test_decides_ddl_from_create_on_the_database_or_a_schema_and_admin_from_createrole_replication_or_bypassrls(self) -> None:
        one = await pg_provider(pg_access_script(identity={**PG_IDENTITY, "can_create_in_schema": True, "create_role": True})).describe_access_async(request(), operation())
        assert (one.summary.ddl, one.summary.admin) == ("yes", "yes")
        two = await pg_provider(pg_access_script(identity={**PG_IDENTITY, "can_create_in_database": True, "bypass_rls": True})).describe_access_async(request(), operation())
        assert (two.summary.ddl, two.summary.admin) == ("yes", "yes")
        three = await pg_provider(pg_access_script(identity={**PG_IDENTITY, "create_db": True})).describe_access_async(request(), operation())
        assert to_wire(three.summary) == {"read": "unknown", "write": "unknown", "ddl": "no", "admin": "no"}

    async def test_degrades_a_failing_catalog_call_to_unknown_and_a_note_instead_of_failing(self) -> None:
        conn = pg_access_script(objects=RuntimeError("permission denied for table pg_auth_members"))
        result = await pg_provider(conn).describe_access_async(request(), operation())
        assert result.account.name == "it_rel_ro"
        assert (result.summary.read, result.summary.write, result.summary.ddl, result.summary.admin) == ("unknown", "unknown", "no", "no")
        assert result.objects == []
        assert result.notes == ["Could not read the object privileges: permission denied for table pg_auth_members"]
        blind = await pg_provider(pg_access_script(identity=RuntimeError("boom"))).describe_access_async(request(), operation())
        assert blind.account.name == "(unknown)"
        assert to_wire(blind.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert blind.notes[0] == "Could not read the account: boom"

    def test_the_access_of_an_object_the_source_does_not_allow_is_left_out(self) -> None:
        result = pg_access_of(PG_IDENTITY, [], [priv("public", "a", "select"), priv("public", "b", "select")], [], [], lambda o: o.name == "a")
        assert [o.object for o in result.objects] == ["a"]


# ── MySQL ────────────────────────────────────────────────────────────

MY_COLUMNS = [
    {"table_name": "customers", "table_type": "BASE TABLE", "column_name": "id", "column_type": "int", "is_nullable": "NO"},
    {"table_name": "customers", "table_type": "BASE TABLE", "column_name": "email", "column_type": "varchar(80)", "is_nullable": "YES"},
    {"table_name": "orders", "table_type": "BASE TABLE", "column_name": "id", "column_type": "int", "is_nullable": "NO"},
    {"table_name": "orders", "table_type": "BASE TABLE", "column_name": "customer_id", "column_type": "int", "is_nullable": "YES"},
    {"table_name": "orders", "table_type": "BASE TABLE", "column_name": "parent_id", "column_type": "int", "is_nullable": "YES"},
    {"table_name": "order items", "table_type": "BASE TABLE", "column_name": "order_id", "column_type": "int", "is_nullable": "NO"},
    {"table_name": "order items", "table_type": "BASE TABLE", "column_name": "line", "column_type": "int", "is_nullable": "NO"},
    {"table_name": "big", "table_type": "VIEW", "column_name": "id", "column_type": "int", "is_nullable": "YES"},
]
MY_KEYS = [
    {"table_name": "customers", "index_name": "PRIMARY", "non_unique": 0, "column_name": "id"},
    {"table_name": "customers", "index_name": "email_uq", "non_unique": 0, "column_name": "email"},
    {"table_name": "orders", "index_name": "PRIMARY", "non_unique": 0, "column_name": "id"},
    {"table_name": "orders", "index_name": "pair_uq", "non_unique": 0, "column_name": "customer_id"},
    {"table_name": "orders", "index_name": "pair_uq", "non_unique": 0, "column_name": "parent_id"},
    {"table_name": "order items", "index_name": "PRIMARY", "non_unique": 0, "column_name": "order_id"},
    {"table_name": "order items", "index_name": "PRIMARY", "non_unique": 0, "column_name": "line"},
]
MY_FOREIGN_KEYS = [
    {"table_name": "order items", "name": "items_order_fk", "column_name": "order_id", "ref_schema": "shop", "ref_table": "orders", "ref_column": "id", "same_database": 1, "on_delete": "CASCADE", "on_update": "NO ACTION"},
    {"table_name": "orders", "name": "orders_customer_fk", "column_name": "customer_id", "ref_schema": "shop", "ref_table": "customers", "ref_column": "id", "same_database": 1, "on_delete": "SET NULL", "on_update": "RESTRICT"},
    {"table_name": "orders", "name": "orders_parent_fk", "column_name": "parent_id", "ref_schema": "shop", "ref_table": "orders", "ref_column": "id", "same_database": 1, "on_delete": "SET DEFAULT", "on_update": "NO ACTION"},
    {"table_name": "orders", "name": "orders_audit_fk", "column_name": "customer_id", "ref_schema": "audit", "ref_table": "log", "ref_column": "id", "same_database": 0, "on_delete": "RESTRICT", "on_update": "RESTRICT"},
]


class TestMysqlRelations:
    def test_marks_keys_keeps_composite_keys_a_self_reference_and_the_rules_and_names_a_foreign_database_as_database_dot_table(self) -> None:
        result = mysql_relations_of(MY_COLUMNS, MY_KEYS, MY_FOREIGN_KEYS)
        assert [(o.name, o.namespace, o.type) for o in result.objects] == [
            ("customers", None, "table"), ("orders", None, "table"), ("order items", None, "table"), ("big", None, "view"),
        ]

        def key_of(obj: str, field: str) -> str | None:
            return next(f for f in next(o for o in result.objects if o.name == obj).fields if f.name == field).key

        assert key_of("customers", "id") == "primary"
        assert key_of("customers", "email") == "unique"
        assert key_of("order items", "line") == "primary"
        # a composite unique index marks nothing; a foreign key column is foreign
        assert key_of("orders", "parent_id") == "foreign"
        assert key_of("orders", "customer_id") == "foreign"
        assert to_wire(result.relations) == [
            {"name": "items_order_fk", "from": {"object": "order items", "fields": ["order_id"]}, "to": {"object": "orders", "fields": ["id"]}, "onDelete": "cascade", "onUpdate": "no action"},
            {"name": "orders_customer_fk", "from": {"object": "orders", "fields": ["customer_id"]}, "to": {"object": "customers", "fields": ["id"]}, "onDelete": "set null", "onUpdate": "restrict"},
            {"name": "orders_parent_fk", "from": {"object": "orders", "fields": ["parent_id"]}, "to": {"object": "orders", "fields": ["id"]}, "onDelete": "set default", "onUpdate": "no action"},
            {"name": "orders_audit_fk", "from": {"object": "orders", "fields": ["customer_id"]}, "to": {"object": "audit.log", "fields": ["id"]}, "onDelete": "restrict", "onUpdate": "restrict"},
        ]

    def test_keeps_a_composite_foreign_key_in_key_order(self) -> None:
        result = mysql_relations_of(
            [{"table_name": "a", "table_type": "BASE TABLE", "column_name": "x", "column_type": "int", "is_nullable": "NO"}],
            [],
            [
                {"table_name": "a", "name": "fk", "column_name": "y", "ref_schema": "shop", "ref_table": "b", "ref_column": "q", "same_database": 1, "on_delete": "CASCADE", "on_update": "CASCADE"},
                {"table_name": "a", "name": "fk", "column_name": "x", "ref_schema": "shop", "ref_table": "b", "ref_column": "p", "same_database": 1, "on_delete": "CASCADE", "on_update": "CASCADE"},
            ],
        )
        assert len(result.relations) == 1
        assert result.relations[0].from_.fields == ["y", "x"]
        assert result.relations[0].to.fields == ["q", "p"]


def my_access(grants: list[str] | None, names: list[str], account: str = "it_rel_ro@%", version: str = "8.4.2", roles: list[str] | None = None) -> Any:
    return mysql_access_of({"account": account, "db": "shop", "version": version}, grants, roles or [], listed(*names), [])


class TestMysqlAccess:
    def test_splits_the_account_into_name_and_host_and_reads_a_table_level_grant_as_read_some_write_none(self) -> None:
        grants = ["GRANT USAGE ON *.* TO `it_rel_ro`@`%`", "GRANT SELECT ON `shop`.`customers` TO `it_rel_ro`@`%`"]
        result = my_access(grants, ["customers", "orders"], account="it_rel_ro@10.0.%")
        assert to_wire(result.account) == {"name": "it_rel_ro", "host": "10.0.%", "database": "shop", "superuser": False}
        assert to_wire(result.server) == {"product": "MySQL", "version": "8.4.2"}
        assert result.grants == grants
        assert [(o.object, o.privileges) for o in result.objects] == [("customers", ["select"]), ("orders", [])]
        assert to_wire(result.summary) == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}

    def test_expands_a_database_level_grant_to_every_object_and_a_global_one_to_all(self) -> None:
        db = my_access(["GRANT SELECT, INSERT, UPDATE, DELETE ON `shop`.* TO `app`@`%`", "GRANT SELECT ON `other`.* TO `app`@`%`"], ["customers", "orders"])
        assert db.objects[0].privileges == ["select", "insert", "update", "delete"]
        assert to_wire(db.summary) == {"read": "all", "write": "all", "ddl": "no", "admin": "no"}
        global_grant = my_access(["GRANT SELECT ON *.* TO `app`@`%`"], ["customers", "orders"])
        assert (global_grant.summary.read, global_grant.summary.write) == ("all", "none")
        # no object listed: the summary is about the grants
        assert (my_access(["GRANT SELECT ON *.* TO `app`@`%`"], []).summary.read) == "all"
        # a grant on tables only is some, as MySQL shows no other table
        tables_only = my_access(["GRANT SELECT, INSERT ON `shop`.`orders` TO `app`@`%`"], ["orders"])
        assert (tables_only.summary.read, tables_only.summary.write) == ("some", "some")

    def test_mixes_global_database_and_table_grants_the_effective_privileges_are_their_union(self) -> None:
        result = my_access(
            [
                "GRANT SELECT ON *.* TO `app`@`%`",
                "GRANT INSERT ON `shop`.* TO `app`@`%`",
                "GRANT UPDATE, DELETE ON `shop`.`orders` TO `app`@`%`",
                "GRANT DELETE ON `elsewhere`.`orders` TO `app`@`%`",
            ],
            ["customers", "orders"],
        )
        assert [(o.object, o.privileges) for o in result.objects] == [
            ("customers", ["select", "insert"]), ("orders", ["select", "insert", "update", "delete"]),
        ]
        assert (result.summary.read, result.summary.write) == ("all", "some")

    def test_treats_all_privileges_with_grant_option_on_everything_as_a_superuser_and_shows_grant_option_as_a_verb(self) -> None:
        root = my_access(["GRANT ALL PRIVILEGES ON *.* TO `root`@`%` WITH GRANT OPTION"], ["customers"], account="root@%")
        assert root.account.superuser is True
        assert to_wire(root.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert "grant option" in root.objects[0].privileges and "select" in root.objects[0].privileges
        some = my_access(["GRANT SELECT ON `shop`.* TO `a`@`%` WITH GRANT OPTION"], ["customers"])
        assert some.objects[0].privileges == ["select", "grant option"]
        assert some.account.superuser is False and some.summary.admin == "no"

    def test_reads_the_spelled_out_privileges_of_mysql_8_next_to_dynamic_ones_as_a_superuser(self) -> None:
        result = my_access(
            [
                "GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, DROP, RELOAD, SHUTDOWN, PROCESS, FILE, REFERENCES, INDEX, ALTER, SHOW DATABASES, SUPER, CREATE VIEW, CREATE USER, TRIGGER, CREATE ROLE, DROP ROLE ON *.* TO `root`@`%` WITH GRANT OPTION",
                "GRANT ALLOW_NONEXISTENT_DEFINER,APPLICATION_PASSWORD_ADMIN,AUDIT_ADMIN,ROLE_ADMIN,SYSTEM_USER ON *.* TO `root`@`%` WITH GRANT OPTION",
            ],
            ["customers"],
            account="root@%",
        )
        assert result.account.superuser is True and result.account.host == "%"
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}

    def test_matches_wildcard_database_names_with_an_escaped_underscore_literal(self) -> None:
        assert my_access(["GRANT SELECT ON `sh%`.* TO `a`@`%`"], ["customers"]).objects[0].privileges == ["select"]
        assert my_access(["GRANT SELECT ON `shop\\_x`.* TO `a`@`%`", "GRANT SELECT ON `sh_p`.* TO `a`@`%`"], ["customers"]).objects[0].privileges == ["select"]
        assert my_access(["GRANT SELECT ON `shop\\_x`.* TO `a`@`%`"], ["customers"]).objects[0].privileges == []

    def test_ignores_column_level_grants_and_says_ddl_for_create_alter_or_drop_and_admin_for_administrator_privileges(self) -> None:
        result = my_access(
            ["GRANT SELECT (id, email), UPDATE (email) ON `shop`.`customers` TO `a`@`%`", "GRANT CREATE, DROP ON `shop`.* TO `a`@`%`", "GRANT PROCESS, SYSTEM_VARIABLES_ADMIN ON *.* TO `a`@`%`"],
            ["customers"],
        )
        assert result.objects[0].privileges == ["create", "drop"]
        assert (result.summary.read, result.summary.write, result.summary.ddl, result.summary.admin) == ("none", "none", "yes", "yes")

    def test_a_failed_grant_read_is_unknown_and_a_mariadb_version_names_mariadb(self) -> None:
        result = mysql_access_of({"account": "a@%", "db": "shop", "version": "11.4.2-MariaDB"}, None, [], listed("customers"), ["Could not read the grants: SELECT command denied"], "MariaDB")
        assert to_wire(result.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert result.grants is None and result.roles is None
        assert result.server.product == "MariaDB"

    def test_reads_a_grant_line_into_privileges_and_scope(self) -> None:
        parsed = parse_grant("GRANT SELECT, INSERT (a, b) ON `shop`.`orders` TO `u`@`%` WITH GRANT OPTION")
        assert parsed is not None
        assert (parsed.privileges, parsed.column_level, parsed.scope_kind, parsed.database, parsed.table, parsed.grant_option) == (["select", "insert"], True, "table", "shop", "orders", True)
        assert parse_grant("GRANT USAGE ON *.* TO `u`@`%`").scope_kind == "global"  # type: ignore[union-attr]
        assert parse_grant("GRANT `r`@`%` TO `u`@`%`") is None
        routine = parse_grant("GRANT EXECUTE ON PROCEDURE `shop`.`p` TO `u`@`%`")
        assert routine is not None and routine.scope_kind == "other"

    def test_reads_the_roles_a_grant_line_gives_quoting_each_part_of_a_name(self) -> None:
        assert roles_of_grant("GRANT `reporting`@`%`, `ro``x`@`h` TO `app`@`%`") == [
            {"label": "reporting", "quoted": "`reporting`@`%`"},
            {"label": "ro`x@h", "quoted": "`ro``x`@`h`"},
        ]
        assert roles_of_grant("GRANT SELECT ON `shop`.* TO `a`@`%`") == []
        assert roles_of_grant("GRANT PROXY ON ``@`` TO `a`@`%`") == []

    async def test_reads_the_grants_again_using_the_roles_of_the_account(self) -> None:
        asked: list[str] = []
        answers = {
            "SHOW GRANTS": ["GRANT `reporting`@`%`, `ro``x`@`h` TO `app`@`%`", "GRANT USAGE ON *.* TO `app`@`%`"],
        }
        using = ["GRANT USAGE ON *.* TO `app`@`%`", "GRANT SELECT ON `shop`.* TO `reporting`@`%`", "GRANT `reporting`@`%`, `ro``x`@`h` TO `app`@`%`"]

        class Cursor:
            def __init__(self) -> None:
                self.rows: list[Any] = []

            async def __aenter__(self) -> "Cursor":
                return self

            async def __aexit__(self, *_a: Any) -> None:
                return None

            async def execute(self, text: str, values: Any = None) -> None:
                asked.append(text)
                if text.startswith("SELECT CURRENT_USER()"):
                    self.rows = [{"account": "app@%", "db": "shop", "version": "8.4.2"}]
                elif text.startswith("SHOW GRANTS FOR CURRENT_USER() USING"):
                    self.rows = [(line,) for line in using]
                else:
                    self.rows = [(line,) for line in answers[text]]

            async def fetchall(self) -> list[Any]:
                return self.rows

        class Conn:
            def cursor(self, *_kind: Any) -> Cursor:
                return Cursor()

        provider = mysql.MysqlDataExplorerProvider("mysql://x@localhost/shop")

        async def with_session(signal: Any, options: Any, work: Any) -> Any:
            return await work(mysql.Session(conn=Conn()))  # type: ignore[arg-type]

        provider._with_session = with_session
        result = await provider.describe_access_async(request("customers"), operation())
        assert result.roles == ["reporting", "ro`x@h"]
        assert asked[-1] == "SHOW GRANTS FOR CURRENT_USER() USING `reporting`@`%`, `ro``x`@`h`"
        assert result.objects[0].privileges == ["select"]
        assert result.grants == using


# ── SQL Server ───────────────────────────────────────────────────────

MS_COLUMNS = [
    {"schema_name": "dbo", "table_name": "Customers", "kind": "U ", "column_name": "Id", "type_name": "int", "max_length": 4, "precision": 10, "scale": 0, "is_nullable": 0},
    {"schema_name": "dbo", "table_name": "Customers", "kind": "U ", "column_name": "Email", "type_name": "nvarchar", "max_length": 160, "precision": 0, "scale": 0, "is_nullable": 1},
    {"schema_name": "sales", "table_name": "Orders", "kind": "U ", "column_name": "Id", "type_name": "bigint", "max_length": 8, "precision": 19, "scale": 0, "is_nullable": 0},
    {"schema_name": "sales", "table_name": "Orders", "kind": "U ", "column_name": "CustomerId", "type_name": "int", "max_length": 4, "precision": 10, "scale": 0, "is_nullable": 1},
    {"schema_name": "sales", "table_name": "Orders", "kind": "U ", "column_name": "ParentId", "type_name": "bigint", "max_length": 8, "precision": 19, "scale": 0, "is_nullable": 1},
    {"schema_name": "sales", "table_name": "Lines", "kind": "U ", "column_name": "OrderId", "type_name": "bigint", "max_length": 8, "precision": 19, "scale": 0, "is_nullable": 0},
    {"schema_name": "sales", "table_name": "Lines", "kind": "U ", "column_name": "Line", "type_name": "int", "max_length": 4, "precision": 10, "scale": 0, "is_nullable": 0},
    {"schema_name": "sales", "table_name": "V_Big", "kind": "V ", "column_name": "Id", "type_name": "bigint", "max_length": 8, "precision": 19, "scale": 0, "is_nullable": 1},
]
MS_KEYS = [
    {"schema_name": "dbo", "table_name": "Customers", "index_name": "PK_Customers", "is_primary_key": 1, "column_name": "Id"},
    {"schema_name": "dbo", "table_name": "Customers", "index_name": "UQ_Email", "is_primary_key": 0, "column_name": "Email"},
    {"schema_name": "sales", "table_name": "Orders", "index_name": "PK_Orders", "is_primary_key": 1, "column_name": "Id"},
    {"schema_name": "sales", "table_name": "Orders", "index_name": "UQ_Pair", "is_primary_key": 0, "column_name": "CustomerId"},
    {"schema_name": "sales", "table_name": "Orders", "index_name": "UQ_Pair", "is_primary_key": 0, "column_name": "ParentId"},
    {"schema_name": "sales", "table_name": "Lines", "index_name": "PK_Lines", "is_primary_key": 1, "column_name": "OrderId"},
    {"schema_name": "sales", "table_name": "Lines", "index_name": "PK_Lines", "is_primary_key": 1, "column_name": "Line"},
]
MS_FOREIGN_KEYS = [
    {"schema_name": "sales", "table_name": "Lines", "name": "FK_Lines_Orders", "column_name": "OrderId", "ref_schema": "sales", "ref_table": "Orders", "ref_column": "Id", "on_delete": "CASCADE", "on_update": "NO_ACTION"},
    {"schema_name": "sales", "table_name": "Orders", "name": "FK_Orders_Customers", "column_name": "CustomerId", "ref_schema": "dbo", "ref_table": "Customers", "ref_column": "Id", "on_delete": "SET_NULL", "on_update": "NO_ACTION"},
    {"schema_name": "sales", "table_name": "Orders", "name": "FK_Orders_Parent", "column_name": "ParentId", "ref_schema": "sales", "ref_table": "Orders", "ref_column": "Id", "on_delete": "SET_DEFAULT", "on_update": "CASCADE"},
]


class FakeCursor:
    def __init__(self, conn: "FakeSqlServerConn") -> None:
        self.conn = conn
        self.description: Any = None
        self.rows: list[Any] = []

    def execute(self, text: str, args: Any = None) -> None:
        self.conn.log.append((text, args))
        for needle, columns, rows in self.conn.script:
            if needle in text:
                if isinstance(rows, Exception):
                    raise rows
                self.description = [(c,) for c in columns]
                self.rows = [tuple(r.get(c) for c in columns) for r in rows]
                return
        self.description = None
        self.rows = []

    def fetchall(self) -> list[Any]:
        return self.rows


class FakeSqlServerConn:
    def __init__(self, script: list[tuple[str, list[str], Any]]) -> None:
        self.script = script
        self.log: list[tuple[str, Any]] = []

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)


def ms_provider(conn: FakeSqlServerConn) -> Any:
    provider = mssql.MssqlDataExplorerProvider("Server=localhost;Database=x")

    async def run(signal: Any, options: Any, work: Any) -> Any:
        import threading

        class H:
            cancelled = threading.Event()

        return work(conn, H())

    provider._run = run
    return provider


COL_NAMES = ["schema_name", "table_name", "kind", "column_name", "type_name", "max_length", "precision", "scale", "is_nullable"]


class TestMssqlRelations:
    async def test_reads_three_catalog_queries_inside_a_rolled_back_transaction_with_the_schema_bound_twice(self) -> None:
        conn = FakeSqlServerConn([
            ("LEFT JOIN sys.columns c", COL_NAMES, MS_COLUMNS),
            ("FROM sys.indexes i", ["schema_name", "table_name", "index_name", "is_primary_key", "column_name"], MS_KEYS),
            ("FROM sys.foreign_keys fk", ["schema_name", "table_name", "name", "column_name", "ref_schema", "ref_table", "ref_column", "on_delete", "on_update"], MS_FOREIGN_KEYS),
        ])
        await ms_provider(conn).list_relations_async(DataExplorerRelationsRequest(), operation())
        catalog = [entry for entry in conn.log if entry[1] is not None]
        assert len(catalog) == 3
        for text, args in catalog:
            assert args == (None, None)
            assert "%s IS NULL OR s.name = %s" in text
            assert "Orders" not in text and "Customers" not in text
        assert conn.log[0][0] == "BEGIN TRANSACTION"
        assert "ROLLBACK" in conn.log[-1][0]
        conn.log.clear()
        await ms_provider(conn).list_relations_async(DataExplorerRelationsRequest(namespace="sales"), operation())
        assert [args for _text, args in conn.log if args is not None] == [("sales", "sales")] * 3

    def test_names_default_schema_objects_bare_marks_the_keys_keeps_composite_keys_and_a_self_reference_and_reads_the_rules(self) -> None:
        result = mssql_relations_of(MS_COLUMNS, MS_KEYS, MS_FOREIGN_KEYS)
        assert [(o.name, o.namespace, o.type) for o in result.objects] == [
            ("Customers", "dbo", "table"), ("sales.Orders", "sales", "table"), ("sales.Lines", "sales", "table"), ("sales.V_Big", "sales", "view"),
        ]

        def key_of(obj: str, field: str) -> str | None:
            return next(f for f in next(o for o in result.objects if o.name == obj).fields if f.name == field).key

        assert key_of("Customers", "Id") == "primary"
        assert key_of("Customers", "Email") == "unique"
        assert key_of("sales.Lines", "Line") == "primary"
        assert key_of("sales.Orders", "ParentId") == "foreign"
        assert to_wire(result.objects[0].fields[1]) == {"name": "Email", "type": "nvarchar(80)", "nullable": True, "key": "unique"}
        assert to_wire(result.relations) == [
            {"name": "FK_Lines_Orders", "from": {"object": "sales.Lines", "fields": ["OrderId"]}, "to": {"object": "sales.Orders", "fields": ["Id"]}, "onDelete": "cascade", "onUpdate": "no action"},
            {"name": "FK_Orders_Customers", "from": {"object": "sales.Orders", "fields": ["CustomerId"]}, "to": {"object": "Customers", "fields": ["Id"]}, "onDelete": "set null", "onUpdate": "no action"},
            {"name": "FK_Orders_Parent", "from": {"object": "sales.Orders", "fields": ["ParentId"]}, "to": {"object": "sales.Orders", "fields": ["Id"]}, "onDelete": "set default", "onUpdate": "cascade"},
        ]


MS_IDENTITY = {"login_name": "it_rel_ro", "user_name": "it_rel_ro", "db": "shop", "is_sysadmin": 0, "is_db_owner": 0, "version": "16.0.4135.4"}
MS_OBJECT_COLUMNS = ["schema_name", "table_name", "can_select", "can_insert", "can_update", "can_delete", "can_references", "can_alter", "can_control"]


def perms(schema: str, table: str, *verbs: str) -> dict[str, Any]:
    row: dict[str, Any] = {"schema_name": schema, "table_name": table}
    for verb in ("select", "insert", "update", "delete", "references", "alter", "control"):
        row[f"can_{verb}"] = 1 if verb in verbs else 0
    return row


def ms_access_script(identity: Any = None, permissions: Any = None, roles: Any = None, objects: Any = None, grants: Any = None) -> FakeSqlServerConn:
    return FakeSqlServerConn([
        ("SUSER_SNAME()", list(MS_IDENTITY), [identity or MS_IDENTITY] if not isinstance(identity, Exception) else identity),
        ("fn_my_permissions", ["permission_name"], [{"permission_name": p} for p in permissions] if not isinstance(permissions, Exception) else permissions) if permissions is not None else ("fn_my_permissions", ["permission_name"], []),
        ("sys.database_role_members", ["role_name"], [{"role_name": r} for r in roles or []]),
        ("HAS_PERMS_BY_NAME", MS_OBJECT_COLUMNS, objects if objects is not None else []),
        ("sys.database_permissions", ["state", "permission", "class_desc", "schema_name", "object_name", "grantee"], grants or []),
    ])


def ms_names(*names: tuple[str, str]) -> DataExplorerAccessRequest:
    objects = [DataExplorerObject(name=n if ns == "dbo" else f"{ns}.{n}", namespace=ns, label=n, type="table") for n, ns in names]

    async def listing() -> list[DataExplorerObject]:
        return objects

    return DataExplorerAccessRequest(objects=listing, allowed=lambda o: not names or any(l.name == o.name for l in objects))


class TestMssqlAccess:
    async def test_reads_the_login_the_database_permissions_the_roles_and_the_permissions_per_table_with_no_name_spliced(self) -> None:
        conn = ms_access_script(
            permissions=["CONNECT", "SELECT"],
            roles=["db_datareader"],
            objects=[perms("dbo", "Customers", "select", "references"), perms("sales", "Orders", "select"), perms("sales", "Hidden", "select")],
            grants=[
                {"state": "GRANT", "permission": "SELECT", "class_desc": "DATABASE", "schema_name": None, "object_name": None, "grantee": "db_datareader"},
                {"state": "DENY", "permission": "DELETE", "class_desc": "OBJECT_OR_COLUMN", "schema_name": "sales", "object_name": "Orders", "grantee": "it_rel_ro"},
            ],
        )
        result = await ms_provider(conn).describe_access_async(ms_names(("Customers", "dbo"), ("Orders", "sales")), operation())
        asked = [text for text, args in conn.log if "SELECT" in text and "BEGIN" not in text]
        assert len(asked) == 5
        assert "IS_SRVROLEMEMBER('sysadmin')" in asked[0]
        assert "fn_my_permissions(NULL, 'DATABASE')" in asked[1]
        assert "HAS_PERMS_BY_NAME" in asked[3]
        for text in asked:
            assert "Customers" not in text and "Orders" not in text
        wire = to_wire(result)
        assert wire["account"] == {"name": "it_rel_ro", "database": "shop", "superuser": False}
        assert wire["server"] == {"product": "SQL Server", "version": "16.0.4135.4"}
        assert wire["roles"] == ["db_datareader"]
        # only the listed objects are reported, named as /objects names them
        assert wire["objects"] == [
            {"object": "Customers", "namespace": "dbo", "privileges": ["select", "references"]},
            {"object": "sales.Orders", "namespace": "sales", "privileges": ["select"]},
        ]
        assert wire["summary"] == {"read": "all", "write": "none", "ddl": "no", "admin": "no"}
        assert wire["grants"] == ["GRANT SELECT TO [db_datareader]", "DENY DELETE ON [sales].[Orders] TO [it_rel_ro]"]

    async def test_says_write_some_and_read_some_for_mixed_permissions(self) -> None:
        conn = ms_access_script(objects=[perms("dbo", "Customers", "select", "insert"), perms("dbo", "Orders")])
        result = await ms_provider(conn).describe_access_async(ms_names(("Customers", "dbo"), ("Orders", "dbo")), operation())
        assert (result.summary.read, result.summary.write) == ("some", "some")

    async def test_treats_a_sysadmin_or_db_owner_as_everything_also_with_no_listed_object(self) -> None:
        conn = ms_access_script(identity={**MS_IDENTITY, "login_name": "sa", "user_name": "dbo", "is_sysadmin": 1, "is_db_owner": 1})
        result = await ms_provider(conn).describe_access_async(ms_names(), operation())
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert result.account.name == "sa" and result.account.superuser is True
        assert result.roles == ["sysadmin"]

    async def test_decides_ddl_and_admin_from_the_database_permissions_and_from_alter_or_control_on_a_table(self) -> None:
        first = await ms_provider(ms_access_script(permissions=["CREATE TABLE", "CONNECT"])).describe_access_async(ms_names(), operation())
        assert (first.summary.ddl, first.summary.admin) == ("yes", "no")
        second = await ms_provider(ms_access_script(permissions=["CONTROL"])).describe_access_async(ms_names(), operation())
        assert (second.summary.ddl, second.summary.admin) == ("yes", "yes")
        third = await ms_provider(ms_access_script(permissions=["CONNECT"], objects=[perms("dbo", "Customers", "select", "alter")])).describe_access_async(ms_names(("Customers", "dbo")), operation())
        assert (third.summary.ddl, third.summary.admin) == ("yes", "no")
        fourth = await ms_provider(ms_access_script(permissions=["CONNECT"])).describe_access_async(ms_names(), operation())
        assert (fourth.summary.ddl, fourth.summary.admin) == ("no", "no")

    async def test_degrades_a_failing_catalog_call_to_unknown_and_a_note_instead_of_failing(self) -> None:
        conn = ms_access_script(objects=None)
        conn.script[3] = ("HAS_PERMS_BY_NAME", MS_OBJECT_COLUMNS, RuntimeError("The SELECT permission was denied on the object"))
        result = await ms_provider(conn).describe_access_async(ms_names(("Customers", "dbo")), operation())
        assert (result.summary.read, result.summary.write) == ("unknown", "unknown")
        assert result.objects == []
        assert result.notes == ["Could not read the object permissions: The SELECT permission was denied on the object"]
        conn2 = ms_access_script()
        conn2.script[1] = ("fn_my_permissions", ["permission_name"], RuntimeError("denied"))
        no_permissions = await ms_provider(conn2).describe_access_async(ms_names(), operation())
        assert (no_permissions.summary.ddl, no_permissions.summary.admin) == ("unknown", "unknown")

    def test_the_access_of_an_object_the_source_does_not_allow_is_left_out(self) -> None:
        result = mssql_access_of(MS_IDENTITY, [], [], [perms("dbo", "A", "select"), perms("dbo", "B", "select")], [], [], lambda o: o.name == "A")
        assert [o.object for o in result.objects] == ["A"]


# ── MongoDB ──────────────────────────────────────────────────────────


def collections(*names: str) -> list[DataExplorerObject]:
    return [DataExplorerObject(name=n, label=n, type="collection") for n in names]


def mongo_status(privileges: list[dict[str, Any]], roles: list[dict[str, Any]] | None = None, users: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "authInfo": {
            "authenticatedUsers": users if users is not None else [{"user": "it_rel_ro", "db": "app"}],
            "authenticatedUserRoles": roles if roles is not None else [{"role": "read", "db": "app"}],
            "authenticatedUserPrivileges": privileges,
        },
        "ok": 1,
    }


def mongo_access(status: Any, *names: str, version: str | None = "7.0.14") -> Any:
    return mongo_access_of(status, version, "app", collections(*names), [])


class FakeMongoDb:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.commands: list[dict[str, Any]] = []

    async def command(self, document: dict[str, Any]) -> Any:
        self.commands.append(document)
        name = next(iter(document))
        answer = self.answers.get(name)
        if isinstance(answer, Exception):
            raise answer
        return answer


class TestMongoAccess:
    async def test_asks_connection_status_with_show_privileges_and_build_info(self) -> None:
        db = FakeMongoDb({"connectionStatus": mongo_status([]), "buildInfo": {"version": "7.0.14"}})
        provider = mongo.MongoDataExplorerProvider("mongodb://x", "app")

        async def scoped(signal: Any, options: Any, work: Any) -> Any:
            return await work(mongo.Scope(client=None, db=db, max_time_ms=1000, comment="c"))  # type: ignore[arg-type]

        provider._scoped = scoped
        result = await provider.describe_access_async(request("orders"), operation())
        assert db.commands == [{"connectionStatus": 1, "showPrivileges": True}, {"buildInfo": 1}]
        assert result.server.version == "7.0.14"

    def test_without_authentication_names_the_account_and_allows_everything(self) -> None:
        result = mongo_access({"authInfo": {"authenticatedUsers": []}, "ok": 1}, "orders", "users")
        assert to_wire(result.account) == {"name": "(no authentication)", "database": "app", "superuser": True}
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert to_wire(result.server) == {"product": "MongoDB", "version": "7.0.14"}
        assert [o.object for o in result.objects] == ["orders", "users"]
        assert "not authenticated" in result.notes[0]
        assert result.grants is None

    def test_reads_a_read_only_account_find_on_the_whole_database_no_writes(self) -> None:
        result = mongo_access(mongo_status([{"resource": {"db": "app", "collection": ""}, "actions": ["find", "listCollections", "listIndexes"]}]), "orders", "users")
        assert to_wire(result.account) == {"name": "it_rel_ro", "database": "app", "superuser": False}
        assert result.roles == ["read@app"]
        assert to_wire(result.summary) == {"read": "all", "write": "none", "ddl": "no", "admin": "no"}
        assert result.objects[0].privileges == ["find", "listCollections", "listIndexes"]
        assert result.grants is not None and result.grants[0] == '{"user":"it_rel_ro","db":"app"}'
        assert len(result.grants) == 2

    def test_reads_mixed_per_collection_privileges(self) -> None:
        result = mongo_access(
            mongo_status([
                {"resource": {"db": "app", "collection": "orders"}, "actions": ["find", "insert", "update", "remove"]},
                {"resource": {"db": "app", "collection": "users"}, "actions": ["find"]},
                {"resource": {"db": "other", "collection": "orders"}, "actions": ["remove"]},
            ]),
            "orders", "users", "audit",
        )
        assert [(o.object, o.privileges) for o in result.objects] == [
            ("orders", ["find", "insert", "update", "remove"]), ("users", ["find"]), ("audit", []),
        ]
        assert (result.summary.read, result.summary.write, result.summary.ddl) == ("some", "some", "no")

    def test_says_write_all_when_every_collection_has_insert_update_and_remove_ddl_with_create_index_admin_with_cluster_rights(self) -> None:
        result = mongo_access(
            mongo_status(
                [
                    {"resource": {"db": "", "collection": ""}, "actions": ["find", "insert", "update", "remove", "createIndex"]},
                    {"resource": {"cluster": True}, "actions": ["createUser", "shutdown"]},
                ],
                [{"role": "readWriteAnyDatabase", "db": "admin"}],
            ),
            "orders",
        )
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        assert result.account.superuser is False

    def test_treats_the_root_role_as_a_superuser(self) -> None:
        result = mongo_access(
            mongo_status([{"resource": {"anyResource": True}, "actions": ["anyAction"]}], [{"role": "root", "db": "admin"}], [{"user": "admin", "db": "admin"}])
        )
        assert result.account.name == "admin" and result.account.superuser is True
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}

    async def test_degrades_a_failing_connection_status_to_unknown_and_a_note_and_a_failing_build_info_to_an_empty_version(self) -> None:
        provider = mongo.MongoDataExplorerProvider("mongodb://x", "app")

        def scoped_with(db: FakeMongoDb) -> Any:
            async def scoped(signal: Any, options: Any, work: Any) -> Any:
                return await work(mongo.Scope(client=None, db=db, max_time_ms=1000, comment="c"))  # type: ignore[arg-type]

            return scoped

        provider._scoped = scoped_with(FakeMongoDb({"connectionStatus": RuntimeError("not authorized on app to execute command"), "buildInfo": {"version": "7"}}))
        result = await provider.describe_access_async(request("orders"), operation())
        assert result.account.name == "(unknown)"
        assert to_wire(result.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert result.notes == ["Could not read the connection status: not authorized on app to execute command"]
        provider._scoped = scoped_with(FakeMongoDb({"connectionStatus": mongo_status([]), "buildInfo": RuntimeError("denied")}))
        no_version = await provider.describe_access_async(request("orders"), operation())
        assert no_version.server.version == ""
        assert no_version.notes[0] == "Could not read the server version: denied"


# ── Redis ────────────────────────────────────────────────────────────

REDIS_INFO = "# Server\r\nredis_version:7.2.4\r\nredis_mode:standalone\r\n"


def getuser(flags: list[str] | None = None, keys: Any = "~*", commands: str = "+@all", channels: str = "&*", selectors: list[Any] | None = None) -> list[Any]:
    return ["flags", flags or ["on"], "passwords", ["<hash>"], "commands", commands, "keys", keys, "channels", channels, "selectors", selectors or []]


def redis_access(name: str, user: Any, info: str | None = REDIS_INFO, **extra: Any) -> Any:
    return acl_access_of(name, acl_user_of(user) if user is not None else None, info, [], **extra)


class FakeRedisSession:
    def __init__(self, name: str, user: Any, info: Any = REDIS_INFO) -> None:
        self.name, self.user, self.info = name, user, info
        self.log: list[tuple[str, ...]] = []

    async def call(self, *args: str) -> Any:
        self.log.append(tuple(args))
        command = " ".join(args[:2]).upper()
        if command == "ACL WHOAMI":
            if isinstance(self.user, Exception) and "unknown" in str(self.user):
                raise self.user
            return self.name
        if command == "ACL GETUSER":
            if isinstance(self.user, Exception):
                raise self.user
            return self.user
        if args[0].upper() == "INFO":
            if isinstance(self.info, Exception):
                raise self.info
            return self.info
        return None


async def redis_run(session: FakeRedisSession) -> Any:
    provider = redis_provider.RedisDataExplorerProvider("redis://localhost")

    async def scoped(signal: Any, work: Any) -> Any:
        return await work(session)

    provider._scoped = scoped

    async def no_objects() -> list[DataExplorerObject]:
        raise AssertionError("Redis needs no object list")

    return await provider.describe_access_async(DataExplorerAccessRequest(objects=no_objects, allowed=lambda o: True), operation())


class TestRedisAccess:
    async def test_asks_acl_whoami_acl_getuser_with_the_name_as_an_argument_and_info_server_and_never_lists_keys(self) -> None:
        session = FakeRedisSession("app", getuser())
        await redis_run(session)
        assert session.log == [("ACL", "WHOAMI"), ("ACL", "GETUSER", "app"), ("INFO", "server")]

    def test_says_everything_for_a_user_with_all_commands_on_every_key_a_superuser(self) -> None:
        result = redis_access("default", getuser(flags=["on", "nopass", "allkeys", "allchannels", "allcommands"]))
        assert to_wire(result.account) == {"name": "default", "superuser": True}
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "no", "admin": "yes"}
        assert to_wire(result.server) == {"product": "Redis", "version": "7.2.4"}
        assert result.objects == []
        assert result.grants == ["flags: on nopass allkeys allchannels allcommands", "keys: ~*", "channels: &*", "commands: +@all"]

    def test_says_read_some_and_write_none_for_read_commands_on_a_key_pattern(self) -> None:
        result = redis_access("it_rel_ro", getuser(commands="-@all +@read", keys="~user:*"))
        assert to_wire(result.summary) == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}
        assert result.account.superuser is False

    def test_says_read_all_when_the_read_commands_run_on_every_key_and_write_with_the_write_category(self) -> None:
        both = redis_access("a", getuser(commands="-@all +@read +@write", keys="~*"))
        assert (both.summary.read, both.summary.write, both.summary.admin) == ("all", "all", "no")
        no_write = redis_access("a", getuser(commands="+@all -@write", keys="~*"))
        assert (no_write.summary.read, no_write.summary.write) == ("all", "none")

    def test_evaluates_the_rules_in_order_all_minus_dangerous_is_not_admin_minus_all_plus_dangerous_is(self) -> None:
        without = redis_access("a", getuser(commands="+@all -@dangerous", keys="~*"))
        assert without.summary.admin == "no" and without.account.superuser is False
        dangerous = redis_access("a", getuser(commands="-@all +@dangerous", keys="~*"))
        assert (dangerous.summary.read, dangerous.summary.write, dangerous.summary.admin) == ("none", "none", "yes")
        assert redis_access("a", getuser(commands="-@all +@admin", keys="~*")).summary.admin == "yes"

    def test_counts_single_commands_switched_on_one_by_one_as_some(self) -> None:
        result = redis_access("a", getuser(commands="-@all +get +set", keys="~*"))
        assert (result.summary.read, result.summary.write) == ("some", "some")

    def test_keeps_read_patterns_for_reads_and_write_patterns_for_writes_and_none_without_keys(self) -> None:
        mixed = redis_access("a", getuser(commands="+@all", keys="%R~cache:* %W~out:*"))
        assert (mixed.summary.read, mixed.summary.write) == ("some", "some")
        reads = redis_access("a", getuser(commands="+@read", keys="%R~*"))
        assert (reads.summary.read, reads.summary.write) == ("all", "none")
        none = redis_access("a", getuser(commands="+@all", keys=""))
        assert (none.summary.read, none.summary.write) == ("none", "none")

    def test_reads_an_older_reply_where_keys_come_as_a_list_and_notes_selectors_and_a_disabled_user(self) -> None:
        result = redis_access("a", getuser(flags=["off"], commands="+@all", keys=["user:*", "cache:*"], selectors=[["commands", "+get", "keys", "~x"]]))
        assert result.grants is not None and "keys: ~user:* ~cache:*" in result.grants
        assert any("selectors" in n for n in result.notes)
        assert "The user is disabled (flag off)." in result.notes

    async def test_falls_back_to_unknown_on_a_server_without_acl_with_a_note(self) -> None:
        result = await redis_run(FakeRedisSession("default", RuntimeError("ERR unknown command 'ACL'")))
        assert result.account.name == "(unknown)"
        assert to_wire(result.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert any("no ACL support" in n for n in result.notes)
        assert result.grants is None

    async def test_degrades_a_failing_acl_getuser_or_info_to_unknown_or_an_empty_version_and_a_note(self) -> None:
        no_getuser = await redis_run(FakeRedisSession("app", RuntimeError("NOPERM this user has no permissions to run the acl command")))
        assert no_getuser.account.name == "app"
        assert no_getuser.summary.read == "unknown"
        assert "Could not read the account's rules: NOPERM" in no_getuser.notes[0]
        no_info = await redis_run(FakeRedisSession("app", getuser(), RuntimeError("NOPERM")))
        assert no_info.server.version == ""
        assert no_info.notes == ["Could not read the server version: NOPERM", "Redis has no per-object list: the key patterns the account may use are in the grants."]

    def test_names_valkey_by_its_server_name(self) -> None:
        result = redis_access("default", getuser(), "valkey_version:8.0.1\r\nserver_name:valkey\r\n")
        assert to_wire(result.server) == {"product": "Valkey", "version": "8.0.1"}


# ── Elasticsearch ────────────────────────────────────────────────────

PRIVILEGES = ["read", "write", "create_index", "delete_index", "manage"]
HELLO = {"name": "node", "version": {"number": "8.15.3"}, "tagline": "You Know, for Search"}


class FakeCluster:
    def __init__(self, route: Any) -> None:
        self.route = route
        self.sent: list[tuple[str, str, Any]] = []

    async def request(self, method: str, path: str, body: Any = None, querystring: Any = None) -> Any:
        self.sent.append((method, path, body))
        return self.route(method, path, body)


async def es_access(route: Any, *names: str) -> tuple[Any, FakeCluster]:
    cluster = FakeCluster(route)
    provider = es.ElasticsearchDataExplorerProvider("http://localhost:9200")

    async def with_cluster(options: Any, signal: Any, work: Any) -> Any:
        return await work(cluster)

    provider._with = with_cluster
    return await provider.describe_access_async(request(*names), operation()), cluster


def secured(user: dict[str, Any], index: dict[str, dict[str, bool]], cluster: dict[str, bool] | None = None) -> Any:
    def route(method: str, path: str, body: Any) -> Any:
        if path == "/":
            return HELLO
        if path == "/_security/_authenticate":
            return user
        if path == "/_security/user/_has_privileges":
            return {"has_all_requested": False, "username": user.get("username"), "index": index, "cluster": cluster or {}}
        return None

    return route


def grant(*granted: str) -> dict[str, bool]:
    return {p: p in granted for p in PRIVILEGES}


class TestElasticsearchAccess:
    async def test_reads_authenticate_then_has_privileges_for_the_listed_indices_and_some_cluster_privileges_with_the_names_in_the_body(self) -> None:
        result, cluster = await es_access(secured({"username": "it_rel_ro", "roles": ["readers"], "enabled": True}, {"logs": grant("read"), "we ird": grant("read")}), "logs", "we ird")
        assert [f"{m} {p}" for m, p, _b in cluster.sent] == ["GET /_security/_authenticate", "GET /", "POST /_security/user/_has_privileges"]
        assert cluster.sent[-1][2] == {"cluster": ["all", "manage", "manage_security", "monitor"], "index": [{"names": ["logs", "we ird"], "privileges": PRIVILEGES}]}
        wire = to_wire(result)
        assert wire["account"] == {"name": "it_rel_ro", "superuser": False}
        assert wire["roles"] == ["readers"]
        assert wire["server"] == {"product": "Elasticsearch", "version": "8.15.3"}
        assert wire["objects"] == [{"object": "logs", "privileges": ["read"]}, {"object": "we ird", "privileges": ["read"]}]
        assert wire["summary"] == {"read": "all", "write": "none", "ddl": "no", "admin": "no"}
        assert '"username":"it_rel_ro"' in wire["grants"][0]

    async def test_says_read_some_and_write_some_for_mixed_index_privileges_and_ddl_yes_for_manage_on_an_index(self) -> None:
        result, _ = await es_access(secured({"username": "app", "roles": []}, {"logs": grant("read", "write"), "audit": grant(), "orders": grant("read", "manage")}), "logs", "audit", "orders")
        assert to_wire(result.summary) == {"read": "some", "write": "some", "ddl": "yes", "admin": "no"}

    async def test_says_everything_for_the_superuser_role_or_the_all_cluster_privilege(self) -> None:
        result, cluster = await es_access(secured({"username": "elastic", "roles": ["superuser"]}, {}, {"all": True, "manage": True, "manage_security": True, "monitor": True}))
        assert to_wire(result.account) == {"name": "elastic", "superuser": True}
        assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
        # no index listed: _has_privileges is still asked for the cluster
        assert cluster.sent[-1][2] == {"cluster": ["all", "manage", "manage_security", "monitor"]}

    async def test_with_security_disabled_names_the_account_and_allows_everything_for_a_400_404_or_405(self) -> None:
        for status in (405, 400, 404):
            def route(method: str, path: str, body: Any, status: int = status) -> Any:
                if path == "/":
                    return HELLO
                raise EngineError(f"Elasticsearch answered {status}: Incorrect HTTP method", status)

            result, cluster = await es_access(route, "logs")
            assert to_wire(result.account) == {"name": "(security disabled)", "superuser": True}
            assert to_wire(result.summary) == {"read": "all", "write": "all", "ddl": "yes", "admin": "yes"}
            assert result.objects[0].object == "logs"
            assert result.notes == ["Security is not enabled on this cluster: every request is allowed."]
            assert not any("_has_privileges" in p for _m, p, _b in cluster.sent)

    async def test_degrades_a_failure_to_unknown_and_a_note_instead_of_failing(self) -> None:
        def unauthenticated(method: str, path: str, body: Any) -> Any:
            if path == "/":
                return HELLO
            raise EngineError("Elasticsearch answered 401: missing authentication credentials", 401)

        result, _ = await es_access(unauthenticated, "logs")
        assert result.account.name == "(unknown)"
        assert to_wire(result.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert "Could not read the account: Elasticsearch answered 401" in result.notes[0]

        def denied(method: str, path: str, body: Any) -> Any:
            if path == "/":
                return HELLO
            if path == "/_security/_authenticate":
                return {"username": "app", "roles": ["r"]}
            raise EngineError("Elasticsearch answered 403: action denied", 403)

        partial, _ = await es_access(denied, "logs")
        assert partial.account.name == "app"
        assert to_wire(partial.summary) == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert "Could not read the privileges" in partial.notes[0]


def test_the_wire_form_of_the_summary_is_camel_case_and_drops_what_is_absent() -> None:
    result = pg_access_of(PG_IDENTITY, [], [priv("public", "a", "select")], None, [])
    wire = json.loads(json.dumps(to_wire(result)))
    assert "grants" not in wire
    assert wire["objects"][0] == {"object": "a", "namespace": "public", "privileges": ["select"]}
