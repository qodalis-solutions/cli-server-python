"""SQL statements: splitting a batch, the kind of each statement and the count query that estimates a write."""

from __future__ import annotations

from qodalis_server_abstractions.data_explorer_js import js_trim

from .limits import DataExplorerWriteEstimate, query_too_long
from .sql_lexer import (
    SQL_READINGS,
    STANDARD_READING,
    SqlReading,
    SqlToken,
    begin_opens_block,
    is_blank_sql,
    is_name_token,
    is_punct_token,
    is_tsql_tokens,
    is_word,
    skip_parentheses,
    sql_reading_for,
    sql_readings_for,
    sql_token_sets,
    starts_routine,
    tokenize_sql,
)
from .sql_lists import (
    KIND_SEVERITY,
    ROUTINE_HEAD_TOKENS,
    SQL_CONTROL_FLOW_WORDS,
    SQL_ESTIMATE_REFUSED,
    SQL_KIND_BY_WORD,
    SQL_OTHER_WRITE_START_WORDS,
    SQL_OTHER_WRITE_WORDS,
    SQL_STATEMENT_START_WORDS,
    SQL_TSQL_RESERVED_WORDS,
    DataExplorerStatementKind,
)
from .sql_read_only import (
    hidden_statement_start,
    is_name_use,
    is_transact_sql,
    leading_word_index,
    read_starts_for,
    sql_outside_access_in,
    sql_query_text_in,
    sql_read_only_error,
    sql_read_only_structure_error,
)


def may_be_transact_sql(reading: SqlReading) -> bool:
    """Whether a text read under ``reading`` may be T-SQL, whose control flow holds statements a ``;`` does not end: the
    SQL Server reading, and the standard one (no dialect given)."""
    return bool(reading.unicode_letters_only) or reading is STANDARD_READING


def split_sql_statements_as(query: str, reading: SqlReading) -> list[str]:
    """Split at the ``;`` that are outside strings, quoted identifiers and comments under ``reading``; see :func:`split_sql_statements`."""
    statements: list[str] = []
    from_ = 0

    def push(to: int) -> None:
        statement = js_trim(query[from_:to])
        if statement and not is_blank_sql(statement, reading):
            statements.append(statement)

    # MySQL's /*! ... */ is one comment here: its `;` do not split (the checks read its text as MySQL runs it)
    tokens = tokenize_sql(query, reading, False)
    transact_sql = may_be_transact_sql(reading)
    first = 0
    # Whether the statement so far holds a `BEGIN` that opens a block at depth 0 (kept as the tokens are read, so no token is read twice)
    block = False
    depth = 0
    for i, t in enumerate(tokens):
        if t.kind == "punct":
            if t.value == "(":
                depth += 1
            elif t.value == ")":
                depth -= 1
        elif transact_sql and depth == 0 and t.kind == "word" and t.value == "BEGIN" and begin_opens_block(tokens, i):
            block = True
        if not (t.kind == "punct" and t.value == ";"):
            continue
        # A routine body or a T-SQL block runs to the end of the text: the rest is this one statement
        head = tokens[first:min(i, first + ROUTINE_HEAD_TOKENS)]
        head_word = head[0].value if head and head[0].kind == "word" else ""
        if starts_routine(head) or (transact_sql and (block or head_word in SQL_CONTROL_FLOW_WORDS)):
            break
        push(t.start)
        from_ = t.end
        first = i + 1
        block = False
        depth = 0
    push(len(query))
    return statements


def split_sql_statements(query: str, dialect: str | None = None) -> list[str]:
    """Split a SQL batch at the ``;`` that are outside strings, quoted identifiers, comments and (Postgres) dollar
    quotes, under the one reading of ``dialect`` (:func:`sql_reading_for`).  Statements are trimmed, keep their own
    comments and never include the ``;``; empty ones and ones holding only comments are dropped.  SQL Server runs
    statements without a ``;`` between them: such a chunk stays one element.  Once a statement starts with
    ``CREATE``/``ALTER`` of a procedure, function, trigger, event, package or rule (also with ``OR REPLACE``,
    ``OR ALTER``, ``DEFINER=...``, ``TEMP``) or with a ``BEGIN`` that opens a block, the rest of the text is that one
    statement: its body holds ``;``.  So it is, for SQL Server and when no dialect is given, once a statement starts
    with ``IF``, ``WHILE``, ``DECLARE`` or ``TRY`` or holds a block ``BEGIN`` at depth 0 (``IF 1=0 BEGIN SELECT 1;
    DELETE FROM b; END`` is one statement).  :func:`statement_kind` says the most severe kind of anything in such a
    piece.  MySQL's ``/*! ... */`` stays whole."""
    # A text over the length bound is not read: it stays one statement, and every check refuses it (query_length_error)
    if query_too_long(query):
        return [query]
    return split_sql_statements_as(query, sql_reading_for(dialect))


