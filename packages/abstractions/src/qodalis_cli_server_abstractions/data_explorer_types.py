"""Data Explorer type definitions for the Qodalis CLI server."""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Any, Callable, Literal


class DataExplorerLanguage(str, Enum):
    """Supported query languages for data explorer providers."""

    SQL = "sql"
    JSON = "json"
    SHELL = "shell"
    GRAPHQL = "graphql"
    REDIS = "redis"
    ELASTICSEARCH = "elasticsearch"


class DataExplorerOutputFormat(str, Enum):
    """Output formats for data explorer query results."""

    TABLE = "table"
    JSON = "json"
    CSV = "csv"
    RAW = "raw"


#: The SQL dialect of a ``sql`` source (what a query builder or report compiles to).
DataExplorerDialect = Literal["postgres", "mssql", "mysql", "sqlite"]

#: What a source does with ``mask_columns`` and ``drop_columns``: see :attr:`DataExplorerProviderOptions.masking`.
DataExplorerMaskingMode = Literal["off", "results", "strict"]

#: What kind of database a source is: it decides what the object tree and the editor offer.
DataExplorerKind = Literal["relational", "document", "keyvalue", "search", "other"]


@dataclass
class DataExplorerTerms:
    """The words a source uses for its things; the Console translates them.

    ``object`` is ``table``, ``collection``, ``key``, ``index`` or ``object``; ``field``
    is ``column`` or ``field``; ``namespace`` (when the source has such a level that
    groups objects) is ``schema`` or ``database``."""

    object: str = "object"
    field: str = "field"
    namespace: str | None = None


@dataclass
class DataExplorerCapabilities:
    """What a source can do, so the Console shows only what works."""

    #: The source lists its objects (``list_objects_async`` or a schema).
    objects: bool = False
    #: The source describes one object (fields, indexes, references, properties).
    describe: bool = False
    #: The source browses an object, by ``"page"`` or ``"cursor"``; ``False`` when it cannot.
    browse: Literal[False, "page", "cursor"] = False
    #: Browse accepts one sort field.
    browse_sort: bool = False
    #: The source counts the rows of an object.
    count: bool = False
    #: The source explains a query.
    explain: bool = False
    #: ``database``: a running query is stopped on the database.  ``request``: the
    #: server stops waiting and the database may finish it.
    cancel: Literal["database", "request"] = "request"
    #: One execute can answer with several result sets.
    multiple_results: bool = False
    #: The query language has parameters.
    parameters: bool = False
    #: The caller may export.
    export: bool = False
    #: The server has the saved query store.
    saved_queries: bool = False
    #: The caller may write shared saved queries.
    manage_saved_queries: bool = False
    #: The source lists the relations between its objects (``list_relations_async``; a source option can switch it off).
    relations: bool = False
    #: The source reports who it connects as and what that account may do (``describe_access_async``; a source option can
    #: switch it off).
    access: bool = False


@dataclass
class DataExplorerTemplate:
    """A predefined query template with optional parameters."""

    name: str
    query: str
    description: str | None = None
    parameters: dict[str, Any] | None = None


@dataclass
class DataExplorerParameterDescriptor:
    """Describes a parameter accepted by a data explorer provider."""

    name: str
    description: str | None = None
    required: bool = False
    default_value: Any = None


@dataclass
class DataExplorerRateLimit:
    """Rate limit of a data source: at most ``max_queries`` executes per
    caller per ``window_seconds``."""

    max_queries: int
    window_seconds: float


