"""The ``data_*`` MCP tools: every operation of the data explorer API as a tool.

The tools call the data explorer facade (``qodalis_server_data_explorer.data_explorer_facade``), the one set of functions the
``data`` server command calls too: the same input rules and the same executor and saved query service as the HTTP routes
of ``/api/qd/data-explorer``, as the same caller, so the source's permissions, rate limit, allowed objects, masked
columns, read-only rules and audit entries apply unchanged.  Each tool needs the permission ``data:query`` (an API
token's scopes decide who sees the tools); what the routes ask of a caller on top of it (``data:manage`` for shared saved
queries and for the grants and roles of ``data_access``, a source's ``export_permissions``) is asked here too.

Answers are the REST answers as structured JSON (a big integer stays a string).  A failure is a tool error whose text is
the message and whose structured content has ``error`` and, when the failure has one, ``errorCode``.  A statement that
changes data never runs without a ``confirmationToken`` (the first call answers with what it would change and a token, and
runs nothing).  A call stops its query when the client goes away.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from qodalis_server_data_explorer import (
    EXPORT_DEFAULT_ROWS,
    EXPORT_MAX_ROWS,
    DataAnswer,
    DataCall,
    DataExplorerFacade,
    DataExplorerFacadeOptions,
)
from qodalis_server_data_explorer.data_explorer_export import DATA_EXPLORER_EXPORT_FORMATS
from qodalis_server_data_explorer.data_explorer_policy import (
    outside_access_error,
    query_parse_error,
    read_only_error,
    split_sql_statements,
    statement_irreversible,
    statement_kind,
)
from qodalis_server_data_explorer.policy.limits import is_read_only, language_name
from qodalis_server_abstractions import scrub_secrets
from .core import TIER_BUILTIN, McpCallContext, McpTool, McpToolResult, object_schema

READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}

EXPORT_FORMATS = ["csv", "json", "ndjson"]
SAVED_SCOPES = ["mine", "shared", "all"]

assert tuple(EXPORT_FORMATS) == tuple(DATA_EXPLORER_EXPORT_FORMATS)


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def failure(message: str, code: str | None = None, **extra: Any) -> McpToolResult:
    """A tool error: the message as text and ``{ error, errorCode? }`` (plus ``extra``) as structured content."""
    # The one place every tool error leaves through: no connection string or password reaches the client
    message = scrub_secrets(message)
    data: dict[str, Any] = {"error": message}
    if code:
        data["errorCode"] = code
    data.update(extra)
    return McpToolResult(text=message, structured=data, is_error=True)


def _failed(answer: DataAnswer) -> McpToolResult:
    """A tool error from a refused or failed operation: its message, its structured ``{ error, errorCode?, ... }``."""
    return McpToolResult(text=answer.error or "The operation failed", structured=answer.data, is_error=True)


def _answer(answer: DataAnswer, text: Callable[[dict[str, Any]], str] | None = None) -> McpToolResult:
    """The answer of an operation as a tool result: its JSON as text (or ``text`` of it), or its failure."""
    if not answer.ok:
        return _failed(answer)
    return McpToolResult(text=text(answer.data) if text else _json(answer.data), structured=answer.data)


def _guard(fn: Callable[[dict[str, Any], McpCallContext], Any]) -> Callable[..., Any]:
    """An unexpected error becomes a tool error with the message (never a protocol error)."""

    async def call(arguments: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(arguments, context)  # type: ignore[no-any-return]
        except Exception as exc:  # noqa: BLE001 - reported to the client
            code = getattr(exc, "error_code", None)
            return failure(str(exc) or type(exc).__name__, code if isinstance(code, str) else None)

    return call


def _rows_text(result: Any) -> str:
    columns = list(result.columns or [])
    rows = result.rows or []
    lines: list[str] = []
    if rows and isinstance(rows[0], dict):
        columns = columns or list(rows[0].keys())
        lines.append(" | ".join(columns))
        lines.extend(" | ".join(str(r.get(c, "")) for c in columns) for r in rows)
    elif columns or rows:
        if columns:
            lines.append(" | ".join(columns))
        lines.extend(" | ".join(str(c) for c in r) for r in rows)
    lines.append(f"({result.row_count} row{'s' if result.row_count != 1 else ''}{', truncated' if result.truncated else ''})")
    return "\n".join(lines)


def _confirmation_text(answer: DataAnswer) -> str:
    """What a person is told when a statement that changes data was not run."""
    confirmation = answer.confirmation or {}
    lines = [
        "NOT EXECUTED: this request changes data. Show it to the person, and run it only if they agree, by calling this tool again "
        f"with the same arguments and \"confirmationToken\": \"{confirmation.get('token')}\" (single use, valid for 5 minutes)."
    ]
    for item in confirmation.get("statements", []):
        parts = [str(item.get("statement", "")).strip()]
        if item.get("object"):
            parts.append(f"object: {item['object']}")
        if item.get("estimatedRows") is not None:
            parts.append(f"about {item['estimatedRows']} rows")
        lines.append("- " + " | ".join(p for p in parts if p))
    return "\n".join(lines)


def _query_result(answer: DataAnswer) -> McpToolResult:
    """The tool result of a query: the table as text, the confirmation to ask, or its failure."""
    result = answer.result
    if result is None:
        return _failed(answer)
    if result.error_code == "confirmation_required":
        return McpToolResult(text=_confirmation_text(answer), structured=answer.data)
    if not result.success:
        return McpToolResult(text=result.error or "query failed", structured=answer.data, is_error=True)
    return McpToolResult(text=_rows_text(result), structured=answer.data)


class DataExplorerMcpToolProvider:
    """The ``data_*`` tools (see the module's doc): ``data_sources``, ``data_schema``, ``data_query``, ``data_objects``,
    ``data_describe``, ``data_browse``, ``data_count``, ``data_explain``, ``data_relations``, ``data_access``,
    ``data_cancel``, ``data_export`` and, when the server keeps saved queries, ``data_saved_list``, ``data_saved_get``,
    ``data_saved_create``, ``data_saved_update``, ``data_saved_delete`` and ``data_saved_run``."""

    mcp_tier = TIER_BUILTIN
    name = "data-explorer"

    def __init__(
        self,
        registry: Any,
        executor: Any,
        caller: Callable[[McpCallContext], Any] | None = None,
        saved_queries: Any = None,
    ) -> None:
        self.registry = registry
        self.executor = executor
        #: Who makes a call (the source's permissions, rate limit and audit apply to it).
        self.caller = caller or (lambda _context: None)
        #: ``SavedQueriesOptions`` (the store is read on every call), or ``None`` when the server has no saved queries.
        self.saved_queries = saved_queries
        #: The operations: the same functions the ``data`` server command calls.
        self.facade = DataExplorerFacade(DataExplorerFacadeOptions(
            registry=lambda: registry, executor=lambda: executor, saved_queries=saved_queries,
        ))

    def _store(self) -> Any:
        return self.saved_queries.store() if self.saved_queries is not None else None

    def _call_of(self, ctx: McpCallContext) -> DataCall:
        """Who calls, and the signal a client that goes away sets (it stops the query)."""
        return DataCall(caller=self.caller(ctx), signal=getattr(ctx, "signal", None))

    def classify_statement(self, source: Any, query: Any) -> str:
        """The class of running ``query`` on ``source``, from the statement (spec 5.1), read by the data explorer's own lexer and policy:

        - ``read`` when the source itself only reads (it refuses a write whatever the text), or the read-only guard says the text only reads;
        - ``change`` for one statement that inserts, updates, deletes or changes the schema;
        - ``destructive`` for anything that cannot be told apart from the worst: no source or text, an unknown source, several statements (a script), a text
          the policy cannot read, a routine call (``exec``, ``call``), what cannot be undone (``drop``, ``truncate``, ``alter ... drop``, a ``delete`` or
          ``update`` with no condition, a Mongo ``deleteMany`` / ``updateMany`` with an empty filter) and every other write.

        It never answers ``read`` for a statement it could not check."""
        if not isinstance(source, str) or not isinstance(query, str) or not query.strip():
            return "destructive"
        entry = self.registry.get(source)
        if entry is None:
            return "destructive"
        options = entry.options
        if is_read_only(options):
            return "read"
        language = options.language
        dialect = getattr(options, "dialect", None)
        dialect = getattr(dialect, "value", dialect)
        refusal = (outside_access_error(language, query, dialect) if getattr(entry.provider, "read_only_queries", False)
                   else read_only_error(language, query, dialect))
        parse_error = query_parse_error(language, query)
        if not refusal and not parse_error:
            return "read"
        # A script: one of its statements may be a write whatever the others are
        if language_name(language) == "sql" and len(split_sql_statements(query, dialect)) != 1:
            return "destructive"
        # Text the reader cannot parse is never less than the worst
        if parse_error:
            return "destructive"
        if statement_kind(language, query, dialect) in ("insert", "update", "delete", "ddl"):
            # What cannot be undone, or cannot be told to, is destructive
            return "destructive" if statement_irreversible(language, query, dialect) else "change"
        # Including a text the kind calls a read that the read-only guard refuses: it cannot be understood
        return "destructive"

    async def classify_saved_run(self, args: dict[str, Any], ctx: McpCallContext) -> str:
        """From the saved statement, found as the run finds it; a query that cannot be found or is not tied to a source is the worst case."""
        saved = await self.facade.saved_statement(args, self._call_of(ctx))
        return self.classify_statement(saved[0], saved[1]) if saved else "destructive"

    # ── The tools ───────────────────────────────────────────────────

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        facade, call_of = self.facade, self._call_of

        async def data_sources(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.sources(call_of(ctx)), lambda data: "\n".join(
                f"{s.get('name')}: {s.get('description', '')} ({s.get('language')})" for s in data["sources"]
            ))

        async def data_schema(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            def text(data: dict[str, Any]) -> str:
                lines = []
                for table in data.get("tables", []):
                    cols = ", ".join(f"{c['name']} {c['type']}" for c in table.get("columns", []))
                    lines.append(f"{table['name']} ({table['type']}): {cols}")
                return "\n".join(lines)

            return _answer(await facade.schema(args, call_of(ctx)), text)

        async def data_query(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _query_result(await facade.execute(args, call_of(ctx)))

        async def data_cancel(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.cancel(args, call_of(ctx)), lambda data: f"Cancelled request {data['requestId']}.")

        async def data_export(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.export_text(args, call_of(ctx)), lambda data: str(data["content"]))

        async def data_objects(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.objects(args, call_of(ctx)))

        async def data_describe(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.describe(args, call_of(ctx)))

        async def data_browse(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.browse(args, call_of(ctx)))

        async def data_count(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.count(args, call_of(ctx)))

        async def data_explain(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.explain(args, call_of(ctx)))

        async def data_relations(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.relations(args, call_of(ctx)))

        async def data_access(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.access(args, call_of(ctx)))

        async def data_saved_list(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            def text(data: dict[str, Any]) -> str:
                lines = [f"{q['id']}: {q['name']} ({q.get('source') or q.get('language')}{', shared' if q.get('shared') else ''})" for q in data["items"]]
                return "\n".join(lines) or "(no saved queries)"

            return _answer(await facade.saved_list(args, call_of(ctx)), text)

        async def data_saved_get(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.saved_get(args, call_of(ctx)))

        async def data_saved_create(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.saved_create(args, call_of(ctx)))

        async def data_saved_update(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.saved_update(args, call_of(ctx)))

        async def data_saved_delete(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _answer(await facade.saved_delete(args, call_of(ctx)), lambda data: f"Deleted saved query {data['id']}.")

        async def data_saved_run(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _query_result(await facade.saved_run(args, call_of(ctx)))

        # ── The definitions ─────────────────────────────────────────

        source = {"type": "string", "description": "Name of the data source, as data_sources lists it."}
        obj = {"type": "string", "description": "Name of the object (table, view, collection, key or index) exactly as data_objects lists it."}
        parameters = {
            "type": "object",
            "description": "Values for the named parameters of the query: @name in a SQL query, by name (a list value fills IN (@ids)). "
                           "Leave out when the query has none.",
        }
        parameter_types = {
            "type": "object",
            "description": "The type of a parameter by name, for an exact number: \"integer\", \"decimal\" or \"number\" (also \"text\", \"boolean\", \"date\", \"datetime\", \"null\", \"json\"). "
                           "Send a number a double cannot hold (an integer beyond 2^53, a decimal with more than 15 significant digits) as a string and name its type here, "
                           "so it is bound exactly. Leave out when not needed.",
        }
        request_id = {
            "type": "string",
            "description": "A name you choose (at most 128 characters) for this run so data_cancel can stop it while it runs. "
                           "One caller cannot run two requests with the same id at once.",
        }
        confirmation_token = {
            "type": "string",
            "description": "The confirmationToken of the answer that listed what this exact source, query and parameters would change, sent only after "
                           "the person has seen it and agreed. Single use, valid for 5 minutes, bound to you. Without a valid token a statement that "
                           "changes data is not run: the answer lists the statements and a fresh token.",
        }
        confirmed = {
            "type": "boolean",
            "description": "Deprecated and ignored: a statement that changes data runs only with confirmationToken.",
        }
        statement = {
            "type": ["integer", "string"],
            "description": "For a script of several statements: the number of the one to run (from 0), or \"all\" (the default). "
                           "Leave out for a single query.",
        }
        saved_id = {"type": "string", "description": "Id of the saved query, as data_saved_list shows it."}
        saved_fields = {
            "name": {"type": "string", "description": "Name of the saved query, 1 to 120 characters."},
            "description": {"type": "string", "description": "What the query is for (optional, at most 500 characters)."},
            "source": {"type": ["string", "null"], "description": "The source the query runs on, or null for a query any source of the language may run (then give language)."},
            "language": {"type": "string", "description": "Language of the query (sql, json, redis, elasticsearch); needed only when source is null."},
            "query": {"type": "string", "description": "The query text, in the language of the source."},
            "parameters": {"type": "object", "description": "Default values of the query's named parameters."},
            "shared": {"type": "boolean", "description": "Share the query with everyone who may use its source. Needs the data:manage permission. Default false (private)."},
        }
        query_tool_note = (
            " The source's read-only rule, allowed objects, masked columns, row cap and rate limit apply. A statement that changes data "
            "is not run on the first call: the answer says what it would change and gives a confirmationToken; after the person agrees, call again with the same arguments and that confirmationToken (single use, valid for 5 minutes)."
        )

        tools: list[McpTool] = [
            McpTool(
                "data_sources",
                "List the data sources you may use: name, language, kind (relational, document, keyvalue, search), the terms the source uses "
                "(table, row, ...), what it can do (capabilities: browse, count, explain, export, relations, access, savedQueries, cancel), "
                "its row cap, whether it is read-only and whether you may export from it. Start here.",
                object_schema(), _guard(data_sources), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_schema", "Schema (tables or collections and their columns) of a data source, as far as the source allows it.",
                object_schema({"source": source}, ["source"]), _guard(data_schema), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_query",
                "Run a query or a script against a data source and return its rows (several result sets for a script)." + query_tool_note,
                object_schema({
                    "source": source,
                    "query": {"type": "string", "description": "The query in the source's language (SQL, a MongoDB JSON command, a Redis command, an Elasticsearch request)."},
                    "parameters": parameters,
                    "parameterTypes": parameter_types,
                    "statement": statement,
                    "requestId": request_id,
                    "confirmationToken": confirmation_token,
                    "confirmed": confirmed,
                }, ["source", "query"]),
                _guard(data_query), ["data:query"], dict(DESTRUCTIVE),
                # The class follows the statement; the annotation stays the worst case for clients that read only that
                classify=lambda args, _ctx: self.classify_statement(args.get("source"), args.get("query")),
            ),
            McpTool(
                "data_objects",
                "List the objects of a data source: tables and views (SQL), collections (MongoDB), keys (Redis) or indices (Elasticsearch). "
                "Filtered by the source's allowed objects. Use \"page\" and \"size\" (SQL, MongoDB) or \"cursor\" (Redis, Elasticsearch: "
                "pass the nextCursor of the previous answer).",
                object_schema({
                    "source": source,
                    "namespace": {"type": "string", "description": "Only objects of this schema or database (SQL: the schema name)."},
                    "q": {"type": "string", "description": "Only objects whose name contains this text (case-insensitive)."},
                    "page": {"type": "integer", "description": "Page number, starting at 1 (sources that page by number; default 1)."},
                    "size": {"type": "integer", "description": "Objects per page, from 1 to 100."},
                    "cursor": {"type": "string", "description": "Continue after this cursor: the nextCursor of the previous answer (sources that page by cursor)."},
                }, ["source"]),
                _guard(data_objects), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_describe",
                "Describe one object of a data source: its fields (name, type, key, nullable, default), indexes, references, properties "
                "and a sample of rows. Supported by sources that can list their objects (SQL, MongoDB, Redis, Elasticsearch); the "
                "object must be one data_objects lists.",
                object_schema({"source": source, "object": obj}, ["source", "object"]),
                _guard(data_describe), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_browse",
                "Read a page of rows of an object without writing a query, optionally sorted by a field data_describe lists. Supported by "
                "sources that can browse (SQL, MongoDB, Redis, Elasticsearch; see the \"browse\" capability of data_sources).",
                object_schema({
                    "source": source,
                    "object": obj,
                    "page": {"type": "integer", "description": "Page number, starting at 1 (sources that page by number; default 1)."},
                    "size": {"type": "integer", "description": "Rows per page, from 1 to 200 (default 50)."},
                    "cursor": {"type": "string", "description": "Continue after this cursor: the nextCursor of the previous answer (sources that page by cursor)."},
                    "sort": {
                        "type": "object",
                        "description": "Sort by one field that data_describe lists; descending is false by default.",
                        "properties": {"field": {"type": "string"}, "descending": {"type": "boolean"}},
                        "required": ["field"],
                    },
                    "requestId": request_id,
                }, ["source", "object"]),
                _guard(data_browse), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_count",
                "Count the rows of an object (an exact count, or an estimate: the answer says which). Supported by sources that can count "
                "(SQL, MongoDB, Redis, Elasticsearch).",
                object_schema({"source": source, "object": obj}, ["source", "object"]),
                _guard(data_count), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_explain",
                "Show the execution plan of one query without running it. Supported by SQL sources (PostgreSQL, MySQL, SQLite, SQL "
                "Server), MongoDB (find and aggregate) and Elasticsearch; the query passes the same checks as data_query.",
                object_schema({
                    "source": source,
                    "query": {"type": "string", "description": "One query in the source's language; it is explained, not run."},
                    "parameters": parameters,
                    "parameterTypes": parameter_types,
                    "requestId": request_id,
                }, ["source", "query"]),
                _guard(data_explain), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_relations",
                "The objects (tables and views) of a relational data source with their fields and the foreign keys among them, for a "
                "diagram of how the tables relate. Filtered by the source's allowed objects and hidden columns. Supported by SQL sources "
                "(see the \"relations\" capability of data_sources).",
                object_schema({
                    "source": source,
                    "namespace": {"type": "string", "description": "Only objects of this schema (the schema name)."},
                    "q": {"type": "string", "description": "Only objects whose name contains this text (case-insensitive)."},
                    "limit": {"type": "integer", "description": "Most objects to list, from 1 to 500 (default 200); the answer says when it was cut."},
                }, ["source"]),
                _guard(data_relations), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_access",
                "Who a data source connects as and what that database account may do: a summary (read, write, ddl, admin) and the "
                "privileges per object. The grants and roles are included only for a caller with the data:manage permission. Cached for "
                "60 seconds; pass refresh to read again.",
                object_schema({
                    "source": source,
                    "q": {"type": "string", "description": "Only objects whose name contains this text (case-insensitive)."},
                    "page": {"type": "integer", "description": "Page of the object list, starting at 1 (default 1)."},
                    "size": {"type": "integer", "description": "Objects per page, from 1 to 100."},
                    "refresh": {"type": "boolean", "description": "Read the account again instead of the answer cached for 60 seconds."},
                }, ["source"]),
                _guard(data_access), ["data:query"], dict(READ_ONLY),
            ),
            McpTool(
                "data_cancel",
                "Stop a request that is still running, by the requestId you gave it (data_query, data_browse, data_explain or data_export). "
                "Answers an error when no running request of yours has that id.",
                object_schema({"requestId": {"type": "string", "description": "The requestId of the running request."}}, ["requestId"]),
                _guard(data_cancel), ["data:query"], {"readOnlyHint": False, "destructiveHint": False},
            ),
            McpTool(
                "data_export",
                "Export the rows of one query that only reads, or of a whole object, as text in a format: csv (with a header row), json "
                "(one array) or ndjson (one object per line). At most maxRows rows come back (the answer says when it was cut); the source's "
                "own export limit and its export permission apply. For more rows than fit, page with data_browse or narrow the query.",
                object_schema({
                    "source": source,
                    "query": {"type": "string", "description": "A query that reads, to export its rows. Give this or object."},
                    "object": {"type": "string", "description": "An object to export all rows of, as data_objects lists it. Give this or query."},
                    "format": {"type": "string", "enum": EXPORT_FORMATS, "description": "csv (default), json or ndjson."},
                    "parameters": parameters,
                    "parameterTypes": parameter_types,
                    "maxRows": {"type": "integer", "description": f"Most rows to return, 1 to {EXPORT_MAX_ROWS} (default {EXPORT_DEFAULT_ROWS})."},
                    "requestId": request_id,
                }, ["source"]),
                _guard(data_export), ["data:query"], dict(READ_ONLY),
            ),
        ]

        if self._store() is not None:
            tools += [
                McpTool(
                    "data_saved_list",
                    "List the saved queries you may see: your own private ones and the shared ones for sources you may use. "
                    "Answers { items, total }.",
                    object_schema({
                        "scope": {"type": "string", "enum": SAVED_SCOPES, "description": "mine (yours), shared, or all (default)."},
                        "source": {"type": "string", "description": "Only queries of this source."},
                        "q": {"type": "string", "description": "Only queries whose name or text contains this."},
                        "page": {"type": "integer", "description": "Page number, from 1 (default 1)."},
                        "size": {"type": "integer", "description": "Queries per page, 1 to 100 (default 20)."},
                    }),
                    _guard(data_saved_list), ["data:query"], dict(READ_ONLY),
                ),
                McpTool(
                    "data_saved_get", "Read one saved query: its text, source, default parameters, owner and version.",
                    object_schema({"id": saved_id}, ["id"]), _guard(data_saved_get), ["data:query"], dict(READ_ONLY),
                ),
                McpTool(
                    "data_saved_create",
                    "Save a query under a name. It is private to you unless shared is true (which needs the data:manage permission).",
                    object_schema(saved_fields, ["name", "query"]), _guard(data_saved_create), ["data:query"], None,
                ),
                McpTool(
                    "data_saved_update",
                    "Change a saved query. Send every field you want to keep (the update replaces the saved query) and its current version; "
                    "when someone changed it meanwhile the answer is a version_conflict error that holds the current query. "
                    "A shared query can be changed only with the data:manage permission.",
                    object_schema({"id": saved_id, "version": {"type": "integer", "description": "The version you read (data_saved_get), from 1."}, **saved_fields},
                                  ["id", "version", "name", "query"]),
                    _guard(data_saved_update), ["data:query"], dict(DESTRUCTIVE),
                ),
                McpTool(
                    "data_saved_delete", "Delete a saved query for good. A shared query can be deleted only with the data:manage permission.",
                    object_schema({"id": saved_id}, ["id"]), _guard(data_saved_delete), ["data:query"], dict(DESTRUCTIVE),
                ),
                McpTool(
                    "data_saved_run",
                    "Run a saved query, by its id or its name, with values for its named parameters (they replace the defaults saved with it)." + query_tool_note,
                    object_schema({
                        "id": saved_id,
                        "name": {"type": "string", "description": "Name of the saved query, when you do not have its id (must match one query exactly)."},
                        "source": {"type": "string", "description": "The source to run on, only for a saved query that is not tied to one."},
                        "parameters": parameters,
                        "parameterTypes": parameter_types,
                        "statement": statement,
                        "requestId": request_id,
                        "confirmationToken": confirmation_token,
                        "confirmed": confirmed,
                    }),
                    _guard(data_saved_run), ["data:query"], dict(DESTRUCTIVE),
                    classify=self.classify_saved_run,
                ),
            ]
        return tools
