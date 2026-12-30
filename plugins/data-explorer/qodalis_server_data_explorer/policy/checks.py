"""The checks by language: the functions the executor calls."""

from __future__ import annotations

from typing import Any

from qodalis_server_abstractions import MONGO_READ_OPERATIONS, parse_mongo_query

from .elasticsearch_policy import es_mask_error, es_objects, es_read_only_error
from .limits import (
    UNICODE_IDENTIFIER_MESSAGE,
    DataExplorerWriteEstimate,
    language_name,
    language_of,
    masked_column_message,
    query_length_error,
    query_too_long,
)
from .mongo_policy import (
    has_write_stage,
    mongo_mask_error,
    mongo_objects_or_error,
    mongo_outside_error,
    mongo_read_only_error,
    mongo_restricted_error,
    mongo_write_estimate,
)
from .patterns import fold_name, is_object_allowed, mask_text_checks_on
from .redis_policy import redis_objects, redis_read_only_error
from .sql_lexer import LONE_CARRIAGE_RETURN, UNICODE_IDENTIFIER, SqlToken, sql_token_sets
from .sql_lists import DataExplorerStatementKind
from .sql_masks import masked_scan, sql_mask_structure_error, sql_statistics_error
from .sql_objects import sql_objects_or_none, sql_unfollowable
from .sql_restricted import identifier_name_error, restricted_mask_check, restricted_objects_check, unmodelled_statement_error
from .sql_read_only import sql_outside_access_in, sql_query_text_in, sql_read_only_error
from .sql_statements import sql_irreversible, sql_statement_kind, sql_write_estimate

_MONGO = ("shell", "json")


def outside_access_error(language: Any, statement: str, dialect: str | None = None) -> str | None:
    """Why a SQL statement reaches outside the database or the transaction, or ``None`` (also for a language that is not
    SQL; a Mongo text is refused for ``$out``, ``$merge`` and server-side JavaScript).  The check of what a read-only
    source must refuse whatever its provider does: functions that read or write files, large objects or the server
    (``pg_read_file``, ``lo_import``, ``load_file``, ``readfile``, ``pg_ls_dir``), that act on another connection or server
    (``dblink_exec``, ``OPENQUERY``, ``OPENROWSET``, ``OPENDATASOURCE``), that change a session setting, a sequence or a lock
    (``set_config``, ``nextval``, ``setval``, ``pg_advisory_lock``), that stop a backend or reload the server
    (``pg_terminate_backend``, ``pg_cancel_backend``, ``pg_reload_conf``), that hold the connection (``pg_sleep``, ``SLEEP``,
    ``BENCHMARK``, ``GET_LOCK``, ``WAITFOR``), ``INTO OUTFILE``, and the SQL Server statements that do not run in a
    transaction (``SHUTDOWN``, ``KILL``, ``DBCC``, ``RECONFIGURE``, ``BACKUP``, ``RESTORE``, ``USE``, ``CHECKPOINT``,
    ``EXEC``, ``xp_*``, ``sp_OA*``).  The executor calls it for each statement of a read-only source, also when the
    provider only reads (``read_only_queries``), where :func:`read_only_error` is not run.  :func:`read_only_error`
    calls it too.

    Args:
        language: The source's language.
        statement: One statement (or a whole text).
        dialect: The source's dialect when known: SQL Server's words are refused for SQL Server and when it is not
            known, ``USE`` and ``KILL`` also for MySQL, none for PostgreSQL and SQLite."""
    too_long = query_length_error(statement)
    if too_long:
        return too_long
    lang = language_name(language)
    if lang == "sql":
        return sql_outside_access_in(sql_token_sets(statement), statement, dialect)
    if lang in _MONGO:
        return mongo_outside_error(statement)
    return None


