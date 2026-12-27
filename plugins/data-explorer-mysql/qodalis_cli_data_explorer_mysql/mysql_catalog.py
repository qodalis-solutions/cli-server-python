"""MySQL catalog queries and the shaping of their rows into data explorer objects, fields, indexes and references.

MySQL has no schemas inside a database: every query is about the connection's current database (``DATABASE()``), and the
table name is a bound parameter.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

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
    referential_rule_of,
)


def quote_ident(name: str) -> str:
    """A name quoted for MySQL: backticks, a backtick inside the name doubled."""
    return "`" + name.replace("`", "``") + "`"


#: A catalog row by column name.
CatalogRow = dict[str, Any]

#: Every table and view of the current database with its columns and primary key, in one query.
SCHEMA_SQL = """SELECT t.TABLE_NAME AS table_name, t.TABLE_TYPE AS table_type, c.COLUMN_NAME AS column_name,
       c.COLUMN_TYPE AS column_type, c.IS_NULLABLE AS is_nullable, c.COLUMN_KEY AS column_key
FROM information_schema.TABLES t
LEFT JOIN information_schema.COLUMNS c ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
WHERE t.TABLE_SCHEMA = DATABASE()
ORDER BY t.TABLE_NAME, c.ORDINAL_POSITION"""

#: The columns of one table.
COLUMNS_SQL = """SELECT COLUMN_NAME AS name, COLUMN_TYPE AS type, IS_NULLABLE AS nullable, COLUMN_DEFAULT AS default_value,
       COLUMN_KEY AS column_key, EXTRA AS extra
FROM information_schema.COLUMNS
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
ORDER BY ORDINAL_POSITION"""

#: The foreign keys of one table, one row per column.
FOREIGN_KEYS_SQL = """SELECT CONSTRAINT_NAME AS name, COLUMN_NAME AS column_name, REFERENCED_TABLE_SCHEMA AS ref_schema,
       REFERENCED_TABLE_NAME AS ref_table, REFERENCED_COLUMN_NAME AS ref_column,
       (REFERENCED_TABLE_SCHEMA = DATABASE()) AS same_database
FROM information_schema.KEY_COLUMN_USAGE
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND REFERENCED_TABLE_NAME IS NOT NULL
ORDER BY CONSTRAINT_NAME, ORDINAL_POSITION"""

#: The indexes of one table, one row per indexed column.
INDEXES_SQL = """SELECT INDEX_NAME AS name, NON_UNIQUE AS non_unique, COLUMN_NAME AS column_name, INDEX_TYPE AS index_type
FROM information_schema.STATISTICS
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
ORDER BY INDEX_NAME, SEQ_IN_INDEX"""

#: Engine, collation, estimated rows, sizes and comment of one table or view.
PROPERTIES_SQL = """SELECT TABLE_TYPE AS table_type, ENGINE AS engine, TABLE_ROWS AS table_rows, DATA_LENGTH AS data_length,
       INDEX_LENGTH AS index_length, TABLE_COLLATION AS collation, TABLE_COMMENT AS comment
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s"""

#: The definition of one view.
VIEW_SQL = """SELECT VIEW_DEFINITION AS definition
FROM information_schema.VIEWS
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s"""

#: The columns of one table in order, and the position of each in the primary key (0 when it is not part of it).
BROWSE_COLUMNS_SQL = """SELECT c.COLUMN_NAME AS name, COALESCE(k.ORDINAL_POSITION, 0) AS pk_position
FROM information_schema.COLUMNS c
LEFT JOIN information_schema.KEY_COLUMN_USAGE k ON k.TABLE_SCHEMA = c.TABLE_SCHEMA AND k.TABLE_NAME = c.TABLE_NAME
     AND k.COLUMN_NAME = c.COLUMN_NAME AND k.CONSTRAINT_NAME = 'PRIMARY'