def skip_ctes(tokens: list[SqlToken]) -> int:
    """The index of the statement after a ``WITH name [(columns)] AS [[NOT] MATERIALIZED] (...) [, ...]`` prefix; -1 when it does not read so."""
    count = len(tokens)

    def at(k: int) -> SqlToken | None:
        return tokens[k] if 0 <= k < count else None

    i = 1
    if is_word(at(i), "RECURSIVE"):
        i += 1
    # SQL Server: `WITH XMLNAMESPACES (...) SELECT ...`, or followed by `, name AS (...)`
    if is_word(at(1), "XMLNAMESPACES") and is_punct_token(at(2), "("):
        i = skip_parentheses(tokens, 2)
        if i < 0:
            return -1
        if not is_punct_token(at(i), ","):
            return i
        i += 1
    while True:
        if not is_name_token(at(i)):
            return -1
        i += 1
        if is_punct_token(at(i), "("):
            i = skip_parentheses(tokens, i)
        if i < 0 or not is_word(at(i), "AS"):
            return -1
        i += 1
        if is_word(at(i), "NOT"):
            i += 1
        if is_word(at(i), "MATERIALIZED"):
            i += 1
        if not is_punct_token(at(i), "("):
            return -1
        i = skip_parentheses(tokens, i)
        if i < 0:
            return -1
        if not is_punct_token(at(i), ","):
            return i
        i += 1


def more_severe(a: DataExplorerStatementKind, b: DataExplorerStatementKind) -> DataExplorerStatementKind:
    """The more severe of two statement kinds."""
    return b if KIND_SEVERITY[b] > KIND_SEVERITY[a] else a


def sql_parts(tokens: list[SqlToken]) -> list[list[SqlToken]]:
    """The tokens split at ``;``, the parts with no token left out."""
    parts: list[list[SqlToken]] = [[]]
    for t in tokens:
        if t.kind == "punct" and t.value == ";":
            parts.append([])
        else:
            parts[-1].append(t)
    return [part for part in parts if part]


def holds_other_statements(tokens: list[SqlToken], reading: SqlReading) -> bool:
    """Whether the tokens of one statement hold others a ``;`` does not end (see :func:`split_sql_statements`): a routine,
    a ``BEGIN`` block, or (for a reading that may be T-SQL) a control-flow first word or a block ``BEGIN`` at depth 0."""
    if starts_routine(tokens[:ROUTINE_HEAD_TOKENS]):
        return True
    if not may_be_transact_sql(reading):
        return False
    if tokens and tokens[0].kind == "word" and tokens[0].value in SQL_CONTROL_FLOW_WORDS:
        return True
    depth = 0
    for i, t in enumerate(tokens):
        if t.kind == "punct" and t.value == "(":
            depth += 1
        elif t.kind == "punct" and t.value == ")":
            depth -= 1
        elif depth == 0 and t.kind == "word" and t.value == "BEGIN" and begin_opens_block(tokens, i):
            return True
    return False


def _variable_at(part: list[SqlToken], i: int) -> bool:
    """Whether the tokens at ``i`` are a user or local variable name: ``@`` with a name written right after it (``@x``,
    ``@`a b```), not ``@@`` (a system variable)."""
    if i + 1 >= len(part):
        return False
    at, name = part[i], part[i + 1]
    return is_punct_token(at, "@") and name.kind in ("word", "ident") and name.start >= 0 and name.start == at.end


