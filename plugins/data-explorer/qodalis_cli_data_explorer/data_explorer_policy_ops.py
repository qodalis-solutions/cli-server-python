"""The checks of one statement in the order every statement gets them, for the executor's execute, explain, write
confirmation and export.  The checks themselves live in the policy facade."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

from qodalis_cli_server_abstractions import parse_mongo_query

from .policy.patterns import mask_text_checks_on
from .policy.redis_policy import REDIS_WRITE, redis_words
from .data_explorer_policy import (
    masked_column_error,
    objects_error,
    outside_access_error,
    query_length_error,
    query_objects,
    query_parse_error,
    query_text_function_error,
    read_only_error,
    split_sql_statements,
    statement_kind,
    write_estimate_query,
)

T = TypeVar("T")

#: A request whose query text is longer than this (all its statements together) runs the whole sequence of its checks in
#: one worker thread: the checks read the whole text and cost up to a few seconds at the length limit (100,000
#: characters), which must not block the event loop.  A shorter request is checked inline: a thread costs more than the
#: check.  The decision is the request's, not one text's, because a script of twenty 4,000-character statements holds as
#: much work as one 80,000-character statement.
OFF_LOOP_LENGTH = 2_000

#: Most statements one request runs.
MAX_STATEMENTS = 20


def is_heavy(text: Any) -> bool:
    """Whether the checks of a request with this query text run in a worker thread."""
    return isinstance(text, str) and len(text) > OFF_LOOP_LENGTH


async def checked(heavy: bool, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Calls ``function(...)`` inline, or in a worker thread when ``heavy`` (see :data:`OFF_LOOP_LENGTH`)."""
    if heavy:
        return await asyncio.to_thread(function, *args, **kwargs)
    return function(*args, **kwargs)


async def off_loop(function: Callable[..., T], text: str, *args: Any, **kwargs: Any) -> T:
    """Calls ``function(text, ...)`` inline for a short text and in a thread for a text over :data:`OFF_LOOP_LENGTH`
    characters (the text decides: use :func:`checked` with the request's flag when the call belongs to a request)."""
    return await checked(is_heavy(text), function, text, *args, **kwargs)


def parameter_names_of(parameters: Any) -> frozenset[str] | None:
    """The names of a request's parameters: PostgreSQL's ``@name`` is a parameter (the binder rewrites it to ``$n``) only for exactly these; ``None`` when there are none."""
    names = list(parameters.keys()) if isinstance(parameters, dict) else []
    return frozenset(names) if names else None


@dataclass
class DataExplorerStatementRefusal:
    """A statement the checks refuse."""

    error: str
    #: ``read_only``, ``object_not_allowed`` or ``masked_column``; ``None`` for a text that cannot be parsed: that fails like
    #: any other failure of a query, with the parse message and no code.
    error_code: str | None


def statement_refusal_sync(
    options: Any, statement: str, read_only: bool, provider_only_reads: bool = False, parameter_names: Any = None,
) -> DataExplorerStatementRefusal | None:
    """The checks every statement passes on its own, in this order: on a read-only run the read-only check (for a
    provider that only reads, the policy's ``outside_access_error`` instead of the text check, which is the part of it
    that does not depend on what the provider does), on a source with ``allowed_objects``, ``mask_columns`` or
    ``drop_columns`` the policy's ``query_text_function_error``, then the allowed objects and the masked columns.
    ``None`` when the statement may be sent to the provider."""
    language = options.language
    dialect = getattr(options, "dialect", None)
    if read_only:
        error = (
            outside_access_error(language, statement, dialect)
            if provider_only_reads
            else read_only_error(language, statement, dialect)
        )
        if error:
            # A text that cannot be read is not a write (it could not run anywhere): the parse message, no ``read_only``
            parse_error = query_parse_error(language, statement)
            if parse_error:
                return DataExplorerStatementRefusal(parse_error, None)
            return DataExplorerStatementRefusal(error, "read_only")
    allowed = getattr(options, "allowed_objects", None)
    # Masks and drops add the query-text check only in `strict` masking (`results` and `off` never refuse text because of them)
    if allowed or (mask_text_checks_on(options) and (getattr(options, "mask_columns", None) or getattr(options, "drop_columns", None))):
        error = query_text_function_error(language, statement, dialect)
        if error:
            return DataExplorerStatementRefusal(error, "object_not_allowed" if allowed else "masked_column")
    objects = objects_error(options, statement, parameter_names)
    if objects:
        return DataExplorerStatementRefusal(objects, "object_not_allowed")
    masked = masked_column_error(options, statement, None, parameter_names)
    if masked:
        return DataExplorerStatementRefusal(masked, "masked_column")
    return None


async def statement_refusal(
    options: Any, statement: str, read_only: bool, provider_only_reads: bool = False, heavy: bool | None = None, parameter_names: Any = None,
) -> DataExplorerStatementRefusal | None:
    """:func:`statement_refusal_sync`, in a thread when ``heavy`` (default: the statement's own length decides)."""
    return await checked(is_heavy(statement) if heavy is None else heavy, statement_refusal_sync, options, statement, read_only, provider_only_reads, parameter_names)


