"""PostgreSQL catalog queries and the shaping of their rows into data explorer objects, fields, indexes and references.

Every query takes the schema and the table as bound parameters (``$1``, ``$2``); nothing is spliced.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable

from qodalis_cli_server_abstractions import (
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerField,
    DataExplorerIndex,
    DataExplorerObject,
    DataExplorerProperty,
    DataExplorerReference,
    DataExplorerRelation,
    DataExplorerRelationEnd,
    DataExplorerRelationField,
    DataExplorerRelationObject,
    DataExplorerRelationsResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaTable,
    access_levels_of,
)

#: Tables of this schema keep their bare name; the tables of every other schema are named ``schema.table``.
DEFAULT_SCHEMA = "public"


def quote_ident(name: str) -> str:
    """A name quoted for PostgreSQL: double quotes, a quote inside the name doubled."""
    return '"' + name.replace('"', '""') + '"'


@dataclass
class PostgresObjectRef:
    """The schema and table an object is in."""

    schema: str
    table: str


def object_name_of(schema: str, table: str) -> str:
    """The name this source gives a table: bare in the default schema, ``schema.table`` elsewhere."""
    return table if schema == DEFAULT_SCHEMA else f"{schema}.{table}"


def object_ref_of(name: str, namespace: str | None) -> PostgresObjectRef:
    """Splits a listed object back into schema and table (the object comes from this provider's own listing)."""
    schema = namespace or DEFAULT_SCHEMA
    prefix = f"{schema}."
    table = name[len(prefix):] if schema != DEFAULT_SCHEMA and name.startswith(prefix) else name
    return PostgresObjectRef(schema=schema, table=table)


def qualified_name(ref: PostgresObjectRef) -> str:
    """A qualified table name with each part quoted separately."""
    return f"{quote_ident(ref.schema)}.{quote_ident(ref.table)}"


#: Every table, view and similar object of every schema the account can use (system schemas left out) with its columns
#: and primary key, in one query.  A table with no column answers one row whose column is null.
SCHEMA_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name, c.relkind::text AS kind,
       a.attname::text AS column_name, pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
       NOT a.attnotnull AS nullable,
       COALESCE(a.attnum = ANY (pk.conkey), false) AS is_primary
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
LEFT JOIN pg_catalog.pg_constraint pk ON pk.conrelid = c.oid AND pk.contype = 'p'
WHERE c.relkind IN ('r', 'v', 'm', 'f', 'p')
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
  AND pg_catalog.has_any_column_privilege(c.oid, 'SELECT')
ORDER BY n.nspname, c.relname, a.attnum"""

#: The columns of one table, with identity and generated markers.
COLUMNS_SQL = """SELECT a.attname::text AS name, pg_catalog.format_type(a.atttypid, a.atttypmod) AS type,
       NOT a.attnotnull AS nullable, pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS default_value,
       a.attidentity::text AS identity, a.attgenerated::text AS generated
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = $1 AND c.relname = $2 AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum"""

#: The primary key, unique and foreign key constraints of one table, columns in constraint order.
CONSTRAINTS_SQL = """SELECT con.conname::text AS name, con.contype::text AS kind,
       ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum ORDER BY k.ord) AS columns,
       fn.nspname::text AS ref_schema, fc.relname::text AS ref_table,
       ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum ORDER BY k.ord) AS ref_columns
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_class fc ON fc.oid = con.confrelid
LEFT JOIN pg_catalog.pg_namespace fn ON fn.oid = fc.relnamespace
WHERE n.nspname = $1 AND c.relname = $2 AND con.contype IN ('p', 'u', 'f')
ORDER BY con.contype, con.conname"""

#: The indexes of one table: key columns (or expressions) in order, access method, unique and primary flags.
INDEXES_SQL = """SELECT i.relname::text AS name, ix.indisunique AS is_unique, ix.indisprimary AS is_primary,
       am.amname::text AS method,
       ARRAY(SELECT pg_catalog.pg_get_indexdef(ix.indexrelid, g.n, true) FROM pg_catalog.generate_series(1, ix.indnkeyatts::int) AS g(n) ORDER BY g.n) AS columns