def is_variable_statement(part: list[SqlToken]) -> bool:
    """Whether one statement (the tokens between ``;``) only assigns or declares the statement's own variables, which changes
    no data and no setting: MySQL ``SET @x := 2`` and ``SET @x = 2, @y = 3``, T-SQL ``SET @x = 1`` and ``DECLARE @x int, @y int = 2``.

    Every item must start with ``@name`` (not ``@@name``, not a setting or ``GLOBAL``/``SESSION``/``LOCAL``/``ROLE``), a ``SET``
    item continues with ``=`` or ``:=``, a comma at the top level must be followed by another ``@name``, and no word that starts
    a statement (``SET``, ``EXEC``, ``KILL``, a second ``DECLARE``, ...) may stand at the top level of what is assigned, since
    T-SQL runs a statement after another without a ``;``.  The value is read like any other text: a write word or a call that
    reaches outside in it still makes the whole text a write."""
    declare = bool(part) and is_word(part[0], "DECLARE")
    if not declare and not (part and is_word(part[0], "SET")):
        return False
    i = 1
    count = len(part)
    while True:
        if not _variable_at(part, i):
            return False
        i += 2
        if not declare:
            if i < count and is_punct_token(part[i], "="):
                i += 1
            elif i + 1 < count and is_punct_token(part[i], ":") and is_punct_token(part[i + 1], "=") and part[i].end == part[i + 1].start:
                i += 2
            else:
                return False
        depth = 0
        while i < count:
            t = part[i]
            if is_punct_token(t, "("):
                depth += 1
            elif is_punct_token(t, ")"):
                depth -= 1
                if depth < 0:
                    return False
            elif depth == 0 and is_punct_token(t, ","):
                break
            elif depth == 0 and t.kind == "word" and t.value in SQL_STATEMENT_START_WORDS:
                return False
            i += 1
        if depth != 0:
            return False
        if i >= count:
            return True
        i += 1


def _statement_from(tokens: list[SqlToken], i: int) -> list[SqlToken]:
    """The tokens from ``i`` to the next ``;``."""
    end = i
    while end < len(tokens) and not is_punct_token(tokens[end], ";"):
        end += 1
    return tokens[i:end]


def most_severe_kind(tokens: list[SqlToken], statement: str, dialect: str | None = None) -> DataExplorerStatementKind:
    """The most severe kind of anything in a piece of several statements (any write word outside strings and comments counts), ``read`` when it holds none."""
    kind: DataExplorerStatementKind = "read"
    # Whether the statement (the part up to the last `;`) holds a SELECT and no INSERT: its INTO then creates a table
    select_seen = False
    insert_seen = False
    count = len(tokens)
    for i, t in enumerate(tokens):
        if t.kind == "punct" and t.value == ";":
            select_seen = False
            insert_seen = False
            continue
        if t.kind != "word":
            continue
        # A statement of the statement's own variables changes nothing; any other SET (a setting, GLOBAL, ROLE, ...) is a write
        if t.value == "SET" and (i == 0 or is_punct_token(tokens[i - 1], ";")) and not is_variable_statement(_statement_from(tokens, i)):
            kind = more_severe(kind, "other-write")
        call = i + 1 < count and is_punct_token(tokens[i + 1], "(")
        by_word = SQL_KIND_BY_WORD.get(t.value)
        if by_word and not (call and t.value in ("REPLACE", "INSERT", "TRUNCATE")):
            kind = more_severe(kind, by_word)  # type: ignore[arg-type]
            if t.value == "INSERT" or t.value == "REPLACE":
                insert_seen = True
        elif t.value == "SELECT":
            select_seen = True
        elif t.value == "INTO" and select_seen and not insert_seen:
            kind = more_severe(kind, "ddl")
        elif t.value in SQL_OTHER_WRITE_WORDS or (
            t.value in SQL_OTHER_WRITE_START_WORDS and (i == 0 or is_punct_token(tokens[i - 1], ";"))
        ):
            kind = more_severe(kind, "other-write")
    # A statement T-SQL starts with no `;` before it, or one that is no read (`DISABLE TRIGGER`, `RECEIVE`, `LISTEN`, ...): not provably a read
    if _transact_sql_source(dialect) and hidden_statement_start(tokens, dialect) is not None:
        kind = more_severe(kind, "other-write")
    return "other-write" if sql_outside_access_in([tokens], statement, dialect) is not None else kind