@dataclass
class DataExplorerProviderOptions:
    """Configuration options for a data explorer provider."""

    name: str
    description: str
    language: DataExplorerLanguage = DataExplorerLanguage.SQL
    default_output_format: DataExplorerOutputFormat = DataExplorerOutputFormat.TABLE
    parameters: list[DataExplorerParameterDescriptor] = field(default_factory=list)
    templates: list[DataExplorerTemplate] = field(default_factory=list)
    timeout: int = 30000
    #: Most rows a query returns.  ``None`` (the default): 1000 for the API and MCP, no cap for a trusted in-process
    #: caller such as the reports plugin, which sets its own limit with the request.
    max_rows: int | None = None
    #: Permissions the caller must hold (all of them, besides ``data:query``)
    #: to see and use the source.  Ignored on an open server.
    required_permissions: list[str] | None = None
    #: Queries may only read (default ``True``): the server checks the query
    #: by language and SQL providers run it in a read-only transaction.  Set
    #: ``False`` for a source that writes.
    read_only: bool = True
    #: Glob patterns (``*``, case-insensitive) of the tables (``schema.table``
    #: or ``table``), collections, Redis keys or Elasticsearch indices the
    #: source shows and accepts.  Best effort: the database account's
    #: permissions are the real boundary.
    allowed_objects: list[str] | None = None
    #: Glob patterns of columns/fields whose values are replaced by ``***``.
    mask_columns: list[str] | None = None
    #: Glob patterns of columns/fields removed from results and the schema.
    drop_columns: list[str] | None = None
    #: What a source does with ``mask_columns`` and ``drop_columns`` (default ``"strict"`` when the source has rules):
    #:
    #: - ``"strict"``: the query-text checks refuse what they cannot follow (an alias, an expression, a filter or a sort on a masked column, a whole row) and
    #:   result columns are masked or dropped by name.  The protection this option set promised until now.
    #: - ``"results"``: the query text is never refused because of masks or drops; only result columns whose NAME matches a rule are masked or dropped, in every
    #:   operation.  A convenience, not protection: an alias or an expression returns the real value, and a sort or filter on a masked column tells its order.
    #: - ``"off"``: the rules are ignored (kept in the configuration, not applied).
    #:
    #: ``allowed_objects`` and read-only are separate and unaffected.  An unknown value is a configuration error (``register`` raises ``ValueError``).
    masking: DataExplorerMaskingMode | None = None
    #: Write every execute to the audit log when the server has one.
    audit: bool = True
    #: At most ``max_queries`` executes per caller per ``window_seconds``.
    rate_limit: DataExplorerRateLimit | None = None
    #: Permissions needed to export results (``json``/``csv`` output in the
    #: web CLI).  Advisory.
    export_permissions: list[str] | None = None
    #: A read-only SQL query that fails because a table or column without
    #: quotes does not exist (PostgreSQL folds such names to lower case) runs
    #: again with the name as the schema spells it, quoted
    #: (``select * from Users`` runs as ``select * from "Users"``), when
    #: exactly one visible name matches.  ``DataExplorerResult.executed_query``
    #: then shows the query that ran.
    fix_name_case: bool = True
    #: The SQL dialect, for ``sql`` sources whose database is known (set by the Postgres, SQL Server, MySQL and
    #: SQLite plugins).
    dialect: DataExplorerDialect | None = None
    #: What kind of database this is.  Default: derived from the language (sql:
    #: relational, json/shell: document, redis: keyvalue, elasticsearch: search,
    #: otherwise other).
    kind: DataExplorerKind | None = None
    #: The words the source uses for its things.  Default: derived from the kind.
    terms: DataExplorerTerms | None = None
    #: Most rows an export reads (default 100000).
    export_max_rows: int = 100000
    #: ``False`` switches the relations capability off (the route answers ``not_supported``).
    relations: bool | None = None
    #: ``False`` switches the access capability off (the route answers ``not_supported``).
    access: bool | None = None
    #: Set to ``"code"`` by a plugin that registers the source its host's code options described: the server then keeps it ``code`` instead of marking it
    #: ``plugin``.  Not listed by ``GET /sources`` (the entry's ``origin`` is).
    origin: Literal["code"] | None = None


#: Why the server refused a data explorer query.
DataExplorerErrorCode = Literal[
    "forbidden", "rate_limited", "read_only", "object_not_allowed", "masked_column", "unknown_source",
    "missing_parameter", "cancelled", "timeout", "confirmation_required", "single_statement", "not_supported",
    "unknown_object", "duplicate_request", "query_too_long", "invalid_parameter",
]


