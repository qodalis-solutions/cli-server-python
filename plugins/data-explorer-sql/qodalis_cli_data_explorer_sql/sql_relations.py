"""The SQLite relations and access reads of the data explorer provider: the three relations queries and the shaping of their
rows, and what the file system says about the database file.  Blocking code (``sqlite3``); the provider runs it in a thread."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Any

from qodalis_cli_server_abstractions import (
    DataExplorerRelation,
    DataExplorerRelationEnd,
    DataExplorerRelationField,
    DataExplorerRelationObject,
    DataExplorerRelationsResult,
)

# Tables, views and their visible columns, in one query (a table-valued pragma joined to the catalog).
RELATIONS_COLUMNS_SQL = r"""SELECT m.name AS table_name, m.type AS kind, c.name AS column_name, c.type AS data_type, c."notnull" AS not_null, c.pk AS pk
FROM sqlite_master m
LEFT JOIN pragma_table_xinfo(m.name) c ON c.hidden <> 1
WHERE m.type IN ('table', 'view') AND m.name NOT LIKE 'sqlite\_%' ESCAPE '\'
ORDER BY m.name, c.cid"""

RELATIONS_UNIQUE_SQL = r"""SELECT m.name AS table_name, il.name AS index_name, ii.name AS column_name
FROM sqlite_master m
JOIN pragma_index_list(m.name) il
JOIN pragma_index_info(il.name) ii
WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite\_%' ESCAPE '\' AND il."unique" = 1 AND il.partial = 0 AND il.origin <> 'pk'
ORDER BY m.name, il.name, ii.seqno"""

RELATIONS_FOREIGN_KEYS_SQL = r"""SELECT m.name AS table_name, f.id AS id, f.seq AS seq, f."table" AS ref_table, f."from" AS from_column, f."to" AS to_column,
       f.on_update AS on_update, f.on_delete AS on_delete
FROM sqlite_master m
JOIN pragma_foreign_key_list(m.name) f
WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite\_%' ESCAPE '\'
ORDER BY m.name, f.id, f.seq"""



def _rows(conn: sqlite3.Connection, text: str) -> list[dict[str, Any]]:
    cursor = conn.execute(text)
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def read_relation_rows(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Runs the three queries: ``columns``, ``unique`` (the columns of every unique index) and ``foreign_keys``."""
    return {
        "columns": _rows(conn, RELATIONS_COLUMNS_SQL),
        "unique": _rows(conn, RELATIONS_UNIQUE_SQL),
        "foreign_keys": _rows(conn, RELATIONS_FOREIGN_KEYS_SQL),
    }


def _rule(value: Any) -> str | None:
    text = str(value if value is not None else "").strip().lower()
    return text or None


def relations_of(rows: dict[str, list[dict[str, Any]]]) -> DataExplorerRelationsResult:
    """Shapes the rows.  A foreign key written without a target column points at the parent's primary key, found in the
    parent's column rows (in key order).  SQLite names no foreign key, so a relation has no ``name``."""
    columns = rows["columns"]

    def primary_of(table: str) -> list[str]:
        keyed = [c for c in columns if c["table_name"] == table and c["column_name"] is not None and (c["pk"] or 0) > 0]
        return [str(c["column_name"]) for c in sorted(keyed, key=lambda c: c["pk"] or 0)]

    primary = {(c["table_name"], c["column_name"]) for c in columns if c["column_name"] is not None and (c["pk"] or 0) > 0}
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for u in rows["unique"]:
        group = groups.setdefault((u["table_name"], u["index_name"]), {"table": u["table_name"], "columns": []})
        if u["column_name"] is not None:
            group["columns"].append(u["column_name"])
    unique = {(g["table"], g["columns"][0]) for g in groups.values() if len(g["columns"]) == 1}
    grouped: dict[tuple[str, int], DataExplorerRelation] = {}
    foreign: set[tuple[str, str]] = set()
    for fk in rows["foreign_keys"]:
        key = (fk["table_name"], fk["id"])
        relation = grouped.get(key)
        if relation is None:
            relation = DataExplorerRelation(
                from_=DataExplorerRelationEnd(object=fk["table_name"], fields=[]),
                to=DataExplorerRelationEnd(object=fk["ref_table"], fields=[]),
                on_delete=_rule(fk["on_delete"]),
                on_update=_rule(fk["on_update"]),
            )
            grouped[key] = relation
        relation.from_.fields.append(fk["from_column"])
        if fk["to_column"] is not None:
            relation.to.fields.append(fk["to_column"])
        else:
            parent = primary_of(fk["ref_table"])
            relation.to.fields.append(parent[fk["seq"]] if fk["seq"] < len(parent) else "")
        foreign.add((fk["table_name"], fk["from_column"]))
    objects: dict[str, DataExplorerRelationObject] = {}
    for row in columns:
        obj = objects.get(row["table_name"])
        if obj is None:
            obj = DataExplorerRelationObject(name=row["table_name"], type=row["kind"], fields=[])
            objects[row["table_name"]] = obj
        if row["column_name"] is None:
            continue
        ident = (row["table_name"], row["column_name"])
        item = DataExplorerRelationField(name=row["column_name"], type=row["data_type"] or "TEXT", nullable=row["not_null"] == 0 and ident not in primary)
        if ident in primary:
            item.key = "primary"
        elif ident in foreign:
            item.key = "foreign"
        elif ident in unique:
            item.key = "unique"
        obj.fields.append(item)
    return DataExplorerRelationsResult(objects=list(objects.values()), relations=list(grouped.values()))


@dataclass
class SqliteAccessFacts:
    """What the file system says about the database file."""

    #: The file's name, or ``:memory:``.
    name: str
    memory: bool
    exists: bool
    #: The process may write to the file (a file that does not exist yet counts as writable when its folder is).
    writable: bool
    version: str


def read_access_facts(conn: sqlite3.Connection, filename: str) -> SqliteAccessFacts:
    """Reads the file's facts and the engine's version."""
    memory = filename in (":memory:", "")
    exists = not memory and os.path.exists(filename)
    writable = memory
    if exists:
        writable = os.access(filename, os.W_OK)
    version = str(conn.execute("SELECT sqlite_version()").fetchone()[0])
    name = ":memory:" if memory else (os.path.basename(filename.replace("\\", "/")) or filename)
    return SqliteAccessFacts(name=name, memory=memory, exists=exists, writable=writable, version=version)
