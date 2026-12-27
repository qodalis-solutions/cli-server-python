"""The read-only check of SQL, the outside-access check and the query-text check, over the tokens of every reading."""

from __future__ import annotations

import unicodedata

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower, ascii_upper

from .sql_lexer import (
    LONE_CARRIAGE_RETURN,
    UNICODE_IDENTIFIER,
    SqlToken,
    begin_opens_block,
    describe_unclassified,
    is_punct_token,
    is_qualifier_dot,
    is_tsql_tokens,
    is_word,
    sql_token_sets,
    starts_routine,
    unclassified_character,
)
from .sql_lists import (
    NO_WORDS,
    ROUTINE_HEAD_TOKENS,
    SQL_AFTER_ALIAS_WORDS_TSQL,
    SQL_BARE_PROCEDURE_SET,
    SQL_COMPLETE_ALONE_WORDS,
    SQL_FUNCTION_WORDS,
    SQL_KIND_BY_WORD,
    SQL_NAME_AFTER_PUNCTUATION,
    SQL_NAME_AFTER_WORDS,
    SQL_NAME_AFTER_WORDS_TSQL,
    SQL_NAME_BEFORE_PUNCTUATION,
    SQL_NAME_BEFORE_PUNCTUATION_TSQL,
    SQL_NAME_BEFORE_WORDS,
    SQL_NAME_BEFORE_WORDS_TSQL,
    SQL_NOT_A_CALL_NEXT,
    SQL_NOT_A_CALL_PUNCTUATION,
    SQL_OUTSIDE_FUNCTION_PREFIXES,
    SQL_OUTSIDE_FUNCTION_SET,
    SQL_QUERY_TEXT_FUNCTION_PREFIXES,
    SQL_QUERY_TEXT_FUNCTION_SET,
    SQL_READ_STARTS,
    SQL_READ_STARTS_MSSQL,
    SQL_ROUTINE_WORDS,
    SQL_SERVER_WORDS_MYSQL,
    SQL_TEXT_STATEMENT_WORDS,
    SQL_TSQL_CONTEXTUAL_WORDS,
    SQL_TSQL_FLOW_RESERVED,
    SQL_TSQL_FLOW_WORDS,
    SQL_TSQL_SERVER_STARTS,
    SQL_TSQL_STATEMENT_STARTS,
    SQL_TSQL_WRITE_WORDS,
    SQL_WRITE_WORDS,
)


def starts_with_any(name: str, prefixes: tuple[str, ...] | list[str]) -> bool:
    """Whether ``name`` starts with one of the prefixes."""
    return any(name.startswith(p) for p in prefixes)


def is_query_text_function(name: str) -> bool:
    """Whether a lower-cased name is a function that runs query text."""
    return name in SQL_QUERY_TEXT_FUNCTION_SET or starts_with_any(name, SQL_QUERY_TEXT_FUNCTION_PREFIXES)


def is_outside_function(name: str) -> bool:
    """Whether a lower-cased name is a function that reaches outside the database or the transaction."""
    return name in SQL_OUTSIDE_FUNCTION_SET or starts_with_any(name, SQL_OUTSIDE_FUNCTION_PREFIXES)


def is_bare_procedure(name: str) -> bool:
    """Whether a lower-cased name is a SQL Server procedure that runs text or reaches the host."""
    return name in SQL_BARE_PROCEDURE_SET or name.startswith("xp_") or name.startswith("sp_oa")


def is_transact_sql(dialect: str | None) -> bool:
    """Whether a source of this dialect is read as T-SQL: SQL Server, and a source whose dialect is not known (it may be SQL Server)."""
    return not dialect or dialect == "mssql"


def server_words_for(dialect: str | None) -> frozenset[str]:
    """The server words refused for a dialect by the name heuristic (:func:`is_name_use`): ``USE`` and ``KILL`` for MySQL, none else.
    SQL Server and an unknown dialect are not here: their reserved words are refused by :func:`tsql_reserved_hit`, with no name heuristic."""
    return SQL_SERVER_WORDS_MYSQL if dialect == "mysql" else NO_WORDS


def read_starts_for(dialect: str | None) -> frozenset[str]:
    """The words a read starts with for a dialect: ``SELECT`` and ``WITH`` for SQL Server, the wider set otherwise (also when the dialect is not known)."""
    return SQL_READ_STARTS_MSSQL if dialect == "mssql" else SQL_READ_STARTS


def leading_word_index(tokens: list[SqlToken]) -> int:
    """The index of the first token that is no opening parenthesis: ``(SELECT 1) UNION (SELECT 2)`` starts with its first word."""
    i = 0
    while i < len(tokens) and tokens[i].kind == "punct" and tokens[i].value == "(":
        i += 1
    return i


