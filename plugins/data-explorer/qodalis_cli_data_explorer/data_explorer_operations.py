"""The structured operations of the data explorer executor (objects, describe, browse, count, explain, export) and the
pieces it shares with ``execute_async``: the timeout and cancel guard and the run options a trusted caller tightens.
Every operation passes the same steps a query does, in this order: unknown source, the source's permissions, the rate
limit, the request's id in the running registry, then its own checks (an object is found in the executor's own listing
and filtered by ``allowed_objects``; a statement passes the read-only, object and masked column checks), the provider
call under the timeout and signal, the row cap, the column policy and the audit entry.

Operations never raise: a refusal or a failure is a :class:`DataExplorerOperationFailure`."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import sys
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    ACCESS_MAX_OBJECTS,
    RELATIONS_DEFAULT_LIMIT,
    RELATIONS_MAX_FIELDS,
    RELATIONS_MAX_LIMIT,
    DataExplorerAccess,
    DataExplorerAccessObject,
    DataExplorerAccessObjects,
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerAuditEntry,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerField,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerRelation,
    DataExplorerRelationField,
    DataExplorerRelationObject,
    DataExplorerRelations,
    DataExplorerRelationsRequest,
    DataExplorerResultSet,
    InvalidParameterError,
    exact_numeric_parameters,
    provider_implements,
    scrub_secrets,
)

from .data_explorer_policy import (
    DataExplorerRateLimiter,
    is_read_only,
    missing_permissions,
    object_allowed,
    query_length_error,
    rate_limit_of,
    split_sql_statements,
)
from .policy.patterns import column_patterns, mask_text_checks_on, rule_columns
from .policy.results import column_hit
from .data_explorer_policy_ops import MAX_STATEMENTS, checked, is_heavy, off_loop, parameter_names_of, statement_kind_async, statement_refusal
from .data_explorer_registry import DataExplorerRegistry, DataExplorerRegistryEntry
from .data_explorer_run import DataExplorerAuditSink, DataExplorerRunOptions
from .data_explorer_running import DataExplorerRunningRequests, follow_signal
from .data_explorer_sets import finish_set, row_limit_of
from .saved_queries.service import DATA_MANAGE_PERMISSION

logger = logging.getLogger(__name__)

#: Longest query text, object name or error kept in an audit entry.
AUDIT_TEXT_MAX_LENGTH = 2000

#: Most statements one request may hold.

#: Largest page a browse, a listing or an export asks the provider for.
MAX_PAGE_SIZE = 200

#: Default size of a page.
DEFAULT_PAGE_SIZE = 50

#: Pages (or cursor steps) read at most while looking for one object by name.
MAX_RESOLVE_PAGES = 50

#: Default of ``export_max_rows``.
DEFAULT_EXPORT_MAX_ROWS = 100_000


@dataclass
class DataExplorerRelationsCall:
    """``GET /relations`` request: the filters and the most objects the answer holds (default 200, at most 500)."""

    namespace: str | None = None
    q: str | None = None
    limit: int | None = None


@dataclass
class DataExplorerAccessCall:
    """``GET /access`` request: the page of the per-object list, a text its objects' names contain, and whether to skip the cache."""

    page: int | None = None
    size: int | None = None
    q: str | None = None
    refresh: bool = False


#: How long an access answer is kept per source, in seconds.
ACCESS_CACHE_SECONDS = 60.0

def can_see_grants(caller: Any) -> bool:
    """Whether the caller may read what the engine says about grants and roles (``data:manage``; a trusted caller or an open
    server may)."""
    has_permission = getattr(caller, "has_permission", None) if caller is not None else None
    return has_permission is None or bool(has_permission(DATA_MANAGE_PERMISSION))


@dataclass
class DataExplorerOperationFailure:
    """A refused or failed operation."""

    source: str
    error: str
    error_code: str | None = None
    success: bool = dataclasses.field(default=False, init=False)


@dataclass
class DataExplorerBrowseCall(DataExplorerBrowseRequest):
    """A browse request as the route passes it: the browse fields and the id that names the run for ``/cancel``."""

    request_id: str | None = None


@dataclass
class DataExplorerBrowseAnswer(DataExplorerBrowseResult):
    """A browse answer."""

    source: str = ""


@dataclass
class DataExplorerCountResult:
    """``POST /objects/count`` answer."""

    source: str
    object: str
    count: int
    estimated: bool


@dataclass
class DataExplorerExplainRequest:
    """``POST /explain`` request."""

    source: str
    query: str
    parameters: dict[str, Any] | None = None
    request_id: str | None = None
    #: The type of parameters whose value is a string (``integer``, ``decimal`` and ``number`` bind exactly).
    parameter_types: dict[str, str] | None = None


@dataclass
class DataExplorerExportRequest:
    """``POST /export`` request (the format is the route's business).  One of ``query`` and ``object``."""

    source: str
    query: str | None = None
    parameters: dict[str, Any] | None = None
    object: str | None = None
    request_id: str | None = None
    #: The type of parameters whose value is a string (``integer``, ``decimal`` and ``number`` bind exactly).
    parameter_types: dict[str, str] | None = None


@dataclass
class DataExplorerExportResult:
    """What an export did: the rows sent, and whether the source's ``export_max_rows`` cut it."""

    source: str
    rows: int
    truncated: bool


def is_failure(result: Any) -> bool:
    """Whether an operation's answer is a failure."""
    return isinstance(result, DataExplorerOperationFailure)


@dataclass
class DataExplorerOperationsHost:
    """Where the operations find what the executor owns."""

    registry: DataExplorerRegistry
    running: DataExplorerRunningRequests
    rate_limiter: DataExplorerRateLimiter
    #: The audit sink, read on every operation (``None`` when the server keeps no audit log).
    audit: Callable[[], Optional[DataExplorerAuditSink]]


# ── Run options, timeout and cancel ─────────────────────────────────


