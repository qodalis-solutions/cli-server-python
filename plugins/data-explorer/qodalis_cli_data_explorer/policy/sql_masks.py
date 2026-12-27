"""Masked and dropped columns in SQL: what a query names, and the shapes that rename or copy them."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower

from .limits import UNICODE_IDENTIFIER_MESSAGE, language_of, masked_refusal, whole_row_message
from .patterns import column_patterns, fold_name
from .sql_lexer import UNICODE_IDENTIFIER, SqlToken, is_name_token, is_qualifier_dot, is_tsql_tokens, is_word, sql_token_sets
from .sql_lists import (
    SELECT_ITEM_BEFORE,
    SET_OPERATIONS,
    SQL_ROW_FUNCTIONS_POSTGRES,
    SQL_KEYWORDS,
    SQL_KEYWORDS_TSQL,
    SQL_SELECT_MODIFIERS,
    SQL_STAR_AFTER_WORDS,
    SQL_STATISTICS_CATALOGS,
)
from .sql_objects import walk_sql_objects
from .sql_restricted import restricted_mask_check


@dataclass
class MaskedReference:
    """A masked or dropped column a query names, and whether every mention is a plain select item."""

    name: str
    plain: bool


def masked_scan(
    options: Any,
    query: str,
    token_sets: list[list[SqlToken]] | None = None,
    known_columns: set[str] | frozenset[str] | None = None,
    parameter_names: set[str] | frozenset[str] | None = None,
) -> tuple[list[MaskedReference], str | None]:
    """The masked or dropped columns a SQL query names, each with whether every mention, under every reading, is a
    plain item of the outer select list (``SELECT email``, ``SELECT u.email,``): outside parentheses, before the first
    ``FROM``, followed by ``,``, ``FROM`` or the end, in a query without ``UNION``/``EXCEPT``/``INTERSECT``/``MINUS``.
    The second element refuses the query outright: a whole row used as a value (Postgres ``SELECT u FROM users u``,
    ``row_to_json(u)``) or a Unicode-escaped name.  ``known_columns`` (a set of ``fold_name`` column names of the visible schema)
    makes the PostgreSQL functional-notation rule the stronger one: ``u.<name>`` is refused when ``<name>`` is no known column."""
    patterns = column_patterns(options).all
    if not patterns.size or language_of(options) != "sql":
        return [], None
    if UNICODE_IDENTIFIER.search(query):
        return [], UNICODE_IDENTIFIER_MESSAGE
    # A text the grammar models is read by the grammar (sql_restricted.py); the walk below reads the statements it does not model
    modelled = restricted_mask_check(options, query, known_columns, parameter_names)
    # A text the grammar could not follow names no columns it can list: the walk below reads the names it can (the result check needs them)
    if modelled is not None and not modelled.grammar:
        return modelled.references, modelled.error
    # folded name -> as first written, every mention plain
    found: dict[str, MaskedReference] = {}
    # PostgreSQL reads `row.name` as a function call of the row: a source of that dialect, or of none known
    dialect = getattr(options, "dialect", None)
    postgres_rows = dialect is None or dialect == "postgres"
    for tokens in token_sets if token_sets is not None else sql_token_sets(query):
        walked = walk_sql_objects(tokens)
        row_names = walked.row_names
        defined = walked.defined
        # `x IN users` (SQLite) reads a whole table as a value: the rows of a masked table in a membership test
        if walked.in_tables:
            return [], whole_row_message(f"IN {tokens[walked.in_tables[0] + 1].raw}")
        keywords = SQL_KEYWORDS_TSQL if is_tsql_tokens(tokens) else SQL_KEYWORDS
        set_operation = any(t.kind == "word" and t.value in SET_OPERATIONS for t in tokens)
        depth = 0
        in_select_list = False
        count = len(tokens)
        for i in range(count):
            t = tokens[i]
            if t.kind == "punct":
                if t.value == "(":
                    depth += 1
                elif t.value == ")":
                    depth -= 1
                elif t.value == ";":
                    in_select_list = False
                continue
            if depth == 0 and t.kind == "word" and (t.value == "SELECT" or t.value == "FROM"):
                in_select_list = t.value == "SELECT"
            if i in defined or (t.kind == "word" and t.value in keywords):
                continue
            nxt = tokens[i + 1] if i + 1 < count else None
            # A qualifier (`u.`) or a function (`upper(`)
            if (nxt is not None and nxt.kind == "punct" and nxt.value == "(") or is_qualifier_dot(tokens, i + 1):
                continue
            qualified = is_qualifier_dot(tokens, i - 1)
            if not qualified and ascii_lower(t.raw) in row_names:
                return [], whole_row_message(t.raw)
            # PostgreSQL functional notation: `u.quote_literal` is `quote_literal(u)`, the whole row as text, when `quote_literal` is no column of `u`
            if (
                qualified
                and postgres_rows
                and i >= 2
                and is_name_token(tokens[i - 2])
                and ascii_lower(tokens[i - 2].raw) in row_names
                and not patterns.matches_column_name(t.raw)
            ):
                if (fold_name(t.raw) not in known_columns) if known_columns is not None else (ascii_lower(t.raw) in SQL_ROW_FUNCTIONS_POSTGRES):
                    return [], whole_row_message(f"{tokens[i - 2].raw}.{t.raw}")
            if not patterns.matches_column_name(t.raw):
                continue
            k = i - 2 if qualified and i >= 2 and tokens[i - 2].kind != "punct" else i
            before = tokens[k - 1].value if k >= 1 else None
            plain = (
                depth == 0
                and in_select_list
                and not set_operation
                and before is not None
                and before in SELECT_ITEM_BEFORE
                # Nothing between the name and what ends the item: no string or number alias (`email 'x'`: SQL Server, MySQL and SQLite read it as `email AS x`),
                # none before it (`'x' email` names a literal `email`; after `TOP 5` a number is no alias)
                and not t.literal_next
                and (not t.literal_before or before == "TOP")
                and (nxt is None or nxt.value in (",", "FROM", ";"))
            )
            key = fold_name(t.raw)
            seen = found.get(key)
            found[key] = MaskedReference(seen.name if seen else t.raw, (seen.plain if seen else True) and plain)
    return list(found.values()), None


def sql_statistics_error(token_sets: list[list[SqlToken]]) -> str | None:
    """Why a statistics catalog is refused on a source that masks or drops a column: those hold values of the columns they describe."""
    for tokens in token_sets:
        for i, t in enumerate(tokens):
            if t.kind == "punct":
                continue
            name = ascii_lower(t.raw)
            if name in SQL_STATISTICS_CATALOGS:
                return f"This source masks columns: {name} is not available"
            if t.kind == "word" and t.value == "DBCC" and is_word(tokens[i + 1] if i + 1 < len(tokens) else None, "SHOW_STATISTICS"):
                return "This source masks columns: DBCC SHOW_STATISTICS is not available"
    return None


# ── Structure that renames or copies masked columns ─────────────────


def sql_mask_structure_error(token_sets: list[list[SqlToken]]) -> str | None:
    """Why a SQL text is refused on a source with masks or drops for a shape that moves a masked column's values under
    another name or into another table without naming it (the mask works by result column name, so a text that changes
    the names defeats it):

    - a column alias list (``WITH x(a, b) AS (...)``, ``t AS x(a, b)``, ``(SELECT ...) AS x(a, b)``, ``VALUES ... AS x(a, b)``);
    - ``*`` (bare or ``t.*``) in any branch of ``UNION``/``INTERSECT``/``EXCEPT``/``MINUS``, in a subquery, a CTE body or a
      derived table, and as a whole row inside a cast, ``ROW(...)`` or a JSON or string function: ``*`` is allowed only in
      the select list of the outermost query that is no set operation (where the result mask by column name applies),
      inside ``EXISTS (...)`` and directly inside ``COUNT(...)``; a bare table or alias used as a value is refused by
      :func:`masked_scan`;
    - SQL Server ``FOR XML`` and ``FOR JSON`` (text the result mask does not read);
    - ``SELECT ... INTO`` and ``CREATE TABLE|VIEW ... AS SELECT`` (they copy the values under new names)."""
    for tokens in token_sets:
        error = _mask_structure_in(tokens)
        if error:
            return error
    return None


_STAR_ITEM_PARENTHESES = frozenset({"TOP"})


def _mask_structure_in(tokens: list[SqlToken]) -> str | None:
    if walk_sql_objects(tokens).alias_lists:
        return masked_refusal("a column alias list (`AS t(a, b)`, `WITH x(a, b) AS`; rename columns in the select list with AS instead)")
    count = len(tokens)
    # For each open parenthesis: the word before it and the word before that
    stack: list[tuple[str | None, str | None]] = []
    last_close: tuple[str | None, str | None] | None = None
    first: str | None = None
    set_operation = False
    star_at_top = False
    insert_seen = False
    definition = False

    def word_before(i: int) -> str | None:
        if i < 0 or i >= count:
            return None
        return tokens[i].value if tokens[i].kind == "word" else None

    def end_statement() -> str | None:
        nonlocal first, set_operation, star_at_top, insert_seen, definition
        error = (
            masked_refusal("`*` in a set operation (UNION, INTERSECT, EXCEPT, MINUS; name the columns in every branch instead)")
            if set_operation and star_at_top
            else None
        )
        first = None
        set_operation = False
        star_at_top = False
        insert_seen = False
        definition = False
        stack.clear()
        return error

    for i in range(count):
        t = tokens[i]
        if t.kind == "punct":
            if t.value == "(":
                stack.append((word_before(i - 1), word_before(i - 2)))
            elif t.value == ")":
                last_close = stack.pop() if stack else None
            elif t.value == ";":
                error = end_statement()
                if error:
                    return error
            elif t.value == "*" and _is_star_item(tokens, i, last_close):
                error = _star_at(stack)
                if error:
                    return error
                if not stack:
                    star_at_top = True
            continue
        if t.kind != "word":
            continue
        if first is None:
            first = t.value
        depth = len(stack)
        if depth == 0:
            if t.value in SET_OPERATIONS:
                set_operation = True
            elif t.value in ("INSERT", "MERGE", "REPLACE", "UPSERT"):
                insert_seen = True
        if t.value == "FOR" and (is_word(tokens[i + 1] if i + 1 < count else None, "XML") or is_word(tokens[i + 1] if i + 1 < count else None, "JSON")):
            return masked_refusal(f"FOR {tokens[i + 1].value} (select the columns and read the rows as they are)")
        if t.value == "INTO" and depth == 0 and not insert_seen and first in ("SELECT", "WITH", "TABLE"):
            return masked_refusal("SELECT ... INTO (it copies the values under new names; read them with a plain SELECT)")
        if (first == "CREATE" or first == "ALTER") and (t.value == "TABLE" or t.value == "VIEW"):
            definition = True
        if definition and (t.value == "SELECT" or t.value == "VALUES"):
            return masked_refusal("CREATE TABLE or VIEW ... AS SELECT (it copies the values under new names)")
        # `TABLE t` is `SELECT * FROM t`
        if (
            t.value == "TABLE"
            and _is_name_start(tokens[i + 1] if i + 1 < count else None)
            and (i == 0 or _is_punct_at(tokens[i - 1], "(") or _is_punct_at(tokens[i - 1], ";") or (word_before(i - 1) or "") in SQL_STAR_AFTER_WORDS)
        ):
            error = _star_at(stack)
            if error:
                return error
            if not stack:
                star_at_top = True
    return end_statement()


def _is_punct_at(t: SqlToken | None, value: str) -> bool:
    return t is not None and t.kind == "punct" and t.value == value


def _is_name_start(t: SqlToken | None) -> bool:
    return t is not None and (t.kind == "ident" or (t.kind == "word" and t.value not in (SQL_KEYWORDS_TSQL if t.tsql else SQL_KEYWORDS)))


def _star_at(stack: list[tuple[str | None, str | None]]) -> str | None:
    """The refusal for a ``*`` at this nesting, or ``None`` when it is allowed there (the outermost select list, ``EXISTS (...)``, ``COUNT(...)``)."""
    if not stack:
        return None
    opener = stack[-1][0]
    if opener == "EXISTS" or opener == "COUNT":
        return None
    return masked_refusal("`*` in a subquery, a derived table, a CTE or as a whole row (name the columns; `*` is only read in the select list of the outermost query)")


def _is_star_item(tokens: list[SqlToken], i: int, last_close: tuple[str | None, str | None] | None) -> bool:
    """Whether the ``*`` at ``i`` is a select list item (``SELECT *``, ``t.*``, ``a, *``, ``TOP 5 *``), not a multiplication or ``COUNT(*)``."""
    if i == 0:
        return True
    prev = tokens[i - 1]
    if prev.kind == "punct":
        if is_qualifier_dot(tokens, i - 1) or prev.value == ",":
            return True
        # `SELECT TOP (5) *`, `SELECT DISTINCT ON (a) *`
        if prev.value == ")":
            return last_close is not None and ((last_close[0] or "") in _STAR_ITEM_PARENTHESES or (last_close[0] == "ON" and last_close[1] == "DISTINCT"))
        return False
    if prev.kind != "word":
        return False
    return prev.value in SQL_SELECT_MODIFIERS or prev.value == "TOP" or prev.value == "PERCENT" or prev.value == "TIES"