def split_at_semicolons(tokens: list[SqlToken]) -> list[list[SqlToken]]:
    """The tokens split at ``;``, the empty parts left out."""
    parts: list[list[SqlToken]] = [[]]
    for t in tokens:
        if t.kind == "punct" and t.value == ";":
            parts.append([])
        else:
            parts[-1].append(t)
    return [part for part in parts if part]


def _at(tokens: list[SqlToken], i: int) -> SqlToken | None:
    return tokens[i] if 0 <= i < len(tokens) else None


def is_name_use(tokens: list[SqlToken], i: int, dialect: str | None = None) -> bool:
    """Whether the word at ``i`` is used as a name (a column, an alias, a qualifier) and so is no statement or
    clause, whatever its spelling: after ``.`` or ``AS`` (``o.lock``, ``AS set``), after ``[`` (a bracketed name read
    without brackets), as an operand (after ``SELECT``, ``,``, ``BY``, ``WHERE``, ``AND``, ``=``, ... and no number or
    string before it), followed by ``,``, ``)``, ``=``, an operator, ``.``, ``AS``, ``AND``, ... or by ``FROM``
    (``SELECT id, backup FROM t``; not after ``DELETE``: ``DELETE FROM t`` is a statement), a MySQL index hint
    (``FROM t USE INDEX (i)``), or ``SHOW CREATE`` (``SHOW CREATE TABLE t`` reads).  The first word of a statement
    never is one.  The operator words are the ones of the dialect (``ILIKE`` is one for PostgreSQL only: for SQL Server and
    an unknown dialect it is a name).  It judges words that are NOT reserved on SQL Server; the reserved ones have no name use there
    (:func:`tsql_reserved_hit`)."""
    return name_by_previous(tokens, i, dialect) or name_by_next(tokens, i, dialect)


def name_by_previous(tokens: list[SqlToken], i: int, dialect: str | None = None) -> bool:
    """The part of :func:`is_name_use` that reads what comes before the word."""
    t = tokens[i]
    if i == 0:
        return False
    prev = tokens[i - 1]
    if is_punct_token(prev, ";"):
        return False
    if is_qualifier_dot(tokens, i - 1) or is_word(prev, "AS") or is_punct_token(prev, "["):
        return True
    if t.value == "CREATE" and is_word(prev, "SHOW"):
        return True
    if not t.literal_before:
        if prev.kind == "punct" and prev.value in SQL_NAME_AFTER_PUNCTUATION:
            return True
        if prev.kind == "word" and prev.value in (SQL_NAME_AFTER_WORDS_TSQL if is_transact_sql(dialect) else SQL_NAME_AFTER_WORDS):
            return True
    return False


def name_by_next(tokens: list[SqlToken], i: int, dialect: str | None = None) -> bool:
    """The part of :func:`is_name_use` that reads what comes after the word."""
    t = tokens[i]
    if i == 0 or is_punct_token(tokens[i - 1], ";"):
        return False
    nxt = _at(tokens, i + 1)
    tsql = is_transact_sql(dialect)
    # A number or a string between the word and the next token (`THROW 50000, 'x', 1`, `ATTACH 'x' AS y`) is an argument: no operand
    if nxt is not None and not nxt.literal_before:
        if nxt.kind == "punct" and nxt.value in (SQL_NAME_BEFORE_PUNCTUATION_TSQL if tsql else SQL_NAME_BEFORE_PUNCTUATION):
            return True
        if nxt.kind == "word":
            if nxt.value in (SQL_NAME_BEFORE_WORDS_TSQL if tsql else SQL_NAME_BEFORE_WORDS):
                return True
            if nxt.value == "FROM" and t.value != "DELETE":
                return True
            # USE INDEX (i), USE KEY FOR JOIN (i)
            if t.value == "USE" and nxt.value in ("INDEX", "KEY"):
                after = _at(tokens, i + 2)
                if is_punct_token(after, "(") or is_word(after, "FOR"):
                    return True
    return False


def is_execute_as(tokens: list[SqlToken], i: int) -> bool:
    """Whether the ``EXEC``/``EXECUTE`` word at ``i`` is ``EXECUTE AS LOGIN = '...'``, ``EXECUTE AS USER = '...'``,
    ``EXECUTE AS 'name'``, ``EXECUTE AS CALLER|SELF|OWNER`` (SQL Server: the later statements run as another login or
    user).  ``SELECT execute AS user FROM t`` is a column with an alias and is not one."""
    as_token = _at(tokens, i + 1)
    if not is_word(as_token, "AS"):
        return False
    if as_token.string_next:  # type: ignore[union-attr]
        return True
    kind = _at(tokens, i + 2)
    if kind is None or kind.kind != "word":
        return False
    if kind.value == "LOGIN" or kind.value == "USER":
        return is_punct_token(_at(tokens, i + 3), "=")
    if kind.value in ("CALLER", "SELF", "OWNER"):
        after = _at(tokens, i + 3)
        return not (is_punct_token(after, ",") or is_punct_token(after, ")") or is_word(after, "FROM"))
    return False