def effective_options(options: Any, run: DataExplorerRunOptions) -> Any:
    """The source's options as one run sees them: a trusted caller's limits only tighten the source's own."""
    effective = options
    if run.read_only and not is_read_only(effective):
        effective = dataclasses.replace(effective, read_only=True)
    if run.max_rows is not None and run.max_rows > 0 and (not effective.max_rows or run.max_rows < effective.max_rows):
        effective = dataclasses.replace(effective, max_rows=int(run.max_rows))
    return effective


def timeout_of(options: Any, run: DataExplorerRunOptions) -> int:
    """The source's timeout in milliseconds, lowered by a trusted caller's."""
    timeout_ms = getattr(options, "timeout", None) or 30000
    if run.timeout_ms is not None and 0 < run.timeout_ms < timeout_ms:
        return int(run.timeout_ms)
    return int(timeout_ms)


class OperationAborted(Exception):
    """The guard's signal was set before the call settled (cancelled or timed out; see :attr:`OperationGuard.reason`)."""


def _swallow(task: "asyncio.Future[Any]") -> None:
    if not task.cancelled():
        task.exception()


class OperationGuard:
    """The signal and timer of one provider call: it is set when the timer fires or when the parent signal is (the
    caller's own signal, ``/cancel``).  Most drivers ignore the signal, so a call is given up on when it fires
    (:meth:`race`); the provider also gets the signal to stop its work."""

    def __init__(self, parent: asyncio.Event, timeout_ms: float) -> None:
        self.timeout_ms = timeout_ms
        self.signal = asyncio.Event()
        self._timed_out = False
        self._handle: asyncio.TimerHandle | None = None
        self._unfollow = follow_signal(parent, self.signal)
        self._arm()

    def _on_timeout(self) -> None:
        self._timed_out = True
        self.signal.set()

    def _arm(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
        if not self.signal.is_set():
            self._handle = asyncio.get_running_loop().call_later(self.timeout_ms / 1000.0, self._on_timeout)

    def touch(self) -> None:
        """Restarts the timer (a long export that keeps delivering rows is not stalled)."""
        if not self.signal.is_set():
            self._arm()

    async def race(self, awaitable: Awaitable[Any]) -> Any:
        """Settles with ``awaitable``, or raises :class:`OperationAborted` when the guard's signal is set first."""
        if self.signal.is_set():
            if asyncio.iscoroutine(awaitable):
                awaitable.close()
            raise OperationAborted()
        task = asyncio.ensure_future(awaitable)
        waiter = asyncio.ensure_future(self.signal.wait())
        try:
            done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            if task in done:
                return task.result()
            raise OperationAborted()
        finally:
            waiter.cancel()
            if not task.done():
                task.cancel()
                task.add_done_callback(_swallow)

    @property
    def reason(self) -> str | None:
        """Why the guard's signal is set: ``timeout`` when the timer did, ``cancelled`` when the caller or ``/cancel`` did."""
        if not self.signal.is_set():
            return None
        return "timeout" if self._timed_out else "cancelled"

    @property
    def reason_message(self) -> str:
        """The message for :attr:`reason`."""
        return f"Query timed out after {int(self.timeout_ms)}ms" if self._timed_out else "Query cancelled"

    def dispose(self) -> None:
        """Stops the timer and the listener.  Call it when the call is over."""
        if self._handle is not None:
            self._handle.cancel()
        self._unfollow()


# ── Statements ──────────────────────────────────────────────────────


def _statements_sync(options: Any, query: str) -> list[str]:
    """:func:`statements_of`, without waiting (for a caller that decides where it runs)."""
    if str(getattr(options.language, "value", options.language)) != "sql":
        return [query]
    return split_sql_statements(query, getattr(options, "dialect", None)) or [query]


async def statements_of(options: Any, query: str) -> list[str]:
    """The statements of a query: SQL text is split with the source's dialect (``split_sql_statements``), any other
    language is one statement.  Text that holds no statement (empty, only comments) stays one, so the checks and the
    provider answer it as they always did."""
    if str(getattr(options.language, "value", options.language)) != "sql":
        return [query]
    parts = await off_loop(split_sql_statements, query, getattr(options, "dialect", None))
    return parts or [query]


def _clamp(text: str) -> str:
    return text[:AUDIT_TEXT_MAX_LENGTH] + "…" if len(text) > AUDIT_TEXT_MAX_LENGTH else text


def _typed_parameters(source: str, options: Any, parameters: dict[str, Any] | None, types: dict[str, str] | None) -> dict[str, Any] | DataExplorerOperationFailure:
    """The request's parameters with the numeric-typed strings made exact, or the ``invalid_parameter`` refusal."""
    dialect = getattr(options, "dialect", None)
    try:
        return exact_numeric_parameters(parameters, types, None if dialect is None else str(getattr(dialect, "value", dialect)))
    except InvalidParameterError as err:
        return _failure(source, str(err), "invalid_parameter")


def _failure(source: str, error: str, error_code: str | None = None) -> DataExplorerOperationFailure:
    return DataExplorerOperationFailure(source=source, error=scrub_secrets(error), error_code=error_code)


def _page_of(value: Any) -> int:
    """The page a client asks for: a whole number from 1."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        return 1
    number = int(value)
    return number if number >= 1 else 1


def _size_of(value: Any) -> int:
    """The page size a client asks for: 1 to :data:`MAX_PAGE_SIZE`, default :data:`DEFAULT_PAGE_SIZE`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        return DEFAULT_PAGE_SIZE
    number = int(value)
    if number < 1:
        return DEFAULT_PAGE_SIZE
    return min(number, MAX_PAGE_SIZE)


def objects_of_schema(tables: Any) -> list[DataExplorerObject]:
    """The objects of a schema, as the default listing shows them."""
    return [
        DataExplorerObject(
            name=t.name,
            namespace=t.namespace or None,
            label=t.name.split(".")[-1] if t.namespace else t.name,
            type=t.type,
        )
        for t in tables
    ]


@dataclass
class _Env:
    """What an operation's body works with."""

    entry: DataExplorerRegistryEntry
    options: Any
    limit: int
    guard: OperationGuard
    context: DataExplorerOperationContext


@dataclass
class _Spec:
    """How an operation is run and audited."""

    source: str
    #: The audit event; ``None`` for an operation that is not audited (listing objects).
    event: str | None = None
    #: The object name as the client sent it, for the audit entry.
    object: str | None = None
    #: The query, for the audit entry.
    query: str | None = None
    request_id: str | None = None
    #: Counts as one query against the source's rate limit.
    counts: bool = True
    #: Needs the source's ``export_permissions``.
    needs_export_permission: bool = False


@dataclass
class _Described:
    """The fields, indexes, references and properties of an object, after the column policy."""

    fields: list[Any]
    indexes: list[Any]
    references: list[Any]
    properties: list[Any]


def _labelled(o: Any) -> DataExplorerObject:
    """An object named by a provider as the listing names it, with the label the listing gives it."""
    namespace = getattr(o, "namespace", None)
    name = o.name
    return DataExplorerObject(name=name, namespace=namespace or None, label=name.split(".")[-1] if namespace else name, type="table")


def _cap_fields(fields: list[DataExplorerRelationField]) -> tuple[list[DataExplorerRelationField], int]:
    """The fields of an object cut to ``RELATIONS_MAX_FIELDS``: when there are more, the key fields (primary, then foreign, then
    unique) are kept first and the rest fills up in column order; the fields stay in column order."""
    if len(fields) <= RELATIONS_MAX_FIELDS:
        return fields, 0
    rank = {"primary": 0, "foreign": 1, "unique": 2}
    order = sorted(range(len(fields)), key=lambda i: (rank.get(fields[i].key or "", 3), i))
    chosen = set(order[:RELATIONS_MAX_FIELDS])
    return [f for i, f in enumerate(fields) if i in chosen], len(fields) - RELATIONS_MAX_FIELDS


class _ExportLimitReached(Exception):
    """Raised inside an export to stop the provider once the row limit is reached."""


class _ExportWithheld(Exception):
    """Raised inside an export when a masked column came back under another name."""


def _is_cursor(provider: Any) -> bool:
    return (getattr(provider, "capabilities", None) or {}).get("browse") == "cursor"


class DataExplorerOperations:
    """The structured operations; ``DataExplorerExecutor`` delegates to it."""

    def __init__(self, host: DataExplorerOperationsHost) -> None:
        self._host = host
        #: The provider's access answers by source, each with the time (``time.monotonic``) it was read.
        self._access_cache: dict[str, tuple[float, DataExplorerAccessResult]] = {}

    # ── The common steps ────────────────────────────────────────────

    async def _operate(
        self,
        spec: _Spec,
        caller: Any,
        run: DataExplorerRunOptions,
        body: Callable[[_Env], Awaitable[Any]],
        row_count_of: Callable[[Any], int | None] | None = None,
    ) -> Any:
        entry = self._host.registry.get(spec.source)
        if entry is None:
            return _failure(spec.source, f"Unknown data source: '{spec.source}'", "unknown_source")
        options = effective_options(entry.options, run)
        start = time.monotonic()

        async def finish(result: Any) -> Any:
            await self._audit(spec, options, caller, result, int((time.monotonic() - start) * 1000), run.origin, row_count_of)
            return result

        missing = missing_permissions(getattr(options, "required_permissions", None), caller)
        if missing:
            return await finish(_failure(spec.source, f"forbidden: missing permission {', '.join(missing)}", "forbidden"))
        if spec.needs_export_permission:
            missing_export = missing_permissions(getattr(options, "export_permissions", None), caller)
            if missing_export:
                return await finish(_failure(spec.source, f"forbidden: missing permission {', '.join(missing_export)}", "forbidden"))
        if spec.counts and not run.trusted and not self._host.rate_limiter.try_acquire(options, caller):
            max_queries, window = rate_limit_of(options)  # type: ignore[misc]
            return await finish(_failure(spec.source, f"Too many queries: at most {max_queries} per {window:g} s", "rate_limited"))
        ticket = self._host.running.start(spec.request_id, caller, run.signal, spec.source)
        if ticket.error:
            return await finish(_failure(spec.source, ticket.error, "duplicate_request"))

        guard = OperationGuard(ticket.signal, timeout_of(options, run))
        limit = row_limit_of(options, run.trusted)
        env = _Env(entry, options, limit, guard, DataExplorerOperationContext(options=options, max_rows=limit, signal=guard.signal))
        try:
            result = await body(env)
        except Exception as err:  # noqa: BLE001 - reported to the caller
            result = (
                _failure(spec.source, guard.reason_message, guard.reason)
                if guard.reason
                else _failure(spec.source, str(err) or type(err).__name__)
            )
        finally:
            guard.dispose()
            ticket.done()
        return await finish(result)

    async def _audit(
        self,
        spec: _Spec,
        options: Any,
        caller: Any,
        result: Any,
        duration_ms: int,
        origin: str | None,
        row_count_of: Callable[[Any], int | None] | None,
    ) -> None:
        """Writes the audit entry of an operation (a failing audit log does not fail the operation)."""
        if spec.event is None or getattr(options, "audit", True) is False:
            return
        try:
            sink = self._host.audit()
            if sink is None:
                return
            success = not is_failure(result)
            row_count = row_count_of(result) if success and row_count_of is not None else None
            metadata: dict[str, Any] = {"source": options.name}
            if spec.object is not None:
                metadata["object"] = _clamp(str(spec.object))
            if spec.query is not None:
                metadata["query"] = _clamp(spec.query)
            metadata["success"] = success
            if row_count is not None:
                metadata["rowCount"] = row_count
            metadata["durationMs"] = duration_ms
            if origin:
                metadata["origin"] = origin
            if not success and result.error:
                metadata["error"] = result.error
            remote = getattr(caller, "remote_address", None) if caller is not None else None
            if remote:
                metadata["remoteAddress"] = remote
            await sink(DataExplorerAuditEntry(
                event=spec.event,
                user_id=(getattr(caller, "user_id", None) if caller is not None else None) or "",
                user_name=(getattr(caller, "user_name", None) if caller is not None else None) or "anonymous",
                metadata=metadata,
            ))
        except Exception:  # noqa: BLE001
            logger.exception("Failed to write the %s audit entry", spec.event)

    # ── Finding an object ───────────────────────────────────────────

    @staticmethod
    def _can_resolve(entry: DataExplorerRegistryEntry) -> bool:
        provider = entry.provider
        return (
            provider_implements(provider, "resolve_object_async")
            or provider_implements(provider, "list_objects_async")
            or provider_implements(provider, "get_schema_async")
        )

    async def _resolve_object(self, env: _Env, name: Any) -> DataExplorerObject | None:
        """Finds the object a client named in the executor's own listing, by exact name, after ``allowed_objects``.  Only
        the listed object is ever passed on (to the provider, to the policy), never one built from the client's text.
        ``None`` when there is no such object."""
        if not isinstance(name, str) or name == "":
            return None
        provider = env.entry.provider
        found: DataExplorerObject | None
        if provider_implements(provider, "resolve_object_async"):
            found = await env.guard.race(provider.resolve_object_async(name, env.context))
            if found is None or found.name != name:
                found = None
        elif provider_implements(provider, "list_objects_async"):
            found = await self._scan_for(env, name)
        else:
            schema = await env.guard.race(self._host.registry.schema_of(env.entry))
            found = next((o for o in objects_of_schema(schema.tables if schema else []) if o.name == name), None)
        return found if found is not None and object_allowed(found, env.options) else None

    async def _scan_for(self, env: _Env, name: str) -> DataExplorerObject | None:
        """Pages through the provider's own list, asked for the name as ``q``, until the exact name shows up."""
        provider = env.entry.provider
        cursor_mode = _is_cursor(provider)
        request = (
            DataExplorerObjectsRequest(q=name, size=MAX_PAGE_SIZE)
            if cursor_mode
            else DataExplorerObjectsRequest(q=name, page=1, size=MAX_PAGE_SIZE)
        )
        for _ in range(MAX_RESOLVE_PAGES):
            page = await env.guard.race(provider.list_objects_async(request, env.context))
            hit = next((o for o in page.items if o.name == name), None)
            if hit is not None:
                return hit
            if page.next_cursor:
                request = DataExplorerObjectsRequest(q=name, size=MAX_PAGE_SIZE, cursor=page.next_cursor)
            elif (
                request.page is not None
                and len(page.items) >= MAX_PAGE_SIZE
                and (page.total is None or request.page * MAX_PAGE_SIZE < page.total)
            ):
                request = dataclasses.replace(request, page=request.page + 1)
            else:
                return None
        return None

    @staticmethod
    def _unknown_object(source: str, name: Any) -> DataExplorerOperationFailure:
        return _failure(source, f"Unknown object: '{name}'", "unknown_object")

    @staticmethod
    def _cannot_list(source: str) -> DataExplorerOperationFailure:
        return _failure(source, "This source cannot list its objects", "not_supported")

    # ── Objects ─────────────────────────────────────────────────────

    async def list_objects(
        self, source: str, request: DataExplorerObjectsRequest, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """One page of the source's objects, filtered by ``allowed_objects``.  From the provider's ``list_objects_async``,
        else from the schema (by ``q`` in the name, sorted by name, paged).  Not counted against the rate limit."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            namespace = request.namespace if isinstance(request.namespace, str) and request.namespace else None
            q = request.q if isinstance(request.q, str) and request.q.strip() else None
            size = _size_of(request.size)
            if provider_implements(provider, "list_objects_async"):
                return await self._list_from_provider(env, source, namespace, q, size, request.page, request.cursor)
            if not provider_implements(provider, "get_schema_async"):
                return self._cannot_list(source)
            schema = await env.guard.race(self._host.registry.schema_of(env.entry))
            needle = q.strip().lower() if q else None
            everything = [
                o
                for o in objects_of_schema(schema.tables if schema else [])
                if (not namespace or o.namespace == namespace)
                and (not needle or needle in o.name.lower() or needle in o.label.lower())
            ]
            everything.sort(key=lambda o: o.name.lower())
            page = _page_of(request.page)
            return DataExplorerObjectsPage(source=source, items=everything[(page - 1) * size : page * size], total=len(everything))

        return await self._operate(_Spec(source=source, counts=False), caller, run or DataExplorerRunOptions(), body)

    async def _list_from_provider(
        self, env: _Env, source: str, namespace: str | None, q: str | None, size: int, page_value: Any, cursor_value: Any,
    ) -> Any:
        provider = env.entry.provider
        cursor_mode = _is_cursor(provider)
        cursor = cursor_value if isinstance(cursor_value, str) and cursor_value else None
        request = DataExplorerObjectsRequest(namespace=namespace, q=q, size=size)
        if cursor:
            request.cursor = cursor
        elif not cursor_mode:
            request.page = _page_of(page_value)
        first = await env.guard.race(provider.list_objects_async(request, env.context))
        patterns = getattr(env.options, "allowed_objects", None)
        items = [o for o in first.items if object_allowed(o, env.options)] if patterns else list(first.items)

        def answer(listed: list[DataExplorerObject], total: int | None = None, next_cursor: str | None = None) -> DataExplorerObjectsPage:
            return DataExplorerObjectsPage(source=source, items=listed, total=total, next_cursor=next_cursor)

        # With allowed_objects the provider's total counts what is hidden on the later pages: a page source is counted through
        # the filtered full read
        counts_hidden = bool(patterns) and not cursor and not cursor_mode and first.next_cursor is None
        if len(items) == len(first.items) and not counts_hidden:
            return answer(items, first.total, first.next_cursor)
        # Something was hidden.  A cursor source answers its short page (no total); a page source is read whole and paged here
        if first.next_cursor is not None or cursor or cursor_mode:
            return answer(items, None, first.next_cursor)
        allowed: list[DataExplorerObject] = []
        for page in range(1, MAX_RESOLVE_PAGES + 1):
            chunk = await env.guard.race(
                provider.list_objects_async(dataclasses.replace(request, page=page, size=MAX_PAGE_SIZE), env.context)
            )
            allowed.extend(o for o in chunk.items if object_allowed(o, env.options))
            if len(chunk.items) < MAX_PAGE_SIZE or (chunk.total is not None and page * MAX_PAGE_SIZE >= chunk.total):
                break
        page_no = _page_of(page_value)
        return answer(allowed[(page_no - 1) * size : page_no * size], len(allowed))

    # ── Relations ───────────────────────────────────────────────────

    async def list_relations(
        self, source: str, request: DataExplorerRelationsCall, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """The objects of a source with their fields and the foreign keys among them, for a diagram.  The provider answers
        from its catalog (one query per kind of thing); this step keeps what the caller may see: objects allowed by
        ``allowed_objects``, then ``namespace`` and ``q``, the first ``limit`` of them (``truncated`` when more exist), the
        fields without dropped and masked columns, at most 60 per object (key fields first, the rest in ``more_fields``),
        and the relations whose two ends are both listed and whose fields are all visible."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if not provider_implements(provider, "list_relations_async") or getattr(env.options, "relations", None) is False:
                return _failure(source, "This source cannot list relations", "not_supported")
            namespace = request.namespace if isinstance(request.namespace, str) and request.namespace else None
            q = request.q.strip().lower() if isinstance(request.q, str) and request.q.strip() else None
            wanted = int(request.limit) if isinstance(request.limit, (int, float)) and not isinstance(request.limit, bool) and request.limit == request.limit and abs(request.limit) != float("inf") else RELATIONS_DEFAULT_LIMIT
            limit = min(max(wanted, 1), RELATIONS_MAX_LIMIT)
            raw = await env.guard.race(provider.list_relations_async(DataExplorerRelationsRequest(namespace=namespace, q=q), env.context))

            column_sets = column_patterns(env.options)

            def hidden(name: str) -> bool:
                return column_hit(env.options, column_sets.all, name)

            candidates: list[DataExplorerRelationObject] = []
            for o in raw.objects or []:
                label = o.name.split(".")[-1] if o.namespace else o.name
                if not object_allowed(DataExplorerObject(name=o.name, namespace=o.namespace, label=label, type=o.type), env.options):
                    continue
                if namespace and o.namespace != namespace:
                    continue
                if q and q not in o.name.lower() and q not in label.lower():
                    continue
                candidates.append(dataclasses.replace(o, label=label))
            # the order `/objects` lists them in (by name, case-insensitive), whatever order the catalog gave
            candidates.sort(key=lambda o: o.name.lower())
            kept = candidates[:limit]
            names = {o.name for o in kept}
            objects: list[DataExplorerRelationObject] = []
            for o in kept:
                fields, more = _cap_fields([f for f in o.fields if not hidden(f.name)])
                objects.append(DataExplorerRelationObject(
                    name=o.name, namespace=o.namespace or None, label=o.label, type=o.type, fields=fields, more_fields=more if more > 0 else None,
                ))
            relations: list[DataExplorerRelation] = [
                r for r in raw.relations or []
                if r.from_.object in names and r.to.object in names and not any(hidden(f) for f in [*r.from_.fields, *r.to.fields])
            ]
            return DataExplorerRelations(source=source, truncated=len(candidates) > len(kept), total=len(candidates), objects=objects, relations=relations)

        return await self._operate(
            _Spec(source=source, event="data_relations"), caller, run or DataExplorerRunOptions(), body, lambda result: len(result.objects),
        )

    # ── Access ──────────────────────────────────────────────────────

    async def describe_access(
        self, source: str, request: DataExplorerAccessCall, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """Who the source connects as and what that account may do.  The provider reads its catalogs; the answer is kept per
        source for 60 seconds (``refresh`` skips the cache).  Only objects ``allowed_objects`` allows are reported, and only
        those the account has a privilege on; ``q`` narrows that per-object list (the summary stays about all objects), which
        is paged.  ``grants`` and ``roles`` are left out unless the caller holds ``data:manage`` (a trusted caller does)."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if not provider_implements(provider, "describe_access_async") or getattr(env.options, "access", None) is False:
                return _failure(source, "This source cannot describe its account", "not_supported")
            cached = None if request.refresh else self._access_cache.get(source)
            if cached is not None and time.monotonic() - cached[0] >= ACCESS_CACHE_SECONDS:
                cached = None
            result = cached[1] if cached else None
            if result is None:
                async def objects() -> list[DataExplorerObject]:
                    return await self._allowed_objects(env, source)

                def allowed(o: Any) -> bool:
                    return object_allowed(_labelled(o), env.options)

                answered = await env.guard.race(provider.describe_access_async(DataExplorerAccessRequest(objects=objects, allowed=allowed), env.context))
                # Only objects the caller may see, and only those the account has some privilege on
                result = dataclasses.replace(
                    answered,
                    objects=[
                        o for o in answered.objects or []
                        if o.privileges and allowed(DataExplorerObject(name=o.object, namespace=o.namespace, label=o.object, type="table"))
                    ],
                    notes=list(answered.notes or []),
                )
                self._access_cache[source] = (time.monotonic(), result)
            read_only_source = is_read_only(env.options)
            needle = request.q.strip().lower() if isinstance(request.q, str) and request.q.strip() else None
            matching = [o for o in result.objects if needle in o.object.lower()] if needle else result.objects
            size = _size_of(request.size)
            page = _page_of(request.page)
            notes = list(result.notes)
            if read_only_source and (result.summary.write != "none" or result.summary.ddl == "yes"):
                notes.append("The source is read-only here although the account may write.")
            manage = can_see_grants(caller)
            hidden = not manage and bool(result.roles or result.grants)
            return DataExplorerAccess(
                source=source,
                account=result.account,
                roles=result.roles if manage and result.roles is not None else None,
                server=result.server,
                read_only_source=read_only_source,
                summary=result.summary,
                objects=DataExplorerAccessObjects(items=matching[(page - 1) * size : page * size], total=len(matching)),
                grants=result.grants if manage and result.grants is not None else None,
                notes=notes,
                grants_hidden=True if hidden else None,
            )

        return await self._operate(_Spec(source=source, event="data_access"), caller, run or DataExplorerRunOptions(), body)

    async def _allowed_objects(self, env: _Env, source: str) -> list[DataExplorerObject]:
        """The objects of the source the caller may see, at most ``ACCESS_MAX_OBJECTS``, by the executor's own listing."""
        provider = env.entry.provider
        found: list[DataExplorerObject] = []
        if not provider_implements(provider, "list_objects_async"):
            if not provider_implements(provider, "get_schema_async"):
                return found
            schema = await env.guard.race(self._host.registry.schema_of(env.entry))
            return [o for o in objects_of_schema(schema.tables if schema else []) if object_allowed(o, env.options)][:ACCESS_MAX_OBJECTS]
        cursor_mode = _is_cursor(provider)
        cursor: str | None = None
        step = 1
        while step <= MAX_RESOLVE_PAGES and len(found) < ACCESS_MAX_OBJECTS:
            page = await self._list_from_provider(env, source, None, None, MAX_PAGE_SIZE, None if (cursor_mode or cursor) else step, cursor)
            if is_failure(page):
                break
            found.extend(page.items)
            if page.next_cursor is not None:
                cursor = page.next_cursor
            elif (
                cursor_mode
                or not page.items
                or (page.total is not None and step * MAX_PAGE_SIZE >= page.total)
                or (page.total is None and len(page.items) < MAX_PAGE_SIZE)
            ):
                break
            step += 1
        return found[:ACCESS_MAX_OBJECTS]

    # ── Describe ────────────────────────────────────────────────────

    async def _describe_of(self, env: _Env, obj: DataExplorerObject) -> _Described | None:
        """Fields, indexes, references and properties of an object, without what ``drop_columns`` hides and with
        ``masked`` marked."""
        provider = env.entry.provider
        if provider_implements(provider, "describe_object_async"):
            raw = await env.guard.race(provider.describe_object_async(obj, env.context))
            raw_fields = list(raw.fields or [])
            raw_indexes = list(raw.indexes or [])
            raw_references = list(raw.references or [])
            raw_properties = list(raw.properties or [])
        elif provider_implements(provider, "get_schema_async"):
            schema = await env.guard.race(self._host.registry.schema_of(env.entry))
            table = next((t for t in (schema.tables if schema else []) if t.name == obj.name), None)
            if table is None:
                return None
            raw_fields = [
                DataExplorerField(name=c.name, type=c.type, nullable=c.nullable, key="primary" if c.primary_key else None)
                for c in table.columns
            ]
            raw_indexes, raw_references, raw_properties = [], [], []
        else:
            return None
        column_sets = column_patterns(env.options)
        drop, mask = column_sets.drop, column_sets.mask

        def hidden(names: Any) -> bool:
            return any(column_hit(env.options, drop, n) for n in names)

        return _Described(
            fields=[
                dataclasses.replace(f, masked=True) if column_hit(env.options, mask, f.name) else f
                for f in raw_fields
                if not column_hit(env.options, drop, f.name)
            ],
            indexes=[i for i in raw_indexes if not hidden(i.fields)],
            references=[r for r in raw_references if not hidden(r.fields)],
            # The CREATE text of a table and the definition of a view name the columns that are dropped or masked
            properties=[p for p in raw_properties if not ((drop.size or mask.size) and p.name in ("sql", "definition"))],
        )

    @staticmethod
    def _browse_fields(env: _Env, described: _Described | None) -> list[str] | None:
        """The field names to pass to a browse: the described ones when the source drops columns, else ``None`` (all)."""
        if rule_columns(env.options)[1] and described is not None:
            return [f.name for f in described.fields]
        return None

    async def _sample_of(self, env: _Env, obj: DataExplorerObject, fields: list[str] | None) -> DataExplorerResultSet | None:
        """Up to five rows of the object, through the provider's browse and the column policy; ``None`` when it cannot."""
        provider = env.entry.provider
        if not provider_implements(provider, "browse_object_async"):
            return None
        try:
            request = DataExplorerBrowseRequest(object=obj.name, size=5)
            if not _is_cursor(provider):
                request.page = 1
            page = await env.guard.race(provider.browse_object_async(obj, request, fields, env.context))
            rows = list(page.rows[:5])
            sample = DataExplorerResultSet(
                columns=page.columns,
                rows=rows,
                row_count=len(rows),
                truncated=page.truncated,
                execution_time=page.execution_time,
                column_types=page.column_types,
            )
            return None if finish_set(sample, env.options, env.limit) else sample
        except Exception:  # noqa: BLE001
            # A cancelled or timed out describe is not a describe without a sample
            if env.guard.reason:
                raise
            return None

    async def describe_object(
        self, source: str, object_name: str, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """Describes one object of the source (fields, indexes, references, properties and a small masked sample)."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if not provider_implements(provider, "describe_object_async") and not provider_implements(provider, "get_schema_async"):
                return _failure(source, "This source cannot describe its objects", "not_supported")
            if not self._can_resolve(env.entry):
                return self._cannot_list(source)
            obj = await self._resolve_object(env, object_name)
            if obj is None:
                return self._unknown_object(source, object_name)
            described = await self._describe_of(env, obj)
            if described is None:
                return self._unknown_object(source, object_name)
            sample = await self._sample_of(env, obj, self._browse_fields(env, described))
            return DataExplorerObjectDetails(
                source=source,
                object=obj,
                fields=described.fields,
                indexes=described.indexes,
                references=described.references,
                properties=described.properties,
                sample=sample,
            )

        return await self._operate(
            _Spec(source=source, event="data_describe", object=object_name), caller, run or DataExplorerRunOptions(), body,
        )

    # ── Browse and count ────────────────────────────────────────────

    async def browse_object(
        self, source: str, request: DataExplorerBrowseRequest, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """A page of an object's rows.  The object must be one the executor's own listing holds (after
        ``allowed_objects``), a sort field one that ``describe`` lists; the provider quotes the names and gets the
        listed object, never the client's text."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if not provider_implements(provider, "browse_object_async"):
                return _failure(source, "This source cannot browse its objects", "not_supported")
            if not self._can_resolve(env.entry):
                return self._cannot_list(source)
            obj = await self._resolve_object(env, request.object)
            if obj is None:
                return self._unknown_object(source, request.object)

            sort = request.sort if isinstance(request.sort, dict) else None
            sort_field = sort.get("field") if sort and isinstance(sort.get("field"), str) else None
            fields: list[str] | None = None
            if sort_field is not None or rule_columns(env.options)[1]:
                described = await self._describe_of(env, obj)
                if sort_field is not None and not (described and any(f.name == sort_field for f in described.fields)):
                    return _failure(
                        source, f"Cannot sort by '{sort_field}': it is not a field of '{obj.name}'", "not_supported",
                    )
                # The order of the rows would give away what a mask hides (paging by size 1 brackets a value): a masked field, or a
                # document field that holds one, is not sorted by
                # (`results` and `off` masking sort by it: the values still come back masked, the order leaks)
                if mask_text_checks_on(env.options) and sort_field is not None and described is not None and any(
                    f.masked and (f.name == sort_field or f.name.startswith(sort_field + ".")) for f in described.fields
                ):
                    return _failure(source, f"Cannot sort by '{sort_field}': the source masks it", "masked_column")
                fields = self._browse_fields(env, described)
            size = _size_of(request.size)
            browse = DataExplorerBrowseRequest(object=obj.name, size=size)
            if not _is_cursor(provider):
                browse.page = _page_of(request.page)
            if isinstance(request.cursor, str) and request.cursor:
                browse.cursor = request.cursor
            if sort_field is not None:
                browse.sort = {"field": sort_field, "descending": bool(sort.get("descending"))}  # type: ignore[union-attr]
            result = await env.guard.race(provider.browse_object_async(obj, browse, fields, env.context))
            refusal = finish_set(result, env.options, env.limit)
            if refusal:
                return _failure(source, refusal, "masked_column")
            values = {f.name: getattr(result, f.name) for f in dataclasses.fields(DataExplorerBrowseResult)}
            values["size"] = result.size if result.size else size
            return DataExplorerBrowseAnswer(source=source, **values)

        return await self._operate(
            _Spec(source=source, event="data_browse", object=request.object, request_id=getattr(request, "request_id", None)),
            caller,
            run or DataExplorerRunOptions(),
            body,
            lambda result: result.row_count,
        )

    async def count_object(
        self, source: str, object_name: str, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """Counts the rows of an object (exactly or by estimate, as the provider says)."""

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if not provider_implements(provider, "count_object_async"):
                return _failure(source, "This source cannot count its objects", "not_supported")
            if not self._can_resolve(env.entry):
                return self._cannot_list(source)
            obj = await self._resolve_object(env, object_name)
            if obj is None:
                return self._unknown_object(source, object_name)
            count, estimated = await env.guard.race(provider.count_object_async(obj, env.context))
            if isinstance(count, bool) or not isinstance(count, (int, float)) or count != count or count in (float("inf"), float("-inf")):
                return _failure(source, "The source did not answer a count")
            return DataExplorerCountResult(source=source, object=obj.name, count=count, estimated=bool(estimated))

        return await self._operate(
            _Spec(source=source, event="data_count", object=object_name), caller, run or DataExplorerRunOptions(), body,
        )

    # ── Explain ─────────────────────────────────────────────────────

    async def explain(self, request: DataExplorerExplainRequest, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """The plan of a query, without running it.  One statement, through the same checks as an execute."""
        source = request.source

        async def body(env: _Env) -> Any:
            provider = env.entry.provider
            if isinstance(request.query, str):
                # Before the text is split or read in any other way
                too_long = query_length_error(request.query)
                if too_long:
                    return _failure(source, too_long, "query_too_long")
            if not provider_implements(provider, "explain_async"):
                return _failure(source, "This source cannot explain a query", "not_supported")
            if not isinstance(request.query, str):
                return _failure(source, "A query is required")
            refused = await self._single_statement(env, source, request.query, request.parameters)
            if isinstance(refused, DataExplorerOperationFailure):
                return refused
            typed = _typed_parameters(source, env.options, request.parameters, request.parameter_types)
            if isinstance(typed, DataExplorerOperationFailure):
                return typed
            plan = await env.guard.race(provider.explain_async(DataExplorerExecutionContext(
                query=refused, parameters=typed, options=env.options, signal=env.guard.signal, max_rows=env.limit,
            )))
            plan.source = source
            return plan

        return await self._operate(
            _Spec(
                source=source, event="data_explain", query=request.query if isinstance(request.query, str) else None,
                request_id=request.request_id,
            ),
            caller,
            run or DataExplorerRunOptions(),
            body,
        )

    async def _single_statement(self, env: _Env, source: str, query: str, parameters: Any = None) -> str | DataExplorerOperationFailure:
        """The one statement of a query after the statement checks, or the refusal."""
        heavy = is_heavy(query)
        parts = await checked(heavy, _statements_sync, env.options, query)
        if len(parts) != 1:
            return _failure(source, "Run one statement at a time", "single_statement")
        # The text that is checked is the text that goes on: the query as written when it holds one statement
        refusal = await statement_refusal(
            env.options, query, is_read_only(env.options), bool(getattr(env.entry.provider, "read_only_queries", False)), heavy,
            parameter_names_of(parameters),
        )
        return _failure(source, refusal.error, refusal.error_code) if refusal else query

    # ── Export ──────────────────────────────────────────────────────

    async def export_rows(
        self,
        request: DataExplorerExportRequest,
        caller: Any,
        run: DataExplorerRunOptions | None,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> Any:
        """Streams the rows of a query (one statement, all checks) or of an object (read as browse does, page after
        page) to ``on_rows``, through the column policy, up to the source's ``export_max_rows``.  Needs the source's
        ``export_permissions``.  The timeout restarts whenever rows arrive."""

        async def body(env: _Env) -> Any:
            return await self._export_body(env, request, on_rows)

        return await self._operate(
            _Spec(
                source=request.source,
                event="data_export",
                object=request.object,
                query=request.query if isinstance(request.query, str) else None,
                request_id=request.request_id,
                needs_export_permission=True,
            ),
            caller,
            run or DataExplorerRunOptions(),
            body,
            lambda result: result.rows,
        )

    async def _export_body(
        self, env: _Env, request: DataExplorerExportRequest, on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> Any:
        source = request.source
        provider = env.entry.provider
        has_query = isinstance(request.query, str)
        if has_query:
            # Before the text is split or read in any other way
            too_long = query_length_error(request.query)
            if too_long:
                return _failure(source, too_long, "query_too_long")
        if has_query == (request.object is not None):
            return _failure(source, 'Give either "query" or "object" to export')
        configured = getattr(env.options, "export_max_rows", None)
        maximum = int(configured) if configured and configured > 0 else DEFAULT_EXPORT_MAX_ROWS
        export_options = dataclasses.replace(env.options, max_rows=maximum)
        state = {"delivered": 0, "truncated": False, "open": True}
        query_text: list[str | None] = [None]

        async def emit(columns: list[str] | None, rows: list[Any], listing: bool = False) -> None:
            if not state["open"] or env.guard.signal.is_set():
                raise _ExportLimitReached()
            if len(rows) == 0:
                return
            room = maximum - state["delivered"]
            if room <= 0:
                state["truncated"] = True
                raise _ExportLimitReached()
            cut = len(rows) > room
            chunk = DataExplorerResultSet(
                columns=columns,
                rows=list(rows[:room]) if cut else list(rows),
                row_count=min(len(rows), room),
                truncated=False,
                execution_time=0,
            )
            withheld = finish_set(chunk, env.options, sys.maxsize, query_text[0], listing, parameter_names_of(request.parameters))
            if withheld:
                raise _ExportWithheld(withheld)
            await on_rows(chunk.columns, chunk.rows)
            state["delivered"] += room if cut else len(rows)
            env.guard.touch()
            if cut:
                state["truncated"] = True
                raise _ExportLimitReached()

        try:
            if has_query:
                refused = await self._single_statement(env, source, request.query, request.parameters)  # type: ignore[arg-type]
                if isinstance(refused, DataExplorerOperationFailure):
                    return refused
                # An export only reads: a statement that writes, or runs a procedure, is not exported even on a writable source
                kind = await statement_kind_async(env.options.language, refused, is_heavy(request.query), getattr(env.options, "dialect", None))
                if kind != "read":
                    return _failure(source, "Only a query that reads can be exported", "not_supported")
                query_text[0] = refused
                typed = _typed_parameters(source, env.options, request.parameters, request.parameter_types)
                if isinstance(typed, DataExplorerOperationFailure):
                    return typed
                context = DataExplorerExecutionContext(
                    query=refused, parameters=typed, options=export_options, signal=env.guard.signal, max_rows=maximum,
                )
                if provider_implements(provider, "export_rows_async"):
                    await env.guard.race(provider.export_rows_async(context, lambda columns, rows: emit(columns, rows)))
                else:
                    result = await env.guard.race(provider.execute_async(context))
                    if not result.success:
                        return _failure(source, result.error or "The query failed", result.error_code)
                    await emit(result.columns, result.rows, True)
                    if result.truncated:
                        state["truncated"] = True
            else:
                if not provider_implements(provider, "browse_object_async"):
                    return _failure(source, "This source cannot browse its objects", "not_supported")
                if not self._can_resolve(env.entry):
                    return self._cannot_list(source)
                obj = await self._resolve_object(env, request.object)
                if obj is None:
                    return self._unknown_object(source, request.object)
                described = await self._describe_of(env, obj) if rule_columns(env.options)[1] else None
                fields = self._browse_fields(env, described)
                cursor_mode = _is_cursor(provider)
                page = 1
                cursor: str | None = None
                while True:
                    browse = DataExplorerBrowseRequest(object=obj.name, size=MAX_PAGE_SIZE)
                    if not cursor_mode:
                        browse.page = page
                    if cursor:
                        browse.cursor = cursor
                    result = await env.guard.race(provider.browse_object_async(obj, browse, fields, env.context))
                    await emit(result.columns, result.rows)
                    if result.next_cursor is not None:
                        more = True
                    elif cursor_mode:
                        more = False
                    elif result.total is not None:
                        more = page * MAX_PAGE_SIZE < result.total
                    else:
                        more = len(result.rows) >= MAX_PAGE_SIZE
                    if not more:
                        break
                    if state["delivered"] >= maximum:
                        state["truncated"] = True
                        break
                    if cursor_mode or result.next_cursor is not None:
                        cursor = result.next_cursor
                    if cursor_mode and cursor is None:
                        break
                    page += 1
        except _ExportWithheld as withheld:
            return _failure(source, str(withheld), "masked_column")
        except _ExportLimitReached:
            pass
        finally:
            state["open"] = False
        return DataExplorerExportResult(source=source, rows=state["delivered"], truncated=state["truncated"])