async def statement_kind_async(language: Any, statement: str, heavy: bool | None = None, dialect: str | None = None) -> str:
    """:func:`statement_kind` of a statement (under the source's ``dialect``), in a thread when ``heavy`` (default: the statement's own length decides)."""
    return await checked(is_heavy(statement) if heavy is None else heavy, statement_kind, language, statement, dialect)


@dataclass
class DataExplorerScriptChecks:
    """The outcome of :func:`check_script_sync`: a refusal, or the texts to run (and their kinds when asked for)."""

    refusal: DataExplorerStatementRefusal | None = None
    #: The statements to run, in order.
    texts: list[str] = field(default_factory=list)
    #: ``statement_kind`` of each text; empty unless the checks were asked for them.
    kinds: list[str] = field(default_factory=list)


def check_script_sync(
    options: Any,
    query: str,
    statement: Any,
    can_batch: bool,
    read_only: bool,
    provider_only_reads: bool,
    want_kinds: bool,
    language_name: str,
    parameter_names: Any = None,
) -> DataExplorerScriptChecks:
    """Every check a request's text passes before anything runs, as one synchronous call so a long text can go to a
    worker thread whole: the length bound, the split into statements and its limit, the choice of one statement, the
    one-at-a-time rule of a provider without batches, the checks of each statement and, when asked, the kind of each.
    The order is the one the refusals have always had."""
    too_long = query_length_error(query)
    if too_long:
        return DataExplorerScriptChecks(DataExplorerStatementRefusal(too_long, "query_too_long"))
    if language_name == "sql":
        parts = split_sql_statements(query, getattr(options, "dialect", None)) or [query]
    else:
        parts = [query]
    if len(parts) > MAX_STATEMENTS:
        return DataExplorerScriptChecks(DataExplorerStatementRefusal(
            f"A script holds at most {MAX_STATEMENTS} statements (this one has {len(parts)})", "not_supported",
        ))
    # A request that holds one statement runs the text as it was written; otherwise each piece runs as split
    if statement is not None and statement != "all":
        if isinstance(statement, bool) or not isinstance(statement, int) or statement < 0 or statement >= len(parts):
            return DataExplorerScriptChecks(DataExplorerStatementRefusal(
                f"Statement {statement} does not exist: the script has {len(parts)}", "not_supported",
            ))
        texts = [query if len(parts) == 1 else parts[statement]]
    else:
        texts = [query] if len(parts) == 1 else parts
    if len(texts) > 1 and not can_batch:
        return DataExplorerScriptChecks(DataExplorerStatementRefusal("This source runs one statement at a time", "single_statement"))
    # Every statement passes on its own before any of them runs
    for text in texts:
        refusal = statement_refusal_sync(options, text, read_only, provider_only_reads, parameter_names)
        if refusal:
            return DataExplorerScriptChecks(refusal)
    kinds = [_kind_asked_about(options.language, text, getattr(options, "dialect", None)) for text in texts] if want_kinds else []
    return DataExplorerScriptChecks(None, texts, kinds)


def changes_data(language: Any, text: str) -> bool:
    """Whether a statement that is not a plain read can change data, as far as its language says: a Mongo text that does
    not parse, a Redis command no writable source runs and an Elasticsearch request without a write verb run nothing,
    because the provider answers their parse or refusal error before it sends anything.  Any other language, and every
    SQL text, is asked about (SQL goes to the database as written)."""
    name = str(getattr(language, "value", language))
    if name in ("shell", "json"):
        return "error" not in parse_mongo_query(text)
    if name == "redis":
        words = redis_words(text)
        return (words[0].upper() if words else "") in REDIS_WRITE
    if name == "elasticsearch":
        words = text.strip().split()
        return len(words) >= 2 and words[0].upper() in ("POST", "PUT", "DELETE", "PATCH")
    return True


def _kind_asked_about(language: Any, text: str, dialect: str | None = None) -> str:
    """``statement_kind`` (under the source's ``dialect``), but ``read`` for a text that runs nothing (see :func:`changes_data`)."""
    kind = statement_kind(language, text, dialect)
    return "read" if kind != "read" and not changes_data(language, text) else kind


@dataclass
class DataExplorerEstimateChecks:
    """What a write's estimate needs from its text: the count query and object, and whether the count query may run."""

    count_query: str | None = None
    object: str | None = None
    #: ``True`` when the count query fits the length limit and passes the read-only, object and masked column checks.
    allowed: bool = False


def estimate_checks_sync(options: Any, text: str, parameter_names: Any = None) -> DataExplorerEstimateChecks:
    """The checks of one write's estimate as one synchronous call (see :func:`check_script_sync`)."""
    estimate = write_estimate_query(options.language, text, getattr(options, "dialect", None))
    named = query_objects(options.language, text)
    obj = estimate.object if estimate is not None else (named[0] if named is not None and len(named) == 1 else None)
    if estimate is None:
        return DataExplorerEstimateChecks(None, obj, False)
    # The count is a query like any other: it must fit the length limit and pass the read-only, object and masked column
    # checks itself
    allowed = not query_length_error(estimate.count_query) and statement_refusal_sync(options, estimate.count_query, True, False, parameter_names) is None
    return DataExplorerEstimateChecks(estimate.count_query, obj, allowed)