def is_exec_call(tokens: list[SqlToken], i: int, first: SqlToken | None, depth: int) -> bool:
    """Whether the ``EXEC``/``EXECUTE`` word at ``i`` runs something rather than names a column or alias, for the dialects where it can be a name
    (PostgreSQL, MySQL, SQLite; on SQL Server and for an unknown dialect ``EXEC`` is reserved and every one is a call): it starts a statement,
    stands in an ``INSERT ... EXEC`` (depth 0 of a statement that starts with ``INSERT``), or is followed by what a call is
    followed by: ``(``, ``@``, a string, a quoted name, or a name that is no clause word.  ``first`` is the first token of the statement."""
    prev = _at(tokens, i - 1)
    if i == 0 or is_punct_token(prev, ";"):
        return True
    if depth == 0 and is_word(first, "INSERT"):
        return True
    if is_qualifier_dot(tokens, i - 1) or is_word(prev, "AS"):
        return False
    if tokens[i].string_next:
        return True
    nxt = _at(tokens, i + 1)
    if nxt is None:
        return False
    # A call is followed by `(`, `@`, `#` (a temporary procedure), a string or a name; an operator, a comma or a closing parenthesis shows a column
    if nxt.kind == "punct":
        return nxt.value not in SQL_NOT_A_CALL_PUNCTUATION or (nxt.value == "." and is_punct_token(_at(tokens, i + 2), "."))
    if nxt.kind == "ident":
        return True
    if nxt.value == "N" and nxt.string_next:
        return True
    return nxt.value not in SQL_NOT_A_CALL_NEXT


def unclassified_error(token_sets: list, prefix: str, dialect: str | None = None) -> str | None:
    """The refusal for a text that holds a character no database reads the same way outside strings, quoted names and comments (a
    Unicode space, a zero-width character, a control character, a fullwidth form: SQL Server skips many as white space, MySQL and
    PostgreSQL read them as part of a name, and which one holds depends on the connection's character set), naming it and where it is; ``None`` when none."""
    found = unclassified_character(token_sets, dialect)
    if found is None:
        return None
    return f"{prefix}: the text holds {describe_unclassified(found)}, which databases read differently; use plain spaces and ASCII punctuation outside strings and quoted names"


def _utf16_prefix(text: str, units: int) -> str:
    """``text.slice(0, units)`` of JavaScript: ``units`` UTF-16 code units (a character outside the BMP counts two and may be cut in half)."""
    out: list[str] = []
    used = 0
    for ch in text:
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > units:
            if width == 2 and used < units:
                out.append(chr(0xD800 + ((ord(ch) - 0x10000) >> 10)))
            break
        out.append(ch)
        used += width
    return "".join(out)


def look_alike_name_error(token_sets: list, prefix: str) -> str | None:
    """The refusal, on a source that restricts what it shows, for a name written with characters that normalise (Unicode NFKC) to another
    string: a fullwidth ``ｅｍａｉｌ``, a ligature, the long s ``ſ``, the Kelvin sign.  SQL Server (width-insensitive collations) and MySQL
    (some collations) resolve such a name to the plain one, so a name check by spelling would not see it.  ``None`` when none."""
    for tokens in token_sets:
        for t in tokens:
            if t.kind == "punct" or t.raw.isascii():
                continue
            normalized = unicodedata.normalize("NFKC", t.raw)
            if normalized != t.raw:
                return f"{prefix}: the name {_utf16_prefix(t.raw, 40)} is written with characters that look like others ({_utf16_prefix(normalized, 40)}); write it the plain way"
    return None


def _fetch_pages_read(tokens: list[SqlToken], i: int) -> bool:
    """Whether the ``FETCH`` at ``i`` pages a read, by the grammar ``[OFFSET n ROW[S]] FETCH {NEXT|FIRST} n ROW[S] ONLY|WITH TIES``: ``NEXT`` or ``FIRST``
    follows (and not ``FROM``: ``FETCH NEXT FROM cursor`` is a cursor statement), and a ``ROW``/``ROWS`` followed by ``ONLY`` or ``WITH`` ends the count at
    the same parenthesis depth, within a few tokens.  The ``OFFSET`` is required by SQL Server (the text is a syntax error there without it, so
    nothing runs) and optional in standard SQL, PostgreSQL, Oracle and DB2: ``FETCH FIRST 10 ROWS ONLY`` stays a read for a source of unknown dialect."""
    if not (is_word(_at(tokens, i + 1), "NEXT") or is_word(_at(tokens, i + 1), "FIRST")) or is_word(_at(tokens, i + 2), "FROM"):
        return False
    depth = 0
    k = i + 2
    count = len(tokens)
    while k < count and k <= i + 64:
        t = tokens[k]
        if is_punct_token(t, "("):
            depth += 1
        elif is_punct_token(t, ")"):
            depth -= 1
        elif depth == 0 and (is_word(t, "FROM") or is_word(t, "INTO")):
            return False
        elif depth == 0 and (is_word(t, "ROW") or is_word(t, "ROWS")):
            return is_word(_at(tokens, k + 1), "ONLY") or is_word(_at(tokens, k + 1), "WITH")
        k += 1
    return False