WHERE c.TABLE_SCHEMA = DATABASE() AND c.TABLE_NAME = %s
ORDER BY c.ORDINAL_POSITION"""

#: The engine's row estimate of one table (null for a view).
ESTIMATE_SQL = """SELECT TABLE_ROWS AS table_rows
FROM information_schema.TABLES
WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s"""


def schema_tables_of(rows: list[CatalogRow]) -> list[DataExplorerSchemaTable]:
    """Shapes the rows of :data:`SCHEMA_SQL`: one entry per table, columns in order."""
    tables: dict[str, DataExplorerSchemaTable] = {}
    for row in rows:
        name = str(row["table_name"])
        entry = tables.get(name)
        if entry is None:
            entry = DataExplorerSchemaTable(name=name, type="view" if "VIEW" in str(row["table_type"]) else "table", columns=[])
            tables[name] = entry
        if row.get("column_name") is not None:
            entry.columns.append(DataExplorerSchemaColumn(
                name=str(row["column_name"]),
                type=str(row["column_type"]),
                nullable=row["is_nullable"] == "YES",
                primary_key=row["column_key"] == "PRI",
            ))
    return list(tables.values())


def _field_type(row: CatalogRow) -> str:
    """The text of a field's type: the database's type plus an auto increment or generated marker."""
    text = str(row["type"])
    extra = str(row.get("extra") or "").lower()
    if "auto_increment" in extra:
        text += " (auto_increment)"
    if "stored generated" in extra:
        text += " (generated, stored)"
    elif "virtual generated" in extra:
        text += " (generated)"
    return text


def _size_text(value: Any) -> str | None:
    """A size in bytes as text."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n < 0:
        return None
    units = ["bytes", "kB", "MB", "GB", "TB"]
    unit = 0
    while n >= 1024 and unit < len(units) - 1:
        n /= 1024
        unit += 1
    if unit == 0:
        return f"{int(n) if n == int(n) else n} bytes"
    return f"{_to_fixed(n, 0 if n >= 10 else 1)} {units[unit]}"


def _to_fixed(value: float, digits: int) -> str:
    """JavaScript's ``toFixed`` (rounds half up on the decimal text)."""
    factor = 10 ** digits
    return f"{math.floor(value * factor + 0.5) / factor:.{digits}f}"


@dataclass
class DescribeParts:
    """The parts of an object description."""

    fields: list[DataExplorerField]
    indexes: list[DataExplorerIndex]
    references: list[DataExplorerReference]
    properties: list[DataExplorerProperty]