def merge_kind(tokens: list[SqlToken]) -> DataExplorerStatementKind:
    """The kind of a ``MERGE`` by its actions: ``delete`` over ``update`` over ``insert``."""
    kind: DataExplorerStatementKind = "insert"
    for i in range(len(tokens) - 1):
        if not is_word(tokens[i], "THEN"):
            continue
        if is_word(tokens[i + 1], "DELETE"):
            return "delete"
        if is_word(tokens[i + 1], "UPDATE"):
            kind = "update"
    return kind


def _transact_sql_source(dialect: str | None) -> bool:
    """Whether a statement of a source of this dialect (none: any) may be T-SQL, whose statements follow each other with no ``;``."""
    return is_transact_sql(dialect)


def _sql_statement_kind_as(statement: str, reading: SqlReading, dialect: str | None = None) -> DataExplorerStatementKind:
    tokens = tokenize_sql(statement, reading)
    # A character no database reads the same way (a Unicode space, a zero-width character, a control character, a fullwidth form) outside a string,
    # a quoted name and a comment: what the text does cannot be told, so it is not a read
    if tokens.unclassified is not None and (not dialect or any(reading is r for r in sql_readings_for(dialect))):
        return "other-write"
    parts = sql_parts(tokens)
    # Several statements, a routine or a block in one piece: the most severe kind of anything in it
    if len(parts) > 1 or (len(parts) == 1 and holds_other_statements(parts[0], reading)):
        return most_severe_kind(tokens, statement, dialect)
    # The statement itself: blank statements around it (`;; SELECT 1 ;`) are no part of it
    statement_tokens = parts[0] if parts else tokens
    # A read may be written in parentheses: `(SELECT 1) UNION (SELECT 2)`
    lead = leading_word_index(statement_tokens)
    at = skip_ctes(statement_tokens) if lead == 0 and is_word(statement_tokens[0] if statement_tokens else None, "WITH") else lead
    first = None if at < 0 or at >= len(statement_tokens) else statement_tokens[at]
    if first is None or first.kind != "word":
        return "other-write"
    # Assigning or declaring the statement's own variables: what its values do is its kind (a read when they only read)
    if at == 0 and is_variable_statement(statement_tokens):
        return most_severe_kind(statement_tokens, statement, dialect)
    # MERGE is what its actions do: a `THEN DELETE` deletes, else a `THEN UPDATE` updates, else it inserts
    if first.value == "MERGE":
        return merge_kind(statement_tokens)
    by_word = SQL_KIND_BY_WORD.get(first.value)
    if by_word:
        return by_word  # type: ignore[return-value]
    if first.value not in read_starts_for(dialect):
        return "other-write"
    # A read that holds no write word and reaches nowhere outside (the side-effect functions are among them)
    if (
        sql_read_only_structure_error(tokens, dialect) is None
        and sql_outside_access_in([tokens], statement, dialect) is None
        and not (_transact_sql_source(dialect) and hidden_statement_start(statement_tokens, dialect) is not None)
    ):
        return "read"
    # SELECT ... INTO creates a table
    if first.value == "SELECT" and any(is_word(t, "INTO") for t in tokens) and not any(is_word(t, "INSERT") for t in tokens):
        return "ddl"
    return "other-write"


def sql_statement_kind(statement: str, dialect: str | None = None) -> DataExplorerStatementKind:
    """Under every reading, the most severe kind (a statement a reading hides a write in is that write).  With the source's
    ``dialect`` only what that database can run counts as a statement: the T-SQL rules (a statement after a read with no ``;``)
    apply to SQL Server or an unknown dialect, so ``SELECT 1 open`` on PostgreSQL or MySQL is a read."""
    kind: DataExplorerStatementKind = "read"
    for reading in SQL_READINGS:
        kind = more_severe(kind, _sql_statement_kind_as(statement, reading, dialect))
    return kind


