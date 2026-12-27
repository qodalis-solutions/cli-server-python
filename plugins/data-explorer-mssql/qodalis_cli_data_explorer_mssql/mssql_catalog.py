"""SQL Server catalog queries and the shaping of their rows into data explorer objects, fields, indexes and references.

Every query takes the schema and the table as bound parameters (``%s``, bound by the driver); nothing is spliced.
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
    referential_rule_of,
)

#: Tables of this schema keep their bare name; the tables of every other schema are named ``schema.table``.
DEFAULT_SCHEMA = "dbo"


def quote_ident(name: str) -> str:
    """A name quoted for SQL Server: brackets, a closing bracket inside the name doubled."""
    return "[" + name.replace("]", "]]") + "]"


@dataclass
class MssqlObjectRef:
    """The schema and table an object is in."""

    schema: str
    table: str


def object_name_of(schema: str, table: str) -> str:
    """The name this source gives a table: bare in the default schema, ``schema.table`` elsewhere."""
    return table if schema == DEFAULT_SCHEMA else f"{schema}.{table}"


def object_ref_of(name: str, namespace: str | None) -> MssqlObjectRef:
    """Splits a listed object back into schema and table (the object comes from this provider's own listing)."""
    schema = namespace or DEFAULT_SCHEMA
    prefix = f"{schema}."
    table = name[len(prefix):] if schema != DEFAULT_SCHEMA and name.startswith(prefix) else name
    return MssqlObjectRef(schema=schema, table=table)


def qualified_name(ref: MssqlObjectRef) -> str:
    """A qualified table name with each part quoted separately."""
    return f"{quote_ident(ref.schema)}.{quote_ident(ref.table)}"


#: A catalog row by column name.
CatalogRow = dict[str, Any]

#: Every table and view of every schema the account can see (the system schemas and the fixed database-role schemas left
#: out) with its columns and primary key, in one query.  The primary key comes from ``sys.indexes.is_primary_key``.
SCHEMA_SQL = """SELECT s.name AS schema_name, o.name AS table_name, o.type AS kind, c.name AS column_name,
       ty.name AS type_name, c.max_length AS max_length, c.precision AS precision, c.scale AS scale, c.is_nullable AS is_nullable,
       CASE WHEN ic.column_id IS NULL THEN 0 ELSE 1 END AS is_primary
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.columns c ON c.object_id = o.object_id
LEFT JOIN sys.types ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.indexes pk ON pk.object_id = o.object_id AND pk.is_primary_key = 1
LEFT JOIN sys.index_columns ic ON ic.object_id = pk.object_id AND ic.index_id = pk.index_id AND ic.column_id = c.column_id
WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0
  AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest') AND s.name NOT LIKE 'db[_]%'
ORDER BY s.name, o.name, c.column_id"""

#: The kind, description and (for a view) definition of one table or view; no row when the object does not exist.
PROPERTIES_SQL = """SELECT o.type AS kind, CAST(ep.value AS nvarchar(4000)) AS comment,
       CASE WHEN o.type = 'V' THEN OBJECT_DEFINITION(o.object_id) END AS definition
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.extended_properties ep ON ep.class = 1 AND ep.major_id = o.object_id AND ep.minor_id = 0 AND ep.name = 'MS_Description'
WHERE s.name = %s AND o.name = %s AND o.type IN ('U', 'V')"""

#: Row estimate and sizes of one table from the partition statistics (this needs the VIEW DATABASE STATE permission).
STATS_SQL = """SELECT SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.row_count END) AS row_count,
       SUM(CASE WHEN ps.index_id IN (0, 1) THEN ps.in_row_data_page_count + ps.lob_used_page_count + ps.row_overflow_used_page_count END) AS data_pages,
       SUM(ps.used_page_count) AS used_pages
FROM sys.dm_db_partition_stats ps
JOIN sys.objects o ON o.object_id = ps.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE s.name = %s AND o.name = %s"""

#: The columns of one table, with identity and computed markers.
COLUMNS_SQL = """SELECT c.name AS name, ty.name AS type_name, c.max_length AS max_length, c.precision AS precision, c.scale AS scale,
       c.is_nullable AS is_nullable, c.is_identity AS is_identity, c.is_computed AS is_computed, cc.is_persisted AS is_persisted,
       dc.definition AS default_value
FROM sys.columns c
JOIN sys.objects o ON o.object_id = c.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.types ty ON ty.user_type_id = c.user_type_id
LEFT JOIN sys.computed_columns cc ON cc.object_id = c.object_id AND cc.column_id = c.column_id
LEFT JOIN sys.default_constraints dc ON dc.object_id = c.default_object_id
WHERE s.name = %s AND o.name = %s
ORDER BY c.column_id"""

#: The indexes of one table, one row per key column.
INDEXES_SQL = """SELECT i.name AS index_name, i.is_unique AS is_unique, i.is_primary_key AS is_primary_key, i.type_desc AS type_desc, c.name AS column_name
FROM sys.indexes i
JOIN sys.objects o ON o.object_id = i.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 0
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE s.name = %s AND o.name = %s AND i.type > 0
ORDER BY i.index_id, ic.key_ordinal, ic.index_column_id"""

#: The foreign keys of one table, one row per column.
FOREIGN_KEYS_SQL = """SELECT fk.name AS name, pc.name AS column_name, rs.name AS ref_schema, ro.name AS ref_table, rc.name AS ref_column
FROM sys.foreign_keys fk
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
JOIN sys.objects o ON o.object_id = fk.parent_object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.objects ro ON ro.object_id = fkc.referenced_object_id
JOIN sys.schemas rs ON rs.schema_id = ro.schema_id
JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id
WHERE s.name = %s AND o.name = %s
ORDER BY fk.name, fkc.constraint_column_id"""

#: The columns of one table in order, and the position of each in the primary key (0 when it is not part of it).
BROWSE_COLUMNS_SQL = """SELECT c.name AS name, ISNULL(ic.key_ordinal, 0) AS pk_position
FROM sys.columns c
JOIN sys.objects o ON o.object_id = c.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.indexes pk ON pk.object_id = o.object_id AND pk.is_primary_key = 1
LEFT JOIN sys.index_columns ic ON ic.object_id = pk.object_id AND ic.index_id = pk.index_id AND ic.column_id = c.column_id
WHERE s.name = %s AND o.name = %s AND o.type IN ('U', 'V')
ORDER BY c.column_id"""

#: The partition statistics' row estimate of one table (null for a view).
ESTIMATE_SQL = """SELECT SUM(ps.row_count) AS estimated_rows
FROM sys.dm_db_partition_stats ps
JOIN sys.objects o ON o.object_id = ps.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE s.name = %s AND o.name = %s AND ps.index_id IN (0, 1)"""

#: The declared type of each column of a statement's first result set, in order (the statement is only analysed).
DESCRIBE_SQL = "SELECT system_type_name FROM sys.dm_exec_describe_first_result_set(%s, NULL, 0) ORDER BY column_ordinal"


def type_text(row: CatalogRow) -> str:
    """A column's type as SQL Server writes it: ``varchar(120)``, ``nvarchar(max)``, ``numeric(10,2)``, ``datetime2(3)``."""
    name = str(row.get("type_name"))
    length = int(row.get("max_length") or 0)
    if name in ("char", "varchar", "binary", "varbinary"):
        return f"{name}({'max' if length == -1 else length})"
    if name in ("nchar", "nvarchar"):
        return f"{name}({'max' if length == -1 else length // 2})"
    if name in ("decimal", "numeric"):
        return f"{name}({int(row.get('precision') or 0)},{int(row.get('scale') or 0)})"
    if name in ("datetime2", "datetimeoffset", "time"):
        return f"{name}({int(row.get('scale') or 0)})"
    return name


_KIND_TYPES = {"U": "table", "V": "view"}


def _truthy(value: Any) -> bool:
    return value is True or value == 1


def schema_tables_of(rows: list[CatalogRow]) -> list[DataExplorerSchemaTable]:
    """Shapes the rows of :data:`SCHEMA_SQL`: one entry per table, columns in order."""
    tables: dict[tuple[str, str], DataExplorerSchemaTable] = {}
    for row in rows:
        schema = str(row["schema_name"])
        table = str(row["table_name"])
        entry = tables.get((schema, table))
        if entry is None:
            entry = DataExplorerSchemaTable(
                name=object_name_of(schema, table), namespace=schema, type=_KIND_TYPES.get(str(row["kind"]).strip(), "table"), columns=[],
            )
            tables[(schema, table)] = entry
        if row.get("column_name") is not None:
            entry.columns.append(DataExplorerSchemaColumn(
                name=str(row["column_name"]), type=type_text(row), nullable=_truthy(row.get("is_nullable")), primary_key=_truthy(row.get("is_primary")),
            ))
    return list(tables.values())


def _pages_text(pages: Any) -> str | None:
    """A size in pages of 8 kB as text."""
    if pages is None:
        return None
    try:
        n = float(pages)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n < 0:
        return None
    value = n * 8192
    units = ["bytes", "kB", "MB", "GB", "TB"]
    unit = 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    if unit == 0:
        return f"{int(value)} bytes"
    digits = 0 if value >= 10 else 1
    return f"{math.floor(value * 10 ** digits + 0.5) / 10 ** digits:.{digits}f} {units[unit]}"


@dataclass
class DescribeParts:
    """The parts of an object description."""

    fields: list[DataExplorerField]
    indexes: list[DataExplorerIndex]
    references: list[DataExplorerReference]
    properties: list[DataExplorerProperty]


def describe_parts(
    columns: list[CatalogRow], indexes: list[CatalogRow], foreign_keys: list[CatalogRow], properties: CatalogRow, stats: CatalogRow | None,
) -> DescribeParts:
    """Shapes the catalog answers for one table into the parts of an object description."""
    by_name: dict[str, DataExplorerIndex] = {}
    for row in indexes:
        name = str(row["index_name"])
        index = by_name.get(name)
        if index is None:
            index = DataExplorerIndex(
                name=name, fields=[], unique=_truthy(row.get("is_unique")), primary=_truthy(row.get("is_primary_key")),
                type=str(row["type_desc"]).lower().replace("_", " "),
            )
            by_name[name] = index
        index.fields.append(str(row["column_name"]))
    index_list = list(by_name.values())
    primary = {f for i in index_list if i.primary for f in i.fields}
    unique_single = {i.fields[0] for i in index_list if i.unique and not i.primary and len(i.fields) == 1}
    foreign: dict[str, dict[str, str]] = {}
    grouped: dict[str, DataExplorerReference] = {}
    for row in foreign_keys:
        target = object_name_of(str(row["ref_schema"]), str(row["ref_table"]))
        column = str(row["column_name"])
        referenced = str(row["ref_column"])
        foreign[column] = {"object": target, "field": referenced}
        name = str(row["name"])
        reference = grouped.get(name)
        if reference is None:
            reference = DataExplorerReference(name=name, fields=[], object=target, referenced_fields=[])
            grouped[name] = reference
        reference.fields.append(column)
        reference.referenced_fields.append(referenced)
    fields: list[DataExplorerField] = []
    for row in columns:
        name = str(row["name"])
        text = type_text(row)
        if _truthy(row.get("is_identity")):
            text += " (identity)"
        if _truthy(row.get("is_computed")):
            text += " (computed, persisted)" if _truthy(row.get("is_persisted")) else " (computed)"
        item = DataExplorerField(name=name, type=text, nullable=_truthy(row.get("is_nullable")) and name not in primary)
        if row.get("default_value") is not None:
            item.default = str(row["default_value"])
        if name in primary:
            item.key = "primary"
        elif name in foreign:
            item.key = "foreign"
            item.references = foreign[name]
        elif name in unique_single:
            item.key = "unique"
        fields.append(item)
    props = [DataExplorerProperty(name="type", value=_KIND_TYPES.get(str(properties.get("kind")).strip(), "table"))]
    if stats:
        if stats.get("row_count") is not None:
            props.append(DataExplorerProperty(name="estimated rows", value=str(int(stats["row_count"]))))
        data = _pages_text(stats.get("data_pages"))
        if data is not None:
            props.append(DataExplorerProperty(name="data size", value=data))
        if stats.get("used_pages") is not None and stats.get("data_pages") is not None:
            index_size = _pages_text(int(stats["used_pages"]) - int(stats["data_pages"]))
            if index_size is not None:
                props.append(DataExplorerProperty(name="index size", value=index_size))
    comment = properties.get("comment")
    if isinstance(comment, str) and comment != "":
        props.append(DataExplorerProperty(name="comment", value=comment))
    if properties.get("definition") is not None:
        props.append(DataExplorerProperty(name="definition", value=str(properties["definition"])))
    return DescribeParts(fields=fields, indexes=index_list, references=list(grouped.values()), properties=props)


# ── Relations and access ─────────────────────────────────────────────────────────────────────────────────────────────

# Relations: one query for the tables and columns, one for the primary and unique keys, one for the foreign keys.  The
# schema to read (or null for every schema) is bound twice, once for each place the query names it; the ``%%`` is a literal
# percent sign for the driver.

RELATIONS_COLUMNS_SQL = """SELECT s.name AS schema_name, o.name AS table_name, o.type AS kind, c.name AS column_name,
       ty.name AS type_name, c.max_length AS max_length, c.precision AS precision, c.scale AS scale, c.is_nullable AS is_nullable
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
LEFT JOIN sys.columns c ON c.object_id = o.object_id
LEFT JOIN sys.types ty ON ty.user_type_id = c.user_type_id
WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0
  AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest') AND s.name NOT LIKE 'db[_]%%'
  AND (%s IS NULL OR s.name = %s)
ORDER BY s.name, o.name, c.column_id"""

RELATIONS_KEYS_SQL = """SELECT s.name AS schema_name, o.name AS table_name, i.name AS index_name, i.is_primary_key AS is_primary_key,
       c.name AS column_name
FROM sys.indexes i
JOIN sys.objects o ON o.object_id = i.object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 0
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE (i.is_primary_key = 1 OR i.is_unique = 1) AND o.type IN ('U', 'V') AND o.is_ms_shipped = 0
  AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest') AND s.name NOT LIKE 'db[_]%%'
  AND (%s IS NULL OR s.name = %s)
ORDER BY s.name, o.name, i.name, ic.key_ordinal"""

RELATIONS_FOREIGN_KEYS_SQL = """SELECT s.name AS schema_name, o.name AS table_name, fk.name AS name, pc.name AS column_name,
       rs.name AS ref_schema, ro.name AS ref_table, rc.name AS ref_column,
       fk.delete_referential_action_desc AS on_delete, fk.update_referential_action_desc AS on_update
FROM sys.foreign_keys fk
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
JOIN sys.objects o ON o.object_id = fk.parent_object_id
JOIN sys.schemas s ON s.schema_id = o.schema_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.objects ro ON ro.object_id = fkc.referenced_object_id
JOIN sys.schemas rs ON rs.schema_id = ro.schema_id
JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id
WHERE (%s IS NULL OR s.name = %s)
ORDER BY s.name, o.name, fk.name, fkc.constraint_column_id"""

ACCESS_IDENTITY_SQL = """SELECT SUSER_SNAME() AS login_name, USER_NAME() AS user_name, DB_NAME() AS db,
       IS_SRVROLEMEMBER('sysadmin') AS is_sysadmin, IS_MEMBER('db_owner') AS is_db_owner,
       CAST(SERVERPROPERTY('ProductVersion') AS nvarchar(128)) AS version"""

ACCESS_DATABASE_PERMISSIONS_SQL = """SELECT permission_name FROM fn_my_permissions(NULL, 'DATABASE')"""

ACCESS_ROLES_SQL = """SELECT r.name AS role_name
FROM sys.database_role_members m
JOIN sys.database_principals r ON r.principal_id = m.role_principal_id
JOIN sys.database_principals u ON u.principal_id = m.member_principal_id
WHERE u.name = USER_NAME()
ORDER BY r.name"""

ACCESS_OBJECTS_SQL = """SELECT s.name AS schema_name, o.name AS table_name,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'SELECT') AS can_select,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'INSERT') AS can_insert,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'UPDATE') AS can_update,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'DELETE') AS can_delete,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'REFERENCES') AS can_references,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'ALTER') AS can_alter,
       HAS_PERMS_BY_NAME(QUOTENAME(s.name) + '.' + QUOTENAME(o.name), 'OBJECT', 'CONTROL') AS can_control
FROM sys.objects o
JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0
  AND s.name NOT IN ('sys', 'INFORMATION_SCHEMA', 'guest') AND s.name NOT LIKE 'db[_]%'
ORDER BY s.name, o.name"""

#: The grants of the account and of the roles it is in, on a named object or on a schema, the database or another class.  The grants of ``public`` on
#: the objects of the system (hundreds of rows that have no name to show) are left out: they are not the account's own grants and would fill the 500.
ACCESS_GRANTS_SQL = """SELECT TOP 500 p.state_desc AS state, p.permission_name AS permission, p.class_desc AS class_desc,
       s.name AS schema_name, o.name AS object_name, gr.name AS grantee
FROM sys.database_permissions p
JOIN sys.database_principals gr ON gr.principal_id = p.grantee_principal_id
LEFT JOIN sys.objects o ON p.class = 1 AND o.object_id = p.major_id
LEFT JOIN sys.schemas s ON s.schema_id = o.schema_id
WHERE (gr.name = USER_NAME() OR IS_MEMBER(gr.name) = 1)
  AND (p.class <> 1 OR o.object_id IS NOT NULL)
ORDER BY gr.name, s.name, o.name, p.permission_name"""

def relations_of(columns: list[CatalogRow], keys: list[CatalogRow], foreign_keys: list[CatalogRow]) -> DataExplorerRelationsResult:
    """Shapes the answers of the three relations queries.  Names are the ones ``/objects`` gives; composite keys keep their order."""
    indexes: dict[tuple[str, str], dict[str, Any]] = {}
    for row in keys:
        table = object_name_of(str(row["schema_name"]), str(row["table_name"]))
        entry = indexes.setdefault((table, str(row["index_name"])), {"table": table, "primary": _truthy(row["is_primary_key"]), "columns": []})
        entry["columns"].append(str(row["column_name"]))
    primary: set[tuple[str, str]] = set()
    unique: set[tuple[str, str]] = set()
    for entry in indexes.values():
        if entry["primary"]:
            primary.update((entry["table"], c) for c in entry["columns"])
        elif len(entry["columns"]) == 1:
            unique.add((entry["table"], entry["columns"][0]))
    grouped: dict[tuple[str, str], DataExplorerRelation] = {}
    foreign: set[tuple[str, str]] = set()
    for row in foreign_keys:
        table = object_name_of(str(row["schema_name"]), str(row["table_name"]))
        key = (table, str(row["name"]))
        relation = grouped.get(key)
        if relation is None:
            relation = DataExplorerRelation(
                name=str(row["name"]),
                from_=DataExplorerRelationEnd(object=table, fields=[]),
                to=DataExplorerRelationEnd(object=object_name_of(str(row["ref_schema"]), str(row["ref_table"])), fields=[]),
                on_delete=referential_rule_of(row.get("on_delete")),
                on_update=referential_rule_of(row.get("on_update")),
            )
            grouped[key] = relation
        relation.from_.fields.append(str(row["column_name"]))
        relation.to.fields.append(str(row["ref_column"]))
        foreign.add((table, str(row["column_name"])))
    objects: dict[str, DataExplorerRelationObject] = {}
    for row in columns:
        schema = str(row["schema_name"])
        name = object_name_of(schema, str(row["table_name"]))
        obj = objects.get(name)
        if obj is None:
            obj = DataExplorerRelationObject(name=name, namespace=schema, type=_KIND_TYPES.get(str(row["kind"]).strip(), "table"), fields=[])
            objects[name] = obj
        if row.get("column_name") is None:
            continue
        column = str(row["column_name"])
        item = DataExplorerRelationField(name=column, type=type_text(row), nullable=_truthy(row.get("is_nullable")) and (name, column) not in primary)
        if (name, column) in primary:
            item.key = "primary"
        elif (name, column) in foreign:
            item.key = "foreign"
        elif (name, column) in unique:
            item.key = "unique"
        obj.fields.append(item)
    return DataExplorerRelationsResult(objects=list(objects.values()), relations=list(grouped.values()))


_PRIVILEGE_COLUMNS = (
    ("can_select", "select"),
    ("can_insert", "insert"),
    ("can_update", "update"),
    ("can_delete", "delete"),
    ("can_references", "references"),
    ("can_alter", "alter"),
    ("can_control", "control"),
)

#: Database permissions that let the user create or change objects.
_DDL_PERMISSIONS = {"CREATE TABLE", "CREATE VIEW", "CREATE PROCEDURE", "CREATE FUNCTION", "CREATE SCHEMA", "ALTER ANY SCHEMA", "ALTER", "CONTROL"}
#: Database permissions that make the user an administrator of the database.
_ADMIN_PERMISSIONS = {"CONTROL", "ALTER ANY USER", "ALTER ANY ROLE", "ALTER ANY DATABASE DDL TRIGGER", "TAKE OWNERSHIP"}


def grant_statements_of(rows: list[CatalogRow]) -> list[str]:
    """The GRANT, DENY and REVOKE-style statements the permission rows stand for."""
    statements: list[str] = []
    for row in rows:
        state = str(row["state"])
        verb = "GRANT" if state.startswith("GRANT") else state
        if row.get("object_name") is not None:
            target = f" ON {qualified_name(MssqlObjectRef(schema=str(row['schema_name']), table=str(row['object_name'])))}"
        elif row.get("class_desc") and row["class_desc"] != "DATABASE":
            target = f" ON {row['class_desc']}"
        else:
            target = ""
        with_option = " WITH GRANT OPTION" if state == "GRANT_WITH_GRANT_OPTION" else ""
        statements.append(f"{verb} {row['permission']}{target} TO {quote_ident(str(row['grantee']))}{with_option}")
    return statements


def access_of(
    identity: CatalogRow | None,
    permissions: list[CatalogRow] | None,
    roles: list[CatalogRow] | None,
    objects: list[CatalogRow] | None,
    grants: list[CatalogRow] | None,
    notes: list[str],
    allowed: Callable[[Any], bool] | None = None,
) -> DataExplorerAccessResult:
    """The access answer from the catalog rows, each ``None`` when its query failed (the matching words are then ``unknown``).
    How the summary is decided:

    - read: ``HAS_PERMS_BY_NAME(..., 'SELECT')`` on every table and view the source allows (``all``), some (``some``), none
      (``none``); with no objects ``all`` for a sysadmin or db_owner and ``unknown`` otherwise.
    - write: ``all`` when every object has insert, update and delete, ``some`` when any has one, else ``none``.
    - ddl: ``yes`` for a sysadmin or db_owner, with a database permission to create or alter objects (CREATE TABLE, CREATE
      VIEW, ALTER ANY SCHEMA, ALTER, CONTROL, ...) or with ALTER or CONTROL on a listed object; else ``no``.
    - admin: ``yes`` for a sysadmin or db_owner or with CONTROL, ALTER ANY USER, ALTER ANY ROLE or TAKE OWNERSHIP on the
      database; else ``no``."""
    sysadmin = _truthy(identity.get("is_sysadmin")) if identity else None
    db_owner = _truthy(identity.get("is_db_owner")) if identity else None
    items: list[DataExplorerAccessObject] = []
    for row in objects or []:
        schema = str(row["schema_name"])
        name = object_name_of(schema, str(row["table_name"]))
        if allowed is not None and allowed(DataExplorerObject(name=name, namespace=schema, label=name, type="table")) is False:
            continue
        items.append(DataExplorerAccessObject(object=name, namespace=schema, privileges=[verb for column, verb in _PRIVILEGE_COLUMNS if _truthy(row.get(column))]))
    powerful = sysadmin is True or db_owner is True
    if objects is not None:
        levels = access_levels_of(items, {"read": "all", "write": "all"} if powerful else {"read": "unknown", "write": "unknown"})
    else:
        levels = {"read": "unknown", "write": "unknown"}
    granted = {str(r["permission_name"]).upper() for r in permissions} if permissions is not None else None
    object_ddl = any("alter" in o.privileges or "control" in o.privileges for o in items)
    unknown = identity is None or granted is None
    ddl = "yes" if powerful or object_ddl or any(p in _DDL_PERMISSIONS for p in granted or ()) else "unknown" if unknown else "no"
    admin = "yes" if powerful or any(p in _ADMIN_PERMISSIONS for p in granted or ()) else "unknown" if unknown else "no"
    role_names = [str(r["role_name"]) for r in roles] if roles is not None else None
    if role_names is not None and sysadmin:
        role_names.insert(0, "sysadmin")
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(
            name=str(identity.get("login_name") if identity.get("login_name") is not None else identity.get("user_name")) if identity else "(unknown)",
            database=str(identity["db"]) if identity else None,
            superuser=sysadmin is True if identity else None,
        ),
        roles=role_names,
        server=DataExplorerAccessServer(product="SQL Server", version=str(identity["version"]) if identity else ""),
        summary=DataExplorerAccessSummary(read=levels["read"], write=levels["write"], ddl=ddl, admin=admin),  # type: ignore[arg-type]
        objects=items,
        grants=grant_statements_of(grants) if grants is not None else None,
        notes=notes,
    )