FROM pg_catalog.pg_index ix
JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid
JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid
JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
JOIN pg_catalog.pg_am am ON am.oid = i.relam
WHERE n.nspname = $1 AND t.relname = $2
ORDER BY i.relname"""

#: Row estimate, sizes, comment and (for a view) definition of one object.
PROPERTIES_SQL = """SELECT c.relkind::text AS kind, c.reltuples::float8 AS estimated_rows,
       CASE WHEN c.relkind IN ('r', 'm') THEN pg_catalog.pg_size_pretty(pg_catalog.pg_total_relation_size(c.oid)) END AS total_size,
       CASE WHEN c.relkind IN ('r', 'm') THEN pg_catalog.pg_size_pretty(pg_catalog.pg_relation_size(c.oid)) END AS table_size,
       CASE WHEN c.relkind IN ('r', 'm') THEN pg_catalog.pg_size_pretty(pg_catalog.pg_indexes_size(c.oid)) END AS index_size,
       pg_catalog.obj_description(c.oid, 'pg_class') AS comment,
       CASE WHEN c.relkind IN ('v', 'm') THEN pg_catalog.pg_get_viewdef(c.oid, true) END AS definition
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = $1 AND c.relname = $2"""

#: The columns of one table in order, and the position of each in the primary key (0 when it is not part of it).
BROWSE_COLUMNS_SQL = """SELECT a.attname::text AS name, COALESCE(pg_catalog.array_position(pk.conkey, a.attnum), 0)::int AS pk_position
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_constraint pk ON pk.conrelid = c.oid AND pk.contype = 'p'
WHERE n.nspname = $1 AND c.relname = $2 AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attnum"""

#: The planner's row estimate of one table (``-1`` when it was never analysed).
ESTIMATE_SQL = """SELECT c.reltuples::float8 AS estimated_rows
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = $1 AND c.relname = $2"""

_KIND_TYPES = {
    "r": "table",
    "v": "view",
    "m": "materialized view",
    "f": "foreign table",
    "p": "partitioned table",
}

#: A catalog row by column name.
CatalogRow = dict[str, Any]


def type_of_kind(kind: Any) -> str:
    """The object type name for a ``pg_class.relkind`` letter."""
    return _KIND_TYPES.get(str(kind), "table")


def schema_tables_of(rows: list[CatalogRow]) -> list[DataExplorerSchemaTable]:
    """Shapes the rows of :data:`SCHEMA_SQL`: one entry per table, columns in order."""
    tables: dict[tuple[str, str], DataExplorerSchemaTable] = {}
    for row in rows:
        schema = str(row["schema_name"])
        table = str(row["table_name"])
        entry = tables.get((schema, table))
        if entry is None:
            entry = DataExplorerSchemaTable(name=object_name_of(schema, table), namespace=schema, type=type_of_kind(row["kind"]), columns=[])
            tables[(schema, table)] = entry
        if row.get("column_name") is not None:
            entry.columns.append(DataExplorerSchemaColumn(
                name=str(row["column_name"]),
                type=str(row["data_type"]),
                nullable=row["nullable"] is True,
                primary_key=row["is_primary"] is True,
            ))
    return list(tables.values())


def _field_type(row: CatalogRow) -> str:
    """The text of a field's type: the database's type plus an identity or generated marker."""
    text = str(row["type"])
    if row.get("identity") == "a":
        text += " (identity always)"
    elif row.get("identity") == "d":
        text += " (identity by default)"
    if row.get("generated") == "s":
        text += " (generated, stored)"
    return text


@dataclass
class DescribeParts:
    """The parts of an object description."""

    fields: list[DataExplorerField]
    indexes: list[DataExplorerIndex]
    references: list[DataExplorerReference]
    properties: list[DataExplorerProperty]


def describe_parts(columns: list[CatalogRow], constraints: list[CatalogRow], indexes: list[CatalogRow], properties: CatalogRow | None) -> DescribeParts:
    """Shapes the catalog answers for one table into the parts of an object description."""
    primary: set[str] = set()
    unique: set[str] = set()
    foreign: dict[str, dict[str, str]] = {}
    references: list[DataExplorerReference] = []
    for constraint in constraints:
        cols = list(constraint.get("columns") or [])
        kind = constraint["kind"]
        if kind == "p":
            primary.update(cols)
        elif kind == "u" and len(cols) == 1:
            unique.add(cols[0])
        elif kind == "f":
            target = object_name_of(str(constraint["ref_schema"]), str(constraint["ref_table"]))
            referenced = list(constraint.get("ref_columns") or [])
            for i, c in enumerate(cols):
                foreign[c] = {"object": target, "field": referenced[i] if i < len(referenced) else ""}
            references.append(DataExplorerReference(name=str(constraint["name"]), fields=cols, object=target, referenced_fields=referenced))
    fields: list[DataExplorerField] = []
    for row in columns:
        name = str(row["name"])
        item = DataExplorerField(name=name, type=_field_type(row), nullable=row["nullable"] is True and name not in primary)
        if row.get("default_value") is not None:
            item.default = str(row["default_value"])
        if name in primary:
            item.key = "primary"
        elif name in foreign:
            item.key = "foreign"
            item.references = foreign[name]
        elif name in unique:
            item.key = "unique"
        fields.append(item)
    index_list = [
        DataExplorerIndex(
            name=str(row["name"]),
            fields=list(row.get("columns") or []),
            unique=row["is_unique"] is True,
            primary=row["is_primary"] is True,
            type=str(row["method"]),
        )
        for row in indexes
    ]
    props: list[DataExplorerProperty] = []
    if properties:
        estimate = properties.get("estimated_rows")
        if isinstance(estimate, (int, float)) and math.isfinite(estimate) and estimate >= 0:
            props.append(DataExplorerProperty(name="estimated rows", value=str(int(math.floor(estimate + 0.5)))))
        for key, name in (("total_size", "total size"), ("table_size", "table size"), ("index_size", "index size")):
            if properties.get(key) is not None:
                props.append(DataExplorerProperty(name=name, value=str(properties[key])))
        if properties.get("comment") not in (None, ""):
            props.append(DataExplorerProperty(name="comment", value=str(properties["comment"])))
        if properties.get("definition") is not None:
            props.append(DataExplorerProperty(name="definition", value=str(properties["definition"])))
    return DescribeParts(fields=fields, indexes=index_list, references=references, properties=props)


# ── Relations and access ─────────────────────────────────────────────────────────────────────────────────────────────

#: The tables and views with their columns (one query); ``$1`` is the schema or null.
RELATIONS_COLUMNS_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name, c.relkind::text AS kind,
       a.attname::text AS column_name, pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
       NOT a.attnotnull AS nullable
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
WHERE c.relkind IN ('r', 'v', 'm', 'f', 'p')
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  AND pg_catalog.has_schema_privilege(n.oid, 'USAGE')
  AND pg_catalog.has_any_column_privilege(c.oid, 'SELECT')
  AND ($1::text IS NULL OR n.nspname = $1::text)
ORDER BY n.nspname, c.relname, a.attnum"""