def _merge_is_hint(tokens: list[SqlToken], i: int, depth: int, openers: list[str | None]) -> bool:
    """Whether the ``MERGE`` at ``i`` is a join hint, the one place a reserved write word stands in a read: ``INNER|LEFT|RIGHT|FULL [OUTER] MERGE JOIN``, or
    ``MERGE JOIN`` and ``MERGE UNION`` right inside the parentheses of an ``OPTION (...)`` list."""
    prev = _at(tokens, i - 1)
    nxt = _at(tokens, i + 1)
    if is_word(nxt, "JOIN"):
        if prev is not None and prev.kind == "word" and prev.value in ("INNER", "LEFT", "RIGHT", "FULL"):
            return True
        before = _at(tokens, i - 2)
        if is_word(prev, "OUTER") and before is not None and before.kind == "word" and before.value in ("LEFT", "RIGHT", "FULL"):
            return True
    return (
        depth > 0
        and len(openers) > 0
        and openers[-1] == "OPTION"
        and (is_word(nxt, "JOIN") or is_word(nxt, "UNION"))
        and (is_punct_token(prev, "(") or is_punct_token(prev, ","))
    )


def tsql_reserved_hit(
    part: list[SqlToken],
    any_depth: frozenset[str] | set[str],
    top_level: frozenset[str] | set[str],
    from_: int,
    flow: bool,
) -> SqlToken | None:
    """The first token of one statement (the tokens between ``;``) that is a T-SQL RESERVED word of ``any_depth`` (at any parenthesis depth) or of
    ``top_level`` (at the top level), counted from the token at ``from_``.  SQL Server never takes a reserved word as an unquoted name, and one
    starts the next statement right after a complete select item or table reference with no ``;`` (``SELECT 1 ilike DROP TABLE t``,
    ``SELECT 1 x COMMIT``, ``SELECT 1 KILL 53``, ``SELECT 1 DELETE ..t``, ``SELECT 1 eSELECT 2``; all verified on SQL Server), so there is NO name
    rule here: no operand, alias, ``AS`` or ``.`` exception.  The grammar exceptions are exactly: ``OFFSET ... ROWS FETCH {NEXT|FIRST} ... ROWS ONLY``,
    ``CASE ... END`` (and its ``ELSE``), and ``MERGE`` as a join hint (:func:`_merge_is_hint`).  A word in brackets or quotes is a quoted name,
    never a word token.  ``flow``: the statement is led by control flow (``IF``, ``WHILE``, ``BEGIN``, ``DECLARE``, ...), where ``BEGIN`` that opens a block,
    ``END`` and the other flow words are structure; a ``BEGIN`` that opens no block (``BEGIN TRAN``, ``BEGIN DIALOG``), ``END CONVERSATION`` and a
    ``FETCH`` that pages no read are statements even there.  One pass, no scan behind a token (the ``FETCH`` look-ahead is bounded)."""
    depth = 0
    openers: list[str | None] = []
    cases: list[int] = []
    count = len(part)
    for i in range(count):
        t = part[i]
        if t.kind == "punct":
            if t.value == "(":
                before = part[i - 1] if i > 0 else None
                openers.append(before.value if before is not None and before.kind == "word" else None)
                depth += 1
            elif t.value == ")":
                if openers:
                    openers.pop()
                depth -= 1
            continue
        if t.kind != "word":
            continue
        v = t.value
        if v == "CASE":
            cases.append(depth)
            continue
        if i < from_:
            continue
        top = depth <= 0
        if v == "END":
            if cases and cases[-1] == depth:
                cases.pop()
                continue
            if top and is_word(_at(part, i + 1), "CONVERSATION"):
                return t
            if top and not flow and "END" in top_level:
                return t
            continue
        if v == "ELSE":
            if cases and cases[-1] == depth:
                continue
            if top and not flow and "ELSE" in top_level:
                return t
            continue
        if v == "BEGIN" and flow:
            if top and not begin_opens_block(part, i):
                return t
            continue
        if v == "FETCH":
            if top and "FETCH" in top_level and not _fetch_pages_read(part, i):
                return t
            continue
        if v == "MERGE" and _merge_is_hint(part, i, depth, openers):
            continue
        # `SHOW CREATE TABLE t` (MySQL; for SQL Server a procedure call with a syntax error: nothing runs): only right behind a leading SHOW
        if v == "CREATE" and i == from_ and is_word(_at(part, i - 1), "SHOW"):
            continue
        if v in any_depth or (top and v in top_level):
            return t
    return None


