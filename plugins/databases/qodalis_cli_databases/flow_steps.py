"""The flow step ``databases.query``, shared with the flows plugin as the service ``flows.steps:databases``: runs one statement on a database of the plugin
with named parameters (``@name``, bound, never spliced into the text).  Reads need ``databases:query`` and run in a read-only transaction where the database
has one; ``write: true`` needs ``databases:migrate`` besides."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, MissingParameterError, bind_named_parameters, has_cli_permission, has_parameters

__all__ = ["DEFAULT_MAX_ROWS", "MAX_ROWS", "create_databases_flow_steps", "bare_statement", "not_one_statement", "not_read_only", "run_read_only"]

DEFAULT_MAX_ROWS = 100
MAX_ROWS = 1000

_READ_START = re.compile(r"^(select|with|show|describe|explain|values)\b", re.IGNORECASE)
_WRITE_WORDS = re.compile(r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|exec|execute|call|attach|detach|replace|vacuum|copy|lock|set|into)\b", re.IGNORECASE)


_IDENT_CHAR = re.compile(r"[A-Za-z0-9_$\u0080-\uffff]")
_TAG_START = re.compile(r"[A-Za-z_\u0080-\uffff]")
_TAG_CHAR = re.compile(r"[A-Za-z0-9_\u0080-\uffff]")
_SPACE_OR_CONTROL = re.compile(r"[\s\u0000-\u001f]")
#: What only SQL Server has to be told apart: it has no read-only mode, so these reach out of the database or run procedures.
_MSSQL_REACH = re.compile(r"\b(openquery|openrowset|opendatasource)\b|\b(xp|sp)_\w+", re.IGNORECASE)
_UNCERTAIN = "the statement cannot be read with certainty (an unterminated quote or comment, or quoting that depends on the server settings); write it plainly or use parameters"


def bare_statement(sql: str, dialect: str = "generic") -> Optional[str]:
    """The statement without comments and quoted text (their contents cannot hide a keyword or a second statement), read with the quoting rules of the
    dialect: PostgreSQL dollar-quoted strings (``$$ ... $$``, ``$tag$ ... $tag$``), ``E'...'`` strings with backslash escapes and nested block comments;
    MySQL ``#`` comments, ``--`` comments only before a space, executable comments (refused), ``"`` as a string; ``[...]`` as a quoted name only on SQL
    Server and SQLite (on PostgreSQL it is an array index).  ``None`` when the text cannot be read with certainty: an unterminated quote or comment, a
    MySQL string with a backslash (its meaning depends on the server's sql_mode).  An unknown dialect reads with the strictest rules of all."""
    pg, my = dialect == "postgres", dialect == "mysql"
    brackets = dialect in ("mssql", "sqlite", "generic")
    nested = pg or dialect in ("mssql", "generic")
    out: list[str] = []
    i, n = 0, len(sql)

    def quoted(start: int, close: str, backslash: bool) -> Optional[int]:
        """The index after the closing quote of a quoted run; ``None`` when unterminated.  ``backslash``: a backslash escapes the next character."""
        j = start
        while j < n:
            if backslash and sql[j] == "\\":
                j += 2
                continue
            if sql[j] == close:
                if sql[j + 1:j + 2] == close:
                    j += 2
                    continue
                return j + 1
            j += 1
        return None

    while i < n:
        c = sql[i]
        nxt = sql[i + 1:i + 2]
        if c == "-" and nxt == "-" and (not my or _SPACE_OR_CONTROL.match(sql[i + 2:i + 3] or " ")):
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        elif my and c == "#":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
        elif c == "/" and nxt == "*":
            if my and sql[i + 2:i + 3] in ("!", "+"):
                return None
            depth, j = 1, i + 2
            while j < n and depth > 0:
                if sql[j] == "*" and sql[j + 1:j + 2] == "/":
                    depth -= 1
                    j += 2
                elif nested and sql[j] == "/" and sql[j + 1:j + 2] == "*":
                    depth += 1
                    j += 2
                else:
                    j += 1
            if depth > 0:
                return None
            i = j
            out.append(" ")
        elif c == "'":
            prev = out[-1] if out else ""
            before = out[-2] if len(out) > 1 else " "
            escape = pg and prev in ("E", "e") and not _IDENT_CHAR.match(before)
            # MySQL reads a backslash as an escape unless sql_mode says otherwise: a string with one is not read with certainty
            end = quoted(i + 1, "'", escape or my)
            if end is None or (my and "\\" in sql[i:end]):
                return None
            if escape:
                out.pop()
            i = end
            out.append("''")
        elif c == '"':
            end = quoted(i + 1, '"', False)
            if end is None or (my and "\\" in sql[i:end]):
                return None
            i = end
            out.append("''")
        elif c == "`":
            end = quoted(i + 1, "`", False)
            if end is None:
                return None
            i = end
            out.append("''")
        elif c == "[" and brackets:
            end = quoted(i + 1, "]", False)
            if end is None:
                return None
            i = end
            out.append("''")
        elif c == "$" and (pg or dialect == "generic") and not _IDENT_CHAR.match(out[-1] if out else " "):
            # ``$$`` or ``$tag$`` opens a string that ends at the same marker; ``$1`` is a parameter
            j = i + 1
            if _TAG_START.match(sql[j:j + 1] or " "):
                while j < n and _TAG_CHAR.match(sql[j]):
                    j += 1
            if sql[j:j + 1] == "$":
                marker = sql[i:j + 1]
                close = sql.find(marker, j + 1)
                if close < 0:
                    return None
                i = close + len(marker)
                out.append("''")
            else:
                out.append(c)
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def not_read_only(sql: str, dialect: str = "generic") -> Optional[str]:
    """Why a statement is not a plain read, or ``None``: a single SELECT-like statement only, no second statement, no writing keyword, and nothing the scanner
    cannot read with certainty.  ``dialect`` selects the quoting rules (:func:`bare_statement`); without it the strictest reading is used."""
    scanned = bare_statement(sql, dialect)
    if scanned is None:
        return _UNCERTAIN
    text = re.sub(r";\s*$", "", scanned.strip())
    if text == "":
        return "the statement is empty"
    if ";" in text:
        return "only one statement is allowed"
    if not _READ_START.match(text):
        return "a read-only query starts with SELECT, WITH, SHOW, DESCRIBE, EXPLAIN or VALUES (set write: true for anything else)"
    word = _WRITE_WORDS.search(text)
    if word:
        return f"{word.group(1).upper()} is not allowed in a read-only query (set write: true)"
    if dialect in ("mssql", "generic") and _MSSQL_REACH.search(text):
        return "OPENQUERY, OPENROWSET, OPENDATASOURCE and xp_ / sp_ procedures are not allowed in a read-only query"
    return None


def not_one_statement(sql: str, dialect: str = "generic") -> Optional[str]:
    """Why the text is not exactly one statement (a ``;`` outside quotes and comments, or text that cannot be read with certainty)."""
    scanned = bare_statement(sql, dialect)
    if scanned is None:
        return _UNCERTAIN
    text = re.sub(r";\s*$", "", scanned.strip())
    if text == "":
        return "the statement is empty"
    return "only one statement is allowed" if ";" in text else None


async def run_read_only(session: Any, sql: str, values: list[Any], max_rows: Optional[int] = None) -> list[dict[str, Any]]:
    """Runs a read where the database itself refuses to write, as a second guard behind the keyword check: a read-only transaction on PostgreSQL and MySQL,
    ``PRAGMA query_only`` on SQLite (restored afterwards).  SQL Server has no such mode: there the keyword check is the only guard."""
    dialect = session.dialect
    if dialect in ("postgres", "mysql"):
        await session.exec("BEGIN READ ONLY" if dialect == "postgres" else "START TRANSACTION READ ONLY")
        try:
            return await session.query(sql, values, max_rows)
        finally:
            try:
                await session.exec("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
    if dialect == "sqlite":
        rows = await session.query("PRAGMA query_only")
        before = (rows[0].get("query_only") if rows else 0) or 0
        await session.exec("PRAGMA query_only = 1")
        try:
            return await session.query(sql, values, max_rows)
        finally:
            try:
                await session.exec(f"PRAGMA query_only = {1 if before else 0}")
            except Exception:  # noqa: BLE001
                pass
    return await session.query(sql, values, max_rows)


def create_databases_flow_steps(databases: Callable[[], Any]) -> list[FlowStepType]:
    async def execute(ctx: Any) -> Any:
        c = ctx.config
        name = str(c.get("connection") or "").strip()
        # An empty name is the default SQL connection
        db = databases().database(name or None)
        if db is None:
            raise FlowStepError("config_error", f"unknown database: {name}" if name else "unknown database: no default SQL connection")
        write = c.get("write") is True
        permissions = ctx.caller.permissions

        def can(p: str) -> bool:
            return has_cli_permission(permissions, p)

        if write and not can("databases:migrate"):
            raise FlowStepError("permission_denied", "writing needs databases:migrate")
        if not can("databases:query"):
            raise FlowStepError("permission_denied", "querying needs databases:query")
        sql = str(c.get("sql") or "")
        dialect = getattr(db.options.connection, "dialect", "generic")
        problem = not_one_statement(sql, dialect) if write else not_read_only(sql, dialect)
        if problem:
            raise FlowStepError("config_error", problem)
        raw_limit = c.get("maxRows")
        limit = DEFAULT_MAX_ROWS if raw_limit is None else raw_limit
        if isinstance(limit, bool) or not isinstance(limit, (int, float)) or int(limit) != limit or not 1 <= limit <= MAX_ROWS:
            raise FlowStepError("config_error", f"maxRows is from 1 to {MAX_ROWS}")
        limit = int(limit)
        parameters = c.get("parameters") if isinstance(c.get("parameters"), dict) else None
        text, values = sql, []
        if has_parameters(parameters):
            try:
                bound = bind_named_parameters(sql, parameters, "question")
                text, values = bound.sql, list(bound.values)
            except MissingParameterError as err:
                raise FlowStepError("config_error", str(err)) from None
        try:
            async with db.options.connection.session() as session:
                rows = await (session.query(text, values, limit + 1) if write else run_read_only(session, text, values, limit + 1))
        except Exception as err:  # noqa: BLE001
            raise FlowStepError("step_error", str(err)) from None
        rows = list(rows) if isinstance(rows, list) else []
        truncated = len(rows) > limit
        return FlowStepPort(port="out", output={"rows": rows[:limit] if truncated else rows, "rowCount": len(rows), "truncated": truncated})

    return [FlowStepType(
        type="databases.query", secrets=True, title="Query a database", group="Databases", icon="🗄️",
        description="Runs one SQL statement on a database of the databases plugin. Parameters are written @name in the SQL and bound from `parameters`. Read-only (a single SELECT-like "
                    "statement, in a read-only transaction where the database has one) unless `write` is on.",
        ports=["out"], required_permissions=["databases:query"],
        config_schema={"type": "object", "properties": {
            "connection": {"type": "string", "title": "Database", "description": "The database (its name); empty: the default SQL connection", "format": "database-connection",
                           "choices": {"provider": "connections", "params": {"kind": "sql"}}},
            "sql": {"type": "string", "title": "SQL", "format": "multiline", "verbatim": True, "description": "One statement; @name marks a parameter. Not a template: values go in `parameters`, never into the text"},
            "parameters": {"type": "object", "title": "Parameters", "description": "Values by name, bound to @name (templates are rendered first)"},
            "maxRows": {"type": "integer", "title": "Most rows", "description": f"Rows kept (default {DEFAULT_MAX_ROWS}, at most {MAX_ROWS})", "default": DEFAULT_MAX_ROWS},
            "write": {"type": "boolean", "title": "Allow writing", "description": "Run a statement that changes data; needs databases:migrate", "default": False}},
            "required": ["sql"]},
        output_schema={"type": "object", "properties": {"rows": {"type": "array"}, "rowCount": {"type": "integer"}, "truncated": {"type": "boolean"}}}, execute=execute)]