def sql_irreversible(statement: str, dialect: str | None = None) -> bool:
    """Whether one SQL statement cannot be undone, or cannot be told to: ``DROP``, ``TRUNCATE``, ``ALTER`` with a ``DROP`` clause, and ``DELETE`` or
    ``UPDATE`` with no ``WHERE`` of its own at the top level (a ``WHERE`` inside parentheses is a subquery's).  Read under every reading
    (:data:`SQL_READINGS`) as the other checks are, after a ``WITH`` prefix: a reading that sees no condition, a character no database reads the same way, or
    text that does not start with a statement word counts; so does a second statement start with no ``;`` before it where the dialect allows it (SQL Server,
    unknown).  ``MERGE`` and a MySQL executable comment (slash, star, bang) are not told apart: they count too."""
    if "/*!" in statement or "/*M!" in statement:
        return True
    for reading in SQL_READINGS:
        tokens = tokenize_sql(statement, reading)
        if tokens.unclassified is not None:
            return True
        parts = sql_parts(tokens)
        if len(parts) != 1:
            return True
        part = parts[0]
        lead = leading_word_index(part)
        at = skip_ctes(part) if lead == 0 and is_word(part[lead] if lead < len(part) else None, "WITH") else lead
        first = part[at] if 0 <= at < len(part) else None
        if first is None or first.kind != "word":
            return True
        if first.value in ("DROP", "TRUNCATE", "MERGE"):
            return True
        # SQL Server (and an unknown dialect) runs a statement that follows another with no `;`: a second statement start inside the text is several statements
        if is_transact_sql(dialect) and is_tsql_tokens(part):
            nest = 0
            for i in range(at + 1, len(part)):
                t = part[i]
                if is_punct_token(t, "("):
                    nest += 1
                elif is_punct_token(t, ")"):
                    nest -= 1
                elif (nest == 0 and t.kind == "word" and t.value not in ("SELECT", "WITH") and not (t.value == "SET" and first.value == "UPDATE")
                      and t.value in SQL_STATEMENT_START_WORDS and (not is_name_use(part, i, dialect) or t.value in SQL_TSQL_RESERVED_WORDS)):
                    return True
        if first.value == "ALTER":
            if any(is_word(t, "DROP") for t in part):
                return True
            continue
        if first.value in ("DELETE", "UPDATE"):
            depth = 0
            where = False
            for i in range(at + 1, len(part)):
                if is_punct_token(part[i], "("):
                    depth += 1
                elif is_punct_token(part[i], ")"):
                    depth -= 1
                elif depth == 0 and is_word(part[i], "WHERE"):
                    where = True
            if not where or depth != 0:
                return True
    return False


def sql_estimate_as(statement: str, reading: SqlReading, dialect: str | None = None) -> DataExplorerWriteEstimate | None:
    """The count of one reading of a ``DELETE FROM <table> [WHERE ...]`` or ``UPDATE <table> SET ...``, or ``None``."""
    tokens = tokenize_sql(statement, reading)
    count = len(tokens)
    first = tokens[0] if tokens else None
    if first is None or first.kind != "word" or any(is_punct_token(t, ";") for t in tokens):
        return None
    # MySQL runs the text of /*! ... */: what it holds is not what the other readings see
    if "/*!" in statement or "/*M!" in statement:
        return None

    def at(k: int) -> SqlToken | None:
        return tokens[k] if 0 <= k < count else None

    update = first.value == "UPDATE"
    i = 1
    if not update:
        if first.value != "DELETE" or not is_word(at(1), "FROM"):
            return None
        i = 2
    if not is_name_token(at(i)):
        return None
    name_start = i
    parts = [tokens[i].raw]
    i += 1
    while is_punct_token(at(i), ".") and is_name_token(at(i + 1)):
        parts.append(tokens[i + 1].raw)
        i += 2
    table = statement[tokens[name_start].start:tokens[i - 1].end]
    # UPDATE <table> SET ...; DELETE FROM <table> [WHERE ...]: an alias, a second table or a hint is not an estimate
    if (not is_word(at(i), "SET")) if update else (i < count and not is_word(at(i), "WHERE")):
        return None
    depth = 0
    lowest = 0
    where: SqlToken | None = None
    end = len(statement)
    # The words after the table (after `SET` for an update: that one is the clause) are all read, also behind ORDER BY
    for j in range(i + 1 if update else i, count):
        t = tokens[j]
        if t.kind == "punct" and t.value == "(":
            depth += 1
        elif t.kind == "punct" and t.value == ")":
            depth -= 1
            lowest = min(lowest, depth)
        if depth != 0 or t.kind != "word":
            continue
        if update and t.value == "FROM":
            return None
        # A word that changes which rows the write touches or starts another statement ends the estimate, unless it stands as
        # a name (`WHERE open = 1`, `AND show`, `limit = 5`): after an operand it never does
        # On SQL Server (and for an unknown dialect) a reserved word is never a name
        if (t.value in SQL_ESTIMATE_REFUSED or t.value in SQL_STATEMENT_START_WORDS) and (
            not is_name_use(tokens, j, dialect) or (is_transact_sql(dialect) and is_tsql_tokens(tokens) and t.value in SQL_TSQL_RESERVED_WORDS)
        ):
            return None
        if t.value == "WHERE" and where is None:
            where = t
        elif t.value == "ORDER" and where is not None and end == len(statement):
            # ORDER BY does not change how many rows match
            end = t.start
    # The parentheses of the text balance, and never close more than they opened
    if depth != 0 or lowest < 0:
        return None
    condition = js_trim(statement[where.end:end]) if where is not None else None
    if where is not None and not condition:
        return None
    # The condition goes in parentheses on lines of its own: in T-SQL no statement can start inside them, and the newline
    # keeps a trailing `--` comment of the condition from taking the closing one
    where_part = f" WHERE (\n{condition}\n)" if condition else ""
    return DataExplorerWriteEstimate(".".join(parts), f"SELECT COUNT(*) FROM {table}{where_part}")