def is_read_only_source(options: Any) -> bool:
    """Whether a source only reads (``read_only`` defaults to ``True``)."""
    return getattr(options, "read_only", True) is not False


@dataclass
class DataExplorerCaller:
    """Who runs a data explorer request, as the server knows it.

    ``has_permission`` is ``None`` on an open server (no auth provider):
    permission options are then not enforced."""

    user_id: str | None = None
    user_name: str | None = None
    #: The client address, for rate limiting anonymous callers.
    remote_address: str | None = None
    has_permission: Callable[[str], bool] | None = None
    #: The id of the API token the request came with (``None`` when it did not use one); the write confirmation binds to it.
    token_id: str | None = None


@dataclass
class DataExplorerAuditEntry:
    """An audit entry the data explorer writes (event ``data_query``)."""

    event: str
    user_id: str
    user_name: str
    metadata: dict[str, Any]


@dataclass
class DataExplorerExecutionContext:
    """Context passed to a data explorer provider when executing a query."""

    query: str
    parameters: dict[str, Any]
    options: DataExplorerProviderOptions
    #: Set when the run is cancelled (``asyncio.Event``); ``None`` when it cannot be.
    signal: Any = None
    #: Read at most ``max_rows + 1`` rows, so the server can tell the result was cut.
    #: The executor always sets it; it is optional because code that builds a
    #: context by hand predates it.
    max_rows: int | None = None


@dataclass
class DataExplorerResultSet:
    """One result set.  SQL rows travel as lists with ``columns``, so two columns
    with the same name keep both values; document sources send dicts and
    ``columns=None``."""

    columns: list[str] | None
    rows: list[list[Any]] | list[dict[str, Any]]
    row_count: int
    truncated: bool
    execution_time: int
    #: Type of each column, parallel to ``columns``; ``None`` where unknown.
    column_types: list[str | None] | None = None
    #: Rows a write changed.
    affected_rows: int | None = None
    #: The statement that produced this set, in a script.
    statement: str | None = None
    #: Why the statement did not complete (it failed, or it was not run because an earlier one failed); ``None`` otherwise.
    error: str | None = None


@dataclass
class DataExplorerResult:
    """Result returned from a data explorer query execution."""

    success: bool
    source: str
    language: DataExplorerLanguage
    default_output_format: DataExplorerOutputFormat
    execution_time: int
    columns: list[str] | None
    rows: list[list[Any]] | list[dict[str, Any]]
    row_count: int
    truncated: bool
    error: str | None
    #: Why the server refused the query, when it did: ``forbidden`` (missing
    #: permission, 403), ``rate_limited`` (429), ``read_only``,
    #: ``object_not_allowed``, ``masked_column``, ``unknown_source``,
    #: ``missing_parameter`` (a ``@name`` of the query has no value).
    error_code: DataExplorerErrorCode | None = None
    #: The query as the server ran it, when it differs from the one sent (see
    #: ``DataExplorerProviderOptions.fix_name_case``); omitted when ``None``.
    executed_query: str | None = None
    #: The result sets, when the query ran several statements or one statement
    #: answered several sets; the top-level fields then describe the first.
    results: list[DataExplorerResultSet] | None = None
    #: Notices from the database (PostgreSQL ``RAISE``, SQL Server ``PRINT``).
    messages: list[str] | None = None
    #: Type of each column, parallel to ``columns``; ``None`` where unknown.
    #: Integers beyond 2^53 and decimals travel as strings and are named here.
    column_types: list[str | None] | None = None
    #: Rows a write changed.
    affected_rows: int | None = None
    #: Set with ``error_code == "confirmation_required"``: the statements that
    #: change data and need ``confirmation_token``
    #: (``{"statements": [{"statement", "kind", "object"?, "estimatedRows"?}], "token"}``).
    confirmation: dict[str, Any] | None = None