def describe_parts(
    columns: list[CatalogRow], foreign_keys: list[CatalogRow], indexes: list[CatalogRow], properties: CatalogRow | None, definition: str | None,
) -> DescribeParts:
    """Shapes the catalog answers for one table into the parts of an object description."""
    foreign: dict[str, dict[str, str]] = {}
    grouped: dict[str, DataExplorerReference] = {}
    for row in foreign_keys:
        same = row.get("same_database")
        target = str(row["ref_table"]) if same in (1, True, "1") else f"{row['ref_schema']}.{row['ref_table']}"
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
    by_name: dict[str, DataExplorerIndex] = {}
    for row in indexes:
        name = str(row["name"])
        index = by_name.get(name)
        if index is None:
            kind = row.get("index_type")
            index = DataExplorerIndex(name=name, fields=[], unique=int(row["non_unique"]) == 0, primary=name == "PRIMARY", type=str(kind).lower() if kind else None)
            by_name[name] = index
        index.fields.append("<expression>" if row.get("column_name") is None else str(row["column_name"]))
    index_list = list(by_name.values())
    unique_single = {i.fields[0] for i in index_list if i.unique and not i.primary and len(i.fields) == 1}
    fields: list[DataExplorerField] = []
    for row in columns:
        name = str(row["name"])
        item = DataExplorerField(name=name, type=_field_type(row), nullable=row["nullable"] == "YES")
        if row.get("default_value") is not None:
            item.default = str(row["default_value"])
        if row.get("column_key") == "PRI":
            item.key = "primary"
        elif name in foreign:
            item.key = "foreign"
            item.references = foreign[name]
        elif name in unique_single:
            item.key = "unique"
        fields.append(item)
    props: list[DataExplorerProperty] = []
    if properties:
        if properties.get("table_type") is not None:
            props.append(DataExplorerProperty(name="type", value="view" if "VIEW" in str(properties["table_type"]) else "table"))
        if properties.get("engine") is not None:
            props.append(DataExplorerProperty(name="engine", value=str(properties["engine"])))
        if properties.get("collation") is not None:
            props.append(DataExplorerProperty(name="collation", value=str(properties["collation"])))
        if properties.get("table_rows") is not None:
            props.append(DataExplorerProperty(name="estimated rows", value=str(int(properties["table_rows"]))))
        data = _size_text(properties.get("data_length"))
        index_size = _size_text(properties.get("index_length"))
        if data is not None and properties.get("data_length") is not None:
            props.append(DataExplorerProperty(name="data size", value=data))
        if index_size is not None and properties.get("index_length") is not None:
            props.append(DataExplorerProperty(name="index size", value=index_size))
        comment = properties.get("comment")
        if isinstance(comment, str) and comment != "" and comment != "VIEW":
            props.append(DataExplorerProperty(name="comment", value=comment))
    if definition is not None:
        props.append(DataExplorerProperty(name="definition", value=definition))
    return DescribeParts(fields=fields, indexes=index_list, references=list(grouped.values()), properties=props)


#: MySQL's name for a result column's type, from the protocol's type code.
def type_name_of(code: int | None, charset: int | None = None, flags: int | None = None) -> str | None:
    """MySQL's name for a result column's type, from the protocol's type code, the character set and the field flags."""
    if code is None:
        return None
    binary = charset == 63
    suffix = " unsigned" if isinstance(flags, int) and flags & 32 else ""
    if code in (0, 246):
        return f"decimal{suffix}"
    simple = {
        1: f"tinyint{suffix}", 2: f"smallint{suffix}", 3: f"int{suffix}", 4: f"float{suffix}", 5: f"double{suffix}", 6: "null",
        7: "timestamp", 8: f"bigint{suffix}", 9: f"mediumint{suffix}", 10: "date", 14: "date", 11: "time", 12: "datetime", 13: "year",
        16: "bit", 245: "json", 247: "enum", 248: "set", 255: "geometry",
    }
    if code in simple:
        return simple[code]
    if code in (15, 253):
        return "varbinary" if binary else "varchar"
    if code == 249:
        return "tinyblob" if binary else "tinytext"
    if code == 250:
        return "mediumblob" if binary else "mediumtext"
    if code == 251:
        return "longblob" if binary else "longtext"
    if code == 252:
        return "blob" if binary else "text"
    if code == 254:
        return "binary" if binary else "char"
    return f"type:{code}"


# ── Relations and access ─────────────────────────────────────────────────────────────────────────────────────────────

# Relations: one query for the tables and columns, one for the indexes (primary and unique keys), one for the foreign keys.

RELATIONS_COLUMNS_SQL = """SELECT t.TABLE_NAME AS table_name, t.TABLE_TYPE AS table_type, c.COLUMN_NAME AS column_name,
       c.COLUMN_TYPE AS column_type, c.IS_NULLABLE AS is_nullable
FROM information_schema.TABLES t
LEFT JOIN information_schema.COLUMNS c ON c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
WHERE t.TABLE_SCHEMA = DATABASE()
ORDER BY t.TABLE_NAME, c.ORDINAL_POSITION"""

RELATIONS_KEYS_SQL = """SELECT TABLE_NAME AS table_name, INDEX_NAME AS index_name, NON_UNIQUE AS non_unique, COLUMN_NAME AS column_name
FROM information_schema.STATISTICS
WHERE TABLE_SCHEMA = DATABASE()
ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"""