def sql_write_estimate(statement: str, dialect: str | None) -> DataExplorerWriteEstimate | None:
    """The statement as a count of the rows it touches.  With a dialect, read as that dialect; without one the
    estimate must be the same under every reading (:data:`SQL_READINGS`).  In both cases the statement must be a single
    statement under every reading, and the count query a single read under every reading too.  The condition goes in
    parentheses on lines of its own (``SELECT COUNT(*) FROM t WHERE (\\n<condition>\\n)``), so in T-SQL no statement can
    start inside it and a trailing ``--`` cannot take the closing parenthesis.  No estimate when the condition's
    parentheses do not balance, when it holds at depth 0 a word that starts a statement, or when it calls a function of
    ``outside_access_error``, ``query_text_function_error`` or one ``statement_kind`` calls a write."""
    for reading in SQL_READINGS:
        if any(is_punct_token(t, ";") for t in tokenize_sql(statement, reading)):
            return None
    estimate: DataExplorerWriteEstimate | None = None
    if dialect:
        estimate = sql_estimate_as(statement, sql_reading_for(dialect), dialect)
    else:
        for reading in SQL_READINGS:
            here = sql_estimate_as(statement, reading, dialect)
            if here is None or (estimate is not None and (estimate.object != here.object or estimate.count_query != here.count_query)):
                return None
            estimate = here
    if estimate is None:
        return None
    # What is built is checked as a text the database will run: one read, however its quotes and comments are read, that
    # calls nothing that reaches outside, runs query text or writes (the condition runs before anyone confirmed), and whose
    # one pair of parentheses around the condition closes at the very end under every reading
    count_query = estimate.count_query
    if sql_read_only_error(count_query) is not None:
        return None
    token_sets = sql_token_sets(count_query)
    if sql_outside_access_in(token_sets, count_query, None) is not None or sql_query_text_in(token_sets, count_query) is not None:
        return None
    if sql_statement_kind(count_query) != "read":
        return None
    for index, reading in enumerate(SQL_READINGS):
        if len(split_sql_statements_as(count_query, reading)) != 1 or not condition_wrapped(token_sets[index]):
            return None
    return estimate


def condition_wrapped(tokens: list[SqlToken]) -> bool:
    """Whether the count query has no condition, or its condition's parentheses (the first ``WHERE (``) open and close at
    the very end: the last token closes them, and they stay open until then."""
    count = len(tokens)
    where = -1
    for i, t in enumerate(tokens):
        if is_word(t, "WHERE") and i + 1 < count and is_punct_token(tokens[i + 1], "("):
            where = i
            break
    if where < 0:
        return not any(is_word(t, "WHERE") for t in tokens)
    depth = 0
    for i in range(where + 1, count):
        t = tokens[i]
        if is_punct_token(t, "("):
            depth += 1
        elif is_punct_token(t, ")"):
            depth -= 1
        if depth < 0 or (depth == 0 and i != count - 1):
            return False
    return depth == 0 and is_punct_token(tokens[count - 1], ")")