#: The reserved words a read may not hold at the top level after its first token (statement starts and control flow).
_TSQL_READ_TOP_LEVEL = frozenset([*SQL_TSQL_STATEMENT_STARTS, *SQL_TSQL_FLOW_RESERVED])
#: The ones inside a statement led by control flow: ``DECLARE`` is structure there, ``BEGIN``/``FETCH`` have their own reading.
_TSQL_FLOW_TOP_LEVEL = frozenset([*[w for w in SQL_TSQL_STATEMENT_STARTS if w != "DECLARE"], "BEGIN", "FETCH"])
_NO_WORDS_SET: frozenset[str] = frozenset()
#: Read starts of other databases that SQL Server runs as a procedure call (``SHOW @p = 1``).
_SQL_NOT_READS_TSQL = frozenset(["SHOW", "DESCRIBE", "DESC", "EXPLAIN"])


def sql_outside_access_in(token_sets: list[list[SqlToken]], query: str, dialect: str | None) -> str | None:
    """Why a read-only SQL text is refused for reaching outside the database or the transaction, over the token sets
    of every reading: the functions of ``SQL_OUTSIDE_FUNCTIONS_POSTGRES`` and its sibling lists, ``INTO OUTFILE``, the
    SQL Server procedures ``xp_*`` and ``sp_OA*``, and the statements that are not transactional (``SHUTDOWN``, ``KILL``,
    ``DBCC``, ``RECONFIGURE``, ``BACKUP``, ``RESTORE``, ``USE``, ``WAITFOR``, ``CHECKPOINT``, ``EXEC``).  A name counts
    as a function only when a ``(`` follows it, a statement word only as a word (never a quoted name).  A text with a character no
    database reads the same way (:func:`unclassified_error`) is refused first."""
    prefix = "Read-only source"
    if LONE_CARRIAGE_RETURN.search(query):
        return f"{prefix}: end lines with \\n or \\r\\n"
    # A name written with Unicode escapes would hide a refused function from the check by name
    if UNICODE_IDENTIFIER.search(query):
        return f'{prefix}: write names without Unicode escapes (U&"...")'
    unclassified = unclassified_error(token_sets, prefix, dialect)
    if unclassified:
        return unclassified
    server_words = server_words_for(dialect)
    transact = is_transact_sql(dialect)
    for tokens in token_sets:
        # SQL Server: the statements that are not transactional, and EXEC, anywhere at the top level (reserved words, no name use), in the tokens of its own reading
        tsql = transact and is_tsql_tokens(tokens)
        if tsql:
            for part in split_at_semicolons(tokens):
                hit = tsql_reserved_hit(part, _NO_WORDS_SET, SQL_TSQL_SERVER_STARTS, 0, True)
                if hit is not None:
                    return f"{prefix}: {hit.value} is not allowed"
        first: SqlToken | None = None
        depth = 0
        count = len(tokens)
        for i in range(count):
            t = tokens[i]
            if t.kind == "punct":
                if t.value == ";":
                    first = None
                    depth = 0
                elif t.value == "(":
                    depth += 1
                elif t.value == ")":
                    depth -= 1
                continue
            if first is None:
                first = t
            name = ascii_lower(t.raw)
            if is_bare_procedure(name):
                return f"{prefix}: {name} is not allowed"
            nxt = tokens[i + 1] if i + 1 < count else None
            if nxt is not None and nxt.kind == "punct" and nxt.value == "(" and is_outside_function(name):
                return f"{prefix}: function {name} is not allowed"
            if t.kind != "word":
                continue
            if t.value in server_words and not is_name_use(tokens, i, dialect):
                return f"{prefix}: {t.value} is not allowed"
            # The sequence advance of SQL Server is not undone by a rollback
            if t.value == "NEXT" and is_word(nxt, "VALUE") and is_word(_at(tokens, i + 2), "FOR"):
                return f"{prefix}: NEXT VALUE FOR is not allowed"
            if (t.value == "EXEC" or t.value == "EXECUTE") and not tsql and is_exec_call(tokens, i, first, depth):
                return f"{prefix}: {t.value} is not allowed"
            if t.value == "INTO" and (is_word(nxt, "OUTFILE") or is_word(nxt, "DUMPFILE")):
                return f"{prefix}: INTO {nxt.value} is not allowed"  # type: ignore[union-attr]
    return None