RELATIONS_FOREIGN_KEYS_SQL = """SELECT k.TABLE_NAME AS table_name, k.CONSTRAINT_NAME AS name, k.COLUMN_NAME AS column_name,
       k.REFERENCED_TABLE_SCHEMA AS ref_schema, k.REFERENCED_TABLE_NAME AS ref_table, k.REFERENCED_COLUMN_NAME AS ref_column,
       (k.REFERENCED_TABLE_SCHEMA = DATABASE()) AS same_database, r.DELETE_RULE AS on_delete, r.UPDATE_RULE AS on_update
FROM information_schema.KEY_COLUMN_USAGE k
JOIN information_schema.REFERENTIAL_CONSTRAINTS r ON r.CONSTRAINT_SCHEMA = k.CONSTRAINT_SCHEMA AND r.CONSTRAINT_NAME = k.CONSTRAINT_NAME AND r.TABLE_NAME = k.TABLE_NAME
WHERE k.TABLE_SCHEMA = DATABASE() AND k.REFERENCED_TABLE_NAME IS NOT NULL
ORDER BY k.TABLE_NAME, k.CONSTRAINT_NAME, k.ORDINAL_POSITION"""

ACCESS_IDENTITY_SQL = """SELECT CURRENT_USER() AS account, DATABASE() AS db, VERSION() AS version"""

#: The statements that give the account its privileges (``SHOW GRANTS`` of the current account).
ACCESS_GRANTS_SQL = "SHOW GRANTS"


def grants_using_sql(roles: list[str]) -> str:
    """The privileges of the account with the roles it holds applied (MySQL 8); ``roles`` are quoted ``role``@``host`` names."""
    return f"SHOW GRANTS FOR CURRENT_USER() USING {', '.join(roles)}"


def _target_name(row: CatalogRow) -> str:
    """The name a foreign key target has in the listing: bare in the current database, ``database.table`` elsewhere."""
    same = row.get("same_database") in (1, True, "1")
    return str(row["ref_table"]) if same else f"{row['ref_schema']}.{row['ref_table']}"


def relations_of(columns: list[CatalogRow], keys: list[CatalogRow], foreign_keys: list[CatalogRow]) -> DataExplorerRelationsResult:
    """Shapes the answers of the three relations queries.  Composite keys keep their order."""
    index_columns: dict[tuple[str, str], dict[str, Any]] = {}
    for row in keys:
        entry = index_columns.setdefault(
            (str(row["table_name"]), str(row["index_name"])),
            {"table": str(row["table_name"]), "unique": int(row["non_unique"]) == 0, "columns": []},
        )
        entry["columns"].append(str(row["column_name"]))
    primary: set[tuple[str, str]] = set()
    unique: set[tuple[str, str]] = set()
    for (_table, index), entry in index_columns.items():
        if index == "PRIMARY":
            primary.update((entry["table"], c) for c in entry["columns"])
        elif entry["unique"] and len(entry["columns"]) == 1:
            unique.add((entry["table"], entry["columns"][0]))
    grouped: dict[tuple[str, str], DataExplorerRelation] = {}
    foreign: set[tuple[str, str]] = set()
    for row in foreign_keys:
        table = str(row["table_name"])
        key = (table, str(row["name"]))
        relation = grouped.get(key)
        if relation is None:
            relation = DataExplorerRelation(
                name=str(row["name"]),
                from_=DataExplorerRelationEnd(object=table, fields=[]),
                to=DataExplorerRelationEnd(object=_target_name(row), fields=[]),
                on_delete=referential_rule_of(row.get("on_delete")),
                on_update=referential_rule_of(row.get("on_update")),
            )
            grouped[key] = relation
        relation.from_.fields.append(str(row["column_name"]))
        relation.to.fields.append(str(row["ref_column"]))
        foreign.add((table, str(row["column_name"])))
    objects: dict[str, DataExplorerRelationObject] = {}
    for row in columns:
        name = str(row["table_name"])
        obj = objects.get(name)
        if obj is None:
            obj = DataExplorerRelationObject(name=name, type="view" if "VIEW" in str(row["table_type"]) else "table", fields=[])
            objects[name] = obj
        if row.get("column_name") is None:
            continue
        column = str(row["column_name"])
        item = DataExplorerRelationField(name=column, type=str(row["column_type"]), nullable=row["is_nullable"] == "YES" and (name, column) not in primary)
        if (name, column) in primary:
            item.key = "primary"
        elif (name, column) in foreign:
            item.key = "foreign"
        elif (name, column) in unique:
            item.key = "unique"
        obj.fields.append(item)
    return DataExplorerRelationsResult(objects=list(objects.values()), relations=list(grouped.values()))