def query_text_function_error(language: Any, statement: str, dialect: str | None = None) -> str | None:
    """Why a statement is refused on a source that has ``allowed_objects``, ``mask_columns`` or ``drop_columns``: it runs
    query text or names objects as strings, which the object and column checks cannot read.  SQL: the functions of
    ``SQL_QUERY_TEXT_FUNCTIONS_POSTGRES`` and its sibling lists (``query_to_xml``, ``crosstab``, ``ts_rewrite``, ``dblink``,
    ``OPENQUERY``, ``sys.dm_db_stats_histogram``, ``pragma_table_info``, ...), the procedures ``sp_executesql``,
    ``sp_prepexec``, ``xp_*``, ..., ``EXEC``/``EXECUTE`` in every form, and as statements ``DO``, ``CALL``, ``PREPARE``,
    ``DEALLOCATE`` and ``CREATE``/``ALTER`` of a function, procedure, trigger, event or rule.  Mongo: server-side
    JavaScript.  Other languages: ``None``.  The executor calls it for each statement of such a source, before the object
    and column checks.  :func:`objects_error` and :func:`masked_column_error` call it too.  ``dialect`` is the source's
    dialect when known; every reading is checked whatever it is (a quote or comment one dialect skips cannot hide a
    statement another runs)."""
    return query_length_error(statement) or restricted_query_error(language, statement, None, dialect)


def masked_column_error(
    options: Any,
    query: str,
    known_columns: set[str] | frozenset[str] | None = None,
    parameter_names: set[str] | frozenset[str] | None = None,
) -> str | None:
    """Why a query is refused under ``mask_columns``/``drop_columns`` (before it runs).  SQL: it names a masked or dropped
    column other than as a plain item of the select list (``SELECT email AS e``, ``upper(email)``, ``WHERE email = ...``),
    uses a whole row as a value, escapes a name, runs query text (:func:`query_text_function_error`) or reads a statistics
    catalog (``pg_stats``, ``DBCC SHOW_STATISTICS``).  Mongo and Elasticsearch: it reads a masked field under another name
    (``distinct``, ``'$email'``, ``$$ROOT``, a key in ``$group``/``$project``, an aggregation, ``sort``, ``docvalue_fields``,
    a script, ...).  ``known_columns``: the ``fold_name`` column names of the visible schema, for the PostgreSQL row-function rule of the scan.
    ``parameter_names``: the names of the request's parameters (PostgreSQL's ``@name`` is one of them only when listed here)."""
    too_long = query_length_error(query)
    if too_long:
        return too_long
    # Masking `results` and `off` never refuse query text: the rules apply to the result columns only
    if not mask_text_checks_on(options):
        return None
    token_sets: list[list[SqlToken]] | None = None
    language = language_of(options)
    if getattr(options, "mask_columns", None) or getattr(options, "drop_columns", None):
        # The masked scan words this one for masks
        if language == "sql":
            if UNICODE_IDENTIFIER.search(query):
                return UNICODE_IDENTIFIER_MESSAGE
            token_sets = sql_token_sets(query)
        restricted = restricted_query_error(language, query, token_sets, getattr(options, "dialect", None))
        if restricted:
            return restricted
        statistics = sql_statistics_error(token_sets) if language == "sql" and token_sets is not None else None
        if statistics:
            return statistics
        if language == "sql":
            # A name the checks cannot compare (non-ASCII, longer than the engine keeps) is refused before anything else is read
            unreadable = identifier_name_error(options, query, parameter_names)
            if unreadable:
                return unreadable
            # A text the grammar models is accepted only when it parses completely (see sql_restricted.py); any other statement is refused when it holds a query
            checked = restricted_mask_check(options, query, known_columns, parameter_names)
            if checked is not None:
                return checked.error
            unmodelled = unmodelled_statement_error(query, getattr(options, "dialect", None), token_sets)
            if unmodelled:
                return unmodelled
        unfollowable = sql_unfollowable(token_sets) if language == "sql" and token_sets is not None else None
        if unfollowable:
            return unfollowable
        renamed = masked_field_error(options, query)
        if renamed:
            return renamed
    references, refused = masked_scan(options, query, token_sets, known_columns, parameter_names)
    if refused:
        return refused
    # The shapes that rename or copy a masked column without naming it (alias lists, `*` in a set operation or a subquery, FOR XML, SELECT INTO)
    structure = sql_mask_structure_error(token_sets) if token_sets is not None and language == "sql" else None
    if structure:
        return structure
    named = next((r for r in references if not r.plain), None)
    return masked_column_message(named.name) if named else None