def sql_query_text_in(token_sets: list[list[SqlToken]], query: str, dialect: str | None = None) -> str | None:
    """Why a SQL text is refused on a source with ``allowed_objects``, ``mask_columns`` or ``drop_columns``: it runs query text,
    names objects as strings, or creates a routine whose body the object checks cannot read, holds a character no database
    reads the same way (:func:`unclassified_error`), or writes a name with look-alike characters (:func:`look_alike_name_error`).
    Over the token sets of every reading: the functions of ``SQL_QUERY_TEXT_FUNCTIONS_POSTGRES`` and its sibling lists, ``EXEC``/``EXECUTE``
    in every form (on SQL Server and for an unknown dialect every one: it is reserved), and (as statements) ``DO``, ``CALL``, ``PREPARE``,
    ``DEALLOCATE``, ``CREATE``/``ALTER`` of a function, procedure, trigger, event or rule.  A function name counts only
    when a ``(`` follows it and a statement word only at the start of a statement, so a column called ``prepare`` or ``do`` is no hit."""
    prefix = "This source restricts objects or columns"
    if LONE_CARRIAGE_RETURN.search(query):
        return f"{prefix}: end lines with \\n or \\r\\n"
    if UNICODE_IDENTIFIER.search(query):
        return f'{prefix}: write names without Unicode escapes (U&"...")'
    unclassified = unclassified_error(token_sets, prefix, dialect)
    if unclassified:
        return unclassified
    look_alike = look_alike_name_error(token_sets, prefix)
    if look_alike:
        return look_alike
    transact = is_transact_sql(dialect)
    for tokens in token_sets:
        tsql = transact and is_tsql_tokens(tokens)
        first: SqlToken | None = None
        depth = 0
        count = len(tokens)
        for i in range(count):
            t = tokens[i]
            if t.kind == "punct":
                if t.value == ";":
                    first = None
                    depth = 0
                elif t.value == "(":
                    depth += 1
                elif t.value == ")":
                    depth -= 1
                continue
            at_start = first is None
            if first is None:
                first = t
            name = ascii_lower(t.raw)
            if is_bare_procedure(name):
                return f"{prefix}: {name} is not allowed"
            call = i + 1 < count and tokens[i + 1].kind == "punct" and tokens[i + 1].value == "("
            if call and is_query_text_function(name):
                return f"{prefix}: function {name} is not allowed"
            # A definition (a default, a check, a generated column, an index expression) runs its functions on every write
            # or read of the table: the functions that reach outside are refused there too (`DEFAULT nextval('s')` is how a
            # sequence is used, and stays)
            if call and is_outside_function(name) and name != "nextval" and name != "setval" and (is_word(first, "CREATE") or is_word(first, "ALTER")):
                return f"{prefix}: function {name} is not allowed in a definition"
            if t.kind != "word":
                continue
            if at_start and t.value in SQL_TEXT_STATEMENT_WORDS:
                return f"{prefix}: {t.value} is not allowed"
            if (t.value == "EXEC" or t.value == "EXECUTE") and (tsql or is_exec_call(tokens, i, first, depth)):
                following = tokens[i + 1] if i + 1 < count else None
                callee = None if following is not None and following.kind == "punct" else ascii_lower(following.raw if following is not None else "")
                if callee is not None and is_bare_procedure(callee):
                    return f"{prefix}: {callee} is not allowed"
                return f"{prefix}: {t.value} of query text is not allowed"
            if (t.value == "CREATE" or t.value == "ALTER") and (
                starts_routine(tokens[i:i + ROUTINE_HEAD_TOKENS]) if at_start else routine_follows(tokens, i)
            ):
                return f"{prefix}: {t.value} of a routine is not allowed"
    return None


def routine_follows(tokens: list[SqlToken], i: int) -> bool:
    """Whether ``CREATE``/``ALTER`` at ``i``, not at the start of a statement, is followed (after ``OR REPLACE``/``OR ALTER``) by a routine word."""
    k = i + 1
    if is_word(_at(tokens, k), "OR") and (is_word(_at(tokens, k + 1), "REPLACE") or is_word(_at(tokens, k + 1), "ALTER")):
        k += 2
    u = _at(tokens, k)
    return u is not None and u.kind == "word" and u.value in SQL_ROUTINE_WORDS


def sql_read_only_error(query: str, dialect: str | None = None) -> str | None:
    """Why a read-only source refuses a SQL text, or ``None``."""
    if LONE_CARRIAGE_RETURN.search(query):
        return "Read-only source: end lines with \\n or \\r\\n"
    # A name written with Unicode escapes would hide a refused function from the check by name
    if UNICODE_IDENTIFIER.search(query):
        return 'Read-only source: write names without Unicode escapes (U&"...")'
    token_sets = sql_token_sets(query)
    unclassified = unclassified_error(token_sets, "Read-only source", dialect)
    if unclassified:
        return unclassified
    for tokens in token_sets:
        error = sql_read_only_structure_error(tokens, dialect)
        if error:
            return error
        # SQL Server runs a statement after a read with no `;` (`SELECT 1 DISABLE TRIGGER t ON x`): one that is no read is refused
        hidden = hidden_statement_start(tokens, dialect) if is_transact_sql(dialect) else None
        if hidden is not None:
            return f"Read-only source: {ascii_upper(hidden.raw)} is not allowed"
    return sql_outside_access_in(token_sets, query, dialect)