RELATIONS_KEYS_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name, con.conname::text AS name, con.contype::text AS kind,
       ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum ORDER BY k.ord) AS columns
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE con.contype IN ('p', 'u')
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  AND ($1::text IS NULL OR n.nspname = $1::text)
ORDER BY n.nspname, c.relname, con.conname"""

RELATIONS_FOREIGN_KEYS_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name, con.conname::text AS name,
       ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum ORDER BY k.ord) AS columns,
       fn.nspname::text AS ref_schema, fc.relname::text AS ref_table,
       ARRAY(SELECT a.attname::text FROM pg_catalog.unnest(con.confkey) WITH ORDINALITY AS k(attnum, ord)
             JOIN pg_catalog.pg_attribute a ON a.attrelid = con.confrelid AND a.attnum = k.attnum ORDER BY k.ord) AS ref_columns,
       con.confdeltype::text AS on_delete, con.confupdtype::text AS on_update
FROM pg_catalog.pg_constraint con
JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_class fc ON fc.oid = con.confrelid
JOIN pg_catalog.pg_namespace fn ON fn.oid = fc.relnamespace
WHERE con.contype = 'f'
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  AND ($1::text IS NULL OR n.nspname = $1::text)
ORDER BY n.nspname, c.relname, con.conname"""

ACCESS_IDENTITY_SQL = """SELECT r.rolname::text AS name, r.rolsuper AS superuser, r.rolcreaterole AS create_role, r.rolcreatedb AS create_db,
       r.rolreplication AS replication, r.rolbypassrls AS bypass_rls,
       pg_catalog.current_database()::text AS database,
       pg_catalog.current_setting('server_version') AS version,
       pg_catalog.has_database_privilege(pg_catalog.current_database(), 'CREATE') AS can_create_in_database,
       EXISTS (SELECT 1 FROM pg_catalog.pg_namespace s WHERE s.nspname <> 'information_schema' AND s.nspname !~ '^pg_'
                 AND pg_catalog.has_schema_privilege(s.oid, 'CREATE')) AS can_create_in_schema
FROM pg_catalog.pg_roles r
WHERE r.rolname = current_user"""