def masked_result_error(options: Any, query: str, columns: Any, parameter_names: set[str] | frozenset[str] | None = None) -> str | None:
    """Why a result is withheld: a masked or dropped column the query selects is missing from the result's columns (it came
    back under another name, e.g. SQL Server ``FOR JSON``).  ``columns`` are the result's columns before masking."""
    too_long = query_length_error(query)
    if too_long:
        return too_long
    if not mask_text_checks_on(options):
        return None
    # The same comparison as the mask itself (:func:`fold_name`): a spelling that folds to a masked column is masked in the result too
    names = {fold_name(str(c)) for c in (columns or [])}
    references, _ = masked_scan(options, query, None, None, parameter_names)
    missing = next((r for r in references if fold_name(r.name) not in names), None)
    return masked_column_message(missing.name) if missing else None


def masked_field_error(options: Any, query: str) -> str | None:
    """The refusals for a masked field read under another name, by language (Mongo and Elasticsearch)."""
    language = language_of(options)
    if language in _MONGO:
        return mongo_mask_error(options, query)
    if language == "elasticsearch":
        return es_mask_error(options, query)
    return None


# ── Checks ───────────────────────────────────────────────────────────


def query_parse_error(language: Any, query: str) -> str | None:
    """Why a query's text cannot be read at all, for a language the policy reads itself (Mongo); ``None`` when it parses or
    the policy has no reader for the language.  A text that cannot be read is no write: the read-only check does not
    answer it ``read_only`` (see ``statement_refusal``).  The message is the Mongo provider's own."""
    if language_name(language) not in _MONGO:
        return None
    parsed = parse_mongo_query(query)
    if "error" not in parsed:
        return None
    return f'{parsed["error"]}. Arguments are data, not code: use JSON, ObjectId("..."), ISODate("..."), NumberLong(...) or NumberDecimal("...")'


def read_only_error(language: Any, query: str, dialect: str | None = None) -> str | None:
    """Why a read-only source refuses the query, or ``None`` when it only reads.  SQL: one statement that starts with a
    read, holds no write word, and passes :func:`outside_access_error` (so a function that acts outside the transaction,
    ``SHUTDOWN``, ``USE``, ``EXEC`` are refused too); a column or alias called ``copy``, ``call`` or ``execute`` is no hit.
    Mongo: the read operations, no ``$out``/``$merge``, no server-side JavaScript.  Redis: the read commands.
    Elasticsearch: reads, by the percent-decoded path.  A reserved word counts as a statement only in statement position
    (not after ``.`` or ``AS``, not as a column followed by ``,``, ``)``, ``=``, an operator or ``FROM``): ``SELECT id,
    backup FROM t`` reads.

    Args:
        dialect: The source's dialect when known: the SQL Server words (``USE``, ``KILL``, ``BACKUP``, ...) are refused
            for SQL Server and when it is not known, ``USE`` and ``KILL`` also for MySQL, none for PostgreSQL and SQLite."""
    too_long = query_length_error(query)
    if too_long:
        return too_long
    lang = language_name(language)
    if lang == "sql":
        return sql_read_only_error(query, dialect)
    if lang in _MONGO:
        # MongoDB sources use either language
        return mongo_read_only_error(query)
    if lang == "redis":
        return redis_read_only_error(query)
    if lang == "elasticsearch":
        return es_read_only_error(query)
    return f"Read-only source: {lang} queries cannot be checked; set read_only=False to allow them"


