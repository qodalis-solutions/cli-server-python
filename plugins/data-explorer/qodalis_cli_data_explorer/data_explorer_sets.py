"""Finishing a result set before it is sent: the row cap, the masked-result check, the column policy and value
normalisation.  Shared by ``execute_async`` and the structured operations."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import DataExplorerResult, DataExplorerResultSet, ignored_parameter_messages, normalize_value

from .data_explorer_policy import apply_column_policy, filter_listing, masked_result_error
from .policy.patterns import column_patterns, rule_columns
from .policy.results import column_hit

#: Rows a source returns at most when its options give no ``max_rows``.
DEFAULT_MAX_ROWS = 1000

#: The row limit of a trusted run that has none (a plugin's own access): large enough to mean no cap, small enough for
#: a 32-bit ``LIMIT``.
UNLIMITED_ROWS = 2_147_483_646


def row_limit_of(options: Any, trusted: bool = False) -> int:
    """The most rows a query returns on the source: its ``max_rows``, else :data:`DEFAULT_MAX_ROWS` for an untrusted
    caller (the API and MCP).  A trusted run (the ``data-explorer`` service, used by reports) with no limit of the
    source or the run is not capped.  (A source's ``max_rows`` is ``None`` unless the source or the run sets it, so a
    trusted caller that sets none gets every row, as on the Node server.)"""
    max_rows = getattr(options, "max_rows", None)
    if max_rows and max_rows > 0:
        return int(max_rows)
    return UNLIMITED_ROWS if trusted else DEFAULT_MAX_ROWS


def finish_set(
    result_set: DataExplorerResultSet | DataExplorerResult,
    options: Any,
    limit: int,
    query: str | None = None,
    listing: bool = False,
    parameter_names: Any = None,
) -> str | None:
    """Makes a result set safe to send, in place: cuts it to the row limit, withholds it when a masked or dropped column
    came back under another name, applies the column policy (masks and drops, also in ``column_types``), then turns
    every cell into a value JSON can carry (:func:`normalize_value`) and fills ``column_types`` for array rows.

    ``query`` is the query that produced the set: it lets the masked-column check see a column that came back under
    another name.  ``listing`` says the query is a listing (``show collections``) that ``allowed_objects`` filters.

    Returns:
        The reason the set is withheld, or ``None``.
    """
    if len(result_set.rows) > limit:
        result_set.rows = result_set.rows[:limit]
        result_set.row_count = len(result_set.rows)
        result_set.truncated = True
    if query is not None:
        masked = masked_result_error(options, query, result_set.columns, parameter_names)
        if masked:
            return masked
        if listing:
            filter_listing(result_set, options, query)
    drop = rule_columns(options)[1]
    drop_set = column_patterns(options).drop
    keep = [not column_hit(options, drop_set, c) for c in result_set.columns] if result_set.columns and drop else None
    apply_column_policy(result_set, options)
    if result_set.column_types is not None and keep is not None:
        result_set.column_types = [t for i, t in enumerate(result_set.column_types) if i < len(keep) and keep[i]]
    _normalize_rows(result_set)
    return None


def _normalize_rows(result_set: Any) -> None:
    """Normalises the cells of a set in place.  Array rows get ``column_types``: the type the provider gave, else the type
    of the column's first non-null value (``None`` where every value is null).  Object rows (documents) are
    normalised whole and get no ``column_types``."""
    rows = result_set.rows
    columns = result_set.columns
    if columns is None:
        result_set.rows = [normalize_value(row).value for row in rows]
        return
    given_types = result_set.column_types or []
    types: list[str | None] = [given_types[i] if i < len(given_types) else None for i in range(len(columns))]
    given = {i for i, t in enumerate(types) if t is not None}
    saw_array_row = False
    out: list[Any] = []
    for row in rows:
        if not isinstance(row, (list, tuple)):
            out.append(normalize_value(row).value)
            continue
        saw_array_row = True
        cells = []
        for i, cell in enumerate(row):
            value, type_ = normalize_value(cell)
            if i < len(types) and i not in given and types[i] is None and type_ != "null":
                types[i] = type_
            cells.append(value)
        out.append(cells)
    result_set.rows = out
    if result_set.column_types is not None or saw_array_row:
        result_set.column_types = types


def set_of_result(result: DataExplorerResult, statement: str | None = None) -> DataExplorerResultSet:
    """The result set a result holds as its top-level fields (the first set of a script)."""
    return DataExplorerResultSet(
        columns=result.columns,
        rows=result.rows,
        row_count=result.row_count,
        truncated=result.truncated,
        execution_time=result.execution_time,
        column_types=result.column_types,
        affected_rows=result.affected_rows,
        statement=statement,
    )


def messages_of(sets: Any, executed: str | None = None) -> list[str]:
    """The notices of a run, in statement order: the rows a set has, the rows a write changed, and the query that ran when
    it is not the one sent.  Short English text (clients do not translate server messages)."""
    messages: list[str] = []
    for item in sets:
        if item.row_count > 0:
            messages.append(f"{item.row_count} rows")
        if item.affected_rows is not None:
            messages.append(f"{item.affected_rows} rows affected")
    if executed is not None:
        messages.append(f"Ran as: {executed}")
    return messages


#: The binder style that reads each dialect's ``@name`` (PostgreSQL has none).
_STYLE_OF_DIALECT = {"mssql": "named", "sqlite": "named", "mysql": "question"}


def unused_parameter_messages(options: Any, query: str, parameters: Any) -> list[str]:
    """One notice per supplied parameter that names a variable the statement declares or assigns itself (``DECLARE @x``,
    ``SET @x = 1``, ``@x := 1``): its value is not used.  Empty for a source without a dialect that has such variables."""
    style = _STYLE_OF_DIALECT.get(getattr(options, "dialect", None) or "")
    if style is None or not isinstance(parameters, dict):
        return []
    return ignored_parameter_messages(query, parameters, style)  # type: ignore[arg-type]
