"""The tables a SQL query names: the walk over its tokens, CTEs and aliases included."""

from __future__ import annotations

from dataclasses import dataclass, field

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower

from .sql_lexer import SqlToken, TokenList, is_tsql_tokens, sql_token_sets
from .sql_lists import (
    MAX_NAME_PARTS,
    MAX_TABLE_LIST_LEVELS,
    SQL_ACTION_BEFORE,
    SQL_ACTION_BEFORE_CASCADE,
    SQL_ALIAS_STOP_WORDS,
    SQL_BARE_ALIAS_WORDS,
    SQL_BARE_ALIAS_WORDS_ANY,
    SQL_CASCADE_STATEMENTS,
    SQL_CLAUSE_WORDS,
    SQL_CLAUSE_WORDS_TSQL,
    SQL_DDL_TYPES,
    SQL_EXPLAIN_WORDS,
    SQL_FROM_FUNCTIONS,
    SQL_GRANT_NOT_TABLE,
    SQL_IN_NOT_A_TABLE,
    SQL_KNOWN_STATEMENT_WORDS,
    SQL_LIST_END_WORDS,
    SQL_LIST_END_WORDS_TSQL,
    SQL_MAINTENANCE_OPTIONS,
    SQL_NOT_A_TARGET,
    SQL_NOT_A_TARGET_TSQL,
    SQL_OBJECT_KEYWORDS,
    SQL_PRIVILEGE_WORDS,
    SQL_SELECT_MODIFIERS,
    SQL_STATEMENT_VERBS,
    SQL_SUBQUERY_STARTS,
    SQL_TABLE_ALIAS_FOLLOWERS,
    SQL_TABLE_REFERENCING_FUNCTIONS,
    SQL_TARGET_MODIFIERS,
)

_INFINITY = 1 << 60


def sql_objects(query: str, token_sets: list[list[SqlToken]] | None = None, dialect: str | None = None) -> list[str]:
    """The tables a SQL query names (after FROM, JOIN, INTO, UPDATE, TABLE and the tables the statements that write,
    lock, grant on, drop, truncate or rename name), without the CTE names it defines."""
    sets = token_sets if token_sets is not None else sql_token_sets(query)
    found = sql_objects_or_none(query, sets, dialect)
    return found if found is not None else sql_objects_unchecked(sets)


def sql_objects_unchecked(token_sets: list[list[SqlToken]]) -> list[str]:
    """The tables of every reading, whether or not a statement's target can be told."""
    found: dict[str, None] = {}
    for tokens in token_sets:
        for name in walk_sql_objects(tokens).objects:
            found[name] = None
    return list(found)


def sql_objects_or_none(query: str, token_sets: list[list[SqlToken]] | None = None, dialect: str | None = None) -> list[str] | None:
    """The tables of :func:`sql_objects`; ``None`` when a statement writes something whose table cannot be told (an
    unknown first word, ``DROP INDEX name`` without its table)."""
    sets = token_sets if token_sets is not None else sql_token_sets(query)
    found: dict[str, None] = {}
    # A name that a CTE of the text names itself inside its own body (`WITH t AS (... FROM t ...)` without RECURSIVE) is the real table `t` for PostgreSQL
    # and MySQL, and the recursion for SQL Server and SQLite: a source of those two dialects ignores the name where only the other readings see a table
    own_body = dialect == "mssql" or dialect == "sqlite"
    for tokens in sets:
        walked = walk_sql_objects(tokens)
        if walked.undetermined:
            return None
        for name in walked.objects:
            if not (own_body and name in walked.soft):
                found[name] = None
    return list(found)


def sql_unfollowable(token_sets: list[list[SqlToken]]) -> str | None:
    """The first construct, in any reading, the walk cannot follow (see :attr:`SqlObjectWalk.construct`), as the refusal text; ``None`` when there is none."""
    for tokens in token_sets:
        walked = walk_sql_objects(tokens)
        if walked.construct:
            return f"This source restricts what may be read, and the checks cannot follow {walked.construct}"
    return None


@dataclass
class SqlObjectWalk:
    """The tables the tokens name (without CTE names); the lower-case names a row of them goes by (tables, CTEs,
    aliases); and the indices of the tokens that name or alias them."""

    objects: list[str] = field(default_factory=list)
    row_names: set[str] = field(default_factory=set)
    defined: set[int] = field(default_factory=set)
    undetermined: bool = False
    #: A column alias list was written (``WITH x(a, b) AS``, ``t AS x(a, b)``): columns renamed without naming them.
    alias_lists: bool = False
    #: Objects that only a CTE's reference to its own name inside its body (no ``RECURSIVE``) makes a table: see :func:`sql_objects_or_none`.
    soft: set[str] = field(default_factory=set)
    #: The indices of the ``IN`` tokens that read a table (``x IN users``, SQLite): a whole table used as a value.
    in_tables: list[int] = field(default_factory=list)
    #: The construct the walk cannot follow and therefore reads nothing of (``CONTAINSTABLE``, an ODBC escape, ``IN 'name'``): the objects are undetermined.
    construct: str | None = None