def query_objects_or_error(language: Any, query: str, token_sets: list[list[SqlToken]] | None = None, dialect: str | None = None) -> list[str] | dict[str, str] | None:
    """The objects a query names, by language, or why they cannot be told; ``None`` when they cannot be told."""
    lang = language_name(language)
    if lang == "sql":
        # A lone carriage return: the objects cannot be told (see sql_read_only_error)
        return None if LONE_CARRIAGE_RETURN.search(query) else sql_objects_or_none(query, token_sets, dialect)
    if lang in _MONGO:
        return mongo_objects_or_error(query)
    if lang == "redis":
        return redis_objects(query)
    if lang == "elasticsearch":
        return es_objects(query)
    return None


def query_objects(language: Any, query: str) -> list[str] | None:
    """The objects a query names, by language; ``None`` when they cannot be told (then refused under ``allowed_objects``)."""
    if query_too_long(query):
        return None
    objects = query_objects_or_error(language, query)
    return None if objects is not None and not isinstance(objects, list) else objects


def objects_error(options: Any, query: str, parameter_names: set[str] | frozenset[str] | None = None) -> str | None:
    """Why the query is refused under ``allowed_objects``, or ``None``: it runs query text (:func:`query_text_function_error`),
    or names an object no pattern allows.  SQL objects are the tables it reads and the targets it writes, locks, grants on,
    drops, renames or comments on; a statement whose target cannot be told (a first word the walker does not model, ``DROP
    INDEX name`` without its table) is refused.  Elasticsearch: every part of the decoded index list."""
    patterns = getattr(options, "allowed_objects", None)
    if not patterns:
        return None
    too_long = query_length_error(query)
    if too_long:
        return too_long
    language = language_of(options)
    # A lone carriage return: the objects cannot be told (see sql_read_only_error)
    if language == "sql" and LONE_CARRIAGE_RETURN.search(query):
        return "This source only accepts queries that name the objects they read"
    token_sets = sql_token_sets(query) if language == "sql" else None
    restricted = restricted_query_error(language, query, token_sets, getattr(options, "dialect", None))
    if restricted:
        return restricted
    if token_sets is not None:
        # A text the grammar models: every object it names must be allowed, and the whole text must parse (see sql_restricted.py)
        unreadable = identifier_name_error(options, query, parameter_names)
        if unreadable:
            return unreadable
        checked = restricted_objects_check(options, query, parameter_names)
        if not checked.get("unmodelled"):
            return checked.get("error")
        unmodelled = unmodelled_statement_error(query, getattr(options, "dialect", None), token_sets)
        if unmodelled:
            return unmodelled
    unfollowable = sql_unfollowable(token_sets) if token_sets is not None else None
    if unfollowable:
        return unfollowable
    objects = query_objects_or_error(language, query, token_sets, getattr(options, "dialect", None))
    if objects is None:
        return "This source only accepts queries that name the objects they read"
    if not isinstance(objects, list):
        return objects["error"]
    denied = next((o for o in objects if not is_object_allowed(o, patterns, language)), None)
    return f"'{denied}' is not available on this source" if denied is not None else None


def restricted_query_error(language: Any, query: str, token_sets: list[list[SqlToken]] | None = None, dialect: str | None = None) -> str | None:
    """Why a query is refused on a source that restricts what it shows (``allowed_objects``, ``mask_columns`` or
    ``drop_columns``) whatever objects it names: SQL that runs query text or names a table as a string, and Mongo
    server-side JavaScript."""
    lang = language_name(language)
    if lang == "sql":
        return sql_query_text_in(token_sets if token_sets is not None else sql_token_sets(query), query, dialect)
    if lang in _MONGO:
        return mongo_restricted_error(query)
    return None