def sql_read_only_structure_error(tokens: list[SqlToken], dialect: str | None = None) -> str | None:
    """The statement structure a read-only source needs: one statement, starting with a read (``SELECT`` or ``WITH`` for SQL Server; leading
    parentheses are skipped: ``(SELECT 1) UNION (SELECT 2)``), holding no write word.  For SQL Server and an unknown dialect the reserved write
    words (``INSERT``, ``DROP``, ``SET``, ``INTO``, ``COMMIT``, ...) have no name use (:func:`tsql_reserved_hit`); the other write words (``LOCK``, ``REPLACE``, ...)
    and every word of the other dialects keep the name rules of :func:`is_name_use`."""
    non_empty = split_at_semicolons(tokens)
    if len(non_empty) != 1:
        return "Read-only source: run one statement at a time"
    statement = non_empty[0]
    lead = leading_word_index(statement)
    first = statement[lead] if lead < len(statement) else None
    if first is None or first.kind != "word" or first.value not in read_starts_for(dialect):
        if dialect == "mssql":
            return "Read-only source: only SELECT or WITH queries are allowed"
        return "Read-only source: only SELECT, WITH, EXPLAIN, SHOW, DESCRIBE, VALUES or TABLE queries are allowed"
    # The T-SQL rules judge the tokens of the SQL Server reading only: the server reads its own text that way (a `[use]` is a quoted name there)
    tsql = is_transact_sql(dialect) and is_tsql_tokens(tokens)
    # Not known to be SQL Server: T-SQL runs `SHOW @p = 1` as `EXEC SHOW @p = 1`, a call of a procedure named SHOW.  No other database has a statement
    # of that shape (a variable right behind the word), so it is refused; the plain `SHOW TABLES` of MySQL stays a read
    if not dialect and tsql and first.value in _SQL_NOT_READS_TSQL and is_punct_token(_at(statement, lead + 1), "@"):
        return "Read-only source: a call of a procedure is not allowed"
    if tsql:
        hit = tsql_reserved_hit(statement, SQL_TSQL_WRITE_WORDS, _TSQL_READ_TOP_LEVEL, lead + 1, False)
        if hit is not None:
            return f"Read-only source: {hit.value} is not allowed"
    # A source that is SQL Server reads its text the SQL Server way only: the words of the other readings (where `[use]` is a `[`, a word and a `]`) are no statement
    # there, and the write words that are no T-SQL word (`LOCK`, `PRAGMA`, `ATTACH`, `VACUUM`, `UPSERT`, `REPLACE` ...) are plain names, none of them starts a statement there
    if dialect == "mssql":
        return None
    count = len(statement)
    for i in range(count):
        t = statement[i]
        if t.kind != "word" or t.value not in SQL_WRITE_WORDS:
            continue
        # Judged above, with no name use
        if tsql and t.value in SQL_TSQL_WRITE_WORDS:
            continue
        if t.value in SQL_FUNCTION_WORDS and i + 1 < count and statement[i + 1].value == "(":
            continue
        # A column, an alias or a qualified name called `lock`, `set`, `grant`, ...; `SHOW CREATE TABLE t` reads
        if is_name_use(statement, i, dialect):
            continue
        return f"Read-only source: {t.value} is not allowed"
    return None


#: What right after a word shows it is an operand, in T-SQL: an operator, a comma, a closing bracket, a dot (not ``::`` and ``?``, which are PostgreSQL's).
_OPERAND_FOLLOWERS = frozenset([",", ")", "]", "}", "=", "<", ">", "|", "&", "^", "~", "!", ".", "%", "/"])


