"""The checks of a restricted SQL source (``allowed_objects``, or masks and drops in ``strict`` masking) that read a text with the grammar of
``sql_grammar.py``: the text is accepted only when every reading of the source's dialect parses ALL of it; the facts the parse keeps are then
judged against the source's rules here.  A statement the grammar does not model at all (anything but a query, INSERT, UPDATE or DELETE) is
``unmodelled``: the callers fall back to the walkers of ``sql_objects.py`` and ``sql_masks.py`` for it, and refuse a query inside it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from qodalis_cli_server_abstractions import declared_names
from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower, js_number_to_string, utf16_offset

from .limits import masked_refusal, whole_row_message
from .patterns import column_patterns, fold_name, is_sql_name_allowed, strip_rule_quotes
from .sql_grammar import INTERNAL_REFUSAL, Mention, Recognition, Refusal, _js_len, _js_slice, recognise, row_key
from .sql_lexer import SqlReading, SqlToken, describe_unclassified, sql_readings_for, tokenize_sql
from .sql_lists import SQL_ROW_FUNCTIONS_POSTGRES
from .sql_statements import sql_statement_kind


@dataclass
class ReadingResult:
    dialect: str
    result: Recognition | Refusal


@dataclass
class RestrictedParse:
    """Every reading of the source's dialect, with what it made of the text.  ``error``: a refusal of the grammar (in the first reading that refuses),
    or ``None`` when every reading parsed all of the text; ``unmodelled``: the text starts with a statement the grammar does not model (every reading agrees)."""

    readings: list[ReadingResult]
    error: str | None
    unmodelled: bool
    #: The names (words and quoted names) the text writes with a character outside printable ASCII, as written, with where each starts (code points).
    non_ascii: list[tuple[str, int]] = field(default_factory=list)
    #: The names longer than the engine's limit under some reading (PostgreSQL 63 bytes, MySQL 64 characters, SQL Server 128): name, start, the limit's label.
    overlong: list[tuple[str, int, str]] = field(default_factory=list)


def _identifier_limit(dialect: str) -> tuple[Any, int, str] | None:
    """The longest identifier an engine keeps (PostgreSQL cuts at 63 bytes, MySQL and SQL Server refuse longer ones; SQLite has no limit)."""
    if dialect == "postgres":
        return (lambda n: len(n.encode("utf-8", "surrogatepass")), 63, "63 bytes (PostgreSQL)")
    if dialect == "mysql":
        return (_js_len, 64, "64 characters (MySQL)")
    if dialect == "mssql":
        return (_js_len, 128, "128 characters (SQL Server)")
    return None


_NON_PRINTABLE_ASCII = re.compile(r"[^\x20-\x7e]")


def grammar_dialect(reading: SqlReading) -> str:
    if reading.tsql_literals:
        return "mssql"
    if reading.e_strings or reading.dollar_quotes:
        return "postgres"
    if reading.mysql_comments:
        return "mysql"
    return "sqlite"


_last_parse: tuple[str, RestrictedParse] | None = None


def _empty_recognition() -> Recognition:
    return Recognition([], [], [], [], [], [], [], [], [], False, False)


def parse_restricted(query: str, dialect: str | None, parameter_names: Any = None) -> RestrictedParse:
    """Parses the text under every reading of the dialect (the last text parsed is kept: the checks of one request read the same text).
    ``parameter_names``: the names of the request's parameters; PostgreSQL's ``@name`` is a parameter only for exactly these (except a name the statement declares itself)."""
    global _last_parse
    bound: frozenset[str] | None = None
    if parameter_names:
        own = {n.lower() for n in declared_names(query, "dollar")}
        bound = frozenset(n for n in parameter_names if n.lower() not in own)
    key = f"{dialect or ''}\0{','.join(sorted(bound)) if bound else ''}\0{query}"
    cached = _last_parse
    if cached is not None and cached[0] == key:
        return cached[1]
    readings: list[ReadingResult] = []
    error: str | None = None
    unmodelled_count = 0
    non_ascii: dict[str, int] = {}
    overlong: dict[str, tuple[int, str]] = {}
    readings_list = sql_readings_for(dialect)
    for reading in readings_list:
        try:
            tokens = tokenize_sql(query, reading, True, True)
        except Exception:  # noqa: BLE001 - the tokeniser failed on this text: refused, never accepted
            readings.append(ReadingResult(grammar_dialect(reading), Refusal(INTERNAL_REFUSAL, False, True)))
            if error is None:
                error = INTERNAL_REFUSAL
            continue
        gd = grammar_dialect(reading)
        limit = _identifier_limit(gd)
        for tk in tokens:
            if tk.kind != "word" and tk.kind != "ident":
                continue
            if _NON_PRINTABLE_ASCII.search(tk.raw) and tk.raw not in non_ascii:
                non_ascii[tk.raw] = tk.start or 0
            if limit is not None and not tk.dq and limit[0](tk.raw) > limit[1] and tk.raw not in overlong:
                overlong[tk.raw] = (tk.start or 0, limit[2])
        result: Recognition | Refusal
        if tokens.unclassified is not None:
            result = Refusal(f"This source only accepts queries its checks fully understand: the text holds the character {describe_unclassified(tokens.unclassified)}, which databases read differently (remove it, or put it inside a string)")
        elif not len(tokens):
            # Nothing to run
            result = _empty_recognition()
        else:
            result = recognise(tokens, gd, None, query, bound)
        if not result.ok and result.unmodelled:
            unmodelled_count += 1
        elif not result.ok and error is None:
            error = result.error  # type: ignore[union-attr]
        readings.append(ReadingResult(gd, result))
    unmodelled = False
    if unmodelled_count == len(readings_list):
        unmodelled = True
    elif unmodelled_count > 0 and error is None:
        error = "This source only accepts queries its checks fully understand: the text starts with a different statement under another reading of the SQL dialect (write the statement plainly)"
    parse = RestrictedParse(readings, error, unmodelled, list(non_ascii.items()), [(n, at, label) for n, (at, label) in overlong.items()])
    _last_parse = (key, parse)
    return parse


def _display_name(parts: list[Any]) -> str:
    return ".".join(p.text for p in parts)


def restricted_objects_check(options: Any, query: str, parameter_names: Any = None) -> dict[str, Any]:
    """The allowed-objects check of a text the grammar models: ``{"error": ...}`` (or no ``error``) when every object is allowed, else the refusal;
    ``{"unmodelled": True}`` when the grammar does not model the statement (the caller falls back)."""
    parse = parse_restricted(query, getattr(options, "dialect", None), parameter_names)
    if parse.unmodelled:
        return {"unmodelled": True}
    patterns = getattr(options, "allowed_objects", None) or []
    names: dict[str, None] = {}
    for rr in parse.readings:
        if not rr.result.ok:
            continue
        for o in rr.result.objects:  # type: ignore[union-attr]
            names[_display_name(o.parts)] = None
            if not is_sql_name_allowed(o.parts, patterns, rr.dialect):
                shown = _display_name(o.parts)
                hint = ""
                if rr.dialect == "postgres" or rr.dialect == "mysql":
                    how = "an unquoted name is folded to lower case, a quoted one is exact" if rr.dialect == "postgres" else "case matters"
                    hint = f" (names match as the database reads them: {how})"
                return {"error": f"'{shown}' is not available on this source{hint}", "objects": list(names)}
    # Every reading that parsed the text names only allowed objects; one that did not is the refusal (a hidden object found by another reading has priority: it is the more useful message)
    if parse.error:
        return {"error": parse.error, "objects": list(names)}
    return {"objects": list(names)}


@dataclass
class MaskCheck:
    #: The refusal, or ``None``.
    error: str | None
    #: The refusal is the grammar's (a construct it could not follow in some reading), not a rule on a column.
    grammar: bool = False
    #: Every masked or dropped column the text names, with whether every mention (under every reading) is a plain select item.
    references: list[Any] = field(default_factory=list)


def _non_plain_message(m: Mention) -> str:
    if m.use == "alias":
        return f"Masked column '{m.name}' can only be selected by its own name: it is used as the name of an alias, table alias or CTE (the mask follows the name; pick another alias)"
    if m.use == "qualifier":
        where = "used as a name before a dot (a method or a field of it)"
    elif m.use == "field":
        where = "read as a field of an expression"
    elif m.clause == "the select list":
        where = "inside an expression or with an alias"
    else:
        where = f"in {m.clause}"
    return f"Masked column '{m.name}' can only be selected by its own name: it is {where}. Select it as a plain item of the outermost SELECT list, without an alias, and filter, sort or join on other columns"


class _Ref:
    __slots__ = ("name", "plain")

    def __init__(self, name: str, plain: bool) -> None:
        self.name = name
        self.plain = plain


def restricted_mask_check(options: Any, query: str, known_columns: Any = None, parameter_names: Any = None) -> MaskCheck | None:
    """The mask and drop check of a text the grammar models: a masked or dropped column may appear only as a plain select item of the outermost select; ``*``
    and ``alias.*`` only as a complete plain item of it; a bare table or alias name is no value; NATURAL joins, JSON operators and functions, and a positional
    ORDER BY / GROUP BY that points at a masked item, or follows a ``*``, are refused.  ``None`` when the grammar does not model the statement."""
    parse = parse_restricted(query, getattr(options, "dialect", None), parameter_names)
    if parse.unmodelled:
        return None
    patterns = column_patterns(options).all
    found: dict[str, _Ref] = {}
    state: dict[str, Any] = {"error": None, "rank": math.inf, "first": math.inf}

    # The refusal that is told: the most telling kind (a whole row, a masked column, `*`, ...), then the first in the text
    def refuse(message: str, at: int, rank: int = 1) -> None:
        if rank < state["rank"] or (rank == state["rank"] and at < state["first"]):
            state["error"] = message
            state["rank"] = rank
            state["first"] = at

    for rr in parse.readings:
        result = rr.result
        if not result.ok:
            continue
        dialect = rr.dialect
        for m in result.mentions:  # type: ignore[union-attr]
            if not patterns.matches_column_name(m.name):
                continue
            key = fold_name(m.name)
            seen = found.get(key)
            found[key] = _Ref(seen.name if seen else m.name, (seen.plain if seen else True) and m.plain)
            if not m.plain:
                refuse(_non_plain_message(m), m.at, 2)
        for m in result.mentions:  # type: ignore[union-attr]
            if dialect == "postgres" and m.qual is not None and m.scope is not None and m.scope.has(row_key(m.qual)) and not patterns.matches_column_name(m.name):
                if (fold_name(m.name) not in known_columns) if known_columns is not None else (ascii_lower(m.name) in SQL_ROW_FUNCTIONS_POSTGRES):
                    refuse(whole_row_message(f"{m.qual}.{m.name}"), m.at, 0)
        for q in result.qualifiers:  # type: ignore[union-attr]
            if patterns.matches_column_name(q.name) and not q.scope.has(row_key(q.name)):
                key = fold_name(q.name)
                seen = found.get(key)
                found[key] = _Ref(seen.name if seen else q.name, False)
                refuse(_non_plain_message(Mention(q.name, False, q.at, "a qualifier", "qualifier")), q.at, 2)
        for b in result.bare_refs:  # type: ignore[union-attr]
            if b.scope.has(row_key(b.name)):
                refuse(whole_row_message(b.name), b.at, 0)
        for s in result.stars:  # type: ignore[union-attr]
            if not s.plain and not s.exempt:
                refuse(masked_refusal(f"`{s.text}` anywhere but as a complete plain item of the outermost select list (name the columns; `*` is read only there, inside COUNT(...) and directly in EXISTS (...))"), s.at, 0)
        for at in result.naturals:  # type: ignore[union-attr]
            refuse(masked_refusal("NATURAL JOIN (it joins on every column of the same name, masked ones too; join with ON and name the columns)"), at, 3)
        for at in result.alias_lists:  # type: ignore[union-attr]
            refuse(masked_refusal("a column alias list (`WITH x(a, b) AS`; it renames columns, so the mask by name cannot follow them; alias the columns in the query instead)"), at, 3)
        for j in result.json:  # type: ignore[union-attr]
            refuse(masked_refusal(f"the JSON operator or function {j.what} (a JSON value may hold masked keys, hidden only when the whole value is selected; select the column itself)"), j.at, 4)
        for p in result.positionals:  # type: ignore[union-attr]
            if p.select is None:
                continue
            items = p.select.items
            if p.n is None:
                # A numeric expression (`+2`, `1 + 1`): the engine may read it as a position; it can point at any item
                star = any(i.kind == "star" for i in items)
                masked = next((i for i in items if i.kind == "column" and i.mention is not None and patterns.matches_column_name(i.mention.name)), None)
                if star:
                    refuse(masked_refusal(f"{p.kind} with a number expression (an engine may read it as a position) when the select list has a `*` (name the columns, or sort by a column)"), p.at, 3)
                elif masked is not None:
                    refuse(masked_refusal(f"{p.kind} with a number expression (an engine may read it as a position, here the masked column '{masked.mention.name}'; write a column name)"), p.at, 3)  # type: ignore[union-attr]
                continue
            up_to = int(min(p.n, len(items)))
            star_at = next((i for i in range(up_to) if items[i].kind == "star"), -1)
            if star_at >= 0:
                refuse(masked_refusal(f"{p.kind} {js_number_to_string(p.n)} after a `*` in the select list (the position is not known; name the column)"), p.at, 3)
            else:
                item = items[int(p.n) - 1] if 1 <= p.n <= len(items) else None
                if item is not None and item.kind == "column" and item.mention is not None and patterns.matches_column_name(item.mention.name):
                    refuse(masked_refusal(f"{p.kind} {js_number_to_string(p.n)}, which is the masked column '{item.mention.name}' (sort or group by another column)"), p.at, 3)
    # A text that some reading could not follow is refused too, after the rules of the readings that could
    if parse.error and state["error"] is None:
        return MaskCheck(parse.error, True, list(found.values()))
    return MaskCheck(state["error"], False, list(found.values()))


def unmodelled_statement_error(query: str, dialect: str | None, token_sets: Any) -> str | None:
    """Why a statement the grammar does not model is refused on a restricted source, or ``None`` when the old walkers may judge it: a read that is no
    SELECT (``EXPLAIN``, ``SHOW``, ``DESCRIBE``, ``TABLE``) is refused (only queries the checks fully understand are accepted), and a statement that is no
    INSERT, UPDATE or DELETE (DDL, ``GRANT``, ``TRUNCATE``, ``MERGE``, ...) keeps its separate checks but may not hold a query (``CREATE VIEW ... AS SELECT``,
    ``CREATE TABLE ... AS``, ``CREATE TABLE ... AS TABLE``, ``MERGE ... USING (SELECT ...)``)."""
    tokens = token_sets[0] if token_sets else None
    first = tokens[0] if tokens else None
    if first is None:
        return None
    head = first.value if first.kind == "word" else first.raw
    if sql_statement_kind(query, dialect) == "read":
        return f"This source only accepts queries its checks fully understand: they cannot follow a {head} statement at position {utf16_offset(query, first.start or 0) + 1} (expected SELECT, WITH, VALUES, INSERT, UPDATE or DELETE; use the explain operation for a plan and the object browser for schemas)"
    # `GRANT SELECT ON t TO x`: the privilege is no query
    if head in ("GRANT", "REVOKE", "DENY"):
        return None
    for s in token_sets:
        for i, t in enumerate(s):
            if t.kind != "word":
                continue
            if t.value == "SELECT" or t.value == "VALUES" or (t.value == "TABLE" and i > 0 and s[i - 1].kind == "word" and s[i - 1].value == "AS"):
                return f"This source only accepts queries its checks fully understand: they cannot follow a query ({t.raw}) inside a {head} statement at position {utf16_offset(query, t.start or 0) + 1} (a query is accepted as a statement of its own, or inside INSERT, UPDATE and DELETE)"
    return None


def identifier_name_error(options: Any, query: str, parameter_names: Any = None) -> str | None:
    """The names (of a column, table, alias, function: any position) the checks of a restricted source cannot compare, or ``None``.  A name with a character
    outside printable ASCII is refused, quoted or not, in every dialect: SQL Server's collations read small capitals, ``ß``, ``æ``, ``œ``, ``þ`` and thousands of
    ignorable code points as plain letters, and other engines fold in their own ways, so a rule by spelling cannot tell what the engine will resolve.  The
    exception is a name a rule itself spells with such characters (``mask_columns``, ``drop_columns``, ``allowed_objects``): exactly that name, code point for
    code point (no folding), is accepted.  A name longer than the engine's limit (PostgreSQL cuts it at 63 bytes) is refused too."""
    parse = parse_restricted(query, getattr(options, "dialect", None), parameter_names)
    if parse.non_ascii:
        rules = _rule_names_with_non_ascii(options)
        refused = next(((n, at) for n, at in parse.non_ascii if n not in rules), None)
        if refused is not None:
            name, at = refused
            shown = f"{_js_slice(name, 0, 40)}..." if _js_len(name) > 40 else name
            return f"Names with non-ASCII characters cannot be checked on a restricted source; this source restricts what may be read: '{shown}' at position {utf16_offset(query, at) + 1} is refused (write the name with ASCII characters, or ask the administrator to list this exact name in the source's rules)"
    if parse.overlong:
        name, at, label = parse.overlong[0]
        shown = f"{_js_slice(name, 0, 40)}..." if _js_len(name) > 40 else name
        return f"The name '{shown}' at position {utf16_offset(query, at) + 1} is longer than the database keeps ({label}): it is cut or refused there, so a rule on a column cannot be compared with it; names that long are not accepted on a restricted source"
    return None


def _rule_names_with_non_ascii(options: Any) -> set[str]:
    """The names the rules spell with characters outside printable ASCII, exactly as written (quotes removed, wildcard parts left out)."""
    out: set[str] = set()
    for attr in ("mask_columns", "drop_columns", "allowed_objects"):
        for raw in getattr(options, attr, None) or []:
            if not isinstance(raw, str) or not _NON_PRINTABLE_ASCII.search(raw):
                continue
            for part in strip_rule_quotes(raw).split("."):
                if _NON_PRINTABLE_ASCII.search(part) and "*" not in part:
                    out.add(part)
    return out