def statement_irreversible(language: Any, statement: str, dialect: str | None = None) -> bool:
    """Whether one statement cannot be undone, or cannot be told to (only meaningful for a statement that writes): SQL ``DROP``, ``TRUNCATE``,
    ``ALTER ... DROP``, ``DELETE`` and ``UPDATE`` with no condition (see :func:`~.sql_statements.sql_irreversible`); Mongo ``deleteMany`` / ``updateMany``
    (and any ``delete*`` / ``update*`` but the ``One`` forms) with an empty or missing filter, and a text the Mongo reader refuses.  Other languages: False."""
    lang = language_name(language)
    if lang == "sql":
        return sql_irreversible(statement, dialect)
    if lang in _MONGO:
        parsed = parse_mongo_query(statement)
        if "error" in parsed:
            return True
        if parsed.get("kind") != "call":
            return False
        operation = str(parsed.get("operation") or "")
        if not (operation.startswith("delete") or operation.startswith("update")) or operation in ("deleteOne", "updateOne"):
            return False
        args = parsed.get("args") or []
        flt = args[0] if args else None
        return not isinstance(flt, dict) or len(flt) == 0
    return False


def statement_kind(language: Any, statement: str, dialect: str | None = None) -> DataExplorerStatementKind:
    """What one statement does, by language.  SQL: the first keyword after comments and a ``WITH`` prefix (a CTE followed by
    ``INSERT``, ``UPDATE`` or ``DELETE`` is that write; ``SELECT ... INTO`` is ``ddl``); a statement that reads but holds a
    write word, or calls a function that acts outside the transaction, is ``other-write``.  A piece that holds several
    statements, a routine or a T-SQL block is the most severe kind of anything in it (``ddl`` wins over the data writes,
    ``delete`` over ``update`` over ``insert``; ``other-write`` over all; ``read`` when it holds no write).  Mongo: by
    operation; a text the reader refuses is ``other-write``.  Redis and Elasticsearch: ``read`` when the read-only check
    accepts it, else ``other-write``.  ``dialect`` is the source's: the T-SQL rules (a statement after a read with no ``;``) apply to
    SQL Server or an unknown dialect only."""
    if query_too_long(statement):
        return "other-write"
    lang = language_name(language)
    if lang == "sql":
        return sql_statement_kind(statement, dialect)
    if lang in _MONGO:
        parsed = parse_mongo_query(statement)
        if "error" in parsed:
            return "other-write"
        if parsed["kind"] == "show":
            return "read"
        # $out and $merge write a collection, whatever the operation reads
        if has_write_stage(parsed["args"]):
            return "other-write"
        operation = parsed["operation"]
        if operation in MONGO_READ_OPERATIONS:
            return "read"
        if operation.startswith("insert"):
            return "insert"
        if operation.startswith("update"):
            return "update"
        if operation.startswith("delete"):
            return "delete"
        return "other-write"
    if lang in ("redis", "elasticsearch"):
        return "read" if read_only_error(lang, statement) is None else "other-write"
    return "other-write"


def write_estimate_query(language: Any, statement: str, dialect: str | None = None) -> DataExplorerWriteEstimate | None:
    """The count that tells what a write touches, or ``None`` when it cannot be told safely.  The caller must (a) run the
    full policy (read-only where it applies, :func:`objects_error`, :func:`masked_column_error`) on the original statement
    before asking for the estimate, and (b) run ``count_query`` through the same policy and, on a source that has one, its
    read-only path (the count must not become a way to learn a masked column or to write): the estimate itself holds
    ``count_query`` to one read (one statement under every SQL reading, accepted by :func:`read_only_error`), but it does not
    check what that read names.  SQL: exactly ``UPDATE <one table> SET ... [WHERE ...]`` or ``DELETE FROM <one table>
    [WHERE ...]`` (no join, table list, ``USING``, subquery target, ``RETURNING``/``OUTPUT``, ``LIMIT``/``TOP`` or CTE):
    ``SELECT COUNT(*) FROM <table> [WHERE <the same condition>]``.  Mongo ``updateOne``, ``updateMany``, ``deleteOne``,
    ``deleteMany``: ``countDocuments`` of the filter."""
    if query_too_long(statement):
        return None
    lang = language_name(language)
    if lang == "sql":
        return sql_write_estimate(statement, dialect)
    if lang in _MONGO:
        return mongo_write_estimate(statement)
    return None