ACCESS_ROLES_SQL = """WITH RECURSIVE member_of(oid) AS (
    SELECT r.oid FROM pg_catalog.pg_roles r WHERE r.rolname = current_user
    UNION
    SELECT m.roleid FROM pg_catalog.pg_auth_members m JOIN member_of ON m.member = member_of.oid
)
SELECT g.rolname::text AS role_name FROM member_of JOIN pg_catalog.pg_roles g ON g.oid = member_of.oid
WHERE g.rolname <> current_user ORDER BY g.rolname"""

ACCESS_OBJECTS_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'SELECT') AS can_select,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'INSERT') AS can_insert,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'UPDATE') AS can_update,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'DELETE') AS can_delete,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'TRUNCATE') AS can_truncate,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'REFERENCES') AS can_references,
       pg_catalog.has_schema_privilege(n.oid, 'USAGE') AND pg_catalog.has_table_privilege(c.oid, 'TRIGGER') AS can_trigger
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'v', 'm', 'f', 'p') AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
ORDER BY n.nspname, c.relname"""

ACCESS_GRANTS_SQL = """SELECT n.nspname::text AS schema_name, c.relname::text AS table_name,
       CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE g.rolname::text END AS grantee,
       pg_catalog.array_agg(DISTINCT a.privilege_type::text ORDER BY a.privilege_type::text) AS privileges
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) a
LEFT JOIN pg_catalog.pg_roles g ON g.oid = a.grantee
WHERE c.relacl IS NOT NULL AND c.relkind IN ('r', 'v', 'm', 'f', 'p')
  AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
  AND (a.grantee = 0 OR pg_catalog.pg_has_role(current_user, a.grantee, 'MEMBER'))
GROUP BY n.nspname, c.relname, a.grantee, g.rolname
ORDER BY n.nspname, c.relname, 3
LIMIT 500"""

_FOREIGN_KEY_RULES = {"a": "no action", "r": "restrict", "c": "cascade", "n": "set null", "d": "set default"}


def relations_of(columns: list[CatalogRow], keys: list[CatalogRow], foreign_keys: list[CatalogRow]) -> DataExplorerRelationsResult:
    """Shapes the answers of the three relations queries.  Names are the ones ``/objects`` gives; composite keys keep their order."""
    primary: set[tuple[str, str]] = set()
    unique: set[tuple[str, str]] = set()
    for key in keys:
        table = object_name_of(str(key["schema_name"]), str(key["table_name"]))
        cols = list(key.get("columns") or [])
        if key["kind"] == "p":
            primary.update((table, c) for c in cols)
        elif len(cols) == 1:
            unique.add((table, cols[0]))
    foreign: set[tuple[str, str]] = set()
    relations: list[DataExplorerRelation] = []
    for fk in foreign_keys:
        origin = object_name_of(str(fk["schema_name"]), str(fk["table_name"]))
        cols = list(fk.get("columns") or [])
        foreign.update((origin, c) for c in cols)
        relations.append(DataExplorerRelation(
            name=str(fk["name"]),
            from_=DataExplorerRelationEnd(object=origin, fields=cols),
            to=DataExplorerRelationEnd(object=object_name_of(str(fk["ref_schema"]), str(fk["ref_table"])), fields=list(fk.get("ref_columns") or [])),
            on_delete=_FOREIGN_KEY_RULES.get(str(fk["on_delete"])),
            on_update=_FOREIGN_KEY_RULES.get(str(fk["on_update"])),
        ))
    objects: dict[str, DataExplorerRelationObject] = {}
    for row in columns:
        schema = str(row["schema_name"])
        name = object_name_of(schema, str(row["table_name"]))
        obj = objects.get(name)
        if obj is None:
            obj = DataExplorerRelationObject(name=name, namespace=schema, type=type_of_kind(row["kind"]), fields=[])
            objects[name] = obj
        if row.get("column_name") is None:
            continue
        column = str(row["column_name"])
        item = DataExplorerRelationField(name=column, type=str(row["data_type"]), nullable=row["nullable"] is True and (name, column) not in primary)
        if (name, column) in primary:
            item.key = "primary"
        elif (name, column) in foreign:
            item.key = "foreign"
        elif (name, column) in unique:
            item.key = "unique"
        obj.fields.append(item)
    return DataExplorerRelationsResult(objects=list(objects.values()), relations=relations)


_PRIVILEGE_COLUMNS = (
    ("can_select", "select"),
    ("can_insert", "insert"),
    ("can_update", "update"),
    ("can_delete", "delete"),
    ("can_truncate", "truncate"),
    ("can_references", "references"),
    ("can_trigger", "trigger"),
)


def access_objects_of(rows: list[CatalogRow]) -> list[DataExplorerAccessObject]:
    """The per-object privileges from :data:`ACCESS_OBJECTS_SQL`, named as ``/objects`` names them."""
    return [
        DataExplorerAccessObject(
            object=object_name_of(str(row["schema_name"]), str(row["table_name"])),
            namespace=str(row["schema_name"]),
            privileges=[verb for column, verb in _PRIVILEGE_COLUMNS if row.get(column) is True],
        )
        for row in rows
    ]


def grant_statements_of(rows: list[CatalogRow]) -> list[str]:
    """The GRANT statements the account's ACL entries stand for, one per table and grantee."""
    statements: list[str] = []
    for row in rows:
        privileges = ", ".join(row.get("privileges") or [])
        grantee = "PUBLIC" if str(row["grantee"]) == "PUBLIC" else quote_ident(str(row["grantee"]))
        statements.append(f"GRANT {privileges} ON {qualified_name(PostgresObjectRef(schema=str(row['schema_name']), table=str(row['table_name'])))} TO {grantee}")
    return statements