@dataclass
class DataExplorerExecuteRequest:
    """Request payload for executing a data explorer query."""

    source: str
    query: str
    parameters: dict[str, Any] | None = None
    #: Names this run so ``POST /cancel`` can stop it.
    request_id: str | None = None
    #: Which statement of a script to run: ``"all"`` (default) or the 0-based index.
    statement: str | int | None = None
    #: Deprecated and ignored: a statement that changes data runs only with ``confirmation_token``.
    confirm_writes: bool | None = None
    #: Deprecated and ignored: a statement that changes data runs only with ``confirmation_token``.
    confirmed: bool | None = None
    #: The ``confirmation.token`` of the ``confirmation_required`` answer for exactly this source, text and parameters.
    confirmation_token: str | None = None
    #: The type of parameters whose value is a string (``integer``, ``decimal``, ``number`` bind exactly).
    parameter_types: dict[str, str] | None = None


@dataclass
class DataExplorerSchemaColumn:
    """Describes a single column in a data explorer schema."""

    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False


@dataclass
class DataExplorerSchemaTable:
    """Describes a table or collection in a data explorer schema."""

    name: str
    type: str
    columns: list[DataExplorerSchemaColumn] = field(default_factory=list)
    #: The schema or database the table belongs to, when the source has that level.
    namespace: str | None = None


@dataclass
class DataExplorerSchemaResult:
    """Schema introspection result from a data explorer provider."""

    source: str
    tables: list[DataExplorerSchemaTable] = field(default_factory=list)


# ── The workbench contract: objects, describe, browse, count, explain ─────────


@dataclass
class DataExplorerSourceInfo:
    """Metadata about a registered data explorer source (the shape of ``GET /sources``)."""

    name: str
    description: str
    language: DataExplorerLanguage
    default_output_format: DataExplorerOutputFormat
    templates: list[DataExplorerTemplate] = field(default_factory=list)
    parameters: list[DataExplorerParameterDescriptor] = field(default_factory=list)
    #: The SQL dialect, when the source's plugin says it.
    dialect: DataExplorerDialect | None = None
    #: Queries may only read.
    read_only: bool | None = None
    #: The caller may export results (``json``/``csv``).
    can_export: bool | None = None
    #: What kind of database this is.
    kind: DataExplorerKind | None = None
    #: The words the source uses for its things.
    terms: DataExplorerTerms | None = None
    #: What the source can do for this caller.
    capabilities: DataExplorerCapabilities | None = None
    #: Most rows a query returns on this source.
    max_rows: int | None = None
    #: The effective masking mode, only when the source has mask or drop rules.
    masking: DataExplorerMaskingMode | None = None


@dataclass
class DataExplorerObject:
    """A thing a source holds: a table, view, collection, key or index."""

    #: The name to pass back to the server (the server checks it is one the source lists).
    name: str
    #: The name to show.
    label: str
    #: ``table``, ``view``, ``collection``, ``key``, ``index``, ...
    type: str
    #: The schema or database, when the source has that level.
    namespace: str | None = None
    #: A finer type, e.g. the Redis type of a key.
    subtype: str | None = None
    #: Row count when cheap to know.
    rows: int | None = None


@dataclass
class DataExplorerObjectsRequest:
    """Request for one page of a source's objects.  Paged by ``page`` and ``size``, or by ``cursor``."""

    namespace: str | None = None
    #: Case-insensitive text the name contains.
    q: str | None = None
    page: int | None = None
    size: int | None = None
    cursor: str | None = None


@dataclass
class DataExplorerObjectsPage:
    """One page of a source's objects."""

    source: str
    items: list[DataExplorerObject] = field(default_factory=list)
    #: ``None`` when the source cannot tell (cursor paging).
    total: int | None = None
    #: Pass as ``cursor`` for the next page; ``None`` on the last.
    next_cursor: str | None = None


@dataclass
class DataExplorerField:
    """A column or field of an object."""

    name: str
    type: str
    nullable: bool | None = None
    #: ``primary``, ``unique`` or ``foreign``.
    key: Literal["primary", "unique", "foreign"] | None = None
    default: str | None = None
    #: ``{"object": ..., "field": ...}``.
    references: dict[str, str] | None = None
    #: The values are replaced by ``***`` in results.
    masked: bool | None = None


