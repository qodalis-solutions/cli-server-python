"""The tasks store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's connection: the tables
``QcliTasksProjects``, ``...Members``, ``...Statuses``, ... created by the migration source ``qcli-tasks`` (``1`` the tables of projects and tasks,
``2`` the reminder runs).  Times are ISO 8601 UTC text (fixed width, so they sort and compare as text), documents JSON text.  A list filters,
orders and pages in SQL, then reads the people and labels of its page in two more queries; the number of a new task is taken in its
transaction; a write that reads before it writes locks the rows it reads (spec section 16)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable, Optional

from qodalis_cli_databases import CliMigration, CodeSource, code_source, quote_ident, quote_table, table_exists
from qodalis_cli_databases.connection import CliSqlConnection, CliSqlSession
from qodalis_cli_databases.dialects import TRANSACTION
from qodalis_cli_databases.runner import CliMigrationDatabaseOptions, CliMigrationRunner, CliMigrationRunOptions
from qodalis_cli_server_abstractions import CliTableNameOptions, qcli_table_name

from .db_errors import is_deadlock, is_unique_violation
from .model import loose_name, plan_placement_async
from .ranks import rank_after, spread_ranks
from .store import KeyTakenError, PageRequest, Record, StatusGoneError, TasksStore

__all__ = ["SqlTasksStore", "TASKS_MIGRATION_SOURCE", "TASKS_TABLES", "like_escape", "table_names", "tasks_migrations"]

#: The migration source of the tasks tables.
TASKS_MIGRATION_SOURCE = "qcli-tasks"
#: Base names of the tables; the full name is the prefix (default ``Qcli``) + ``Tasks`` + this: ``QcliTasksProjects``, ...
TASKS_TABLES = ("Projects", "Members", "Statuses", "Labels", "Tasks", "Assignees", "TaskLabels", "Comments", "Activity", "Watchers", "Mentions", "ReminderRuns")

# ``source`` and ``sourceRef``: limits of 64 and 200 code points; SQL Server counts UTF-16 units, so twice as wide there.
# ``rank`` is compared and sorted by code unit in every database (a ranks' order is ASCII order).
_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(64)", "name": "varchar(200)", "source": "varchar(64)", "sourceRef": "varchar(200)", "title": "varchar(1200)",
                 "long": "text", "time": "varchar(30)", "int": "integer", "rank": 'varchar(100) COLLATE "C"'},
    "mysql": {"key": "varchar(64)", "short": "varchar(64)", "name": "varchar(200)", "source": "varchar(64)", "sourceRef": "varchar(200)", "title": "varchar(1200)",
              "long": "longtext", "time": "varchar(30)", "int": "int", "rank": "varchar(100) CHARACTER SET ascii COLLATE ascii_bin"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(64)", "name": "nvarchar(200)", "source": "nvarchar(128)", "sourceRef": "nvarchar(400)", "title": "nvarchar(1200)",
              "long": "nvarchar(max)", "time": "varchar(30)", "int": "int", "rank": "varchar(100) COLLATE Latin1_General_BIN2"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "name": "TEXT", "source": "TEXT", "sourceRef": "TEXT", "title": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER", "rank": "TEXT"},
}

_CHUNK = 400


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = CliTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qcli_table_name(f"Tasks{base}", options) for base in TASKS_TABLES}


async def _index_exists(db: CliSqlSession, table: str, index: str, schema: Optional[str]) -> bool:
    d = db.dialect
    if d == "postgres":
        rows = await db.query("SELECT 1 FROM pg_indexes WHERE indexname = ? AND tablename = ? AND schemaname = COALESCE(?, current_schema())", [index, table, schema])
    elif d == "mysql":
        rows = await db.query("SELECT 1 FROM information_schema.statistics WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?", [table, index])
    elif d == "mssql":
        rows = await db.query(
            "SELECT 1 AS x FROM sys.indexes i JOIN sys.tables t ON t.object_id = i.object_id JOIN sys.schemas s ON s.schema_id = t.schema_id "
            "WHERE i.name = ? AND t.name = ? AND s.name = COALESCE(?, SCHEMA_NAME())", [index, table, schema])
    else:
        rows = await db.query("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = ?", [index, table])
    return len(rows) > 0


async def _column_exists(db: CliSqlSession, table: str, column: str, schema: Optional[str]) -> bool:
    d = db.dialect
    if d == "postgres":
        rows = await db.query("SELECT 1 FROM information_schema.columns WHERE table_name = ? AND column_name = ? AND table_schema = COALESCE(?, current_schema())", [table, column, schema])
    elif d == "mysql":
        rows = await db.query("SELECT 1 FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name = ? AND column_name = ?", [table, column])
    elif d == "mssql":
        rows = await db.query("SELECT 1 AS x FROM information_schema.columns WHERE table_name = ? AND column_name = ? AND table_schema = COALESCE(?, SCHEMA_NAME())", [table, column, schema])
    else:
        rows = await db.query(f"SELECT 1 FROM pragma_table_info('{table}') WHERE name = ?", [column])
    return len(rows) > 0


class _Kit:
    """What the migrations share: the column types of the dialect, and a ``create`` that makes a table and its indexes one by one (a run that
    stopped halfway is completed by the next)."""

    def __init__(self, db: CliSqlSession, names: dict[str, str], schema: Optional[str]) -> None:
        self.db = db
        self.names = names
        self.schema = schema
        self.d = db.dialect
        self.t = _TYPES[self.d]

    def q(self, name: str) -> str:
        return quote_ident(self.d, name)

    def qt(self, base: str) -> str:
        return quote_table(self.d, self.names[base], self.schema)

    def col(self, name: str, kind: str, null: bool = False) -> str:
        return f"{self.q(name)} {self.t[kind]} {'NULL' if null else 'NOT NULL'}"

    def index(self, base: str, name: str, columns: list[str], unique: bool = False) -> tuple[str, str]:
        full = f"{'UX' if unique else 'IX'}_{self.names[base]}_{name}"
        return full, f"CREATE {'UNIQUE ' if unique else ''}INDEX {self.q(full)} ON {self.qt(base)} ({', '.join(self.q(c) for c in columns)})"

    async def create(self, base: str, columns: list[str], primary_key: list[str], indexes: Optional[list[tuple[str, str]]] = None) -> None:
        table = self.names[base]
        if not await table_exists(self.db, table, self.schema):
            stamps = [self.col("CreatedAt", "time"), self.col("UpdatedAt", "time")]
            pk = f"CONSTRAINT {self.q('PK_' + table)} PRIMARY KEY ({', '.join(self.q(k) for k in primary_key)})"
            await self.db.exec(f"CREATE TABLE {self.qt(base)} ({', '.join(columns + stamps + [pk])})")
        for name, sql in indexes or []:
            if not await _index_exists(self.db, table, name, self.schema):
                await self.db.exec(sql)


def tasks_migrations(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> CodeSource:
    """The tasks tables as migrations (source ``qcli-tasks``: ``1`` the tables of projects and tasks, ``2`` the reminder runs, ``3`` source references of
    tasks and comments and memberships by subject)."""
    names = table_names(table_prefix, schema, tables)

    def drop_tables(bases: list[str]) -> Callable[[CliSqlSession], Any]:
        async def down(db: CliSqlSession) -> None:
            for base in reversed(bases):
                if await table_exists(db, names[base], schema):
                    await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

        return down

    async def up_tables(db: CliSqlSession) -> None:
        k = _Kit(db, names, schema)
        col, index = k.col, k.index
        await k.create("Projects", [col("Id", "key"), col("Key", "short"), col("Name", "name"), col("Description", "long"), col("Private", "int"), col("ArchivedAt", "time", True),
                                    col("NextNumber", "int"), col("Version", "int")], ["Id"], [index("Projects", "Key", ["Key"], True)])
        await k.create("Members", [col("ProjectId", "key"), col("Kind", "short"), col("SubjectId", "name"), col("Role", "short")], ["ProjectId", "Kind", "SubjectId"])
        await k.create("Statuses", [col("Id", "key"), col("ProjectId", "key"), col("Name", "name"), col("Category", "short"), col("Position", "int"), col("Color", "short", True)],
                       ["Id"], [index("Statuses", "ProjectId_Position", ["ProjectId", "Position"])])
        await k.create("Labels", [col("Id", "key"), col("ProjectId", "key"), col("Name", "name"), col("Color", "short", True)], ["Id"],
                       [index("Labels", "ProjectId_Name", ["ProjectId", "Name"], True)])
        await k.create("Tasks", [
            col("Id", "key"), col("ProjectId", "key"), col("Number", "int"), col("Title", "title"), col("Description", "long"), col("StatusId", "key"), col("Priority", "short"),
            col("ReporterId", "key", True), col("ParentId", "key", True), col("DueAt", "time", True), col("StartAt", "time", True), col("Rank", "rank"), col("CompletedAt", "time", True),
            col("Version", "int"), col("Source", "source", True), col("SourceRef", "sourceRef", True), col("DeletedAt", "time", True),
        ], ["Id"], [
            index("Tasks", "ProjectId_Number", ["ProjectId", "Number"], True), index("Tasks", "StatusId_Rank", ["StatusId", "Rank"]),
            index("Tasks", "ProjectId_StatusId", ["ProjectId", "StatusId"]), index("Tasks", "ParentId", ["ParentId"]), index("Tasks", "DeletedAt", ["DeletedAt"]),
            index("Tasks", "ReporterId", ["ReporterId"]), index("Tasks", "DueAt", ["DueAt"]),
        ])
        await k.create("Assignees", [col("TaskId", "key"), col("UserId", "key")], ["TaskId", "UserId"], [index("Assignees", "UserId", ["UserId"])])
        await k.create("TaskLabels", [col("TaskId", "key"), col("LabelId", "key")], ["TaskId", "LabelId"], [index("TaskLabels", "LabelId", ["LabelId"])])
        await k.create("Comments", [col("Id", "key"), col("TaskId", "key"), col("AuthorId", "key"), col("Body", "long"), col("EditedAt", "time", True), col("DeletedAt", "time", True)],
                       ["Id"], [index("Comments", "TaskId_CreatedAt", ["TaskId", "CreatedAt"])])
        await k.create("Activity", [col("Id", "key"), col("TaskId", "key"), col("ActorId", "key"), col("At", "time"), col("Kind", "short"), col("Field", "short", True),
                                    col("From", "long", True), col("To", "long", True)], ["Id"], [index("Activity", "TaskId_At", ["TaskId", "At"])])
        await k.create("Watchers", [col("TaskId", "key"), col("UserId", "key")], ["TaskId", "UserId"], [index("Watchers", "UserId", ["UserId"])])
        await k.create("Mentions", [col("Id", "key"), col("TaskId", "key"), col("CommentId", "key", True), col("UserId", "key"), col("ById", "key"), col("At", "time"),
                                    col("ReadAt", "time", True)], ["Id"], [index("Mentions", "UserId_ReadAt", ["UserId", "ReadAt"]), index("Mentions", "TaskId", ["TaskId"])])

    async def up_reminder_runs(db: CliSqlSession) -> None:
        # One row per day the daily reminders ran (spec section 17): the copy of the server whose insert succeeds sends them
        k = _Kit(db, names, schema)
        await k.create("ReminderRuns", [k.col("Day", "short"), k.col("StartedAt", "time")], ["Day"])

    async def up_flow_steps(db: CliSqlSession) -> None:
        # Flows and tasks together (spec section 19.1): a task a step of a flow made is found again by ``(Source, SourceRef)`` so a retried step makes it once;
        # the comment of a step carries the same key; the memberships of a flow are read by subject (a flow's projects)
        k = _Kit(db, names, schema)
        d = db.dialect
        # SQL Server has no COLUMN keyword in ADD; a run that stopped halfway has the column already
        if not await _column_exists(db, names["Comments"], "SourceRef", schema):
            await db.exec(f"ALTER TABLE {k.qt('Comments')} ADD {'' if d == 'mssql' else 'COLUMN '}{k.q('SourceRef')} {k.t['sourceRef']} NULL")
        for base, name, columns in (("Tasks", "Source_SourceRef", ["Source", "SourceRef"]), ("Comments", "TaskId_SourceRef", ["TaskId", "SourceRef"]), ("Members", "Kind_SubjectId", ["Kind", "SubjectId"])):
            full, sql = k.index(base, name, columns)
            if not await _index_exists(db, names[base], full, schema):
                await db.exec(sql)

    async def down_flow_steps(db: CliSqlSession) -> None:
        d = db.dialect
        for base, name in (("Tasks", "Source_SourceRef"), ("Comments", "TaskId_SourceRef"), ("Members", "Kind_SubjectId")):
            full = f"IX_{names[base]}_{name}"
            if await _index_exists(db, names[base], full, schema):
                await db.exec(f"DROP INDEX {quote_ident(d, full)} ON {quote_table(d, names[base], schema)}" if d in ("mysql", "mssql") else f"DROP INDEX {quote_ident(d, full)}")
        if await _column_exists(db, names["Comments"], "SourceRef", schema):
            await db.exec(f"ALTER TABLE {quote_table(d, names['Comments'], schema)} DROP COLUMN {quote_ident(d, 'SourceRef')}")

    return code_source(TASKS_MIGRATION_SOURCE, [
        CliMigration(id="1", name="tasks tables", up=up_tables, down=drop_tables([b for b in TASKS_TABLES if b != "ReminderRuns"])),
        CliMigration(id="2", name="reminder runs", up=up_reminder_runs, down=drop_tables(["ReminderRuns"])),
        CliMigration(id="3", name="flow steps: source references and memberships by subject", up=up_flow_steps, down=down_flow_steps),
    ])


# -- value helpers ---------------------------------------------------------------------------------------------------------

def _str(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _num(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _bit(v: Any) -> int:
    return 1 if v else 0


def _json(v: Any) -> Any:
    try:
        return None if v is None else json.loads(str(v))
    except ValueError:
        return None


def _stringify(v: Any) -> Optional[str]:
    return None if v is None else json.dumps(v, ensure_ascii=False)


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def like_escape(text: str) -> str:
    """``!`` is the escape character in every dialect (a backslash is one in some and a literal in others); ``[`` too, for SQL Server, where it
    opens a character class."""
    return "".join("!" + c if c in "!%_[" else c for c in text)


def _chunks(items: list[Any], size: int = _CHUNK) -> list[list[Any]]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def _unique(items: list[Any]) -> list[Any]:
    return list(dict.fromkeys(items))


def _paging(dialect: str, paging: Optional[PageRequest]) -> tuple[str, list[int]]:
    paging = paging or PageRequest()
    if dialect == "mssql":
        return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [paging.skip, paging.size]
    return " LIMIT ? OFFSET ?", [paging.size, paging.skip]


def _limit(dialect: str, n: int) -> tuple[str, list[int]]:
    return _paging(dialect, PageRequest(1, n, 0))


def _lock(dialect: str) -> tuple[str, str]:
    """A row lock for a statement that reads before it writes (SQLite serializes writers): ``(hint, suffix)``."""
    return (" WITH (UPDLOCK, HOLDLOCK)" if dialect == "mssql" else "", " FOR UPDATE" if dialect in ("postgres", "mysql") else "")


_PROJECT_COLUMNS = ("Id", "Key", "Name", "Description", "Private", "ArchivedAt", "NextNumber", "Version", "CreatedAt", "UpdatedAt")
_TASK_ROW_COLUMNS = ("Id", "ProjectId", "Number", "Title", "StatusId", "Priority", "ReporterId", "ParentId", "DueAt", "StartAt", "Rank", "CompletedAt", "Version", "Source",
                     "SourceRef", "DeletedAt", "CreatedAt", "UpdatedAt")
_STATUS_COLUMNS = ("Id", "ProjectId", "Name", "Category", "Position", "Color")
_COMMENT_COLUMNS = ("Id", "TaskId", "AuthorId", "Body", "EditedAt", "DeletedAt", "CreatedAt", "UpdatedAt", "SourceRef")
_TASK_COLUMN_OF = {"title": "Title", "description": "Description", "statusId": "StatusId", "priority": "Priority", "parentId": "ParentId", "dueAt": "DueAt", "startAt": "StartAt",
                   "rank": "Rank", "completedAt": "CompletedAt"}


class _Ctx:
    """The session of a statement or transaction, with the quoting of its dialect."""

    def __init__(self, db: CliSqlSession, names: dict[str, str], schema: Optional[str]) -> None:
        self.db = db
        self._names = names
        self._schema = schema

    def t(self, base: str) -> str:
        return quote_table(self.db.dialect, self._names[base], self._schema)

    def q(self, name: str) -> str:
        return quote_ident(self.db.dialect, name)

    def cols(self, names: tuple[str, ...] | list[str], alias: Optional[str] = None) -> str:
        return ", ".join(f"{alias}.{self.q(n)}" if alias else self.q(n) for n in names)


def _weight(q: Callable[[str], str]) -> str:
    return f"CASE t.{q('Priority')} WHEN 'urgent' THEN 4 WHEN 'high' THEN 3 WHEN 'medium' THEN 2 WHEN 'low' THEN 1 ELSE 0 END"


def _scope(c: _Ctx, scope: Record, p: str = "p") -> tuple[str, list[Any]]:
    """The scope as a condition on the project aliased ``p``."""
    if scope.get("all"):
        return "1 = 1", []
    q = c.q
    # ``membersOnly``: a public project is not seen either, only the ones that list the subject (a flow)
    open_ = "" if scope.get("membersOnly") else f"{p}.{q('Private')} = 0 OR "
    groups = [g.lower() for g in scope.get("groups") or []]
    member = f"(m.{q('Kind')} = 'user' AND m.{q('SubjectId')} = ?)"
    if groups:
        member += f" OR (m.{q('Kind')} = 'group' AND LOWER(m.{q('SubjectId')}) IN ({_marks(len(groups))}))"
    sql = f"({open_}EXISTS (SELECT 1 FROM {c.t('Members')} m WHERE m.{q('ProjectId')} = {p}.{q('Id')} AND ({member})))"
    return sql, [scope["userId"], *groups]


# -- mapping ---------------------------------------------------------------------------------------------------------------

def _project(r: Record) -> Record:
    return {"id": str(r["Id"]), "key": str(r["Key"]), "name": str(r["Name"]), "description": str(r["Description"] if r.get("Description") is not None else ""),
            "private": _num(r["Private"]) == 1, "archivedAt": _str(r.get("ArchivedAt")), "nextNumber": _num(r["NextNumber"]), "version": _num(r["Version"]),
            "createdAt": str(r["CreatedAt"]), "updatedAt": str(r["UpdatedAt"])}


def _status(r: Record) -> Record:
    return {"id": str(r["Id"]), "projectId": str(r["ProjectId"]), "name": str(r["Name"]), "category": str(r["Category"]), "position": _num(r["Position"]), "color": _str(r.get("Color"))}


def _label(r: Record) -> Record:
    return {"id": str(r["Id"]), "projectId": str(r["ProjectId"]), "name": str(r["Name"]), "color": _str(r.get("Color"))}


def _member(r: Record) -> Record:
    return {"projectId": str(r["ProjectId"]), "kind": str(r["Kind"]), "subjectId": str(r["SubjectId"]), "role": str(r["Role"])}


def _task_row(r: Record) -> Record:
    return {"id": str(r["Id"]), "projectId": str(r["ProjectId"]), "number": _num(r["Number"]), "title": str(r["Title"]), "statusId": str(r["StatusId"]), "priority": str(r["Priority"]),
            "reporterId": _str(r.get("ReporterId")), "parentId": _str(r.get("ParentId")), "dueAt": _str(r.get("DueAt")), "startAt": _str(r.get("StartAt")), "rank": str(r["Rank"]),
            "completedAt": _str(r.get("CompletedAt")), "version": _num(r["Version"]), "source": _str(r.get("Source")), "sourceRef": _str(r.get("SourceRef")),
            "deletedAt": _str(r.get("DeletedAt")), "createdAt": str(r["CreatedAt"]), "updatedAt": str(r["UpdatedAt"]), "assignees": [], "labels": []}


def _comment(r: Record) -> Record:
    return {"id": str(r["Id"]), "taskId": str(r["TaskId"]), "authorId": str(r["AuthorId"]), "body": str(r["Body"] if r.get("Body") is not None else ""),
            "editedAt": _str(r.get("EditedAt")), "deletedAt": _str(r.get("DeletedAt")), "createdAt": str(r["CreatedAt"]), "updatedAt": str(r["UpdatedAt"]),
            "sourceRef": _str(r.get("SourceRef"))}


async def _hydrate(c: _Ctx, tasks: list[Record]) -> list[Record]:
    """Fills the assignees and labels of the tasks: two queries for all of them."""
    if not tasks:
        return tasks
    q = c.q
    by_id = {t["id"]: t for t in tasks}
    for ids in _chunks(list(by_id)):
        for r in await c.db.query(f"SELECT {q('TaskId')}, {q('UserId')} FROM {c.t('Assignees')} WHERE {q('TaskId')} IN ({_marks(len(ids))}) ORDER BY {q('CreatedAt')}, {q('UserId')}", ids):
            by_id[str(r["TaskId"])]["assignees"].append(str(r["UserId"]))
        for r in await c.db.query(f"SELECT {q('TaskId')}, {q('LabelId')} FROM {c.t('TaskLabels')} WHERE {q('TaskId')} IN ({_marks(len(ids))}) ORDER BY {q('CreatedAt')}, {q('LabelId')}", ids):
            by_id[str(r["TaskId"])]["labels"].append(str(r["LabelId"]))
    return tasks


def _row_select(c: _Ctx) -> str:
    q = c.q
    return (f"{c.cols(_TASK_ROW_COLUMNS, 't')}, (SELECT COUNT(*) FROM {c.t('Tasks')} s WHERE s.{q('ParentId')} = t.{q('Id')} AND s.{q('DeletedAt')} IS NULL) AS {q('SubtaskCount')}, "
            f"(SELECT pt.{q('Number')} FROM {c.t('Tasks')} pt WHERE pt.{q('Id')} = t.{q('ParentId')}) AS {q('ParentNumber')}")


def _as_row(r: Record) -> Record:
    return {**_task_row(r), "subtaskCount": _num(r.get("SubtaskCount")), "parentNumber": None if r.get("ParentNumber") is None else _num(r["ParentNumber"])}


async def _rows(c: _Ctx, sql: str, params: list[Any]) -> list[Record]:
    return await _hydrate(c, [_as_row(r) for r in await c.db.query(sql, params)])


async def _full_task(c: _Ctx, where: str, params: list[Any]) -> Optional[Record]:
    rows = await c.db.query(f"SELECT {c.cols([*_TASK_ROW_COLUMNS, 'Description'], 't')} FROM {c.t('Tasks')} t WHERE {where}", params)
    if not rows:
        return None
    return (await _hydrate(c, [{**_task_row(rows[0]), "description": str(rows[0]["Description"] if rows[0].get("Description") is not None else "")}]))[0]


async def _lock_status(c: _Ctx, status_id: str, project_id: str) -> bool:
    """Whether the status exists in the project, read with its row locked until the transaction ends (a delete of the status waits for this write,
    and the other way round)."""
    hint, suffix = _lock(c.db.dialect)
    q = c.q
    rows = await c.db.query(f"SELECT {q('Id')} FROM {c.t('Statuses')}{hint} WHERE {q('Id')} = ? AND {q('ProjectId')} = ?{suffix}", [status_id, project_id])
    return len(rows) > 0


async def _lock_status_row(c: _Ctx, status_id: str) -> None:
    """Locks the status row (when it exists) as the first statement of a transaction that plans ranks in its column: a plain read before the lock
    would fix the snapshot of a MySQL REPEATABLE READ transaction, and the neighbours read afterwards would be old."""
    hint, suffix = _lock(c.db.dialect)
    await c.db.query(f"SELECT {c.q('Id')} FROM {c.t('Statuses')}{hint} WHERE {c.q('Id')} = ?{suffix}", [status_id])


async def _write_activity(c: _Ctx, items: list[Record], now: str) -> None:
    cols = ["Id", "TaskId", "ActorId", "At", "Kind", "Field", "From", "To", "CreatedAt", "UpdatedAt"]
    for a in items:
        await c.db.query(f"INSERT INTO {c.t('Activity')} ({', '.join(c.q(n) for n in cols)}) VALUES ({_marks(len(cols))})",
                         [a["id"], a["taskId"], a["actorId"], a["at"], a["kind"], a.get("field"), _stringify(a.get("from")), _stringify(a.get("to")), now, now])


async def _write_mentions(c: _Ctx, items: list[Record], now: str) -> None:
    cols = ["Id", "TaskId", "CommentId", "UserId", "ById", "At", "ReadAt", "CreatedAt", "UpdatedAt"]
    for m in items:
        await c.db.query(f"INSERT INTO {c.t('Mentions')} ({', '.join(c.q(n) for n in cols)}) VALUES ({_marks(len(cols))})",
                         [m["id"], m["taskId"], m.get("commentId"), m["userId"], m["byId"], m["at"], m.get("readAt"), now, now])


async def _write_watchers(c: _Ctx, task_id: str, user_ids: list[str], now: str) -> None:
    """Adds the watchers that are not there yet; two writers adding the same person both succeed (the insert itself skips a row that exists, so no
    primary key error aborts a PostgreSQL transaction)."""
    q, d = c.q, c.db.dialect
    cols = ", ".join(q(n) for n in ("TaskId", "UserId", "CreatedAt", "UpdatedAt"))
    for user_id in _unique(list(user_ids)):
        params: list[Any] = [task_id, user_id, now, now]
        if d == "mssql":
            sql = (f"INSERT INTO {c.t('Watchers')} ({cols}) SELECT ?, ?, ?, ? WHERE NOT EXISTS "
                   f"(SELECT 1 FROM {c.t('Watchers')} WITH (UPDLOCK, HOLDLOCK) WHERE {q('TaskId')} = ? AND {q('UserId')} = ?)")
            params += [task_id, user_id]
        elif d == "mysql":
            sql = f"INSERT INTO {c.t('Watchers')} ({cols}) VALUES (?, ?, ?, ?) ON DUPLICATE KEY UPDATE {q('TaskId')} = {q('TaskId')}"
        else:
            sql = f"INSERT INTO {c.t('Watchers')} ({cols}) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING"
        await c.db.query(sql, params)


async def _write_links(c: _Ctx, table: str, column: str, task_id: str, ids: list[str], now: str) -> None:
    q = c.q
    await c.db.query(f"DELETE FROM {c.t(table)} WHERE {q('TaskId')} = ?", [task_id])
    for i in ids:
        await c.db.query(f"INSERT INTO {c.t(table)} ({', '.join(q(n) for n in ('TaskId', column, 'CreatedAt', 'UpdatedAt'))}) VALUES (?, ?, ?, ?)", [task_id, i, now, now])


async def _window_of(c: _Ctx, status_id: str, exclude_id: Optional[str], before: Optional[str], after: Optional[str]) -> Record:
    """What a move needs to know of the target status, read on the connection of the caller (inside a write transaction or alone)."""
    q = c.q
    base = f"FROM {c.t('Tasks')} WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL AND {q('Id')} <> ?"
    exclude = exclude_id or ""
    one_sql, one_params = _limit(c.db.dialect, 1)

    def anchor(r: Optional[Record]) -> Optional[Record]:
        return {"id": str(r["Id"]), "rank": str(r["Rank"])} if r else None

    async def read(extra: str, params: list[Any], order: str) -> Optional[Record]:
        rows = await c.db.query(f"SELECT {q('Id')}, {q('Rank')} {base}{extra} ORDER BY {q('Rank')} {order}, {q('Id')} {order}{one_sql}", [status_id, exclude, *params, *one_params])
        return anchor(rows[0] if rows else None)

    async def find(id_: str) -> Optional[Record]:
        rows = await c.db.query(f"SELECT {q('Id')}, {q('Rank')} {base} AND {q('Id')} = ?", [status_id, exclude, id_])
        return anchor(rows[0] if rows else None)

    window: Record = {"last": await read("", [], "DESC")}
    if before:
        a = await find(before)
        if a:
            window["before"] = {"anchor": a, "prev": await read(f" AND ({q('Rank')} < ? OR ({q('Rank')} = ? AND {q('Id')} < ?))", [a["rank"], a["rank"], a["id"]], "DESC")}
    if after:
        a = await find(after)
        if a:
            window["after"] = {"anchor": a, "next": await read(f" AND ({q('Rank')} > ? OR ({q('Rank')} = ? AND {q('Id')} > ?))", [a["rank"], a["rank"], a["id"]], "ASC")}
    return window


async def _renumber(c: _Ctx, status_id: str, now: str, own: bool = True) -> None:
    q = c.q

    async def run() -> None:
        rows = await c.db.query(f"SELECT {q('Id')} FROM {c.t('Tasks')} WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL ORDER BY {q('Rank')}, {q('Id')}", [status_id])
        ranks = spread_ranks(len(rows))
        for i, r in enumerate(rows):
            await c.db.query(f"UPDATE {c.t('Tasks')} SET {q('Rank')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ?", [ranks[i], now, str(r["Id"])])

    if not own:
        await run()
        return
    tx = TRANSACTION[c.db.dialect]
    await c.db.exec(tx["begin"])
    try:
        await _lock_status_row(c, status_id)
        await run()
        await c.db.exec(tx["commit"])
    except BaseException:
        try:
            await c.db.exec(tx["rollback"])
        except Exception:  # noqa: BLE001 - the original error wins
            pass
        raise


def _my_work_from(c: _Ctx, kind: str, query: Record) -> tuple[str, list[Any], str, list[Any]]:
    """The tasks of one kind of My work: the FROM and WHERE (``t``, ``p``, ``st`` joined), its parameters, the time column of a mention and its parameters."""
    q, t = c.q, c.t
    scope_sql, scope_params = _scope(c, query["scope"])
    joins = f"FROM {t('Tasks')} t JOIN {t('Projects')} p ON p.{q('Id')} = t.{q('ProjectId')} JOIN {t('Statuses')} st ON st.{q('Id')} = t.{q('StatusId')}"
    open_ = f"t.{q('DeletedAt')} IS NULL AND st.{q('Category')} <> 'done' AND p.{q('ArchivedAt')} IS NULL AND {scope_sql}"
    assigned = f"EXISTS (SELECT 1 FROM {t('Assignees')} a WHERE a.{q('TaskId')} = t.{q('Id')} AND a.{q('UserId')} = ?)"
    created = "t." + q("CreatedAt")
    if kind == "assigned":
        return f"{joins} WHERE {open_} AND {assigned}", [*scope_params, query["userId"]], created, []
    if kind == "due":
        return f"{joins} WHERE {open_} AND {assigned} AND t.{q('DueAt')} IS NOT NULL AND t.{q('DueAt')} < ?", [*scope_params, query["userId"], query["dueBefore"]], created, []
    if kind == "watching":
        return (f"{joins} WHERE {open_} AND EXISTS (SELECT 1 FROM {t('Watchers')} w WHERE w.{q('TaskId')} = t.{q('Id')} AND w.{q('UserId')} = ?)",
                [*scope_params, query["userId"]], created, [])
    unread = f"FROM {t('Mentions')} m WHERE m.{q('TaskId')} = t.{q('Id')} AND m.{q('UserId')} = ? AND m.{q('ReadAt')} IS NULL"
    return (f"{joins} WHERE t.{q('DeletedAt')} IS NULL AND {scope_sql} AND EXISTS (SELECT 1 {unread})", [*scope_params, query["userId"]],
            f"(SELECT MAX(m.{q('At')}) {unread})", [query["userId"]])


class SqlTasksStore(TasksStore):
    """:meth:`ready` applies the migration source ``qcli-tasks`` (or let the databases plugin apply it: ``store.migration_source``).
    ``history``: the migration history tables when they are not named like the tasks tables (``{table_prefix, schema, tables}``)."""

    kind = "sql"

    def __init__(self, connection: CliSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None,
                 history: Optional[dict[str, Any]] = None, runner: Optional[CliMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = tasks_migrations(table_prefix, schema, tables)
        self._runner = runner
        self._history = history if history is not None else {"table_prefix": table_prefix, "schema": schema}
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            if self._runner is None:
                h = self._history
                runner = CliMigrationRunner("tasks", CliMigrationDatabaseOptions(self.connection, table_prefix=h.get("table_prefix"), schema=h.get("schema"), tables=dict(h.get("tables") or {})))
            else:
                runner = CliMigrationRunner(self._runner.name, self._runner.options)
            runner.add_source(self.migration_source)
            run = await runner.up(CliMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"tasks schema: {getattr(run, 'error', '')}")
            self._ready = True

    async def close(self) -> None:
        return None

    async def _session(self, fn: Callable[[_Ctx], Any]) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(_Ctx(db, self.names, self.schema))

    async def _tx(self, fn: Callable[[_Ctx], Any]) -> Any:
        async def inner(c: _Ctx) -> Any:
            tx = TRANSACTION[c.db.dialect]
            await c.db.exec(tx["begin"])
            try:
                result = await fn(c)
                await c.db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await c.db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

        # A deadlock or serialization failure rolled the transaction back (two writes took the same rows in another order): run it again, a few times
        for attempt in range(4):
            try:
                return await self._session(inner)
            except Exception as err:  # noqa: BLE001
                if attempt == 3 or not is_deadlock(err):
                    raise
                await asyncio.sleep(0.05 * (attempt + 1))

    # ------------------------------------------------------------------ projects

    async def create_project(self, project: Record, statuses: list[Record], members: list[Record]) -> None:
        async def go(c: _Ctx) -> None:
            q, t, db = c.q, c.t, c.db
            await db.query(f"INSERT INTO {t('Projects')} ({c.cols(_PROJECT_COLUMNS)}) VALUES ({_marks(len(_PROJECT_COLUMNS))})",
                           [project["id"], project["key"], project["name"], project["description"], _bit(project["private"]), project["archivedAt"], project["nextNumber"],
                            project["version"], project["createdAt"], project["updatedAt"]])
            cols = ["Id", "ProjectId", "Name", "Category", "Position", "Color", "CreatedAt", "UpdatedAt"]
            for s in statuses:
                await db.query(f"INSERT INTO {t('Statuses')} ({', '.join(q(n) for n in cols)}) VALUES ({_marks(len(cols))})",
                               [s["id"], s["projectId"], s["name"], s["category"], s["position"], s.get("color"), project["createdAt"], project["createdAt"]])
            mcols = ["ProjectId", "Kind", "SubjectId", "Role", "CreatedAt", "UpdatedAt"]
            for m in members:
                await db.query(f"INSERT INTO {t('Members')} ({', '.join(q(n) for n in mcols)}) VALUES ({_marks(len(mcols))})",
                               [m["projectId"], m["kind"], m["subjectId"], m["role"], project["createdAt"], project["createdAt"]])

        try:
            await self._tx(go)
        except Exception as err:
            if is_unique_violation(err):
                # A key taken is the one unique index that a caller can hit; a repeated id is a bug and stays an error
                taken = await self.get_project({"key": project["key"]})
                if taken and taken["id"] != project["id"]:
                    raise KeyTakenError(project["key"]) from err
            raise

    async def get_project(self, by: Record) -> Optional[Record]:
        async def go(c: _Ctx) -> Optional[Record]:
            column = "Id" if "id" in by else "Key"
            rows = await c.db.query(f"SELECT {c.cols(_PROJECT_COLUMNS)} FROM {c.t('Projects')} WHERE {c.q(column)} = ?", [by["id"] if "id" in by else by["key"]])
            # A key is compared exactly: SQL Server and MySQL compare text case-insensitively by default, so ``demo`` would find ``DEMO``
            found = next((r for r in rows if "id" in by or str(r["Key"]) == by["key"]), None)
            return _project(found) if found else None

        return await self._session(go)

    async def get_projects(self, ids: list[str]) -> list[Record]:
        if not ids:
            return []

        async def go(c: _Ctx) -> list[Record]:
            out: list[Record] = []
            for part in _chunks(_unique(ids)):
                out += [_project(r) for r in await c.db.query(f"SELECT {c.cols(_PROJECT_COLUMNS)} FROM {c.t('Projects')} WHERE {c.q('Id')} IN ({_marks(len(part))})", part)]
            return out

        return await self._session(go)

    async def list_projects(self, query: Record) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            where: list[str] = []
            params: list[Any] = []
            if query.get("archived") == "true":
                where.append(f"p.{q('ArchivedAt')} IS NOT NULL")
            elif query.get("archived") == "false":
                where.append(f"p.{q('ArchivedAt')} IS NULL")
            scope_sql, scope_params = _scope(c, query["scope"])
            where.append(scope_sql)
            params += scope_params
            text = (query.get("q") or "").strip()
            if text:
                like = f"%{like_escape(text.lower())}%"
                where.append(f"(LOWER(p.{q('Name')}) LIKE ? ESCAPE '!' OR LOWER(p.{q('Key')}) LIKE ? ESCAPE '!' OR LOWER(p.{q('Description')}) LIKE ? ESCAPE '!')")
                params += [like, like, like]
            clause = " WHERE " + " AND ".join(where)
            total = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Projects')} p{clause}", params))[0]["N"])
            p_sql, p_params = _paging(db.dialect, query.get("paging"))
            rows = await db.query(
                f"SELECT {c.cols(_PROJECT_COLUMNS, 'p')}, (SELECT COUNT(*) FROM {t('Tasks')} x WHERE x.{q('ProjectId')} = p.{q('Id')} AND x.{q('DeletedAt')} IS NULL) AS {q('TaskCount')}, "
                f"(SELECT COUNT(*) FROM {t('Tasks')} x JOIN {t('Statuses')} s ON s.{q('Id')} = x.{q('StatusId')} WHERE x.{q('ProjectId')} = p.{q('Id')} AND x.{q('DeletedAt')} IS NULL "
                f"AND s.{q('Category')} <> 'done') AS {q('OpenCount')} FROM {t('Projects')} p{clause} ORDER BY LOWER(p.{q('Name')}), p.{q('Id')}{p_sql}", [*params, *p_params])
            return {"total": total, "items": [{**_project(r), "taskCount": _num(r["TaskCount"]), "openCount": _num(r["OpenCount"])} for r in rows]}

        return await self._session(go)

    async def update_project(self, id: str, expected_version: Optional[int], patch: Record, now: str) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            hint, suffix = _lock(db.dialect)
            rows = await db.query(f"SELECT {c.cols(_PROJECT_COLUMNS)} FROM {t('Projects')}{hint} WHERE {q('Id')} = ?{suffix}", [id])
            if not rows:
                return {"ok": False, "reason": "not_found"}
            current = _project(rows[0])
            if expected_version is not None and current["version"] != expected_version:
                return {"ok": False, "reason": "conflict", "current": current}
            nxt = {**current, **{k: v for k, v in patch.items() if k in ("name", "description", "private", "archivedAt")}, "version": current["version"] + 1, "updatedAt": now}
            await db.query(f"UPDATE {t('Projects')} SET {q('Name')} = ?, {q('Description')} = ?, {q('Private')} = ?, {q('ArchivedAt')} = ?, {q('Version')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ?",
                           [nxt["name"], nxt["description"], _bit(nxt["private"]), nxt["archivedAt"], nxt["version"], nxt["updatedAt"], id])
            return {"ok": True, "value": nxt}

        return await self._tx(go)

    async def delete_project(self, id: str) -> None:
        async def go(c: _Ctx) -> None:
            q, t, db = c.q, c.t, c.db
            in_project = f"(SELECT {q('Id')} FROM {t('Tasks')} WHERE {q('ProjectId')} = ?)"
            for table in ("Assignees", "TaskLabels", "Comments", "Activity", "Watchers", "Mentions"):
                await db.query(f"DELETE FROM {t(table)} WHERE {q('TaskId')} IN {in_project}", [id])
            for table in ("Tasks", "Statuses", "Labels", "Members"):
                await db.query(f"DELETE FROM {t(table)} WHERE {q('ProjectId')} = ?", [id])
            await db.query(f"DELETE FROM {t('Projects')} WHERE {q('Id')} = ?", [id])

        await self._tx(go)

    async def get_members(self, project_id: str) -> list[Record]:
        return await self.get_members_of([project_id])

    async def get_members_of(self, project_ids: list[str]) -> list[Record]:
        if not project_ids:
            return []

        async def go(c: _Ctx) -> list[Record]:
            q = c.q
            out: list[Record] = []
            for part in _chunks(list(project_ids)):
                rows = await c.db.query(f"SELECT {c.cols(['ProjectId', 'Kind', 'SubjectId', 'Role'])} FROM {c.t('Members')} WHERE {q('ProjectId')} IN ({_marks(len(part))}) ORDER BY {q('Kind')}, {q('SubjectId')}", part)
                out += [_member(r) for r in rows]
            return out

        return await self._session(go)

    async def replace_members(self, project_id: str, members: list[Record], now: str) -> None:
        async def go(c: _Ctx) -> None:
            q = c.q
            await c.db.query(f"DELETE FROM {c.t('Members')} WHERE {q('ProjectId')} = ?", [project_id])
            cols = ["ProjectId", "Kind", "SubjectId", "Role", "CreatedAt", "UpdatedAt"]
            for m in members:
                await c.db.query(f"INSERT INTO {c.t('Members')} ({', '.join(q(n) for n in cols)}) VALUES ({_marks(len(cols))})", [project_id, m["kind"], m["subjectId"], m["role"], now, now])

        await self._tx(go)

    async def flow_member_ids(self) -> list[str]:
        async def go(c: _Ctx) -> list[str]:
            q = c.q
            rows = await c.db.query(f"SELECT DISTINCT {q('SubjectId')} FROM {c.t('Members')} WHERE {q('Kind')} = ?", ["flow"])
            return sorted(str(r["SubjectId"]) for r in rows)

        return await self._session(go)

    async def memberships_of(self, kind: str, subject_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            q = c.q
            rows = await c.db.query(f"SELECT {q('ProjectId')}, {q('Kind')}, {q('SubjectId')}, {q('Role')} FROM {c.t('Members')} WHERE {q('Kind')} = ? AND {q('SubjectId')} = ?", [kind, subject_id])
            return [{"projectId": str(r["ProjectId"]), "kind": str(r["Kind"]), "subjectId": str(r["SubjectId"]), "role": str(r["Role"])} for r in rows]

        return await self._session(go)

    async def remove_members_of(self, kind: str, subject_id: str) -> list[str]:
        async def go(c: _Ctx) -> list[str]:
            q = c.q
            rows = await c.db.query(f"SELECT {q('ProjectId')} FROM {c.t('Members')} WHERE {q('Kind')} = ? AND {q('SubjectId')} = ?", [kind, subject_id])
            if rows:
                await c.db.query(f"DELETE FROM {c.t('Members')} WHERE {q('Kind')} = ? AND {q('SubjectId')} = ?", [kind, subject_id])
            return list(dict.fromkeys(str(r["ProjectId"]) for r in rows))

        return await self._tx(go)

    # ------------------------------------------------------------------ workflow

    async def list_statuses(self, project_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT {c.cols(_STATUS_COLUMNS)} FROM {c.t('Statuses')} WHERE {c.q('ProjectId')} = ? ORDER BY {c.q('Position')}, {c.q('Id')}", [project_id])
            return [_status(r) for r in rows]

        return await self._session(go)

    async def get_statuses(self, ids: list[str]) -> list[Record]:
        if not ids:
            return []

        async def go(c: _Ctx) -> list[Record]:
            out: list[Record] = []
            for part in _chunks(_unique(ids)):
                out += [_status(r) for r in await c.db.query(f"SELECT {c.cols(_STATUS_COLUMNS)} FROM {c.t('Statuses')} WHERE {c.q('Id')} IN ({_marks(len(part))})", part)]
            return out

        return await self._session(go)

    async def insert_status(self, status: Record, now: str) -> None:
        async def go(c: _Ctx) -> None:
            cols = [*_STATUS_COLUMNS, "CreatedAt", "UpdatedAt"]
            await c.db.query(f"INSERT INTO {c.t('Statuses')} ({c.cols(cols)}) VALUES ({_marks(len(cols))})",
                             [status["id"], status["projectId"], status["name"], status["category"], status["position"], status.get("color"), now, now])

        await self._session(go)

    async def update_status(self, status: Record, completed: str, now: str) -> None:
        async def go(c: _Ctx) -> None:
            q, t, db = c.q, c.t, c.db
            await db.query(f"UPDATE {t('Statuses')} SET {q('Name')} = ?, {q('Category')} = ?, {q('Color')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ?",
                           [status["name"], status["category"], status.get("color"), now, status["id"]])
            if completed == "set":
                await db.query(f"UPDATE {t('Tasks')} SET {q('CompletedAt')} = COALESCE({q('CompletedAt')}, ?), {q('Version')} = {q('Version')} + 1, {q('UpdatedAt')} = ? "
                               f"WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL", [now, now, status["id"]])
            elif completed == "clear":
                await db.query(f"UPDATE {t('Tasks')} SET {q('CompletedAt')} = NULL, {q('Version')} = {q('Version')} + 1, {q('UpdatedAt')} = ? WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL",
                               [now, status["id"]])
            elif completed == "bump":
                await db.query(f"UPDATE {t('Tasks')} SET {q('Version')} = {q('Version')} + 1, {q('UpdatedAt')} = ? WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL",
                               [now, status["id"]])

        await self._tx(go)

    async def reorder_statuses(self, project_id: str, ids: list[str], now: str) -> None:
        async def go(c: _Ctx) -> None:
            q = c.q
            for i, sid in enumerate(ids):
                await c.db.query(f"UPDATE {c.t('Statuses')} SET {q('Position')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ? AND {q('ProjectId')} = ?", [i, now, sid, project_id])

        await self._tx(go)

    async def delete_status(self, project_id: str, id: str, move_to: str, completed: str, now: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            q, t, db = c.q, c.t, c.db
            # Both statuses are locked first, in one order: a write into either waits for this delete (or it for the write), and a target that is gone refuses it
            for sid in sorted([id, move_to]):
                if not await _lock_status(c, sid, project_id):
                    raise StatusGoneError(sid)
            # Every task of the status, deleted ones too (they keep a status), in their order
            # (locked: a task that is being moved out meanwhile is not overwritten, see the guard of the UPDATE below)
            hint, suffix = _lock(db.dialect)
            moving = await db.query(f"SELECT {q('Id')} FROM {t('Tasks')}{hint} WHERE {q('StatusId')} = ? AND {q('ProjectId')} = ? ORDER BY {q('Rank')}, {q('Id')}{suffix}", [id, project_id])
            lim_sql, lim_params = _limit(db.dialect, 1)
            last_rows = await db.query(f"SELECT {q('Rank')} FROM {t('Tasks')} WHERE {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL ORDER BY {q('Rank')} DESC, {q('Id')} DESC{lim_sql}",
                                       [move_to, *lim_params])
            last: Optional[str] = str(last_rows[0]["Rank"]) if last_rows else None
            long = False
            for r in moving:
                last = rank_after(last)
                if len(last) > 64:
                    long = True
                completed_sql = f", {q('CompletedAt')} = COALESCE({q('CompletedAt')}, ?)" if completed == "set" else f", {q('CompletedAt')} = NULL" if completed == "clear" else ""
                await db.query(f"UPDATE {t('Tasks')} SET {q('StatusId')} = ?, {q('Rank')} = ?, {q('Version')} = {q('Version')} + 1, {q('UpdatedAt')} = ?{completed_sql} WHERE {q('Id')} = ? AND {q('StatusId')} = ?",
                               [move_to, last, now, *([now] if completed == "set" else []), str(r["Id"]), id])
            await db.query(f"DELETE FROM {t('Statuses')} WHERE {q('Id')} = ? AND {q('ProjectId')} = ?", [id, project_id])
            # Positions stay a gapless order
            rest = await db.query(f"SELECT {q('Id')}, {q('Position')} FROM {t('Statuses')} WHERE {q('ProjectId')} = ? ORDER BY {q('Position')}, {q('Id')}", [project_id])
            for i, r in enumerate(rest):
                if _num(r["Position"]) != i:
                    await db.query(f"UPDATE {t('Statuses')} SET {q('Position')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ?", [i, now, str(r["Id"])])
            if long:
                await _renumber(c, move_to, now, False)
            out: list[Record] = []
            for part in _chunks([str(r["Id"]) for r in moving]):
                # Only the tasks that really went to the target: one that left the status meanwhile was not touched
                for r in await db.query(f"SELECT {q('Id')}, {q('Number')}, {q('Version')} FROM {t('Tasks')} WHERE {q('Id')} IN ({_marks(len(part))}) AND {q('StatusId')} = ? AND {q('DeletedAt')} IS NULL",
                                        [*part, move_to]):
                    out.append({"id": str(r["Id"]), "number": _num(r["Number"]), "version": _num(r["Version"])})
            return out

        return await self._tx(go)

    # ------------------------------------------------------------------ labels

    _LABEL_COLUMNS = ("Id", "ProjectId", "Name", "Color")

    async def list_labels(self, project_id: str) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            rows = await c.db.query(f"SELECT {c.cols(self._LABEL_COLUMNS)} FROM {c.t('Labels')} WHERE {c.q('ProjectId')} = ? ORDER BY LOWER({c.q('Name')}), {c.q('Id')}", [project_id])
            return [_label(r) for r in rows]

        return await self._session(go)

    async def get_labels(self, ids: list[str]) -> list[Record]:
        if not ids:
            return []

        async def go(c: _Ctx) -> list[Record]:
            out: list[Record] = []
            for part in _chunks(_unique(ids)):
                out += [_label(r) for r in await c.db.query(f"SELECT {c.cols(self._LABEL_COLUMNS)} FROM {c.t('Labels')} WHERE {c.q('Id')} IN ({_marks(len(part))})", part)]
            return out

        return await self._session(go)

    async def insert_label(self, label: Record, now: str) -> None:
        async def go(c: _Ctx) -> None:
            cols = [*self._LABEL_COLUMNS, "CreatedAt", "UpdatedAt"]
            await c.db.query(f"INSERT INTO {c.t('Labels')} ({c.cols(cols)}) VALUES ({_marks(len(cols))})", [label["id"], label["projectId"], label["name"], label.get("color"), now, now])

        await self._session(go)

    async def update_label(self, label: Record, now: str) -> None:
        async def go(c: _Ctx) -> None:
            q = c.q
            await c.db.query(f"UPDATE {c.t('Labels')} SET {q('Name')} = ?, {q('Color')} = ?, {q('UpdatedAt')} = ? WHERE {q('Id')} = ?", [label["name"], label.get("color"), now, label["id"]])

        await self._session(go)

    async def delete_label(self, project_id: str, id: str) -> None:
        async def go(c: _Ctx) -> None:
            q = c.q
            await c.db.query(f"DELETE FROM {c.t('TaskLabels')} WHERE {q('LabelId')} = ?", [id])
            await c.db.query(f"DELETE FROM {c.t('Labels')} WHERE {q('Id')} = ? AND {q('ProjectId')} = ?", [id, project_id])

        await self._tx(go)

    # ------------------------------------------------------------------ tasks

    async def create_task(self, task: Record, now: str, once: bool = False) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            # The status is locked first (a delete of it waits for this write); one that is gone refuses the create
            if not await _lock_status(c, task["statusId"], task["projectId"]):
                raise StatusGoneError(task["statusId"])
            # The project's row lock is taken first (a no-op write): concurrent creates in one project queue here
            await db.query(f"UPDATE {t('Projects')} SET {q('NextNumber')} = {q('NextNumber')} WHERE {q('Id')} = ?", [task["projectId"]])
            # A step of a flow that runs again finds the task it made (its key is ``<runId>:<nodeId>:<visit>``): nothing is written.  Looked up under the
            # lock, so two copies retrying one step make one task
            if once and task.get("source") == "flows" and task.get("sourceRef"):
                there = await db.query(f"SELECT {q('Id')} FROM {t('Tasks')} WHERE {q('Source')} = ? AND {q('SourceRef')} = ? AND {q('ProjectId')} = ? AND {q('DeletedAt')} IS NULL", ["flows", task["sourceRef"], task["projectId"]])
                if there:
                    found = await _full_task(c, f"t.{q('Id')} = ?", [str(there[0]["Id"])])
                    if found:
                        return {**found, "existed": True}
            # The number is taken next, in the same transaction, and a rollback gives it back
            await db.query(f"UPDATE {t('Projects')} SET {q('NextNumber')} = {q('NextNumber')} + 1 WHERE {q('Id')} = ?", [task["projectId"]])
            nxt = await db.query(f"SELECT {q('NextNumber')} FROM {t('Projects')} WHERE {q('Id')} = ?", [task["projectId"]])
            if not nxt:
                raise ValueError("unknown project")
            number = _num(nxt[0]["NextNumber"]) - 1
            # Without a rank the task goes to the end of its column, read now under the lock of the status
            given = task.get("rank")
            if given is not None:
                rank = given
            else:
                last = (await _window_of(c, task["statusId"], None, None, None))["last"]
                rank = rank_after(last["rank"] if last else None)
            cols = ["Id", "ProjectId", "Number", "Title", "Description", "StatusId", "Priority", "ReporterId", "ParentId", "DueAt", "StartAt", "Rank", "CompletedAt", "Version", "Source",
                    "SourceRef", "DeletedAt", "CreatedAt", "UpdatedAt"]
            await db.query(f"INSERT INTO {t('Tasks')} ({c.cols(cols)}) VALUES ({_marks(len(cols))})",
                           [task["id"], task["projectId"], number, task["title"], task.get("description") or "", task["statusId"], task["priority"], task.get("reporterId"), task.get("parentId"),
                            task.get("dueAt"), task.get("startAt"), rank, task.get("completedAt"), 1, task.get("source"), task.get("sourceRef"), None, task["createdAt"], task["createdAt"]])
            await _write_links(c, "Assignees", "UserId", task["id"], task["assignees"], now)
            await _write_links(c, "TaskLabels", "LabelId", task["id"], task["labels"], now)
            await _write_activity(c, task["activity"], now)
            await _write_watchers(c, task["id"], task["watchers"], now)
            await _write_mentions(c, task["mentions"], now)
            renumbered = given is None and len(rank) > 64
            if renumbered:
                await _renumber(c, task["statusId"], now, False)
                rank = (await _full_task(c, f"t.{q('Id')} = ?", [task["id"]]))["rank"]  # type: ignore[index]
            rest = {k: v for k, v in task.items() if k not in ("activity", "watchers", "mentions")}
            return {**rest, "rank": rank, "number": number, "version": 1, "deletedAt": None, "updatedAt": task["createdAt"],
                    "assignees": sorted(task["assignees"]), "labels": sorted(task["labels"])}

        return await self._tx(go)

    async def count_flow_tasks(self, by: Record) -> int:
        async def go(c: _Ctx) -> int:
            q, t = c.q, c.t
            if "sourceRef" in by:
                rows = await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Tasks')} WHERE {q('Source')} = ? AND {q('SourceRef')} = ?", ["flows", by["sourceRef"]])
            elif "runId" in by:
                rows = await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Tasks')} WHERE {q('Source')} = ? AND ({q('SourceRef')} = ? OR {q('SourceRef')} LIKE ? ESCAPE '!')",
                                        ["flows", by["runId"], f"{like_escape(by['runId'])}:%"])
            else:
                rows = await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Tasks')} WHERE {q('Source')} = ? AND {q('ReporterId')} = ? AND {q('CreatedAt')} >= ?", ["flows", by["reporterId"], by["since"]])
            return _num(rows[0]["N"]) if rows else 0

        return await self._session(go)

    async def get_task(self, by: Record) -> Optional[Record]:
        async def go(c: _Ctx) -> Optional[Record]:
            q = c.q
            if "id" in by:
                return await _full_task(c, f"t.{q('Id')} = ? AND t.{q('DeletedAt')} IS NULL", [by["id"]])
            return await _full_task(c, f"t.{q('ProjectId')} = ? AND t.{q('Number')} = ? AND t.{q('DeletedAt')} IS NULL", [by["projectId"], by["number"]])

        return await self._session(go)

    async def list_tasks(self, query: Record) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            where: list[str] = [f"t.{q('DeletedAt')} IS NULL"]
            params: list[Any] = []
            scope_sql, scope_params = _scope(c, query["scope"])
            where.append(scope_sql)
            params += scope_params

            def add(sql: str, *values: Any) -> None:
                where.append(sql)
                params.extend(values)

            g = query.get
            if g("projectId"):
                add(f"t.{q('ProjectId')} = ?", g("projectId"))
            if g("statusId"):
                add(f"t.{q('StatusId')} = ?", g("statusId"))
            if g("statusName"):
                # The name matches like ``loose_name`` (the commands' matcher): case ignored, spaces, dashes and underscores one separator, runs collapsed
                # (the stored name: five halving passes, enough for runs up to 32)
                name = f"REPLACE(REPLACE(LOWER(st.{q('Name')}), '-', ' '), '_', ' ')"
                for _ in range(5):
                    name = f"REPLACE({name}, '  ', ' ')"
                add(f"{name} = ?", loose_name(g("statusName")))
            if g("category") == "open":
                add(f"st.{q('Category')} <> 'done'")
            elif g("category"):
                add(f"st.{q('Category')} = ?", g("category"))
            if g("assigneeId"):
                add(f"EXISTS (SELECT 1 FROM {t('Assignees')} a WHERE a.{q('TaskId')} = t.{q('Id')} AND a.{q('UserId')} = ?)", g("assigneeId"))
            if g("reporterId"):
                add(f"t.{q('ReporterId')} = ?", g("reporterId"))
            if g("labelId"):
                add(f"EXISTS (SELECT 1 FROM {t('TaskLabels')} tl WHERE tl.{q('TaskId')} = t.{q('Id')} AND tl.{q('LabelId')} = ?)", g("labelId"))
            if g("labelName"):
                add(f"EXISTS (SELECT 1 FROM {t('TaskLabels')} tl JOIN {t('Labels')} l ON l.{q('Id')} = tl.{q('LabelId')} WHERE tl.{q('TaskId')} = t.{q('Id')} AND LOWER(l.{q('Name')}) = ?)",
                    g("labelName").lower())
            if g("priority"):
                add(f"t.{q('Priority')} = ?", g("priority"))
            if g("parentId") == "none":
                add(f"t.{q('ParentId')} IS NULL")
            elif g("parentId"):
                add(f"t.{q('ParentId')} = ?", g("parentId"))
            due = g("due")
            if due == "none":
                add(f"t.{q('DueAt')} IS NULL")
            elif due == "overdue":
                add(f"t.{q('DueAt')} < ? AND st.{q('Category')} <> 'done'", query["startOfToday"])
            elif due == "today":
                add(f"t.{q('DueAt')} >= ? AND t.{q('DueAt')} < ?", query["startOfToday"], query["endOfToday"])
            elif due == "week":
                add(f"t.{q('DueAt')} >= ? AND t.{q('DueAt')} < ?", query["startOfToday"], query["endOfWeek"])
            if g("dueFrom") is not None:
                add(f"t.{q('DueAt')} >= ?", g("dueFrom"))
            if g("dueTo") is not None:
                add(f"t.{q('DueAt')} < ?", g("dueTo"))
            text = (g("q") or "").strip()
            if text:
                like = f"%{like_escape(text.lower())}%"
                ref = g("qRef")
                ref_sql = f" OR (p.{q('Key')} = ? AND t.{q('Number')} = ?)" if ref else ""
                add(f"(LOWER(t.{q('Title')}) LIKE ? ESCAPE '!' OR LOWER(t.{q('Description')}) LIKE ? ESCAPE '!'{ref_sql})", like, like, *([ref["key"], ref["number"]] if ref else []))
            frm = (f"FROM {t('Tasks')} t JOIN {t('Projects')} p ON p.{q('Id')} = t.{q('ProjectId')} JOIN {t('Statuses')} st ON st.{q('Id')} = t.{q('StatusId')} "
                   f"WHERE {' AND '.join(where)}")
            total = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} {frm}", params))[0]["N"])
            sort = query["sort"]
            direction = "DESC" if sort["desc"] else "ASC"
            order = {
                "created": f"t.{q('CreatedAt')} {direction}",
                "updated": f"t.{q('UpdatedAt')} {direction}",
                "due": f"CASE WHEN t.{q('DueAt')} IS NULL THEN 1 ELSE 0 END, t.{q('DueAt')} {direction}",
                "priority": f"{_weight(q)} {direction}",
                "title": f"LOWER(t.{q('Title')}) {direction}",
                "number": f"p.{q('Key')} {direction}, t.{q('Number')} {direction}",
            }[sort["field"]]
            p_sql, p_params = _paging(db.dialect, query.get("paging"))
            items = await _rows(c, f"SELECT {_row_select(c)} {frm} ORDER BY {order}, t.{q('Id')} ASC{p_sql}", [*params, *p_params])
            return {"items": items, "total": total}

        return await self._session(go)

    async def board(self, project_id: str, per_status: int) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            q, t, db = c.q, c.t, c.db
            statuses = await db.query(f"SELECT {q('Id')} FROM {t('Statuses')} WHERE {q('ProjectId')} = ? ORDER BY {q('Position')}, {q('Id')}", [project_id])
            totals: dict[str, int] = {}
            for r in await db.query(f"SELECT {q('StatusId')}, COUNT(*) AS {q('N')} FROM {t('Tasks')} WHERE {q('ProjectId')} = ? AND {q('DeletedAt')} IS NULL GROUP BY {q('StatusId')}", [project_id]):
                totals[str(r["StatusId"])] = _num(r["N"])
            # The first tasks of every column in one query (a window per status), not one query per column
            inner = (f"SELECT {_row_select(c)}, ROW_NUMBER() OVER (PARTITION BY t.{q('StatusId')} ORDER BY t.{q('Rank')}, t.{q('Id')}) AS {q('Rn')} FROM {t('Tasks')} t "
                     f"WHERE t.{q('ProjectId')} = ? AND t.{q('DeletedAt')} IS NULL")
            rows = await _rows(c, f"SELECT * FROM ({inner}) x WHERE x.{q('Rn')} <= ? ORDER BY x.{q('StatusId')}, x.{q('Rn')}", [project_id, per_status])
            by_status: dict[str, list[Record]] = {}
            for r in rows:
                by_status.setdefault(r["statusId"], []).append(r)
            return [{"statusId": str(s["Id"]), "total": totals.get(str(s["Id"]), 0), "items": by_status.get(str(s["Id"]), [])} for s in statuses]

        return await self._session(go)

    async def board_page(self, project_id: str, status_id: str, paging: PageRequest) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            where = f"t.{q('ProjectId')} = ? AND t.{q('StatusId')} = ? AND t.{q('DeletedAt')} IS NULL"
            total = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Tasks')} t WHERE {where}", [project_id, status_id]))[0]["N"])
            p_sql, p_params = _paging(db.dialect, paging)
            items = await _rows(c, f"SELECT {_row_select(c)} FROM {t('Tasks')} t WHERE {where} ORDER BY t.{q('Rank')}, t.{q('Id')}{p_sql}", [project_id, status_id, *p_params])
            return {"items": items, "total": total}

        return await self._session(go)

    async def update_task(self, id: str, change: Record) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            hint, suffix = _lock(db.dialect)
            to_set = dict(change.get("set") or {})
            place = change.get("place")
            now = change["now"]
            # A task written into a status: that status row is locked FIRST, before any plain read (a plain read fixes the snapshot of a MySQL REPEATABLE READ
            # transaction, and the neighbours read afterwards must be the committed ones), as in a status delete; it must still be one of the task's project.
            # The service gives the project; without it the task's project is read (a plain read, so only for callers that cannot say).
            target = place["statusId"] if place else to_set.get("statusId")
            if target is not None:
                project_id = change.get("projectId")
                if project_id is None:
                    owner = await db.query(f"SELECT {q('ProjectId')} FROM {t('Tasks')} WHERE {q('Id')} = ?", [id])
                    project_id = str(owner[0]["ProjectId"]) if owner else None
                if project_id is not None and not await _lock_status(c, target, str(project_id)):
                    raise StatusGoneError(target)
            locked = await db.query(f"SELECT {q('Version')}, {q('DeletedAt')}, {q('StatusId')} FROM {t('Tasks')}{hint} WHERE {q('Id')} = ?{suffix}", [id])
            if not locked or locked[0]["DeletedAt"] is not None:
                return {"ok": False, "reason": "not_found"}
            expected = change.get("expectedVersion")
            if expected is not None and _num(locked[0]["Version"]) != expected:
                return {"ok": False, "reason": "conflict", "current": await _full_task(c, f"t.{q('Id')} = ?", [id])}
            # A move inside the column (``place`` without a status in ``set``): the task must still be in it
            if place and to_set.get("statusId") is None and str(locked[0]["StatusId"]) != place["statusId"]:
                raise StatusGoneError(place["statusId"])
            renumber_after = bool(change.get("renumberColumn"))
            if place:
                # The column is locked (its status row): the neighbours are read now, in this transaction, and a renumbering is done in it too
                plan = await plan_placement_async(
                    lambda: _window_of(c, place["statusId"], id, place.get("before"), place.get("after")),
                    lambda: _renumber(c, place["statusId"], now, False),
                )
                to_set["rank"] = plan["rank"]
                renumber_after = renumber_after or bool(plan.get("renumber"))
            sets = [f"{q('Version')} = {q('Version')} + 1", f"{q('UpdatedAt')} = ?"]
            values: list[Any] = [now]
            for key, value in to_set.items():
                if key not in _TASK_COLUMN_OF:
                    continue
                sets.append(f"{q(_TASK_COLUMN_OF[key])} = ?")
                values.append(value)
            await db.query(f"UPDATE {t('Tasks')} SET {', '.join(sets)} WHERE {q('Id')} = ?", [*values, id])
            if change.get("assignees") is not None:
                await _write_links(c, "Assignees", "UserId", id, change["assignees"], now)
            if change.get("labels") is not None:
                await _write_links(c, "TaskLabels", "LabelId", id, change["labels"], now)
            await _write_activity(c, change.get("activity") or [], now)
            await _write_watchers(c, id, change.get("watchers") or [], now)
            await _write_mentions(c, change.get("mentions") or [], now)
            task = await _full_task(c, f"t.{q('Id')} = ?", [id])
            if renumber_after:
                await _renumber(c, task["statusId"], now, False)  # type: ignore[index]
                task = await _full_task(c, f"t.{q('Id')} = ?", [id])
            return {"ok": True, "value": task}

        return await self._tx(go)

    async def count_subtasks(self, task_id: str) -> int:
        async def go(c: _Ctx) -> int:
            q = c.q
            return _num((await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {c.t('Tasks')} WHERE {q('ParentId')} = ? AND {q('DeletedAt')} IS NULL", [task_id]))[0]["N"])

        return await self._session(go)

    async def soft_delete_task(self, id: str, expected_version: Optional[int], activity: Record, now: str) -> Record:
        async def go(c: _Ctx) -> Record:
            q, t, db = c.q, c.t, c.db
            hint, suffix = _lock(db.dialect)
            locked = await db.query(f"SELECT {q('Version')}, {q('DeletedAt')} FROM {t('Tasks')}{hint} WHERE {q('Id')} = ?{suffix}", [id])
            if not locked or locked[0]["DeletedAt"] is not None:
                return {"ok": False, "reason": "not_found"}
            if expected_version is not None and _num(locked[0]["Version"]) != expected_version:
                return {"ok": False, "reason": "conflict", "current": await _full_task(c, f"t.{q('Id')} = ?", [id])}
            await db.query(f"UPDATE {t('Tasks')} SET {q('DeletedAt')} = ?, {q('Version')} = {q('Version')} + 1, {q('UpdatedAt')} = ? "
                           f"WHERE ({q('Id')} = ? OR {q('ParentId')} = ?) AND {q('DeletedAt')} IS NULL", [now, now, id, id])
            await _write_activity(c, [activity], now)
            return {"ok": True, "value": await _full_task(c, f"t.{q('Id')} = ?", [id])}

        return await self._tx(go)

    async def purge_deleted(self, before: str) -> int:
        async def go(c: _Ctx) -> int:
            q, t, db = c.q, c.t, c.db
            lim_sql, lim_params = _limit(db.dialect, 200)
            rows = await db.query(f"SELECT {q('Id')} FROM {t('Tasks')} WHERE {q('DeletedAt')} IS NOT NULL AND {q('DeletedAt')} < ? ORDER BY {q('Id')}{lim_sql}", [before, *lim_params])
            if not rows:
                return 0
            ids = [str(r["Id"]) for r in rows]
            for table in ("Assignees", "TaskLabels", "Comments", "Activity", "Watchers", "Mentions"):
                await db.query(f"DELETE FROM {t(table)} WHERE {q('TaskId')} IN ({_marks(len(ids))})", ids)
            await db.query(f"DELETE FROM {t('Tasks')} WHERE {q('Id')} IN ({_marks(len(ids))})", ids)
            return len(ids)

        removed = 0
        while True:
            done = await self._tx(go)
            removed += done
            if done < 200:
                return removed

    # ------------------------------------------------------------------ the place of a task in a column

    async def column_window(self, status_id: str, exclude_id: Optional[str], before: Optional[str], after: Optional[str]) -> Record:
        return await self._session(lambda c: _window_of(c, status_id, exclude_id, before, after))

    async def renumber_column(self, status_id: str, now: str) -> None:
        await self._session(lambda c: _renumber(c, status_id, now))

    async def last_rank(self, status_id: str) -> Optional[Record]:
        return (await self.column_window(status_id, None, None, None))["last"]

    # ------------------------------------------------------------------ comments, activity, watchers, mentions

    async def insert_comment(self, comment: Record, activity: Record, mentions: list[Record], watchers: list[str]) -> Optional[Record]:
        async def go(c: _Ctx) -> Optional[Record]:
            if comment.get("sourceRef"):
                there = await c.db.query(f"SELECT {c.cols(_COMMENT_COLUMNS)} FROM {c.t('Comments')} WHERE {c.q('TaskId')} = ? AND {c.q('SourceRef')} = ? AND {c.q('DeletedAt')} IS NULL", [comment["taskId"], comment["sourceRef"]])
                if there:
                    return _comment(there[0])
            await c.db.query(f"INSERT INTO {c.t('Comments')} ({c.cols(_COMMENT_COLUMNS)}) VALUES ({_marks(len(_COMMENT_COLUMNS))})",
                             [comment["id"], comment["taskId"], comment["authorId"], comment["body"], comment.get("editedAt"), comment.get("deletedAt"), comment["createdAt"], comment["updatedAt"], comment.get("sourceRef")])
            await _write_activity(c, [activity], comment["createdAt"])
            await _write_mentions(c, mentions, comment["createdAt"])
            await _write_watchers(c, comment["taskId"], watchers, comment["createdAt"])
            return None

        return await self._tx(go)

    async def get_comment(self, id: str) -> Optional[Record]:
        async def go(c: _Ctx) -> Optional[Record]:
            rows = await c.db.query(f"SELECT {c.cols(_COMMENT_COLUMNS)} FROM {c.t('Comments')} WHERE {c.q('Id')} = ?", [id])
            return _comment(rows[0]) if rows else None

        return await self._session(go)

    async def update_comment(self, id: str, patch: Record, activity: Record, mentions: list[Record], now: str) -> Optional[Record]:
        async def go(c: _Ctx) -> Optional[Record]:
            q, db = c.q, c.db
            sets = [f"{q('UpdatedAt')} = ?"]
            values: list[Any] = [now]
            for key, column in (("body", "Body"), ("editedAt", "EditedAt"), ("deletedAt", "DeletedAt")):
                if key in patch:
                    sets.append(f"{q(column)} = ?")
                    values.append(patch[key])
            await db.query(f"UPDATE {c.t('Comments')} SET {', '.join(sets)} WHERE {q('Id')} = ?", [*values, id])
            rows = await db.query(f"SELECT {c.cols(_COMMENT_COLUMNS)} FROM {c.t('Comments')} WHERE {q('Id')} = ?", [id])
            if not rows:
                return None
            await _write_activity(c, [activity], now)
            await _write_mentions(c, mentions, now)
            return _comment(rows[0])

        return await self._tx(go)

    async def list_comments(self, task_id: str, paging: PageRequest) -> Record:
        async def go(c: _Ctx) -> Record:
            q = c.q
            total = _num((await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {c.t('Comments')} WHERE {q('TaskId')} = ?", [task_id]))[0]["N"])
            p_sql, p_params = _paging(c.db.dialect, paging)
            rows = await c.db.query(f"SELECT {c.cols(_COMMENT_COLUMNS)} FROM {c.t('Comments')} WHERE {q('TaskId')} = ? ORDER BY {q('CreatedAt')}, {q('Id')}{p_sql}", [task_id, *p_params])
            return {"items": [_comment(r) for r in rows], "total": total}

        return await self._session(go)

    async def list_activity(self, task_id: str, paging: PageRequest) -> Record:
        async def go(c: _Ctx) -> Record:
            q = c.q
            total = _num((await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {c.t('Activity')} WHERE {q('TaskId')} = ?", [task_id]))[0]["N"])
            p_sql, p_params = _paging(c.db.dialect, paging)
            rows = await c.db.query(f"SELECT {c.cols(['Id', 'TaskId', 'ActorId', 'At', 'Kind', 'Field', 'From', 'To'])} FROM {c.t('Activity')} WHERE {q('TaskId')} = ? "
                                    f"ORDER BY {q('At')} DESC, {q('Id')} DESC{p_sql}", [task_id, *p_params])
            return {"total": total, "items": [{"id": str(r["Id"]), "taskId": str(r["TaskId"]), "actorId": str(r["ActorId"]), "at": str(r["At"]), "kind": str(r["Kind"]),
                                               "field": _str(r.get("Field")), "from": _json(r.get("From")), "to": _json(r.get("To"))} for r in rows]}

        return await self._session(go)

    async def add_watchers(self, task_id: str, user_ids: list[str], now: str) -> None:
        await self._tx(lambda c: _write_watchers(c, task_id, user_ids, now))

    async def remove_watcher(self, task_id: str, user_id: str) -> None:
        async def go(c: _Ctx) -> None:
            await c.db.query(f"DELETE FROM {c.t('Watchers')} WHERE {c.q('TaskId')} = ? AND {c.q('UserId')} = ?", [task_id, user_id])

        await self._session(go)

    async def list_watchers(self, task_id: str) -> list[str]:
        async def go(c: _Ctx) -> list[str]:
            rows = await c.db.query(f"SELECT {c.q('UserId')} FROM {c.t('Watchers')} WHERE {c.q('TaskId')} = ? ORDER BY {c.q('UserId')}", [task_id])
            return [str(r["UserId"]) for r in rows]

        return await self._session(go)

    async def mark_mentions_read(self, user_id: str, scope: Record, now: str, task_ids: Optional[list[str]] = None) -> int:
        async def go(c: _Ctx) -> int:
            q, t, db = c.q, c.t, c.db
            ids = task_ids
            if ids is None:
                # Without task ids: the tasks of the scope that hold an unread mention of the user (a deleted task and one out of scope never)
                frm, params, _at, _at_params = _my_work_from(c, "mentioned", {"userId": user_id, "scope": scope, "limit": 0, "dueBefore": now})
                ids = [str(r["Id"]) for r in await db.query(f"SELECT t.{q('Id')} AS {q('Id')} {frm}", params)]
            marked = 0
            for part in _chunks(list(ids)):
                where = f"{q('UserId')} = ? AND {q('ReadAt')} IS NULL AND {q('TaskId')} IN ({_marks(len(part))})"
                n = _num((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Mentions')} WHERE {where}", [user_id, *part]))[0]["N"])
                if not n:
                    continue
                await db.query(f"UPDATE {t('Mentions')} SET {q('ReadAt')} = ?, {q('UpdatedAt')} = ? WHERE {where}", [now, now, user_id, *part])
                marked += n
            return marked

        return await self._tx(go)

    # ------------------------------------------------------------------ the daily reminders

    async def claim_reminder_run(self, day: str, now: str) -> bool:
        async def go(c: _Ctx) -> None:
            cols = ["Day", "StartedAt", "CreatedAt", "UpdatedAt"]
            await c.db.query(f"INSERT INTO {c.t('ReminderRuns')} ({c.cols(cols)}) VALUES ({_marks(len(cols))})", [day, now, now, now])

        try:
            await self._session(go)
            return True
        except Exception as err:
            # The day is the primary key: a row that exists is the claim of another run
            if is_unique_violation(err):
                return False
            raise

    async def prune_reminder_runs(self, before: str) -> int:
        async def go(c: _Ctx) -> int:
            q = c.q
            n = _num((await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {c.t('ReminderRuns')} WHERE {q('StartedAt')} < ?", [before]))[0]["N"])
            if n:
                await c.db.query(f"DELETE FROM {c.t('ReminderRuns')} WHERE {q('StartedAt')} < ?", [before])
            return n

        return await self._session(go)

    # ------------------------------------------------------------------ my work

    async def my_work(self, kind: str, query: Record) -> list[Record]:
        async def go(c: _Ctx) -> list[Record]:
            q = c.q
            frm, params, at, at_params = _my_work_from(c, kind, query)
            # The time column of a mention carries its own parameter: in the select list, then in the order
            select = f"{_row_select(c)}, {at} AS {q('At')}"
            order = f"{_weight(q)} DESC, {at} DESC, t.{q('Id')} ASC"
            lim_sql, lim_params = _limit(c.db.dialect, query["limit"])
            rows = await c.db.query(f"SELECT {select} {frm} ORDER BY {order}{lim_sql}", [*at_params, *params, *at_params, *lim_params])
            tasks = await _hydrate(c, [_as_row(r) for r in rows])
            return [{"kind": kind, "task": task, "at": str(rows[i]["At"]) if kind == "mentioned" else None} for i, task in enumerate(tasks)]

        return await self._session(go)

    async def my_work_counts(self, query: Record) -> Record:
        async def go(c: _Ctx) -> Record:
            out = {"assigned": 0, "due": 0, "mentioned": 0, "watching": 0}
            for kind in out:
                frm, params, _at, _at_params = _my_work_from(c, kind, query)
                out[kind] = _num((await c.db.query(f"SELECT COUNT(*) AS {c.q('N')} {frm}", params))[0]["N"])
            return out

        return await self._session(go)