def access_of(
    identity: CatalogRow | None,
    roles: list[CatalogRow] | None,
    objects: list[CatalogRow] | None,
    grants: list[CatalogRow] | None,
    notes: list[str],
    allowed: Callable[[Any], bool] | None = None,
) -> DataExplorerAccessResult:
    """The access answer from the catalog rows, each kind of row ``None`` when its query failed (the matching words are then
    ``unknown``).  How the summary is decided:

    - read: ``select`` on every object (``all``), on some (``some``), on none (``none``), by ``has_table_privilege`` over the
      listed objects; with no objects it is ``all`` for a superuser and ``unknown`` otherwise.
    - write: ``all`` when every object has insert, update and delete, ``some`` when any object has one of them, else ``none``.
    - ddl: ``yes`` for a superuser, with CREATE on the database, or with CREATE on any non-system schema; else ``no``.
    - admin: ``yes`` for a superuser or a role with CREATEROLE, REPLICATION or BYPASSRLS; else ``no``."""
    superuser = (identity.get("superuser") is True) if identity else None
    listed = (
        [o for o in access_objects_of(objects) if allowed is None or allowed(DataExplorerObject(name=o.object, namespace=o.namespace, label=o.object, type="table")) is not False]
        if objects is not None
        else []
    )
    if objects is not None:
        levels = access_levels_of(listed, {"read": "all", "write": "all"} if superuser else {"read": "unknown", "write": "unknown"})
    else:
        levels = {"read": "unknown", "write": "unknown"}
    if identity is None:
        ddl, admin = "unknown", "unknown"
    else:
        ddl = "yes" if superuser or identity.get("can_create_in_database") is True or identity.get("can_create_in_schema") is True else "no"
        admin = "yes" if superuser or identity.get("create_role") is True or identity.get("replication") is True or identity.get("bypass_rls") is True else "no"
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(
            name=str(identity["name"]) if identity else "(unknown)",
            database=str(identity["database"]) if identity else None,
            superuser=superuser is True if identity else None,
        ),
        roles=[str(r["role_name"]) for r in roles] if roles is not None else None,
        server=DataExplorerAccessServer(product="PostgreSQL", version=str(identity["version"]) if identity else ""),
        summary=DataExplorerAccessSummary(read=levels["read"], write=levels["write"], ddl=ddl, admin=admin),  # type: ignore[arg-type]
        objects=listed,
        grants=grant_statements_of(grants) if grants is not None else None,
        notes=notes,
    )