#: The privileges MySQL has on a table or view.  ``ALL PRIVILEGES`` stands for all of them.
TABLE_PRIVILEGES = ["select", "insert", "update", "delete", "create", "drop", "alter", "index", "references", "trigger", "create view", "show view"]

#: Privileges that make an account an administrator when granted on ``*.*``.
_ADMIN_PRIVILEGES = {
    "super", "create user", "shutdown", "file", "process", "reload", "grant option", "replication slave", "replication client",
    "create role", "drop role",
}


@dataclass
class ParsedGrant:
    """One privilege statement, read from a line of ``SHOW GRANTS``."""

    #: Lower-case privileges; ``all privileges`` stays as it is; column lists are cut off.
    privileges: list[str]
    #: Whether any privilege names columns (``SELECT (a, b)``): it does not count for the table.
    column_level: bool
    #: ``global``, ``database``, ``table`` or ``other``.
    scope_kind: str
    database: str = ""
    table: str = ""
    grant_option: bool = False


def _read_quoted(text: str, at: int) -> tuple[str, int] | None:
    """Reads one backtick-quoted name from ``text`` at ``at``: the name and the index after it, or ``None``."""
    if at >= len(text) or text[at] != "`":
        return None
    name = ""
    i = at + 1
    while i < len(text):
        if text[i] == "`":
            if i + 1 < len(text) and text[i + 1] == "`":
                name += "`"
                i += 2
                continue
            return name, i + 1
        name += text[i]
        i += 1
    return None


def _read_scope(text: str, at: int) -> tuple[list[str], int] | None:
    """Reads ```a`.`b```, ```a`.*`` or ``*.*`` at ``at``: its parts (``*`` or a name) and the index after it."""
    parts: list[str] = []
    i = at
    while True:
        if i < len(text) and text[i] == "*":
            parts.append("*")
            i += 1
        else:
            quoted = _read_quoted(text, i)
            if quoted is None:
                return None
            parts.append(quoted[0])
            i = quoted[1]
        if i < len(text) and text[i] == ".":
            i += 1
            continue
        return parts, i


def _split_privileges(text: str) -> list[str]:
    """Splits the privilege list at commas outside parentheses."""
    parts: list[str] = []
    depth = 0
    current = ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        parts.append(current.strip())
    return parts


_GRANT_HEAD = re.compile(r"^GRANT\s+([\s\S]*?)\s+ON\s+(TABLE\s+|FUNCTION\s+|PROCEDURE\s+)?", re.IGNORECASE)
_WITH_OPTION = re.compile(r"\sWITH\s+GRANT\s+OPTION\s*\Z", re.IGNORECASE)
_TO = re.compile(r"^\s+TO\s", re.IGNORECASE)
_COLUMN_LIST = re.compile(r"\s*\([\s\S]*\)\s*\Z")