def statement_word_is_name(tokens: list[SqlToken], i: int) -> bool:
    """Whether a T-SQL statement word that is NOT reserved (``SQL_TSQL_CONTEXTUAL_WORDS``: ``DISABLE``, ``ENABLE``, ``RECEIVE``, ``SEND``, ``GET``, ``MOVE``,
    ``THROW``, ...), standing at the top level after a read, is used as a NAME: only (a) right after a qualifying ``.`` (:func:`is_qualifier_dot`), (b)
    right after ``AS`` or ``[``, (c) as an operand (after ``SELECT``, ``,``, ``BY``, ``WHERE``, an operator, ... with no literal between), or (d) as the alias of
    a select item or table reference: it follows a complete operand (a name, a quoted name, ``)`` or a literal) and what follows can only continue
    the select (the end of the text, ``;``, ``,``, ``)`` or a word of ``SQL_AFTER_ALIAS_WORDS_TSQL``) with no literal after it.  Anything else
    (``SELECT 1 x DISABLE TRIGGER ALL ON t``, ``SELECT 1 send ON CONVERSATION @h``) is the statement; when undecidable it is one.  The operator words are
    the T-SQL ones: ``ILIKE`` is a name there and shows nothing."""
    t = tokens[i]
    prev = tokens[i - 1] if i > 0 else None
    nxt = _at(tokens, i + 1)
    if i == 0 or is_punct_token(prev, ";"):
        return False
    if is_qualifier_dot(tokens, i - 1) or is_word(prev, "AS") or is_punct_token(prev, "["):
        return True
    if not t.literal_before:
        if prev.kind == "punct" and prev.value in SQL_NAME_AFTER_PUNCTUATION:  # type: ignore[union-attr]
            return True
        if prev.kind == "word" and prev.value in SQL_NAME_AFTER_WORDS_TSQL:  # type: ignore[union-attr]
            return True
    completes = (
        t.literal_before
        or prev.kind == "ident"  # type: ignore[union-attr]
        or (prev.kind == "punct" and prev.value == ")")  # type: ignore[union-attr]
        or (prev.kind == "word" and prev.value not in SQL_NAME_AFTER_WORDS_TSQL)  # type: ignore[union-attr]
    )
    # A word an operator, a comma or a closing parenthesis follows is an operand (`WHERE use = 1`, `f(use)`, `use.x`); `-`, `+` and `*` are
    # not here: `KILL -2` is a statement. A literal after the word (`KILL 53`) is no operand.
    if not t.literal_next and nxt is not None and nxt.kind == "punct" and nxt.value in _OPERAND_FOLLOWERS:
        return True
    # A statement that is complete with no argument is read as that statement at the end of a read; `SEND ON CONVERSATION` is SEND's own syntax
    if t.value in SQL_COMPLETE_ALONE_WORDS or (t.value == "SEND" and is_word(nxt, "ON")):
        return False
    if not completes or t.literal_next:
        return False
    return (
        nxt is None
        or is_punct_token(nxt, ";")
        or is_punct_token(nxt, ",")
        or is_punct_token(nxt, ")")
        or (nxt.kind == "word" and nxt.value in SQL_AFTER_ALIAS_WORDS_TSQL)
    )


def hidden_statement_start(tokens: list[SqlToken], dialect: str | None = None) -> SqlToken | None:
    """The T-SQL statement hidden in a text: a token that starts a statement the text does not account for as part of a read.
    SQL Server runs a statement after another with no ``;`` between them, so ``SELECT * FROM t KILL 53`` is two statements.  For each
    statement (the tokens between ``;``): a first word that is no read start (``SELECT``/``WITH`` for SQL Server, the wider set for an unknown
    dialect), no control flow and no write is not provably a read and is the hit (``DISABLE``, ``RECEIVE``, ``LISTEN``, a name, ...); after a read
    every reserved statement word and control-flow word at the top level is a hit with no name rule (:func:`tsql_reserved_hit`); after control flow
    (``IF``, ``WHILE``, ``BEGIN``, ``DECLARE``, ``SET``, ...) the reserved statement words are, with ``BEGIN`` that opens a block, ``END`` and ``FETCH`` that pages
    a read as structure; and the unreserved statement words (``SQL_TSQL_CONTEXTUAL_WORDS``) are, unless used as a name
    (:func:`statement_word_is_name`).  A statement led by a write word is a write already.  Returns the token, so the caller can say which."""
    # Only SQL Server runs a statement after another with no `;`, and it reads its text as the SQL Server reading does
    if not is_tsql_tokens(tokens):
        return None
    read_starts = read_starts_for(dialect)
    for part in split_at_semicolons(tokens):
        lead = leading_word_index(part)
        t = part[lead] if lead < len(part) else None
        if t is None:
            continue
        if t.kind != "word":
            return t
        if is_word(t, "END") and is_word(_at(part, lead + 1), "CONVERSATION"):
            return t
        if t.value in read_starts:
            flow = False
        elif begin_opens_block(part, lead) if t.value == "BEGIN" else t.value in SQL_TSQL_FLOW_WORDS:
            flow = True
        elif t.value in SQL_WRITE_WORDS or t.value in SQL_KIND_BY_WORD:
            continue
        else:
            return t
        reserved = tsql_reserved_hit(part, _NO_WORDS_SET, _TSQL_FLOW_TOP_LEVEL if flow else _TSQL_READ_TOP_LEVEL, lead + 1, flow)
        if reserved is not None:
            return reserved
        depth = 0
        for k in range(lead + 1, len(part)):
            u = part[k]
            if is_punct_token(u, "("):
                depth += 1
            elif is_punct_token(u, ")"):
                depth -= 1
            elif u.kind == "word" and depth <= 0 and u.value in SQL_TSQL_CONTEXTUAL_WORDS and not statement_word_is_name(part, k):
                return u
    return None