def reading_dialect(tokens: list[SqlToken]) -> str | None:
    """The dialect whose reading produced these tokens: ``mssql``, ``postgres``, ``mysql``, ``sqlite``; ``None`` for the standard reading.
    Every reading of a text is walked (a source whose dialect is known included), so a word is judged by the rules of ITS reading."""
    reading = getattr(tokens, "reading", None)
    if reading is None:
        return "mssql" if is_tsql_tokens(tokens) else None
    if reading.tsql_literals:
        return "mssql"
    if reading.e_strings or reading.dollar_quotes:
        return "postgres"
    if reading.mysql_comments:
        return "mysql"
    if reading.brackets:
        return "sqlite"
    return None


def walk_sql_objects(tokens: list[SqlToken]) -> SqlObjectWalk:
    """:func:`_walk_uncached`, once per token list (the checks of one query share the walk)."""
    if isinstance(tokens, TokenList):
        if tokens.walk is None:
            tokens.walk = _walk_uncached(tokens)
        return tokens.walk
    return _walk_uncached(tokens)


def _walk_uncached(tokens: list[SqlToken]) -> SqlObjectWalk:
    """THE RULE of this walk, and of every check built on it: on a source that restricts what may be read (``allowed_objects``, ``mask_columns``,
    ``drop_columns``) every top-level token of the text is accounted for.  A construct the walk models is read (a table after FROM, JOIN, INTO, UPDATE,
    TABLE, USING, REFERENCES, ``IN``; the CTE scope; the aliases); a construct it does not model is REFUSED, never skipped: ``undetermined`` (the objects
    cannot be told) with, where it can be named, the ``construct`` ("this source restricts what may be read, and the checks cannot follow <construct>").
    A reading judges a word by the rules of its own dialect."""
    count = len(tokens)
    # The tokens of the SQL Server reading are judged with the reserved words of SQL Server only: the other clause words are names there (`FROM t limit, u`)
    tsql = is_tsql_tokens(tokens)
    dialect = reading_dialect(tokens)
    # The words of the clause lists this dialect takes as a bare table alias (`FROM allowed option, secret`); the standard reading takes any of them
    if dialect in ("postgres", "mysql", "sqlite"):
        alias_ok: frozenset[str] | None = SQL_BARE_ALIAS_WORDS[dialect]  # type: ignore[index]
    elif tsql:
        alias_ok = None
    else:
        alias_ok = SQL_BARE_ALIAS_WORDS_ANY
    construct: str | None = None
    # The target of a write cannot be told for some statement (an unknown first word, `DROP INDEX name` without its table)
    undetermined = False

    def unfollowable(what: str) -> None:
        nonlocal undetermined, construct
        undetermined = True
        if construct is None:
            construct = what

    CLAUSE_WORDS = SQL_CLAUSE_WORDS_TSQL if tsql else SQL_CLAUSE_WORDS
    LIST_END_WORDS = SQL_LIST_END_WORDS_TSQL if tsql else SQL_LIST_END_WORDS
    NOT_A_TARGET = SQL_NOT_A_TARGET_TSQL if tsql else SQL_NOT_A_TARGET

    def tok(k: int) -> SqlToken | None:
        return tokens[k] if 0 <= k < count else None

    def is_name(t: SqlToken | None) -> bool:
        return t is not None and (t.kind == "ident" or t.kind == "word")

    def is_punct(t: SqlToken | None, value: str) -> bool:
        return t is not None and t.kind == "punct" and t.value == value

    def is_word_at(k: int, value: str) -> bool:
        t = tok(k)
        return t is not None and t.kind == "word" and t.value == value

    def word_at(k: int) -> str | None:
        t = tok(k)
        return t.value if t is not None and t.kind == "word" else None

    def alias_here(k: int) -> bool:
        """A clause word of this dialect that is an alias here: what follows it is a ``,``, a ``)``, a ``;``, the end or a clause (``FROM a option, b``,
        ``FROM a option JOIN b``), never a literal (``LIMIT 5, 10``).  ``INSERT INTO t VALUES (``, ``UPDATE t SET a`` and ``FOR UPDATE`` are no alias."""
        t = tok(k)
        if t is None or t.kind != "word":
            return False
        after = tok(k + 1)
        if after is None:
            follows = True
        elif after.kind == "punct":
            follows = not t.literal_next and after.value in (",", ")", ";")
        else:
            follows = after.kind == "word" and after.value in SQL_TABLE_ALIAS_FOLLOWERS
        return follows and ((alias_ok is not None and t.value in alias_ok) or t.value in SQL_ALIAS_STOP_WORDS)

    def ends_list(k: int) -> bool:
        """A word that ends a FROM or USING list: the shared list-end words (cut down to the reserved ones for SQL Server), and for SQL Server
        ``USING (columns)`` of a join, which a table alias with a column list never is there."""
        t = tok(k)
        return t is not None and t.kind == "word" and ((t.value in LIST_END_WORDS and not alias_here(k)) or (tsql and t.value == "USING" and is_punct(tok(k + 1), "(")))

    # Parenthesis depth of each token (a parenthesis has the depth outside it)
    depth_at: list[int] = []
    depth = 0
    for t in tokens:
        if t.kind == "punct" and t.value == ")":
            depth -= 1
        depth_at.append(depth)
        if t.kind == "punct" and t.value == "(":
            depth += 1
    # The index of the parenthesis closing each `(` (-1: never closed) and of the first `;` from each token on.
    # Looked up instead of scanned for, so a text of many parentheses is read in linear time.
    match_of = [-1] * count
    unclosed: list[int] = []
    for i, t in enumerate(tokens):
        if t.kind == "punct":
            if t.value == "(":
                unclosed.append(i)
            elif t.value == ")" and unclosed:
                match_of[unclosed.pop()] = i
    next_semicolon = [_INFINITY] * (count + 1)
    for k in range(count - 1, -1, -1):
        t = tokens[k]
        next_semicolon[k] = k if t.kind == "punct" and t.value == ";" else next_semicolon[k + 1]

    # CTE names: WITH [RECURSIVE] name [ (columns) ] AS [[NOT] MATERIALIZED] ( ... ) [, name ...].  Only the names a WITH
    # list defines: `WINDOW w AS (...)`, `CREATE TABLE t AS (...)` and `t AS x(...)` define no table.  A CTE stands for a table
    # only until the end of the parentheses (or the statement) it is defined in
    # `start` is where the name begins to stand for the CTE; `from_` where its definition begins (a reference between them is the CTE naming itself)
    ctes: list[list] = []  # [name, start, end, from_]
    defined: set[int] = set()
    # A column alias list was written: `WITH x(a, b) AS (...)`, `t AS x(a, b)`, `(SELECT ...) AS x(a, b)`
    alias_lists = False
    for i in range(count):
        if not is_word_at(i, "WITH"):
            continue
        j = i + 1
        recursive = False
        if is_word_at(j, "RECURSIVE"):
            recursive = True
            j += 1
        while True:
            if not is_name(tok(j)):
                break
            name_at = j
            j += 1
            columns = False
            if is_punct(tok(j), "("):
                if match_of[j] < 0:
                    break
                j = match_of[j] + 1
                columns = True
            if not is_word_at(j, "AS"):
                break
            j += 1
            if is_word_at(j, "NOT"):
                j += 1
            if is_word_at(j, "MATERIALIZED"):
                j += 1
            if not is_punct(tok(j), "("):
                break
            # A CTE stands for itself inside its own body under WITH RECURSIVE, in SQL Server (which has no keyword) and in SQLite (which reads every self-reference as a
            # recursion). In PostgreSQL and MySQL without RECURSIVE its name is in scope only AFTER its body, and inside it still names the real table
            # (`WITH secret AS (SELECT * FROM secret) SELECT * FROM secret` reads the table twice, verified on PostgreSQL 17 and MySQL 8.4).
            # Names match exactly, case included (MySQL's CTE names are case-sensitive: `WITH Secret AS (...) SELECT * FROM secret` reads the table).
            own = recursive or tsql or dialect == "sqlite"
            ctes.append([tokens[name_at].raw, name_at if own or match_of[j] < 0 else match_of[j] + 1, count, name_at])
            defined.add(name_at)
            if columns:
                alias_lists = True
            if match_of[j] < 0:
                break
            j = match_of[j] + 1
            if not is_punct(tok(j), ","):
                break
            j += 1
    # A CTE ends at the first `;` or the `)` that closes the parentheses it is in
    open_ctes: list[list] = []
    cte_at = {c[1]: c for c in ctes}
    for k, t in enumerate(tokens):
        if t.kind == "punct" and t.value == ";":
            for c in open_ctes:
                c[2] = k
            open_ctes.clear()
        elif t.kind == "punct" and t.value == ")":
            while open_ctes and depth_at[open_ctes[-1][3]] > depth_at[k]:
                open_ctes.pop()[2] = k
        cte = cte_at.get(k)
        if cte is not None:
            # A definition that ends right where its scope would begin (`(WITH a AS (...))`) has no scope
            if (t.kind == "punct" and t.value == ")") or (t.kind == "punct" and t.value == ";"):
                cte[2] = k
            else:
                open_ctes.append(cte)
    # Per name, the stretches (start, end) it stands for a CTE in, merged and sorted, for a binary search
    cte_ranges: dict[str, list[list[int]]] = {}
    for name, start, end, _from in sorted(ctes, key=lambda c: c[1]):
        if end <= start:
            continue
        ranges = cte_ranges.setdefault(name, [])
        if ranges and start < ranges[-1][1]:
            ranges[-1][1] = max(ranges[-1][1], end)
        else:
            ranges.append([start, end])

    def is_cte(name: str, at: int) -> bool:
        ranges = cte_ranges.get(name)
        if not ranges:
            return False
        lo = 0
        hi = len(ranges) - 1
        while lo < hi:
            mid = (lo + hi + 1) >> 1
            if ranges[mid][0] <= at:
                lo = mid
            else:
                hi = mid - 1
        return ranges[lo][0] <= at < ranges[lo][1]

    # A reference to a CTE's own name between its name and the end of its body, where it is no CTE (the real table of PostgreSQL and MySQL): the object is soft
    ctes_by_name: dict[str, list[list]] = {}
    for c in ctes:
        ctes_by_name.setdefault(c[0], []).append(c)

    def in_own_body(name: str, at: int) -> bool:
        return any(c[3] < at < c[1] for c in ctes_by_name.get(name, ()))

    def add_object(name: str, at: int) -> None:
        """A table the text reads: counted as an object unless a CTE of this name is in scope there."""
        if is_cte(name, at):
            return
        objects.append(name)
        (soft_names if in_own_body(name, at) else hard_names).add(name)

    objects: list[str] = []
    row_names: set[str] = {ascii_lower(c[0]) for c in ctes}
    soft_names: set[str] = set()
    hard_names: set[str] = set()
    in_tables: list[int] = []
    openers: list[str | None] = []
    # Where the last FROM or USING list scan stopped, and the depth it ran at: a list that starts inside it,
    # at the same depth, would walk the same tokens again to the same end, so it only reads its first item.
    # This (not any one keyword in SQL_LIST_END_WORDS) is what keeps the walk linear: no token is scanned twice.
    list_end = 0
    list_depth = -1
    # Per parenthesis depth, a JOIN was read and its `ON` or `USING (columns)` has not come yet
    join_pending: dict[int, bool] = {}
    # The first word of the statement the walk is in
    statement_first: str | None = None

    def read_name(start: int) -> tuple[str, int] | None:
        """A dotted name; ``..`` is an empty part (``db..table``, SQL Server's default schema).  A SQL Server temporary table is a name
        too: ``#local`` (this session only) and ``##global`` (every session can read it: refused on a source that restricts objects,
        since no pattern can say whose it is), written as the two or one ``#`` and the name right behind them."""
        nonlocal undetermined
        first = start
        hashes = ""
        if is_punct(tok(start), "#"):
            hash2 = tok(start + 1)
            second = is_punct(hash2, "#") and hash2.start == tokens[start].end  # type: ignore[union-attr]
            first = start + (2 if second else 1)
            hashes = "##" if second else "#"
            named = tok(first)
            if not is_name(named) or named.start != tokens[first - 1].end:  # type: ignore[union-attr]
                return None
            if second:
                undetermined = True
        if not is_name(tok(first)):
            return None
        parts = [hashes + tokens[first].raw]
        # `[##secret]` is the same global temporary table as `##secret`
        if parts[0].startswith("##"):
            undetermined = True
        k = first + 1
        # A name has at most a few parts; a longer chain is not read on, so keywords in it cannot make this quadratic
        while is_punct(tok(k), ".") and len(parts) < MAX_NAME_PARTS:
            if is_name(tok(k + 1)):
                parts.append(tokens[k + 1].raw)
                k += 2
            elif is_punct(tok(k + 1), "."):
                parts.append("")
                k += 1
            else:
                break
        return ".".join(parts), k

    def unreadable_target(k: int) -> None:
        """Where a table is named but what stands there is no name the walk can read (``FROM ..t``, ``INTO .t``, ``FROM @tv``: SQL Server reads a
        name that starts with dots, and a table variable): the objects cannot be told."""
        nonlocal undetermined
        u = tok(k)
        if u is not None and u.kind == "punct" and (u.value == "." or u.value == "@"):
            undetermined = True

    def read_alias(k: int) -> int:
        """An alias ``[AS] alias`` at ``k`` (a table's, or a derived table's, whose row it names), and a column alias
        list after it (``AS x(a, b)``: it renames columns, so a mask by column name cannot see which column is which).
        Returns the index after."""
        nonlocal alias_lists
        named = False
        t = tok(k)
        if t is not None and t.kind == "word" and t.value == "AS":
            n = tok(k + 1)
            if is_name(n):
                row_names.add(ascii_lower(n.raw))  # type: ignore[union-attr]
                defined.add(k + 1)
                named = True
            k += 2
        elif t is not None and t.kind == "word" and (alias_here(k) or (t.value not in CLAUSE_WORDS and not ends_list(k) and t.value not in SQL_ALIAS_STOP_WORDS)):
            row_names.add(ascii_lower(t.raw))
            defined.add(k)
            k += 1
            named = True
        if named and is_punct(tok(k), "("):
            alias_lists = True
        return k

    def read_table(k: int, in_list: bool) -> int:
        """A table (with its alias) at ``k``; in a FROM or USING list ``f(...)`` is a function, not a table.  Returns the index after it."""
        t = tok(k)
        if t is not None and t.kind == "word" and (t.value == "ONLY" or t.value == "LATERAL"):
            k += 1
        t = tok(k)
        # A reserved clause word is no table name (`FROM WHERE`, `SELECT apply FROM t`): a table with such a name is written quoted, and where one stands the
        # text is read by no database that way: refused. A clause word this dialect does not reserve IS a name here (`FROM option`).
        if t is not None and t.kind == "word" and (t.value in CLAUSE_WORDS or t.value in LIST_END_WORDS):
            if alias_ok is not None and t.value in alias_ok and not is_punct(tok(k + 1), "("):
                pass  # read below as the table it names
            elif not ((alias_ok is not None and t.value in alias_ok) or tsql):
                unfollowable(f"the clause word {t.raw.upper()} where a table name stands (write a table of that name quoted)")
                return k
            else:
                return k
        name = read_name(k)
        if name is None:
            unreadable_target(k)
        if name is not None and in_list and is_punct(tok(name[1]), "(") and ascii_lower(name[0].rsplit(".", 1)[-1]) in SQL_TABLE_REFERENCING_FUNCTIONS:
            unfollowable(name[0].rsplit(".", 1)[-1].upper())
        if name is None or (in_list and is_punct(tok(name[1]), "(")):
            return k
        add_object(name[0], k)
        row_names.add(ascii_lower(name[0].rsplit(".", 1)[-1]))
        for d in range(k, name[1]):
            defined.add(d)
        return read_alias(name[1])

    def read_item(k: int, in_list: bool, level: int) -> int:
        """An item of a FROM, USING or JOIN list at ``k``: a table, a function, a subquery (read by the walk; its alias
        names a row) or a parenthesised table list (``(a, b)``, ``(a)``, ``((a JOIN b ON ...))``), whose tables are read
        like the ones outside.  Returns the index after it.  A list nested deeper than MAX_TABLE_LIST_LEVELS or one that
        holds nothing readable cannot be told, so the walk says so (``undetermined``) and the object check refuses the query."""
        nonlocal undetermined
        t = tok(k)
        if t is not None and t.kind == "word" and (t.value == "ONLY" or t.value == "LATERAL"):
            k += 1
        # `{ OJ a LEFT OUTER JOIN b ON ... }` (ODBC escape): a shape this walk does not read
        if is_punct(tok(k), "{"):
            unfollowable("an ODBC escape (`{ OJ ... }`)")
            return k
        if not is_punct(tok(k), "("):
            return read_table(k, in_list)
        close = match_of[k]
        # Never closed, or a `;` inside: the list ends there (the scan that calls this stops at it), and what the parenthesis held was not read
        if close < 0 or next_semicolon[k] < close:
            unfollowable("an unclosed parenthesis in a table list")
            return k
        if level >= MAX_TABLE_LIST_LEVELS:
            undetermined = True
            return close + 1
        inner = k + 1
        while is_punct(tok(inner), "("):
            inner += 1
        first = tok(inner)
        if first is not None and first.kind == "word" and first.value in SQL_SUBQUERY_STARTS:
            return read_alias(close + 1)
        if first is None or (first.kind == "punct" and first.value in (")", ",", ";")):
            undetermined = True
            return close + 1
        # A table list: every item between the parentheses, separated by commas at this level
        m = k + 1
        while True:
            m = read_item(m, True, level + 1)
            comma = -1
            while m < close:
                u = tokens[m]
                if u.kind == "punct" and u.value == "(":
                    if match_of[m] < 0:
                        break
                    m = match_of[m]
                elif u.kind == "punct" and u.value == ",":
                    comma = m
                    break
                m += 1
            if comma < 0:
                break
            m = comma + 1
        return read_alias(close + 1)

    def skip_words(k: int, words: frozenset[str] | set[str]) -> int:
        for _ in range(8):
            w = word_at(k)
            if w is None or w not in words:
                break
            k += 1
        return k

    def skip_parens(k: int) -> int:
        """The index after the parentheses opening at ``k`` (``TOP (10)``, ``VACUUM (FULL)``); ``k`` when none open there."""
        return match_of[k] + 1 if is_punct(tok(k), "(") and match_of[k] >= 0 else k

    def add_target(k: int) -> int:
        """A table that a statement writes, locks, grants on or drops: counted as an object like one it reads.  -1 when none stands at ``k``."""
        word = word_at(k)
        if word is not None and (word in NOT_A_TARGET or word in SQL_STATEMENT_VERBS or word in CLAUSE_WORDS or word in LIST_END_WORDS):
            return -1
        name = read_name(k)
        if name is None:
            unreadable_target(k)
            return -1
        add_object(name[0], k)
        row_names.add(ascii_lower(name[0].rsplit(".", 1)[-1]))
        for d in range(k, name[1]):
            defined.add(d)
        return name[1]

    def add_targets(k: int) -> bool:
        """``a, b, c`` (TRUNCATE, DROP TABLE, LOCK): every name; the words after one (``RESTART IDENTITY``, ``READ``) are skipped up to the comma."""
        any_target = False
        for _ in range(64):
            nxt = add_target(skip_words(k, SQL_TARGET_MODIFIERS))
            if nxt < 0:
                break
            any_target = True
            k = nxt
            m = 0
            while m < 3:
                t = tok(k)
                if t is None or t.kind != "word" or t.value in CLAUSE_WORDS or ends_list(k):
                    break
                k += 1
                m += 1
            if not is_punct(tok(k), ","):
                break
            k += 1
        return any_target

    def delete_names_from(k: int) -> bool:
        """Whether ``DELETE`` is followed by a list of names and then ``FROM`` (``DELETE t1, t2 FROM t1 JOIN t2 ON ...``)."""
        for _ in range(16):
            name = None if is_word_at(k, "FROM") else read_name(k)
            if name is None:
                return False
            k = name[1]
            if is_word_at(k, "FROM"):
                return True
            if not is_punct(tok(k), ","):
                return False
            k += 1
        return False

    def write_targets(i: int, start: bool) -> None:
        """The tables a statement writes, from the word that starts it (or, for the data statements, anywhere: SQL Server runs a
        second statement without a ``;``)."""
        nonlocal undetermined
        value = tokens[i].value
        prev = tok(i - 1)

        def found(ok: bool) -> None:
            nonlocal undetermined
            if not ok and (start or tsql):
                undetermined = True

        if value in ("DELETE", "INSERT", "REPLACE", "MERGE", "TRUNCATE"):
            # `REPLACE(a, b, c)`; `ON DELETE CASCADE`; `BEFORE INSERT ON t`; `CREATE OR REPLACE VIEW` (an `INSERT OR REPLACE` names its table at the INSERT)
            if is_punct(tok(i + 1), "(") or (prev is not None and prev.kind == "word" and prev.value in SQL_ACTION_BEFORE):
                return
            # `GRANT SELECT, INSERT ON t TO x`: the privileges, no statement
            if statement_first in ("GRANT", "REVOKE", "DENY"):
                return
            if value == "REPLACE" and word_at(i - 1) == "OR":
                return
            # MySQL and SQL Server `DELETE t1[, t2] FROM t1 JOIN t2 ...`: the names before FROM are tables or aliases of the FROM list, read there
            if value == "DELETE" and delete_names_from(i + 1):
                return
            k = skip_words(i + 1, SQL_TARGET_MODIFIERS)
            if word_at(k) == "TOP":
                k = skip_words(skip_parens(k + 1), SQL_TARGET_MODIFIERS)
            found(add_targets(k) if value == "TRUNCATE" else add_target(k) >= 0)
            return
        if value == "UPDATE":
            if prev is not None and prev.kind == "word" and prev.value in SQL_ACTION_BEFORE:
                return
            if is_punct(tok(i + 1), "("):
                return
            # MySQL's `UPDATE a, b SET ...` writes both; SQL Server's `UPDATE TOP (n) t SET ...`
            k = skip_words(i + 1, SQL_TARGET_MODIFIERS)
            if word_at(k) == "TOP":
                k = skip_words(skip_parens(k + 1), SQL_TARGET_MODIFIERS)
            found(add_targets(k))
            return
        if value == "PARTITION":
            # ALTER TABLE a ATTACH PARTITION secret FOR VALUES ...
            if word_at(i - 1) == "ATTACH" or word_at(i - 1) == "DETACH":
                add_target(i + 1)
            return
        if value == "COPY":
            if start and not is_punct(tok(i + 1), "("):
                found(add_target(i + 1) >= 0)
            return
        if value == "LOCK":
            if start:
                found(add_targets(skip_words(i + 1, SQL_TARGET_MODIFIERS)))
            return
        if value == "HANDLER":
            if start:
                found(add_target(i + 1) >= 0)
            return
        if value in ("VACUUM", "ANALYZE", "CLUSTER", "REINDEX"):
            if not start:
                return
            k = i + 1
            for _ in range(6):
                nxt = skip_words(skip_parens(k), SQL_MAINTENANCE_OPTIONS)
                if nxt == k:
                    break
                k = nxt
            if value == "REINDEX" and (word_at(k) or "") in ("INDEX", "SCHEMA", "DATABASE", "SYSTEM"):
                undetermined = True
                return
            found(add_target(k) >= 0)
            return
        if value in ("GRANT", "REVOKE", "DENY"):
            if not start and (word_at(i + 1) or "") not in SQL_PRIVILEGE_WORDS:
                return
            on = -1
            k = i + 1
            n = 0
            while k < count and n < 64 and not is_punct(tokens[k], ";"):
                if word_at(k) == "ON":
                    on = k
                    break
                k += 1
                n += 1
            k = -1 if on < 0 else skip_words(on + 1, _TABLE_ONLY)
            if k < 0 or (word_at(k) or "") in SQL_GRANT_NOT_TABLE or is_punct(tok(k), ":"):
                undetermined = True
                return
            if not add_targets(k):
                undetermined = True
            return
        if value == "RENAME":
            # ALTER TABLE a RENAME TO b; RENAME TABLE a TO b, c TO d
            if word_at(i + 1) == "TO" or word_at(i + 1) == "AS":
                add_target(i + 2)
                return
            if not start:
                return
            k = skip_words(i + 1, _TABLE_ONLY)
            any_rename = False
            for _ in range(64):
                a = add_target(k)
                if a < 0 or word_at(a) != "TO":
                    break
                any_rename = True
                b = add_target(a + 1)
                if b < 0:
                    break
                k = b
                if not is_punct(tok(k), ","):
                    break
                k += 1
            found(any_rename)
            return
        if value == "COMMENT":
            if not start:
                return
            kind = word_at(i + 2)
            if word_at(i + 1) != "ON":
                found(False)
                return
            if kind == "COLUMN":
                name = read_name(i + 3)
                parts = name[0].split(".") if name else []
                if len(parts) < 2:
                    found(False)
                    return
                objects.append(".".join(parts[:-1]))
                return
            found(kind in ("TABLE", "VIEW", "MATERIALIZED", "FOREIGN") and add_target(skip_words(i + 2, _COMMENT_TYPES)) >= 0)
            return
        if value in ("DROP", "ALTER", "CREATE"):
            # `SHOW CREATE TABLE t` reads the table t; the other objects it shows (`PROCEDURE`, `EVENT`, ...) are not told
            if value == "CREATE" and word_at(i - 1) == "SHOW":
                if word_at(i + 1) == "TABLE" or word_at(i + 1) == "VIEW":
                    add_target(i + 2)
                else:
                    undetermined = True
                return
            # The first kind of object named within a few words: `CREATE OR REPLACE VIEW`, `CREATE UNIQUE INDEX`, `DROP TABLE IF EXISTS`
            kind = None
            at = -1
            k = i + 1
            n = 0
            while k < count and n < 12:
                if is_punct(tokens[k], ";") or is_punct(tokens[k], "("):
                    break
                w = word_at(k)
                if w is not None and w in SQL_DDL_TYPES:
                    kind = w
                    at = k
                    break
                k += 1
                n += 1
            if kind == "TABLE" or kind == "VIEW":
                found(add_targets(at + 1) if value == "DROP" else add_target(skip_words(at + 1, SQL_TARGET_MODIFIERS)) >= 0)
            elif kind == "INDEX":
                on = -1
                k = at + 1
                n = 0
                while k < count and n < 24 and not is_punct(tokens[k], ";"):
                    if word_at(k) == "ON":
                        on = k
                        break
                    k += 1
                    n += 1
                found(on >= 0 and add_target(skip_words(on + 1, SQL_TARGET_MODIFIERS)) >= 0)
            else:
                found(False)
            return

    for i in range(count):
        t = tokens[i]
        if t.kind == "punct":
            if t.value == "(":
                prev = tok(i - 1)
                openers.append(prev.value if prev is not None and prev.kind == "word" else None)
                join_pending[depth_at[i] + 1] = False
                continue
            if t.value == ";":
                join_pending.clear()
                continue
            if t.value == ")":
                if openers:
                    openers.pop()
                continue
        # A function that takes a TABLE as its argument (SQL Server `CONTAINSTABLE(secret, ...)`): the walk does not read its argument as a table
        if is_name(t) and is_punct(tok(i + 1), "(") and not is_punct(tok(i - 1), ".") and ascii_lower(t.raw) in SQL_TABLE_REFERENCING_FUNCTIONS:
            unfollowable(t.raw.upper())
        if t.kind != "word":
            continue
        prev = tok(i - 1)
        statement_start = i == 0 or is_punct(prev, ";")
        if statement_start:
            statement_first = t.value
        if statement_start and t.value not in SQL_KNOWN_STATEMENT_WORDS:
            undetermined = True
        write_targets(i, statement_start)
        # `TRUNCATE a CASCADE`, `DROP TABLE a CASCADE` reach the tables that depend on a: no pattern can tell which
        if (
            t.value == "CASCADE"
            and (statement_first or "") in SQL_CASCADE_STATEMENTS
            and not (prev is not None and prev.kind == "word" and prev.value in SQL_ACTION_BEFORE_CASCADE)
        ):
            undetermined = True
        if statement_start and (t.value == "DESCRIBE" or t.value == "DESC" or t.value == "EXPLAIN"):
            nxt = tok(i + 1)
            if is_name(nxt) and not (nxt.kind == "word" and nxt.value in SQL_EXPLAIN_WORDS):  # type: ignore[union-attr]
                read_table(i + 1, False)
            continue
        if t.value == "FROM" or t.value == "USING":
            if t.value == "FROM" and (openers[-1] if openers else "") in SQL_FROM_FUNCTIONS:
                continue
            # REVOKE ... FROM <grantee>: a role, no table
            if t.value == "FROM" and (statement_first == "REVOKE" or statement_first == "DENY"):
                continue
            # SQLite reads `FROM 'secret'` as the table secret, and a string is no token of this walk: no table can be told
            if t.string_next and t.value == "FROM":
                undetermined = True
            # `JOIN b USING (id)`: the columns of a join, no table list (a USING without a JOIN before it, `DELETE ... USING a, b` or
            # `MERGE ... USING s`, names tables)
            if t.value == "USING" and join_pending.get(depth_at[i]):
                join_pending[depth_at[i]] = False
                continue
            # Every item of the list: a table, a subquery or a function, up to the next `,` at this depth
            k = i + 1
            if i < list_end and depth_at[i] == list_depth:
                read_item(k, True, 0)
                continue
            while True:
                k = read_item(k, True, 0)
                nxt_k = -1
                while k < count:
                    u = tokens[k]
                    if u.kind == "punct" and u.value == "(":
                        # Skip the parentheses; a `;` inside them (or no closing one) ends the list
                        if match_of[k] < 0 or next_semicolon[k] < match_of[k]:
                            break
                        k = match_of[k]
                    elif u.kind == "punct" and (u.value == ")" or u.value == ";"):
                        break
                    elif u.kind == "punct" and u.value == ",":
                        if u.string_next:
                            undetermined = True
                        nxt_k = k + 1
                        break
                    elif ends_list(k):
                        # SQL Server: `FROM t FOR SYSTEM_TIME ALL, secret` goes on after the temporal clause
                        if u.value == "FOR" and is_word_at(k + 1, "SYSTEM_TIME"):
                            k += 1
                            continue
                        # A clause word straight before a `,` (no literal: `LIMIT 5, 10`) is an alias this reading reserves but another version or dialect may not
                        # (`FROM a option, secret`): the list goes on, so no table after it is missed
                        if is_punct(tok(k + 1), ",") and not u.literal_next:
                            k += 1
                            continue
                        break
                    k += 1
                if nxt_k < 0:
                    break
                k = nxt_k
            list_end = k
            list_depth = depth_at[i]
            continue
        # `x IN users`, `x NOT IN main."users"` (SQLite): `IN` followed by a name that is no list reads that TABLE. A string (`IN 'users'`) is read as a table name
        # too and cannot be told here. Other databases have no such form; the words that follow `IN` there (`IN BOOLEAN MODE`, `IN SHARE MODE`) are no table.
        if t.value == "IN" and statement_first != "SHOW" and not is_punct(tok(i - 1), "."):
            nxt = tok(i + 1)
            if t.string_next:
                unfollowable("`IN` followed by a string (SQLite reads it as a table name)")
            elif is_name(nxt) and not (nxt.kind == "word" and nxt.value in SQL_IN_NOT_A_TABLE) and not is_punct(tok(i + 2), "("):  # type: ignore[union-attr]
                if add_target(i + 1) >= 0:
                    in_tables.append(i)
            continue
        # `SHOW COLUMNS IN users` names a table as `FROM` does
        if t.value == "IN" and statement_first == "SHOW" and (word_at(i - 1) or "") in ("COLUMNS", "FIELDS", "INDEX", "INDEXES", "KEYS"):
            read_table(i + 1, False)
            continue
        # UPDATE is read by write_targets (its modifiers, `FOR UPDATE`); `DROP TABLE IF EXISTS x` names x
        if t.value == "UPDATE":
            continue
        # A foreign key reads the table it references to check its rows
        if t.value == "REFERENCES":
            read_table(i + 1, False)
            continue
        if t.value == "ON" and join_pending.get(depth_at[i]):
            join_pending[depth_at[i]] = False
            continue
        # `SELECT STRAIGHT_JOIN a`, `SELECT apply FROM t`: a select modifier and a column, no join
        if t.value == "STRAIGHT_JOIN" and (word_at(i - 1) or "") in SQL_SELECT_MODIFIERS:
            continue
        if t.value == "APPLY" and not (word_at(i - 1) == "CROSS" or word_at(i - 1) == "OUTER"):
            continue
        if t.value == "JOIN" or t.value == "STRAIGHT_JOIN":
            join_pending[depth_at[i]] = True
        if t.value == "JOIN" or t.value == "STRAIGHT_JOIN" or t.value == "APPLY":
            if t.string_next:
                undetermined = True
            read_item(i + 1, True, 0)
            continue
        # SHOW TABLE STATUS: `TABLE` there is no table keyword
        if t.value == "TABLE" and statement_first == "SHOW":
            continue
        if t.value in SQL_OBJECT_KEYWORDS:
            read_table(skip_words(i + 1, SQL_TARGET_MODIFIERS) if t.value == "TABLE" else i + 1, False)
    soft = {n for n in soft_names if n not in hard_names}
    return SqlObjectWalk(list(dict.fromkeys(objects)), row_names, defined, undetermined, alias_lists, soft, in_tables, construct)


_TABLE_ONLY = frozenset({"TABLE"})
_COMMENT_TYPES = frozenset({"TABLE", "VIEW", "MATERIALIZED", "FOREIGN"})