def parse_grant(line: str) -> ParsedGrant | None:
    """Reads one line of ``SHOW GRANTS``: ``GRANT <privileges> ON <scope> TO <account> [WITH GRANT OPTION]``.  A line that is
    not a privilege grant (a role granted to the account: ``GRANT role TO account``, a ``PROXY`` grant, a routine grant) is
    ``None`` or of kind ``other``."""
    match = _GRANT_HEAD.match(line)
    if not match:
        return None
    with_option = bool(_WITH_OPTION.search(line))
    privileges: list[str] = []
    column_level = False
    for raw in _split_privileges(match.group(1)):
        if "(" in raw:
            column_level = True
        name = _COLUMN_LIST.sub("", raw).strip().lower()
        if name:
            privileges.append("all privileges" if name == "all" else name)
    is_routine = bool(match.group(2)) and not re.match(r"^TABLE", match.group(2), re.IGNORECASE)
    read = None if is_routine else _read_scope(line, match.end())
    parts = read[0] if read and _TO.match(line[read[1]:]) else None
    scope_kind, database, table = "other", "", ""
    if parts is not None and len(parts) == 2:
        if parts[0] == "*" and parts[1] == "*":
            scope_kind = "global"
        elif parts[1] == "*":
            scope_kind, database = "database", parts[0]
        elif parts[0] != "*":
            scope_kind, database, table = "table", parts[0], parts[1]
    return ParsedGrant(privileges, column_level, scope_kind, database, table, with_option or "grant option" in privileges)


def roles_of_grant(line: str) -> list[dict[str, str]]:
    """The roles a ``GRANT `r`@`%` TO `u`@`%``` line (a grant with no ``ON``) gives the account, each as a label and a quoted name pair."""
    match = re.match(r"^GRANT\s+([\s\S]*?)\s+TO\s+", line, re.IGNORECASE)
    if not match or re.search(r"\sON\s", match.group(1), re.IGNORECASE) or re.match(r"^\s*(PROXY)\b", match.group(1), re.IGNORECASE):
        return []
    found: list[dict[str, str]] = []
    text = match.group(1)
    i = 0
    while i < len(text):
        name = _read_quoted(text, i)
        if name is None:
            i += 1
            continue
        host = "%"
        end = name[1]
        if end < len(text) and text[end] == "@":
            host_part = _read_quoted(text, end + 1)
            if host_part is not None:
                host = host_part[0]
                end = host_part[1]
        found.append({"label": name[0] if host == "%" else f"{name[0]}@{host}", "quoted": f"{quote_ident(name[0])}@{quote_ident(host)}"})
        i = end
    return found


def _database_matches(pattern: str, database: str) -> bool:
    """A database name of a grant as a pattern: ``_`` and ``%`` are wildcards unless escaped with a backslash."""
    source = ""
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            i += 1
            source += re.escape(pattern[i])
        elif ch == "%":
            source += ".*"
        elif ch == "_":
            source += "."
        else:
            source += re.escape(ch)
        i += 1
    return re.fullmatch(source, database, re.IGNORECASE | re.DOTALL) is not None


def _table_verbs(privileges: list[str]) -> list[str]:
    """The table-level privileges a list of privileges stands for."""
    return list(TABLE_PRIVILEGES) if "all privileges" in privileges else [p for p in privileges if p in TABLE_PRIVILEGES]


