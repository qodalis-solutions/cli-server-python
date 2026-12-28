"""Executor that dispatches queries to the correct Data Explorer provider."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    DataExplorerAuditEntry,
    DataExplorerBrowseRequest,
    DataExplorerExecutionContext,
    DataExplorerObjectsRequest,
    DataExplorerResult,
    DataExplorerResultSet,
    InvalidParameterError,
    exact_numeric_parameters,
    normalize_value,
    parse_mongo_query,
    provider_implements,
    scrub_secrets,
)

from .data_explorer_confirmation import ConfirmationBinding, ConfirmationTokens, confirmation_caller_of
from .data_explorer_operations import (
    MAX_STATEMENTS,
    DataExplorerAccessCall,
    DataExplorerExplainRequest,
    DataExplorerExportRequest,
    DataExplorerOperations,
    DataExplorerOperationsHost,
    DataExplorerRelationsCall,
    OperationGuard,
    effective_options,
    timeout_of,
)
from .data_explorer_policy import (
    DataExplorerRateLimiter,
    fix_name_case as fix_case,
    is_read_only,
    missing_permissions,
    name_case_hint,
    query_length_error,
    quote_name_ansi,
    rate_limit_of,
)
from .data_explorer_policy_ops import (
    changes_data,
    check_script_sync,
    checked,
    estimate_checks_sync,
    is_heavy,
    parameter_names_of,
    statement_refusal,
)
from .data_explorer_registry import DataExplorerRegistry, DataExplorerRegistryEntry
from .data_explorer_run import AUDIT_QUERY_MAX_LENGTH, DataExplorerAuditSink, DataExplorerRunOptions
from .data_explorer_running import DataExplorerRunningRequests
from .data_explorer_sets import finish_set, messages_of, row_limit_of, set_of_result, unused_parameter_messages

logger = logging.getLogger(__name__)

#: Most names whose case a query has fixed before it runs again
#: (``DataExplorerProviderOptions.fix_name_case``).
MAX_NAME_FIXES = 5

__all__ = [
    "AUDIT_QUERY_MAX_LENGTH",
    "MAX_NAME_FIXES",
    "DataExplorerAuditSink",
    "DataExplorerExecutor",
    "DataExplorerRunOptions",
    "result_to_dict",
]


def result_to_dict(result: DataExplorerResult) -> dict[str, Any]:
    """The result as a snake_case dict; ``error_code`` only when the server
    refused the query and ``executed_query`` only when the server changed it
    (works with older abstractions, whose result has no such fields)."""
    data = asdict(result)
    code = getattr(result, "error_code", None)
    if code:
        data["error_code"] = code
    else:
        data.pop("error_code", None)
    executed = getattr(result, "executed_query", None)
    if executed:
        data["executed_query"] = executed
    else:
        data.pop("executed_query", None)
    for key in ("results", "messages", "column_types", "affected_rows", "confirmation"):
        if data.get(key) is None:
            data.pop(key, None)
    return data


def _field(request: Any, name: str, default: Any = None) -> Any:
    """A field of an execute request given as a dict (snake_case keys) or as a ``DataExplorerExecuteRequest``."""
    if isinstance(request, dict):
        return request.get(name, default)
    return getattr(request, name, default)


@dataclass
class _Request:
    source: str
    query: str
    parameters: dict[str, Any]
    request_id: str | None
    statement: Any
    confirmation_token: Any
    parameter_types: dict[str, str] | None

    @classmethod
    def of(cls, request: Any) -> "_Request":
        return cls(
            source=_field(request, "source", "") or "",
            query=_field(request, "query", "") or "",
            parameters=_field(request, "parameters") or {},
            request_id=_field(request, "request_id"),
            statement=_field(request, "statement"),
            confirmation_token=_field(request, "confirmation_token"),
            parameter_types=_field(request, "parameter_types") or None,
        )


class DataExplorerExecutor:
    """Executes data explorer queries: the source's permissions, rate limit, read-only rules, allowed objects and masked
    columns first, then the provider with a timeout, then the row limit, column masking and the audit entry.  It is
    also the one entry for the structured operations (objects, describe, browse, count, explain, export), which follow
    the same steps (see ``data_explorer_operations``), and it keeps the running requests that ``POST /cancel`` stops."""

    def __init__(
        self,
        registry: DataExplorerRegistry,
        *,
        audit: Optional[Callable[[], Optional[DataExplorerAuditSink]]] = None,
        rate_limiter: DataExplorerRateLimiter | None = None,
        confirmation_secret: Callable[[], str | None] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        """
        Args:
            confirmation_secret: The shared secret of the write confirmation tokens (the plugin's ``confirmationSecret``),
                read on every use.  Without one the executor uses a key it made when it started: a restart, or another
                server instance behind a load balancer, does not accept the tokens of this one.
            now: The clock of the confirmation tokens in milliseconds since the epoch (tests).
        """
        self._registry = registry
        self._tokens = ConfirmationTokens(confirmation_secret, now)
        #: Read on every query, so an audit log mounted later counts.
        self._audit = audit
        self._rate_limiter = rate_limiter or DataExplorerRateLimiter()
        #: The requests that are running, by the id the client gave them.
        self.running = DataExplorerRunningRequests()
        self._operations = DataExplorerOperations(DataExplorerOperationsHost(
            registry=registry,
            running=self.running,
            rate_limiter=self._rate_limiter,
            audit=lambda: self._audit() if self._audit is not None else None,
        ))

    # ── Structured operations (see data_explorer_operations) ────────

    async def list_objects(
        self, source: str, request: DataExplorerObjectsRequest | None = None, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> Any:
        """One page of the source's objects (not counted against the rate limit).  Never raises."""
        return await self._operations.list_objects(source, request or DataExplorerObjectsRequest(), caller, run)

    async def describe_object(self, source: str, object_name: str, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """Describes one object the source lists.  Never raises."""
        return await self._operations.describe_object(source, object_name, caller, run)

    async def list_relations(self, source: str, request: DataExplorerRelationsCall, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """The objects of the source with their fields and the relations among them.  Never raises."""
        return await self._operations.list_relations(source, request, caller, run)

    async def describe_access(self, source: str, request: DataExplorerAccessCall, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """Who the source connects as and what that account may do.  Never raises."""
        return await self._operations.describe_access(source, request, caller, run)

    async def browse_object(self, source: str, request: DataExplorerBrowseRequest, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """A page of an object's rows.  Never raises."""
        return await self._operations.browse_object(source, request, caller, run)

    async def count_object(self, source: str, object_name: str, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """Counts the rows of an object.  Never raises."""
        return await self._operations.count_object(source, object_name, caller, run)

    async def explain(self, request: DataExplorerExplainRequest, caller: Any = None, run: DataExplorerRunOptions | None = None) -> Any:
        """The plan of a query, without running it.  Never raises."""
        return await self._operations.explain(request, caller, run)

    async def export_rows(
        self, request: DataExplorerExportRequest, caller: Any, run: DataExplorerRunOptions | None, on_rows: Callable[..., Any],
    ) -> Any:
        """Streams the rows of a query or an object to ``on_rows``, up to the source's ``export_max_rows``.  Never raises."""
        return await self._operations.export_rows(request, caller, run, on_rows)

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(
        self, request: Any, caller: Any = None, run: DataExplorerRunOptions | None = None,
    ) -> DataExplorerResult:
        """Execute a query against the named source as ``caller``.

        The text is split into statements (SQL) and every statement passes the checks on its own before anything runs.
        One statement goes to the provider's ``execute_async``; several go to ``execute_batch_async`` (at most 20).

        ``request`` is a dict (``source``, ``query``, ``parameters``, ``parameter_types``, ``request_id``, ``statement``,
        ``confirmation_token``) or a ``DataExplorerExecuteRequest``.  A statement that changes data runs only with the
        ``confirmation_token`` of the answer that listed it (``confirm_writes`` and ``confirmed`` are ignored).  ``caller`` (a ``DataExplorerCaller``: permissions, rate
        limit, audit) is ``None`` for trusted code.  Never raises: errors (and refusals, with ``error_code``) are in
        the result.  ``run`` (a trusted caller's options) only tightens the source's rules."""
        run = run or DataExplorerRunOptions()
        req = _Request.of(request)
        entry = self._registry.get(req.source)
        if entry is None:
            return _failure(req.source, None, f"Unknown data source: '{req.source}'", 0, "unknown_source")
        # A trusted caller's limits only tighten the source's own
        options = effective_options(entry.options, run)
        start = time.monotonic()

        missing = missing_permissions(getattr(options, "required_permissions", None), caller)
        if missing:
            return await self._refuse(req, options, caller, f"forbidden: missing permission {', '.join(missing)}", "forbidden", run.origin)
        if not run.trusted and not self._rate_limiter.try_acquire(options, caller):
            max_queries, window = rate_limit_of(options)  # type: ignore[misc]
            return await self._refuse(
                req, options, caller, f"Too many queries: at most {max_queries} per {window:g} s", "rate_limited", run.origin,
            )
        ticket = self.running.start(req.request_id, caller, run.signal, req.source)
        if ticket.error:
            return await self._refuse(req, options, caller, ticket.error, "duplicate_request", run.origin)
        try:
            return await self._execute_statements(req, entry, options, caller, run, ticket.signal, start)
        finally:
            ticket.done()

    async def _execute_statements(
        self,
        req: _Request,
        entry: DataExplorerRegistryEntry,
        options: Any,
        caller: Any,
        run: DataExplorerRunOptions,
        signal: asyncio.Event,
        start: float,
    ) -> DataExplorerResult:
        """Everything after the permission, rate limit and running registry steps."""
        provider = entry.provider
        read_only = is_read_only(options)
        # Before the text is split or read in any other way
        too_long = query_length_error(req.query)
        if too_long:
            return await self._refuse(req, options, caller, too_long, "query_too_long", run.origin)
        # The numeric parameters a client sent as strings (a number a double cannot hold) become exact numbers
        try:
            typed = exact_numeric_parameters(req.parameters, req.parameter_types, _dialect_of(options))
        except InvalidParameterError as err:
            return await self._refuse(req, options, caller, str(err), "invalid_parameter", run.origin)
        # A write is asked about unless the run is trusted (the service it goes through only reads)
        asks = not run.trusted and not read_only
        # The whole sequence of the text's checks runs inline for a short request and in one worker thread for a long one
        heavy = is_heavy(req.query)
        checks = await checked(
            heavy, check_script_sync, options, req.query, req.statement, provider_implements(provider, "execute_batch_async"),
            read_only, bool(getattr(provider, "read_only_queries", False)), asks, _language_of(options), parameter_names_of(req.parameters),
        )
        if checks.refusal:
            return await self._refuse(req, options, caller, checks.refusal.error, checks.refusal.error_code, run.origin)
        texts = checks.texts
        timeout_ms = timeout_of(options, run)
        # A statement that changes data runs only with the token of its own preview (``confirm_writes`` and ``confirmed``
        # no longer count)
        if asks:
            binding = ConfirmationBinding(
                caller=confirmation_caller_of(caller),
                source=getattr(options, "name", req.source),
                statements=texts,
                parameters=req.parameters,
                parameter_types=req.parameter_types,
            )
            asked = await self._ask_confirmation(req, entry, options, caller, texts, checks.kinds, binding, typed, signal, timeout_ms, start, run.origin, heavy)
            if asked is not None:
                return asked
        if len(texts) == 1:
            return await self._run_one(req, entry, options, caller, run, signal, timeout_ms, texts[0], start, typed, heavy)
        return await self._run_batch(req, entry, options, caller, run, signal, timeout_ms, texts, start, typed, heavy)

    async def _run_one(
        self,
        req: _Request,
        entry: DataExplorerRegistryEntry,
        options: Any,
        caller: Any,
        run: DataExplorerRunOptions,
        signal: asyncio.Event,
        timeout_ms: int,
        text: str,
        start: float,
        parameters: dict[str, Any],
        heavy: bool,
    ) -> DataExplorerResult:
        """One statement through the provider's ``execute_async``, with the case fix of a missing name on a read-only source."""
        provider = entry.provider
        read_only = is_read_only(options)
        limit = row_limit_of(options, run.trusted)
        provider_only_reads = bool(getattr(provider, "read_only_queries", False))
        query = text
        fixes = 0
        while True:
            if fixes > 0:
                # The query with a name's case fixed is checked like any other
                refusal = await statement_refusal(options, query, read_only, provider_only_reads, heavy, parameter_names_of(req.parameters))
                if refusal:
                    return await self._refuse(req, options, caller, refusal.error, refusal.error_code, run.origin)
            guard = OperationGuard(signal, timeout_ms)
            try:
                context = DataExplorerExecutionContext(
                    query=query, parameters=parameters, options=options, signal=guard.signal, max_rows=limit,
                )
                result = await guard.race(provider.execute_async(context))
                if query != text:
                    result.executed_query = query
                if result.success:
                    # The masked-result check reads the query text again: in a worker thread for a long request
                    withheld = await checked(heavy, self._finish_one, result, options, limit, query, req.parameters)
                    if withheld:
                        # A masked column came back under another name: withhold the rows
                        result = _failure(req.source, options, withheld, _elapsed_ms(start), "masked_column")
                elif result.error:
                    result.error = scrub_secrets(result.error)
            except Exception as err:  # noqa: BLE001 - reported in the result
                if guard.reason:
                    result = _failure(req.source, options, guard.reason_message, _elapsed_ms(start), guard.reason)
                else:
                    code = "missing_parameter" if getattr(err, "code", None) == "missing_parameter" else None
                    result = _failure(req.source, options, str(err) or type(err).__name__, _elapsed_ms(start), code)
            finally:
                guard.dispose()
            if guard.reason:
                break
            # A missing table or column that the shown schema has with capitals (SQL sources answer failures in the
            # result or raise them)
            if result.success or result.error_code or not result.error or _language_of(options) != "sql":
                break
            schema = await self._visible_schema(entry)
            # A read-only query changed nothing, so it runs again with the name's case fixed (one name per run)
            fixed = (
                fix_case(query, result.error, schema, _quote_of(provider))
                if read_only and getattr(options, "fix_name_case", True) is not False and fixes < MAX_NAME_FIXES
                else None
            )
            if fixed is not None:
                logger.info("Data explorer query on source '%s' runs again as: %s", req.source, fixed)
                query = fixed
                fixes += 1
                continue
            hint = name_case_hint(result.error, schema)
            if hint:
                result.error = f"{result.error.rstrip()}\n{hint}"
            break
        await self._write_audit(req, options, caller, result, _elapsed_ms(start), run.origin)
        return result

    def _finish_one(self, result: DataExplorerResult, options: Any, limit: int, query: str, parameters: Any) -> str | None:
        """:meth:`_finish_result` and the notices of one statement's answer, as one synchronous call (see ``checked``)."""
        withheld = self._finish_result(result, options, limit, query, parameter_names_of(parameters))
        if not withheld:
            result.messages = [
                *(result.messages or []), *messages_of(result.results or [], result.executed_query),
                *unused_parameter_messages(options, query, parameters),
            ]
        return withheld

    @staticmethod
    def _finish_result(result: DataExplorerResult, options: Any, limit: int, query: str, parameter_names: Any = None) -> str | None:
        """Finishes the sets of one statement's answer in place and fills ``results``.  A provider may answer several sets
        from one statement (``results`` with at least one set: several recordsets of a SQL Server batch, hits and
        aggregations of Elasticsearch): those are the sets, each finished like a single one, and the top-level fields
        mirror the first.  Otherwise the top-level fields are the one set.

        Returns:
            The reason the answer is withheld (a masked column came back under another name), or ``None``.
        """
        given = list(result.results) if result.results else None
        if not given:
            withheld = finish_set(result, options, limit, query, True, parameter_names)
            if not withheld:
                result.results = [set_of_result(result)]
            return withheld
        for i, item in enumerate(given):
            withheld = finish_set(item, options, limit, query, i == 0, parameter_names)
            if withheld:
                return withheld
        first = given[0]
        result.columns = first.columns
        result.rows = first.rows
        result.row_count = first.row_count
        result.truncated = first.truncated
        result.column_types = first.column_types if first.column_types else None
        result.affected_rows = first.affected_rows
        result.results = given
        return None

    async def _run_batch(
        self,
        req: _Request,
        entry: DataExplorerRegistryEntry,
        options: Any,
        caller: Any,
        run: DataExplorerRunOptions,
        signal: asyncio.Event,
        timeout_ms: int,
        texts: list[str],
        start: float,
        parameters: dict[str, Any],
        heavy: bool,
    ) -> DataExplorerResult:
        """Several statements through the provider's ``execute_batch_async``, on one connection, stopping at the first
        failure.  A provider reports a failure by raising an error whose ``results`` holds the sets that completed; the
        answer then has ``success=False``, the error and those sets.  The top-level fields mirror the first set.  A
        statement no set reports is listed as not run (a set with ``error``), and the request has not succeeded."""
        limit = row_limit_of(options, run.trusted)
        guard = OperationGuard(signal, timeout_ms)
        try:
            sets: list[DataExplorerResultSet]
            error: str | None = None
            error_code: str | None = None
            try:
                context = DataExplorerExecutionContext(
                    query=req.query, parameters=parameters, options=options, signal=guard.signal, max_rows=limit,
                )
                sets = list(await guard.race(entry.provider.execute_batch_async(context, texts)))
            except Exception as err:  # noqa: BLE001
                if guard.reason:
                    raise
                done = getattr(err, "results", None)
                sets = list(done) if isinstance(done, (list, tuple)) else []
                error = scrub_secrets(str(err) or type(err).__name__)
                if getattr(err, "code", None) == "missing_parameter":
                    error_code = "missing_parameter"
            result = _failure(req.source, options, error or "", _elapsed_ms(start), error_code)
            withheld = await checked(heavy, _finish_sets, sets, texts, options, limit, parameter_names_of(req.parameters))
            if withheld:
                result = _failure(req.source, options, withheld, _elapsed_ms(start), "masked_column")
                sets = []
            if result.error_code != "masked_column":
                # A statement the provider did not report ran no result: it is listed as not run, and the request has not
                # succeeded (nothing is skipped silently)
                if not guard.reason:
                    not_run, first_missing = _not_run_sets(texts, sets, error)
                    if not_run:
                        if error is None:
                            error = f"Statement {first_missing + 1} did not run: the source stopped before it"
                        sets = [*sets, *not_run]
                first = sets[0] if sets else None
                result.success = error is None
                result.error = error
                if first is not None:
                    result.columns = first.columns
                    result.rows = first.rows
                    result.row_count = first.row_count
                    result.truncated = first.truncated
                    if first.column_types:
                        result.column_types = first.column_types
                    if first.affected_rows is not None:
                        result.affected_rows = first.affected_rows
                result.results = sets
                result.messages = [*messages_of(sets), *await checked(heavy, unused_parameter_messages, options, req.query, req.parameters)]
        except Exception as err:  # noqa: BLE001
            if guard.reason:
                result = _failure(req.source, options, guard.reason_message, _elapsed_ms(start), guard.reason)
            else:
                result = _failure(req.source, options, str(err) or type(err).__name__, _elapsed_ms(start))
        finally:
            guard.dispose()
        await self._write_audit(req, options, caller, result, _elapsed_ms(start), run.origin)
        return result

    # ── Write confirmation ──────────────────────────────────────────

    async def _ask_confirmation(
        self,
        req: _Request,
        entry: DataExplorerRegistryEntry,
        options: Any,
        caller: Any,
        texts: list[str],
        kinds: list[str],
        binding: ConfirmationBinding,
        parameters: dict[str, Any],
        signal: asyncio.Event,
        timeout_ms: int,
        start: float,
        origin: str | None,
        heavy: bool,
    ) -> DataExplorerResult | None:
        """When one of the statements changes data and the request carries no valid token for it: answers
        ``confirmation_required`` with an entry per such statement and a fresh single-use token, and runs nothing but the
        estimates; ``None`` when every statement is a read or the token is valid.  An estimate is a count query that passes
        the same checks, runs read-only with one row at most, and is left out on any failure.  Estimates are not counted
        against the rate limit."""
        if all(kind == "read" for kind in kinds):
            return None
        # The token of an earlier answer for exactly these statements, parameters, source and caller (spent here)
        if self._tokens.consume(req.confirmation_token, binding):
            return None
        guard = OperationGuard(signal, timeout_ms)
        statements: list[dict[str, Any]] = []
        try:
            for i, text in enumerate(texts):
                if guard.reason:
                    break
                if kinds[i] == "read":
                    continue
                estimate = await self._estimate(req, entry, options, text, guard, parameters, heavy)
                statements.append({"statement": text, "kind": kinds[i], **estimate})
        finally:
            guard.dispose()
        if guard.reason:
            result = _failure(req.source, options, guard.reason_message, _elapsed_ms(start), guard.reason)
        else:
            result = _failure(
                req.source, options, "This request changes data and needs confirmation", _elapsed_ms(start), "confirmation_required",
            )
            result.confirmation = {"statements": statements, "token": self._tokens.issue(binding)}
        await self._write_audit(req, options, caller, result, _elapsed_ms(start), origin)
        return result

    async def _estimate(
        self, req: _Request, entry: DataExplorerRegistryEntry, options: Any, text: str, guard: OperationGuard,
        parameters: dict[str, Any], heavy: bool,
    ) -> dict[str, Any]:
        """The object a write names and how many rows it would touch, as far as they can be told (never raises)."""
        checks = await checked(heavy, estimate_checks_sync, options, text, parameter_names_of(parameters))
        answer: dict[str, Any] = {"object": checks.object} if checks.object is not None else {}
        if checks.count_query is None or not checks.allowed:
            return answer
        try:
            count_options = dataclasses.replace(options, read_only=True, max_rows=1)
            context = DataExplorerExecutionContext(
                query=checks.count_query, parameters=parameters, options=count_options, signal=guard.signal, max_rows=1,
            )
            counted = await guard.race(entry.provider.execute_async(context))
            if not counted.success:
                return answer
            row = counted.rows[0] if counted.rows else None
            if isinstance(row, (list, tuple)):
                cell = row[0] if row else None
            elif isinstance(row, dict):
                cell = next(iter(row.values()), None)
            else:
                cell = row
            value = normalize_value(cell).value
            if isinstance(value, bool):
                return answer
            if isinstance(value, (int, float)):
                count = float(value)
            elif isinstance(value, str) and value.isascii() and value.isdigit():
                count = float(int(value))
            else:
                return answer
            if count != count or count in (float("inf"), float("-inf")) or count < 0:
                return answer
            # One document at most, whatever the filter matches
            one = _language_of(options) != "sql" and self._touches_one_document(text)
            answer["estimatedRows"] = min(int(count), 1) if one else int(count)
        except Exception:  # noqa: BLE001
            # No estimate: the confirmation is asked without a count
            pass
        return answer

    @staticmethod
    def _touches_one_document(text: str) -> bool:
        parsed = parse_mongo_query(text)
        return "error" not in parsed and parsed.get("kind") == "call" and parsed.get("operation") in ("updateOne", "deleteOne", "replaceOne")

    # ── Helpers ─────────────────────────────────────────────────────

    async def _visible_schema(self, entry: DataExplorerRegistryEntry) -> Any:
        """The source's schema as its callers see it, or ``None`` when the provider cannot give one."""
        try:
            return await self._registry.schema_of(entry)
        except Exception:  # noqa: BLE001
            logger.debug("No schema for the name hint on source '%s'", getattr(entry.options, "name", ""), exc_info=True)
            return None

    async def _refuse(
        self, req: _Request, options: Any, caller: Any, error: str, code: str, origin: str | None = None,
    ) -> DataExplorerResult:
        result = _failure(req.source, options, error, 0, code)
        await self._write_audit(req, options, caller, result, 0, origin)
        return result

    async def _write_audit(
        self, req: _Request, options: Any, caller: Any, result: DataExplorerResult, duration_ms: int, origin: str | None = None,
    ) -> None:
        """Writes the ``data_query`` audit entry; a failing audit log does not fail the query."""
        if getattr(options, "audit", True) is False or self._audit is None:
            return
        try:
            sink = self._audit()
            if sink is None:
                return
            metadata: dict[str, Any] = {
                "source": options.name,
                "query": _truncate(req.query),
                "success": result.success,
                "rowCount": result.row_count,
                "durationMs": duration_ms,
            }
            if origin:
                metadata["origin"] = origin
            if result.error:
                metadata["error"] = result.error
            executed = getattr(result, "executed_query", None)
            if executed:
                metadata["executedQuery"] = _truncate(executed)
            remote = getattr(caller, "remote_address", None) if caller is not None else None
            if remote:
                metadata["remoteAddress"] = remote
            await sink(DataExplorerAuditEntry(
                event="data_query",
                user_id=(getattr(caller, "user_id", None) if caller is not None else None) or "",
                user_name=(getattr(caller, "user_name", None) if caller is not None else None) or "anonymous",
                metadata=metadata,
            ))
        except Exception:  # noqa: BLE001
            logger.exception("Failed to write the data_query audit entry")


def _truncate(text: str) -> str:
    return text[:AUDIT_QUERY_MAX_LENGTH] + "…" if len(text) > AUDIT_QUERY_MAX_LENGTH else text


def _quote_of(provider: Any) -> Callable[[str], str]:
    """The provider's ``quote_name`` (older abstractions have none: ANSI)."""
    quote = getattr(provider, "quote_name", None)
    return quote if callable(quote) else quote_name_ansi


def _language_of(options: Any) -> str:
    language = getattr(options, "language", "sql")
    return str(getattr(language, "value", language))


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _finish_sets(sets: list[DataExplorerResultSet], texts: list[str], options: Any, limit: int, parameter_names: Any = None) -> str | None:
    """Finishes the sets of a batch in place; the reason the answer is withheld (a masked column came back under another
    name), or ``None``."""
    for i, item in enumerate(sets):
        if item.statement is None and i < len(texts):
            item.statement = texts[i]
        withheld = finish_set(item, options, limit, texts[i] if i < len(texts) else None, False, parameter_names)
        if withheld:
            return withheld
    return None


def _dialect_of(options: Any) -> str | None:
    dialect = getattr(options, "dialect", None)
    return None if dialect is None else str(getattr(dialect, "value", dialect))


def _not_run_sets(texts: list[str], sets: list[DataExplorerResultSet], failure: str | None) -> tuple[list[DataExplorerResultSet], int]:
    """The statements of a script that no result set reports (matched by the statement text, as many times as the script
    holds it): a result set each, empty, with ``error``.  The first of them carries the provider's failure when there was
    one (it is the statement that failed); the others say an earlier statement stopped the script.  Also the index of the
    first statement not reported (``-1`` when none)."""
    reported: dict[str, int] = {}
    for item in sets:
        if item.statement is not None:
            reported[item.statement] = reported.get(item.statement, 0) + 1
    out: list[DataExplorerResultSet] = []
    first = -1
    for i, text in enumerate(texts):
        left = reported.get(text, 0)
        if left > 0:
            reported[text] = left - 1
            continue
        if failure is not None:
            why = failure if not out else "Not run: an earlier statement failed"
        else:
            why = "Not run: the source stopped before this statement"
        if first < 0:
            first = i
        out.append(DataExplorerResultSet(columns=[], rows=[], row_count=0, truncated=False, execution_time=0, statement=text, error=why))
    return out, first


def _failure(source: str, options: Any, error: str, execution_time: int, error_code: str | None = None) -> DataExplorerResult:
    error = scrub_secrets(error)
    return DataExplorerResult(
        success=False,
        source=source,
        language=options.language if options is not None else "sql",  # type: ignore[arg-type]
        default_output_format=options.default_output_format if options is not None else "table",  # type: ignore[arg-type]
        execution_time=execution_time,
        columns=None,
        rows=[],
        row_count=0,
        truncated=False,
        error=error,
        error_code=error_code,  # type: ignore[arg-type]
    )