@dataclass
class DataExplorerIndex:
    """An index of an object."""

    name: str
    fields: list[str]
    unique: bool
    primary: bool
    type: str | None = None


@dataclass
class DataExplorerReference:
    """A foreign key of an object."""

    fields: list[str]
    object: str
    referenced_fields: list[str]
    name: str | None = None


@dataclass
class DataExplorerProperty:
    """A name and a value the source reports about an object (size, engine, ttl, ...)."""

    name: str
    value: str


@dataclass
class DataExplorerObjectDetails:
    """What ``describe`` answers for one object."""

    source: str
    object: DataExplorerObject
    fields: list[DataExplorerField] = field(default_factory=list)
    indexes: list[DataExplorerIndex] = field(default_factory=list)
    references: list[DataExplorerReference] = field(default_factory=list)
    properties: list[DataExplorerProperty] = field(default_factory=list)
    #: A few rows, when the caller asked for them.
    sample: DataExplorerResultSet | None = None


@dataclass
class DataExplorerBrowseRequest:
    """Request to browse an object: a page of its rows, sorted by one of its fields."""

    #: An object the source lists.
    object: str
    page: int | None = None
    size: int | None = None
    cursor: str | None = None
    #: ``{"field": ..., "descending": ...}``; ``field`` is one ``describe`` lists.
    sort: dict[str, Any] | None = None


@dataclass
class DataExplorerBrowseResult(DataExplorerResultSet):
    """A page of an object's rows."""

    size: int = 0
    page: int | None = None
    total: int | None = None
    next_cursor: str | None = None


@dataclass
class DataExplorerPlanNode:
    """A node of a query plan."""

    label: str
    children: list[DataExplorerPlanNode] = field(default_factory=list)
    detail: str | None = None
    cost: float | None = None
    rows: float | None = None
    properties: list[DataExplorerProperty] | None = None


@dataclass
class DataExplorerPlan:
    """A query plan, as a tree or as text, with the database's own answer in ``raw``."""

    source: str
    #: ``tree`` or ``text``.
    format: Literal["tree", "text"]
    raw: Any = None
    plan: DataExplorerPlanNode | None = None
    text: str | None = None


@dataclass
class DataExplorerOperationContext:
    """What a provider receives for an operation that is not a query."""

    options: DataExplorerProviderOptions
    #: Read at most ``max_rows + 1`` rows.
    max_rows: int
    #: Set when the operation is cancelled (``asyncio.Event``); ``None`` when it cannot be.
    signal: Any = None


# ── Wire names ────────────────────────────────────────────────────────────────

#: Fields whose value is user data (rows, raw plans, parameters): never renamed inside.
_OPAQUE_FIELDS = frozenset({"rows", "raw", "parameters", "metadata"})


def _camel(name: str) -> str:
    head, *tail = name.split("_")
    return head + "".join(part.capitalize() for part in tail)


def to_wire(value: Any) -> Any:
    """A contract value as the JSON the servers send: dataclasses become dicts with
    camelCase names, enums their value, lists and dicts are walked.  ``None`` fields
    of the optional members of the contract (the ones the TypeScript contract writes
    with ``?``) are left out; ``columns``, ``total``-like members that the contract
    declares nullable keep their ``None``.  The values under ``rows``, ``raw`` and
    ``parameters`` are user data and stay as they are."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        out: dict[str, Any] = {}
        for f in fields(value):
            item = getattr(value, f.name)
            if item is None and (f.name not in _NULLABLE_FIELDS or (f.name == "error" and type(value).__name__ == "DataExplorerResultSet")):
                # a result set carries ``error`` only when its statement failed or did not run; a result's own ``error`` is always sent
                continue
            out[_camel(f.name)] = item if f.name in _OPAQUE_FIELDS else to_wire(item)
        return out
    if isinstance(value, list):
        return [to_wire(item) for item in value]
    if isinstance(value, dict):
        return dict(value)
    return value


#: Members the TypeScript contract declares without ``?`` that may be ``null`` (they travel as ``null``).
_NULLABLE_FIELDS = frozenset({"columns", "error"})