def access_of(
    identity: CatalogRow | None,
    grants: list[str] | None,
    roles: list[str],
    objects: list[DataExplorerObject],
    notes: list[str],
    product: str | None = None,
) -> DataExplorerAccessResult:
    """The access answer from ``SHOW GRANTS``.  How the summary is decided: the grants are expanded per object, the effective
    privileges of a table being the union of the global (``*.*``), the database (``db.*``, a wildcard database name included)
    and the table grants that apply to it; a column-level grant counts for nothing.

    - read: ``all`` when the account holds ``select`` on ``*.*`` or on the whole database; ``some`` when it holds it only on
      tables (MySQL shows an account just the tables it may use, so a table grant cannot be called all); else ``none``.
    - write: ``all`` when ``*.*`` or the database grants insert, update and delete; ``some`` when any write privilege is
      granted anywhere (also on a table only); else ``none``.
    - ddl: ``yes`` when the applicable grants (global, this database, a table of it) include create, alter or drop.
    - admin: ``yes`` for ``ALL PRIVILEGES`` or SUPER, CREATE USER, SHUTDOWN, FILE, PROCESS, RELOAD, GRANT OPTION,
      REPLICATION or any ``..._ADMIN`` privilege on ``*.*``; else ``no``.
    - superuser: ``ALL PRIVILEGES`` on ``*.*``, or (MySQL 8 spells it out next to dynamic privileges) select, insert, update,
      delete, create, drop, alter and SUPER with the grant option on ``*.*``.

    A ``WITH GRANT OPTION`` shows as the verb ``grant option`` on the objects it covers."""
    account_text = str(identity["account"]) if identity else ""
    at = account_text.rfind("@")
    name = (account_text[:at] if at > 0 else account_text) if identity else "(unknown)"
    host = account_text[at + 1:] if identity and at > 0 else None
    database = str(identity["db"]) if identity and identity.get("db") is not None else None
    parsed = [g for g in (parse_grant(line) for line in (grants or [])) if g is not None and not g.column_level]
    known = grants is not None
    global_grants = [g for g in parsed if g.scope_kind == "global"]
    for_database = [g for g in parsed if g.scope_kind == "database" and database is not None and _database_matches(g.database, database)]
    table_grants = [g for g in parsed if g.scope_kind == "table" and database is not None and _database_matches(g.database, database)]

    items: list[DataExplorerAccessObject] = []
    for o in objects:
        applicable = [*global_grants, *for_database, *(g for g in table_grants if g.table.lower() == o.name.lower())]
        verbs = {v for g in applicable for v in _table_verbs(g.privileges)}
        privileges = [v for v in TABLE_PRIVILEGES if v in verbs]
        if any(g.grant_option for g in applicable):
            privileges.append("grant option")
        items.append(DataExplorerAccessObject(object=o.name, privileges=privileges))
    global_privileges = {p for g in global_grants for p in g.privileges}
    # MySQL 8 spells ALL PRIVILEGES out when the account also holds dynamic privileges: the static ones with SUPER and the grant option count as it
    global_all = "all privileges" in global_privileges or (
        all(v in global_privileges for v in ("select", "insert", "update", "delete", "create", "drop", "alter", "super"))
        and any(g.grant_option for g in global_grants)
    )
    broad = [v for g in [*global_grants, *for_database] for v in _table_verbs(g.privileges)]
    on_tables = [v for g in table_grants for v in _table_verbs(g.privileges)]
    write_verbs = ("insert", "update", "delete")
    # MySQL shows an account only the tables it has a privilege on, so the summary reasons with the scope of the grants
    if known:
        read = "all" if "select" in broad else "some" if "select" in on_tables else "none"
        if all(v in broad for v in write_verbs):
            write = "all"
        elif any(v in broad or v in on_tables for v in write_verbs):
            write = "some"
        else:
            write = "none"
    else:
        read, write = "unknown", "unknown"
    applicable_verbs = {*broad, *(v for g in table_grants for v in _table_verbs(g.privileges))}
    ddl = "unknown" if not known else "yes" if any(v in applicable_verbs for v in ("create", "alter", "drop")) else "no"
    if not known:
        admin = "unknown"
    elif global_all or any(g.grant_option for g in global_grants) or any(p in _ADMIN_PRIVILEGES or p.endswith("_admin") or p.endswith(" admin") for p in global_privileges):
        admin = "yes"
    else:
        admin = "no"
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(name=name, host=host or None, database=database or None, superuser=global_all if known else None),
        roles=roles if grants is not None else None,
        server=DataExplorerAccessServer(product=product or "MySQL", version=str(identity["version"]) if identity else ""),
        summary=DataExplorerAccessSummary(read=read, write=write, ddl=ddl, admin=admin),  # type: ignore[arg-type]
        objects=items,
        grants=grants,
        notes=notes,
    )
