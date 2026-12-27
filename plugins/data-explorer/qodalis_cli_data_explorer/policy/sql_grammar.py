"""THE RECOGNISER of restricted SQL sources (``allowed_objects``, or masks and drops in ``strict`` masking).

The rule: a text is accepted only if ALL of it is read by the small positive grammar below.  A construct the grammar does not model is
not skipped: the text is refused, with the first construct it could not follow and the form that is accepted.  The grammar is a
recursive-descent parser over the tokens of ONE reading of the text (see :func:`sql_readings_for`); the caller runs it under every
reading of the source's dialect and accepts a text only when every reading accepts it.  The parser keeps facts (objects, column
mentions, ``*`` items, bare names, positional references, JSON operators); ``sql_restricted.py`` judges them against the source's rules.

Linear: every token is consumed once; the only look-ahead is bounded by ``MAX_DEPTH``.  Nesting deeper than ``MAX_DEPTH`` is refused
(an explicit depth counter: the parser never leans on the interpreter's recursion limit).
"""

from __future__ import annotations

import re
from typing import Any, Callable

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower, utf16_offset

from .sql_lexer import SqlToken

GrammarDialect = str  # 'postgres' | 'mssql' | 'mysql' | 'sqlite'

MAX_DEPTH = 64
#: A name with more parts than this (server.database.schema.table) is refused.
MAX_NAME_PARTS_FOLLOWED = 3

# ── Facts ────────────────────────────────────────────────────────────


class NamePart:
    """One part of a name: the text without quotes, and whether it was quoted."""

    __slots__ = ("text", "quoted")

    def __init__(self, text: str, quoted: bool) -> None:
        self.text = text
        self.quoted = quoted


class ObjectRef:
    """A table, view or other relation the text reads or writes (never a CTE of the text); ``at``: the index of its first token."""

    __slots__ = ("parts", "at")

    def __init__(self, parts: list[NamePart], at: int) -> None:
        self.parts = parts
        self.at = at


class Scope:
    __slots__ = ("rows", "parent")

    def __init__(self, parent: "Scope | None" = None) -> None:
        self.rows: set[str] = set()
        self.parent = parent

    def has(self, name: str) -> bool:
        s: Scope | None = self
        while s is not None:
            if name in s.rows:
                return True
            s = s.parent
        return False


class Mention:
    """A mention of a column by name (a bare name, or the last part of a dotted one).  ``plain``: a plain item of the outermost select
    (decided when the statement ends); ``clause``: where it stands; ``use``: how it was used (``column``, ``qualifier``, ``field``, ``alias``);
    ``qual``: the name written right before it and a dot, and ``scope`` the scope it was written in."""

    __slots__ = ("name", "plain", "at", "clause", "use", "qual", "scope")

    def __init__(self, name: str, plain: bool, at: int, clause: str, use: str | None = None) -> None:
        self.name = name
        self.plain = plain
        self.at = at
        self.clause = clause
        self.use = use
        self.qual: str | None = None
        self.scope: Scope | None = None


class StarFact:
    """A ``*`` or ``alias.*``: ``plain`` a complete plain item of the outermost select; ``exempt``: allowed anywhere."""

    __slots__ = ("at", "plain", "exempt", "text")

    def __init__(self, at: int, plain: bool, exempt: bool, text: str) -> None:
        self.at = at
        self.plain = plain
        self.exempt = exempt
        self.text = text


class BareRef:
    """A bare name used as a value: a column, or (when it names a table or alias of the scope) a whole row."""

    __slots__ = ("name", "at", "scope")

    def __init__(self, name: str, at: int, scope: Scope) -> None:
        self.name = name
        self.at = at
        self.scope = scope


class SelectItemInfo:
    __slots__ = ("kind", "mention")

    def __init__(self, kind: str, mention: Mention | None = None) -> None:
        self.kind = kind
        self.mention = mention


class SelectInfo:
    __slots__ = ("items",)

    def __init__(self) -> None:
        self.items: list[SelectItemInfo] = []


class Positional:
    """``ORDER BY 2``, ``GROUP BY 2``: ``n`` is the number as JavaScript reads it (a float)."""

    __slots__ = ("kind", "n", "at", "select")

    def __init__(self, kind: str, n: float, at: int, select: SelectInfo | None) -> None:
        self.kind = kind
        self.n = n
        self.at = at
        self.select = select


class JsonFact:
    __slots__ = ("at", "what")

    def __init__(self, at: int, what: str) -> None:
        self.at = at
        self.what = what


class Recognition:
    """What a text that parsed completely holds."""

    ok = True
    unmodelled = False

    def __init__(self, objects: list[ObjectRef], mentions: list[Mention], stars: list[StarFact], bare_refs: list[BareRef], qualifiers: list[BareRef],
                 naturals: list[int], alias_lists: list[int], positionals: list[Positional], json: list[JsonFact], write: bool, set_operation: bool) -> None:
        self.objects = objects
        self.mentions = mentions
        self.stars = stars
        self.bare_refs = bare_refs
        #: Names written before a dot (a table, alias or schema; a masked column used as a qualifier when it names none of the scope).
        self.qualifiers = qualifiers
        #: The indices of ``NATURAL`` joins.
        self.naturals = naturals
        #: The indices of the column lists of CTEs (``WITH x(a, b) AS``): they rename columns.
        self.alias_lists = alias_lists
        self.positionals = positionals
        self.json = json
        #: The text writes (INSERT, UPDATE, DELETE).
        self.write = write
        #: Whether a set operation stands at the top level of the statement.
        self.set_operation = set_operation


class Refusal:
    """A text the grammar does not follow: ``error`` names the construct and the accepted form; ``unmodelled``: the statement does not
    start with a word this grammar models (the caller may fall back)."""

    ok = False

    def __init__(self, error: str, unmodelled: bool = False, internal: bool = False) -> None:
        self.error = error
        self.unmodelled = unmodelled
        #: The recogniser failed on a reason of its own (a bug, a nesting no counter caught): the text is refused all the same.
        self.internal = internal


# ── Words ────────────────────────────────────────────────────────────

#: Structural words: never an unquoted alias, name or operand (unless the dialect lists them in ``BARE_ALIAS_OK``).
STRUCTURAL: frozenset[str] = frozenset([
    "SELECT", "FROM", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "FETCH", "FOR", "UNION", "INTERSECT", "EXCEPT", "MINUS", "JOIN", "INNER",
    "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "ON", "USING", "WINDOW", "QUALIFY", "RETURNING", "INTO", "WITH", "VALUES", "SET", "AS", "AND", "OR", "NOT",
    "IS", "IN", "LIKE", "ILIKE", "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END", "ESCAPE", "COLLATE", "OVER", "FILTER", "WITHIN", "OUTER", "APPLY", "PIVOT",
    "UNPIVOT", "OPTION", "TABLESAMPLE", "LATERAL", "STRAIGHT_JOIN", "DISTINCT", "ALL", "ANY", "SOME", "EXISTS", "ASC", "DESC", "XOR", "ONLY", "TABLE", "DEFAULT",
])

#: The reserved words of SQL Server (Microsoft list): the only structural words there (the others are names: ``SELECT 1 limit``).
TSQL_RESERVED: frozenset[str] = frozenset([
    "ADD", "ALL", "ALTER", "AND", "ANY", "AS", "ASC", "AUTHORIZATION", "BACKUP", "BEGIN", "BETWEEN", "BREAK", "BROWSE", "BULK", "BY", "CASCADE",
    "CASE", "CHECK", "CHECKPOINT", "CLOSE", "CLUSTERED", "COALESCE", "COLLATE", "COLUMN", "COMMIT", "COMPUTE", "CONSTRAINT", "CONTAINS",
    "CONTAINSTABLE", "CONTINUE", "CONVERT", "CREATE", "CROSS", "CURRENT", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "CURRENT_USER",
    "CURSOR", "DATABASE", "DBCC", "DEALLOCATE", "DECLARE", "DEFAULT", "DELETE", "DENY", "DESC", "DISTINCT", "DISTRIBUTED", "DOUBLE", "DROP",
    "ELSE", "END", "ERRLVL", "ESCAPE", "EXCEPT", "EXEC", "EXECUTE", "EXISTS", "EXIT", "EXTERNAL", "FETCH", "FILE", "FILLFACTOR", "FOR", "FOREIGN",
    "FREETEXT", "FREETEXTTABLE", "FROM", "FULL", "FUNCTION", "GOTO", "GRANT", "GROUP", "HAVING", "HOLDLOCK", "IDENTITY", "IDENTITY_INSERT",
    "IDENTITYCOL", "IF", "IN", "INDEX", "INNER", "INSERT", "INTERSECT", "INTO", "IS", "JOIN", "KEY", "KILL", "LEFT", "LIKE", "LINENO", "MERGE",
    "NATIONAL", "NOCHECK", "NONCLUSTERED", "NOT", "NULL", "NULLIF", "OF", "OFF", "OFFSETS", "ON", "OPEN", "OPENDATASOURCE", "OPENQUERY",
    "OPENROWSET", "OPENXML", "OPTION", "OR", "ORDER", "OUTER", "OVER", "PERCENT", "PIVOT", "PLAN", "PRECISION", "PRIMARY", "PRINT", "PROC",
    "PROCEDURE", "PUBLIC", "RAISERROR", "READ", "READTEXT", "RECONFIGURE", "REFERENCES", "REPLICATION", "RESTORE", "RESTRICT", "RETURN",
    "REVERT", "REVOKE", "RIGHT", "ROLLBACK", "ROWCOUNT", "ROWGUIDCOL", "RULE", "SAVE", "SCHEMA", "SECURITYAUDIT", "SELECT", "SESSION_USER",
    "SET", "SETUSER", "SHUTDOWN", "SOME", "STATISTICS", "SYSTEM_USER", "TABLE", "TABLESAMPLE", "TEXTSIZE", "THEN", "TO", "TOP", "TRAN",
    "TRANSACTION", "TRIGGER", "TRUNCATE", "TRY_CONVERT", "TSEQUAL", "UNION", "UNIQUE", "UNPIVOT", "UPDATE", "UPDATETEXT", "USE", "USER",
    "VALUES", "VARYING", "VIEW", "WAITFOR", "WHEN", "WHERE", "WHILE", "WITH", "WRITETEXT",
])

#: The structural words a dialect takes as a BARE table or item alias (live: PostgreSQL 17, MySQL 8.4, SQLite 3, SQL Server 2019 on
#: Azure SQL Edge, ``SELECT 1 FROM t <word>``): the others are reserved there.
BARE_ALIAS_OK: dict[str, frozenset[str]] = {
    "postgres": frozenset(["SET", "VALUES", "OPTION", "QUALIFY"]),
    "mysql": frozenset(["FULL", "OFFSET", "RETURNING"]),
    "sqlite": frozenset(["OFFSET", "WINDOW", "FETCH", "FOR", "TABLESAMPLE", "WITH", "QUALIFY", "OPTION"]),
    "mssql": frozenset(),
}

#: What an unquoted word may be where a value stands although it is structural: constants of the SQL standard.
CONSTANT_WORDS: frozenset[str] = frozenset([
    "NULL", "TRUE", "FALSE", "UNKNOWN", "CURRENT_DATE", "CURRENT_TIME", "CURRENT_TIMESTAMP", "LOCALTIME", "LOCALTIMESTAMP", "CURRENT_USER", "SESSION_USER",
    "USER", "SYSTEM_USER", "CURRENT_CATALOG", "CURRENT_SCHEMA", "CURRENT_ROLE", "DEFAULT",
])

#: The words an engine can read as a COLUMN of that name although SQL takes them for constants, per dialect (live, 2026-12-27): there the grammar reads
#: them as column mentions (a mask rule on that name applies); the other constants stay constants.
COLUMN_WORDS: dict[str, frozenset[str]] = {
    "postgres": frozenset(["UNKNOWN", "VALUE", "VALUES", "CURRENT", "ROW"]),
    "mysql": frozenset(["USER", "SESSION_USER", "SYSTEM_USER", "CURRENT_ROLE", "CURRENT_CATALOG", "CURRENT_SCHEMA", "UNKNOWN", "VALUE", "CURRENT"]),
    "mssql": frozenset(["CURRENT_ROLE", "CURRENT_CATALOG", "UNKNOWN", "TRUE", "FALSE", "LOCALTIME", "LOCALTIMESTAMP", "VALUE", "ROW"]),
    "sqlite": frozenset(["USER", "CURRENT_USER", "SESSION_USER", "SYSTEM_USER", "CURRENT_ROLE", "CURRENT_CATALOG", "CURRENT_SCHEMA", "UNKNOWN", "TRUE", "FALSE", "LOCALTIME", "LOCALTIMESTAMP", "VALUE", "CURRENT", "ROW"]),
}
#: MySQL's typed-literal words (PostgreSQL has all of ``TYPED_LITERAL_WORDS``; SQL Server and SQLite none).
MYSQL_TYPED_LITERALS: frozenset[str] = frozenset(["DATE", "TIME", "TIMESTAMP"])

#: SQL Server table hints, the only ones read: ``WITH (hint, ...)``, or one of them alone in parentheses (live: ``(NOLOCK)`` works,
#: ``(NOLOCK, ROWLOCK)`` does not).  A list, in this order: the message of a refused hint shows the first eight.
TSQL_TABLE_HINTS_LIST: tuple[str, ...] = (
    "NOLOCK", "READUNCOMMITTED", "READCOMMITTED", "READCOMMITTEDLOCK", "REPEATABLEREAD", "SERIALIZABLE", "HOLDLOCK", "UPDLOCK", "XLOCK", "TABLOCK",
    "TABLOCKX", "PAGLOCK", "ROWLOCK", "NOWAIT", "READPAST", "SNAPSHOT", "NOEXPAND", "FORCESEEK", "FORCESCAN", "KEEPIDENTITY", "KEEPDEFAULTS", "IGNORE_CONSTRAINTS",
    "IGNORE_TRIGGERS",
)
TSQL_TABLE_HINTS: frozenset[str] = frozenset(TSQL_TABLE_HINTS_LIST)

OPERATORS: frozenset[str] = frozenset([
    "+", "-", "*", "/", "%", "^", "&", "|", "~", "#", "<", ">", "=", "==", "<>", "!=", "<=", ">=", "<=>", "<<", ">>", "||", "->", "->>", "#>", "#>>", "@>", "<@",
    "?", "?|", "?&", "@?", "@@", "~*", "!~", "!~*", "~~", "!~~", "~~*", "!~~*", "&&", "<->", "<#>", "^@", "<<=", ">>=", "&<", "&>", "-|-", "<%", "%>", ":=",
])
JSON_OPERATORS: frozenset[str] = frozenset(["->", "->>", "#>", "#>>", "@>", "<@", "?", "?|", "?&", "@?", "@@"])
COMPARISONS: frozenset[str] = frozenset(["=", "==", "<>", "!=", "<", ">", "<=", ">=", "<=>"])
PREFIX_OPERATORS: frozenset[str] = frozenset(["-", "+", "~", "!"])
#: PostgreSQL's prefix operators beyond ``PREFIX_OPERATORS``: ``@`` (absolute value; ``@@`` is two of them): ``@id`` is an operator and the column ``id``.
PG_PREFIX_OPERATORS: frozenset[str] = frozenset(["@"])
#: The query hints of ``OPTION (...)`` in SQL Server (one hint, or several joined by commas); ``#`` stands for an integer.
TSQL_QUERY_HINTS: tuple[tuple[str, ...], ...] = (
    ("RECOMPILE",), ("MAXDOP", "#"), ("FAST", "#"), ("MAXRECURSION", "#"), ("FORCE", "ORDER"), ("KEEP", "PLAN"), ("KEEPFIXED", "PLAN"), ("EXPAND", "VIEWS"), ("ROBUST", "PLAN"),
    ("HASH", "GROUP"), ("ORDER", "GROUP"), ("HASH", "UNION"), ("MERGE", "UNION"), ("CONCAT", "UNION"), ("HASH", "JOIN"), ("LOOP", "JOIN"), ("MERGE", "JOIN"),
    ("FORCE", "EXTERNALPUSHDOWN"), ("DISABLE", "EXTERNALPUSHDOWN"), ("OPTIMIZE", "FOR", "UNKNOWN"), ("NO_PERFORMANCE_SPOOL",),
)
TYPED_LITERAL_WORDS: frozenset[str] = frozenset([
    "DATE", "TIME", "TIMESTAMP", "TIMESTAMPTZ", "TIMETZ", "INT", "INTEGER", "BIGINT", "SMALLINT", "TEXT", "VARCHAR", "CHAR", "BOOLEAN", "BOOL", "NUMERIC",
    "DECIMAL", "FLOAT", "REAL", "JSON", "JSONB", "UUID", "BYTEA", "BIT", "XML", "MONEY",
])
INTERVAL_UNITS: frozenset[str] = frozenset([
    "YEAR", "QUARTER", "MONTH", "WEEK", "DAY", "HOUR", "MINUTE", "SECOND", "MICROSECOND", "MILLISECOND", "YEARS", "MONTHS", "WEEKS", "DAYS", "HOURS", "MINUTES",
    "SECONDS", "YEAR_MONTH", "DAY_HOUR", "DAY_MINUTE", "DAY_SECOND", "DAY_MICROSECOND", "HOUR_MINUTE", "HOUR_SECOND", "HOUR_MICROSECOND", "MINUTE_SECOND",
    "MINUTE_MICROSECOND", "SECOND_MICROSECOND",
])
MYSQL_SELECT_MODIFIERS: frozenset[str] = frozenset(["SQL_NO_CACHE", "SQL_CACHE", "SQL_CALC_FOUND_ROWS", "HIGH_PRIORITY", "SQL_SMALL_RESULT", "SQL_BIG_RESULT", "SQL_BUFFER_RESULT", "DISTINCTROW"])
#: Cast targets that name an object from a string: the cast resolves a hidden table, function, role or type by name.  ASCII case folding only
#: (JavaScript's ``/i`` does not fold ``ſ`` to ``s``).
REG_TYPE = re.compile(r"reg(class|proc|procedure|oper|operator|type|role|namespace|config|dictionary|collation)\Z", re.IGNORECASE | re.ASCII)
_MYSQL_CHARSET_PREFIX = re.compile(r"_[A-Z0-9]+\Z")
_DIGITS = re.compile(r"[0-9]+\Z")

#: The words that may stand right after an alias: clause and join words (they show the word before was an alias).
ALIAS_FOLLOWERS: frozenset[str] = frozenset([
    "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "NATURAL", "STRAIGHT_JOIN", "WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "UNION", "EXCEPT",
    "INTERSECT", "WINDOW", "FETCH", "FOR", "ON", "USING", "FROM", "INTO", "RETURNING",
])

#: Functions that read INSIDE a JSON value (extract a key or an element, search, open it as rows): a masked key comes out of them as a plain
#: value the result mask cannot see.  Functions that only build JSON from values (``to_json``, ``row_to_json``, ``json_build_object``,
#: ``json_agg``, ``JSON_OBJECT``) return a JSON string, which the result mask reads like any other.
JSON_READERS = re.compile(
    r"(?:jsonb?_(?:extract|path|each|array_elements|object_keys|populate|to_record|to_recordset|strip_nulls|set|insert|delete|pretty|typeof|array_length)"
    r"|json_(?:value|query|unquote|contains|search|keys|table|length|depth|valid|modify|replace|remove|overlaps|storage)"
    r"|openjson|isjson|json_path_|jsonb_path_)"
)


def _is_json_function(lower: str) -> bool:
    return JSON_READERS.match(lower) is not None


def _is_w(t: SqlToken | None, value: str) -> bool:
    return t is not None and t.kind == "word" and t.value == value


def _is_p(t: SqlToken | None, value: str) -> bool:
    return t is not None and t.kind == "punct" and t.value == value


def _is_name_tok(t: SqlToken | None) -> bool:
    return t is not None and (t.kind == "word" or t.kind == "ident")


class Stop(Exception):
    """The refusal: raised where the grammar cannot follow, caught at the top (:func:`recognise`)."""

    def __init__(self, error: str, unmodelled: bool = False) -> None:
        super().__init__(error)
        self.error = error
        self.unmodelled = unmodelled


def _js_slice(text: str, start: int, end: int | None = None) -> str:
    """``text.slice(start, end)`` of JavaScript (UTF-16 code units; a negative index counts from the end)."""
    if text.isascii():
        return text[start:end]
    units = text.encode("utf-16-le", "surrogatepass")
    n = len(units) // 2
    a = max(n + start, 0) if start < 0 else min(start, n)
    b = n if end is None else (max(n + end, 0) if end < 0 else min(end, n))
    if b < a:
        return ""
    return units[2 * a:2 * b].decode("utf-16-le", "surrogatepass")


def _js_len(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-16-le", "surrogatepass")) // 2


def _show(t: SqlToken | None) -> str:
    """The name written for a token in a message."""
    if t is None:
        return "the end of the text"
    if t.kind == "literal":
        return "a string literal" if t.value == "S" else f"the number {t.raw}"
    text = f'"{t.raw}"' if t.kind == "ident" else t.raw
    return f"`{_js_slice(text, 0, 40)}...`" if _js_len(text) > 40 else f"`{text}`"


class _Summary:
    """The summary of an expression: a lone column (``col``), a lone ``alias.*`` (``star``), or anything else (``other``)."""

    __slots__ = ("k", "mention", "star")

    def __init__(self, k: str, mention: Mention | None = None, star: StarFact | None = None) -> None:
        self.k = k
        self.mention = mention
        self.star = star


OTHER = _Summary("other")


def cte_key(text: str, quoted: bool) -> str:
    """The key a CTE name and a reference to it must share: exact text, and the same quoting."""
    return f"{chr(34) if quoted else chr(39)}{text}"


def row_key(name: str) -> str:
    """The name a row (a table, an alias, a CTE) goes by in a comparison with a bare name: ASCII lower case, trailing spaces gone."""
    return ascii_lower(name).rstrip(" ")


class _Cte:
    __slots__ = ("text", "quoted")

    def __init__(self, text: str, quoted: bool) -> None:
        self.text = text
        self.quoted = quoted


#: The message of a text the recogniser failed on for a reason of its own (a bug, a nesting no counter caught): the text is refused, never accepted
#: and never answered with a server error.
INTERNAL_REFUSAL = "This source only accepts queries its checks fully understand: the checks could not read this text to the end (an internal limit; make the query shorter or simpler)"


def recognise(tokens: list[SqlToken], dialect: GrammarDialect, tsql_words: bool | None = None, sql: str | None = None, parameter_names: "frozenset[str] | set[str] | None" = None) -> Recognition | Refusal:
    """Reads ALL of the tokens of one text under one reading: the facts it holds, or the refusal (the first construct the grammar could not
    follow).  ``sql``: the text, for the positions of the messages (UTF-16 units, as the reference counts them).  Any error that is no
    refusal of the grammar (a bug, a nesting no limit caught) is a refusal too: a text this reader cannot read is never accepted."""
    try:
        parser = Parser(tokens, dialect, dialect == "mssql" if tsql_words is None else tsql_words, sql, parameter_names)
        return parser.statement()
    except Stop as e:
        return Refusal(e.error, e.unmodelled)
    except Exception:  # noqa: BLE001 - the guard: an internal error (also RecursionError) is a refusal
        return Refusal(INTERNAL_REFUSAL, False, True)


class Parser:
    def __init__(self, t: list[SqlToken], dialect: GrammarDialect, tsql_words: bool, sql: str | None = None, parameter_names: "frozenset[str] | set[str] | None" = None) -> None:
        self.t = t
        self.parameter_names = parameter_names
        self.n = len(t)
        self.sql = sql
        self.dialect = dialect
        self.p = 0
        self.depth = 0
        self.clause = "the query"
        self.objects: list[ObjectRef] = []
        self.mentions: list[Mention] = []
        self.stars: list[StarFact] = []
        self.bare_refs: list[BareRef] = []
        self.qualifiers: list[BareRef] = []
        self.naturals: list[int] = []
        self.alias_lists: list[int] = []
        self.positionals: list[Positional] = []
        self.json: list[JsonFact] = []
        #: CTE names of the enclosing queries, innermost last.
        self.cte_levels: list[dict[str, _Cte]] = []
        self.write = False
        self.set_operation = False
        self.pg = dialect == "postgres"
        self.my = dialect == "mysql"
        self.ms = dialect == "mssql"
        self.lite = dialect == "sqlite"
        self.alias = BARE_ALIAS_OK[dialect]
        self.structural = TSQL_RESERVED if tsql_words else STRUCTURAL
        self.scope = Scope()
        #: The plain-item candidates of the outermost select (set while its items are read).
        self.candidates: list[tuple[Mention | None, StarFact | None]] = []
        self.outermost_info: SelectInfo | None = None

    # ── Plumbing ─────────────────────────────────────────────────────

    @property
    def tok(self) -> SqlToken | None:
        p = self.p
        return self.t[p] if p < self.n else None

    def at(self, k: int) -> SqlToken | None:
        i = self.p + k
        return self.t[i] if 0 <= i < self.n else None

    def word(self, value: str, k: int = 0) -> bool:
        i = self.p + k
        if i < 0 or i >= self.n:
            return False
        t = self.t[i]
        return t.kind == "word" and t.value == value

    def punct(self, value: str, k: int = 0) -> bool:
        i = self.p + k
        if i < 0 or i >= self.n:
            return False
        t = self.t[i]
        return t.kind == "punct" and t.value == value

    def adjacent(self, k: int) -> bool:
        a = self.at(k)
        b = self.at(k + 1)
        return a is not None and b is not None and a.end is not None and a.end == b.start

    def _position(self, token: SqlToken) -> int:
        start = token.start
        if self.sql is not None:
            start = utf16_offset(self.sql, start)
        return start + 1

    def fail(self, expected: str, token: SqlToken | None | bool = True) -> Any:
        """The refusal: the construct (the token where the grammar stopped), where, and what was expected there."""
        tok = self.tok if token is True else token
        where = f" at position {self._position(tok)}" if tok is not None and tok.start is not None else ""  # type: ignore[union-attr]
        raise Stop(f'This source only accepts queries its checks fully understand: they cannot follow {_show(tok)}{where} (expected {expected}). Write the query with the forms the README of the data explorer lists under "What strict mode accepts"')  # type: ignore[arg-type]

    def enter(self) -> None:
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise Stop(f"This source only accepts queries its checks fully understand: the text nests parentheses, subqueries or expressions more than {MAX_DEPTH} levels deep (flatten it)")

    def leave(self) -> None:
        self.depth -= 1

    def expect_punct(self, value: str, expected: str | None = None) -> None:
        if not self.punct(value):
            self.fail(expected if expected is not None else f"`{value}`")
        self.p += 1

    def expect_word(self, value: str, expected: str | None = None) -> None:
        if not self.word(value):
            self.fail(expected if expected is not None else f"`{value}`")
        self.p += 1

    def with_clause(self, clause: str, run: Callable[[], Any]) -> Any:
        before = self.clause
        self.clause = clause
        try:
            return run()
        finally:
            self.clause = before

    def is_structural(self, t: SqlToken) -> bool:
        return t.kind == "word" and t.value in self.structural and t.value not in self.alias

    def is_alias_token(self, t: SqlToken | None) -> bool:
        """A word or a quoted name that may be a bare alias."""
        if t is None:
            return False
        if t.kind == "ident":
            return True
        return t.kind == "word" and not self.is_structural(t)

    def _pop_level(self, level: dict[str, _Cte]) -> None:
        for i, existing in enumerate(self.cte_levels):
            if existing is level:
                del self.cte_levels[i]
                return

    # ── Statement ────────────────────────────────────────────────────

    def statement(self) -> Recognition:
        first = self.tok
        if first is None:
            raise Stop("This source only accepts queries its checks fully understand: the text is empty", True)
        if first.kind == "punct" and first.value == "(":
            self.query_top()
        elif first.kind == "word":
            v = first.value
            if v == "SELECT" or v == "VALUES":
                self.query_top()
            elif v == "WITH":
                self.with_statement()
            elif v == "INSERT":
                self.insert()
            elif v == "REPLACE":
                if self.my or self.lite:
                    self.insert()
                else:
                    raise Stop("", True)
            elif v == "UPDATE":
                self.update()
            elif v == "EXPLAIN":
                # Never modelled: a plan of a text is no query the checks follow (the explain operation is the way; it never runs the statement)
                raise Stop("", True)
            elif v == "DELETE":
                self.delete()
            else:
                raise Stop("", True)
        else:
            raise Stop("", True)
        if self.punct(";"):
            self.p += 1
        if self.p < self.n:
            nxt = self.tok
            raise Stop(
                f"This source only accepts queries its checks fully understand: they cannot follow {_show(nxt)} at position {self._position(nxt) if nxt is not None else 1} after the end of the statement (run ONE statement, optionally ended by `;`)"
            )
        self.finalise()
        return Recognition(self.objects, self.mentions, self.stars, self.bare_refs, self.qualifiers, self.naturals, self.alias_lists, self.positionals, self.json, self.write, self.set_operation)

    def finalise(self) -> None:
        # A set operation at the top: no select is "the outermost one" whose items come back by their own names
        if self.set_operation:
            return
        for mention, star in self.candidates:
            if mention is not None:
                mention.plain = True
            if star is not None:
                star.plain = True

    def with_statement(self) -> None:
        level = self.with_prefix()
        try:
            nxt = self.tok
            if _is_w(nxt, "SELECT") or _is_w(nxt, "VALUES") or _is_p(nxt, "("):
                self.query_top()
            elif _is_w(nxt, "INSERT"):
                self.insert()
            elif _is_w(nxt, "UPDATE"):
                self.update()
            elif _is_w(nxt, "DELETE"):
                self.delete()
            else:
                self.fail("SELECT, INSERT, UPDATE or DELETE after the WITH list")
        finally:
            self._pop_level(level)

    def with_prefix(self) -> dict[str, _Cte]:
        """``WITH [RECURSIVE] name [(columns)] AS [[NOT] MATERIALIZED] (query) {, ...}``; pushes and returns the CTE level (the caller pops it)."""
        self.expect_word("WITH")
        recursive = self.word("RECURSIVE")
        if recursive:
            self.p += 1
        level: dict[str, _Cte] = {}
        self.cte_levels.append(level)
        # Where a CTE's own name is the CTE inside its body (live, 2026-12-27): WITH RECURSIVE, SQL Server (implicitly) and SQLite; in PostgreSQL and MySQL
        # without RECURSIVE the name inside the body is the real table
        self_visible = recursive or self.ms or self.lite
        while True:
            n = self.tok
            if n is None or not (n.kind == "ident" or (n.kind == "word" and not self.is_structural(n))):
                self.fail("a CTE name")
            cte = _Cte(n.raw, n.kind == "ident")  # type: ignore[union-attr]
            self.name_mention(self.p, n.raw)  # type: ignore[union-attr]
            self.p += 1
            if self.punct("("):
                # The column names of the CTE
                self.alias_lists.append(self.p)
                self.p += 1
                while True:
                    if not _is_name_tok(self.tok):
                        self.fail("a column name")
                    self.p += 1
                    if self.punct(","):
                        self.p += 1
                        continue
                    break
                self.expect_punct(")")
            self.expect_word("AS")
            if self.word("NOT") and self.word("MATERIALIZED", 1):
                self.p += 2
            elif self.word("MATERIALIZED"):
                self.p += 1
            key = cte_key(cte.text, cte.quoted)
            if self_visible:
                level[key] = cte
            self.expect_punct("(")
            if self.word("INSERT") or self.word("UPDATE") or self.word("DELETE") or self.word("MERGE"):
                self.fail("a SELECT (a data-modifying CTE is not accepted)")
            self.with_clause("a CTE", lambda: self.query_sub())
            self.expect_punct(")")
            level[key] = cte
            if self.punct(","):
                self.p += 1
                continue
            break
        return level

    # ── Queries ──────────────────────────────────────────────────────

    def query_top(self) -> None:
        """The statement's query (``top``: its first select is the outermost one)."""
        self.query(True, False)

    def query_sub(self, exists: bool = False) -> None:
        """A query inside parentheses or a CTE: never the outermost."""
        self.enter()
        outer = self.scope
        self.scope = Scope(outer)
        try:
            if self.word("WITH"):
                level = self.with_prefix()
                self.query(False, exists)
                self._pop_level(level)
            else:
                self.query(False, exists)
        finally:
            self.scope = outer
            self.leave()

    def query(self, top: bool, exists: bool) -> None:
        """query := term { (UNION [ALL|DISTINCT] | INTERSECT [ALL|DISTINCT] | EXCEPT [ALL|DISTINCT]) term } [ORDER BY ...] [LIMIT ...] [OFFSET ...] [FETCH ...]
        term := select | VALUES rows | '(' query ')'"""
        single: SelectInfo | None = None
        terms = 0
        is_select = False
        while True:
            is_first = terms == 0
            info = self.query_term(top and is_first, exists)
            terms += 1
            if is_first:
                single = info
                is_select = info is not None
            t = self.tok
            if t is not None and t.kind == "word" and (t.value == "UNION" or t.value == "INTERSECT" or t.value == "EXCEPT" or (t.value == "MINUS" and not self.pg and not self.ms)):
                if top or self.depth == 0:
                    self.set_operation = True
                self.p += 1
                if self.word("ALL") or self.word("DISTINCT"):
                    self.p += 1
                continue
            break
        if terms > 1:
            single = None
        self.query_tail(single if is_select else None)

    def query_term(self, top: bool, exists: bool) -> SelectInfo | None:
        t = self.tok
        if _is_p(t, "("):
            # A parenthesised query: only when a query starts after the run of parentheses
            k = 1
            while _is_p(self.at(k), "("):
                k += 1
                if k > MAX_DEPTH:
                    self.fail(f"nesting of at most {MAX_DEPTH} parentheses")
            if not (_is_w(self.at(k), "SELECT") or _is_w(self.at(k), "WITH") or _is_w(self.at(k), "VALUES")):
                self.fail("a query in parentheses (SELECT, WITH or VALUES)")
            self.p += 1
            self.query_sub(exists)
            self.expect_punct(")")
            return None
        if _is_w(t, "VALUES"):
            self.p += 1

            def rows() -> None:
                while True:
                    if self.word("ROW") and self.my:
                        self.p += 1
                    self.expect_punct("(")
                    self.expr_list(")")
                    if self.punct(","):
                        self.p += 1
                        continue
                    break

            self.with_clause("a VALUES list", rows)
            return None
        if _is_w(t, "SELECT"):
            return self.select(top, exists)
        return self.fail("SELECT, VALUES or a query in parentheses")

    def select(self, top: bool, exists: bool) -> SelectInfo:
        self.expect_word("SELECT")
        info = SelectInfo()
        # Modifiers
        while True:
            t = self.tok
            if t is None or t.kind != "word":
                break
            if t.value == "ALL":
                self.p += 1
            elif t.value == "DISTINCT":
                self.p += 1
                if self.pg and self.word("ON"):
                    self.p += 1
                    self.expect_punct("(")

                    def distinct_on() -> None:
                        self.order_or_group_list("DISTINCT ON", info, top)
                        self.expect_punct(")")

                    self.with_clause("DISTINCT ON", distinct_on)
            elif self.my and (t.value in MYSQL_SELECT_MODIFIERS or t.value == "STRAIGHT_JOIN"):
                self.p += 1
            elif self.ms and t.value == "TOP":
                self.p += 1

                def top_count() -> None:
                    if self.punct("("):
                        self.p += 1
                        self.enter()
                        self.expr()
                        self.leave()
                        self.expect_punct(")")
                    elif self.tok is not None and self.tok.kind == "literal" and self.tok.value == "N":
                        self.p += 1
                    elif self.punct("@"):
                        self.parameter()
                    else:
                        self.fail("a number, a parameter or `(expression)` after TOP")

                self.with_clause("TOP", top_count)
                if self.word("PERCENT"):
                    self.p += 1
                if self.word("WITH") and self.word("TIES", 1):
                    self.p += 2
            else:
                break
        # Items
        in_scope = self.scope
        stars_before = len(self.stars)
        self.with_clause("the select list", lambda: self.select_items(info, top, exists, []))
        # The select list of an EXISTS subquery is exempt for a lone `*` only: any other item next to it is read like anywhere else
        if exists and len(info.items) > 1:
            for k in range(stars_before, len(self.stars)):
                self.stars[k].exempt = False
        if self.word("INTO"):
            self.fail("no INTO (SELECT ... INTO copies data into a table; read the rows with a plain SELECT)")
        if self.word("FROM"):
            self.p += 1
            self.with_clause("FROM", lambda: self.from_list(in_scope))
        if self.word("WHERE"):
            self.p += 1
            self.with_clause("WHERE", lambda: self.expr())
        if self.word("GROUP") and self.word("BY", 1):
            self.p += 2

            def group() -> None:
                if self.word("ALL") or self.word("DISTINCT"):
                    self.p += 1
                self.order_or_group_list("GROUP BY", info, top)

            self.with_clause("GROUP BY", group)
            if self.word("WITH") and (self.word("ROLLUP", 1) or self.word("CUBE", 1)):
                self.p += 2
        if self.word("HAVING"):
            self.p += 1
            self.with_clause("HAVING", lambda: self.expr())
        if self.word("WINDOW") and (self.pg or self.my or self.lite) and _is_name_tok(self.at(1)) and self.word("AS", 2):
            self.p += 1

            def windows() -> None:
                while True:
                    if not _is_name_tok(self.tok):
                        self.fail("a window name")
                    self.p += 1
                    self.expect_word("AS")
                    self.expect_punct("(")
                    self.window_spec()
                    if self.punct(","):
                        self.p += 1
                        continue
                    break

            self.with_clause("WINDOW", windows)
        if top:
            self.outermost_info = info
        return info

    def select_items(self, info: SelectInfo, candidate: bool, exists: bool, ends: list[str]) -> None:
        """items := item { ',' item }
        item := '*' | name '.' '*' | [alias '='] expr [[AS] alias]      (``alias =`` is SQL Server's)
        ``ends``: the words/puncts that may follow a complete plain item (for RETURNING and OUTPUT lists more than a select's)."""
        while True:
            self.select_item(info, candidate, exists, ends)
            if self.punct(","):
                self.p += 1
                continue
            break

    def select_item(self, info: SelectInfo, candidate: bool, exists: bool, ends: list[str]) -> None:
        start = self.tok
        start_at = self.p
        # A bare `*`
        if _is_p(start, "*"):
            self.p += 1
            star = self.star_fact(start_at, "*", exists)
            plain = self.item_ends(ends)
            info.items.append(SelectItemInfo("star"))
            if candidate and plain:
                self.candidates.append((None, star))
            return
        # SQL Server: `alias = expression`
        aliased = False
        if self.ms and (_is_name_tok(start) or (start is not None and start.kind == "literal")) and self.punct("=", 1) and not self.punct("=", 2) and not self.punct(">", 2):
            if start.kind == "word" and start.value in self.structural:  # type: ignore[union-attr]
                self.fail("an alias before `=`")
            self.alias_mention(start)  # type: ignore[arg-type]
            self.p += 2
            aliased = True
        summary = self.expr()
        if summary.k == "star":
            # `alias.*`: a complete item (nothing before or after it within the item)
            plain = not aliased and self.item_ends(ends)
            # The lone `alias.*` of an EXISTS select list is discarded like its `*` (nothing is applied to it: a cast, a call or an operator makes it no complete item)
            if exists and plain:
                summary.star.exempt = True  # type: ignore[union-attr]
            info.items.append(SelectItemInfo("star"))
            if candidate and plain:
                self.candidates.append((None, summary.star))
            return
        # Alias
        has_alias = aliased
        if self.word("AS"):
            self.p += 1
            a = self.tok
            if a is not None and (_is_name_tok(a) or (a.kind == "literal" and a.value == "S" and not self.pg)) and not (a.kind == "word" and self.is_structural(a)):
                self.alias_mention(a)
                self.p += 1
            else:
                self.fail("an alias after AS")
            has_alias = True
        else:
            a = self.tok
            if a is not None and (self.is_alias_token(a) or (a.kind == "literal" and a.value == "S" and not self.pg)) and self.alias_word_ok(a, True):
                self.alias_mention(a)
                self.p += 1
                has_alias = True
        if summary.k == "col":
            info.items.append(SelectItemInfo("column", summary.mention))
            if candidate and not has_alias and self.item_ends(ends):
                self.candidates.append((summary.mention, None))
        else:
            info.items.append(SelectItemInfo("other"))

    def alias_mention(self, t: SqlToken) -> None:
        """An alias of a select item is a name a result column goes by: an alias that is a masked column's name is a mention of it (refused as one)."""
        self.name_mention(self.p, _js_slice(t.raw, 1, -1) if t.kind == "literal" else t.raw)

    def name_mention(self, at: int, name: str) -> None:
        """A name that stands as an alias (a column alias, a table or derived-table alias, a CTE name): the result and the scope go by it, so an alias that
        is a masked or dropped column's name is a mention of that column that is no plain item: refused on a source that masks."""
        self.mention(at, name, "alias").clause = "an alias"

    def alias_word_ok(self, t: SqlToken, item_list: bool) -> bool:
        """A structural word the dialect still takes as a bare alias (``FROM t option, u``) is an alias only where what follows shows it: ``,``, ``)``, ``;``, the
        end of the text or a clause or join word (``FROM t window w AS (...)`` is a window clause, not the alias ``window``).  Other words need no such sign."""
        if t.kind != "word" or t.value not in self.structural:
            return True
        n = self.at(1)
        if n is None:
            return True
        if n.kind == "punct":
            return n.value == "," or n.value == ")" or n.value == ";"
        return n.kind == "word" and ((n.value == "FROM" or n.value in ALIAS_FOLLOWERS) if item_list else n.value in ALIAS_FOLLOWERS)

    def item_ends(self, ends: list[str]) -> bool:
        """Whether the select item just read is complete: ``,``, FROM, the end of the text or ``;`` follow (plus ``ends`` for RETURNING and OUTPUT lists)."""
        t = self.tok
        if t is None:
            return True
        if t.kind == "punct":
            return t.value == ";" or t.value == ","
        if t.kind == "word":
            return t.value == "FROM" or t.value in ends
        return False

    def star_fact(self, at: int, text: str, exists: bool, exempt: bool = False) -> StarFact:
        fact = StarFact(at, False, exempt or exists, text)
        self.stars.append(fact)
        return fact

    def order_or_group_list(self, kind: str, info: SelectInfo | None, top: bool) -> None:
        """A list of ORDER BY / GROUP BY / DISTINCT ON terms.  A term that is a numeric literal expression (``2``, ``+2``, ``(2)``, ``2 COLLATE x``, ``1 + 1``) is
        positional; ``n`` is the position when the term reduces to one integer, else ``None`` (it can point anywhere)."""
        while True:
            start_at = self.p
            mentions = len(self.mentions)
            self.expr()
            numeric = self.numeric_term(start_at, self.p) if len(self.mentions) == mentions else None
            if numeric is not None:
                self.positionals.append(Positional(kind, numeric[0], start_at, info if top else None))
            if kind == "ORDER BY":
                if self.word("ASC") or self.word("DESC"):
                    self.p += 1
                elif self.word("USING") and self.tok is not None:
                    self.fail("ASC or DESC")
                if self.word("NULLS") and (self.word("FIRST", 1) or self.word("LAST", 1)):
                    self.p += 2
            if self.punct(","):
                self.p += 1
                continue
            break

    def numeric_term(self, frm: int, to: int) -> "tuple[float | None] | None":
        """Whether the tokens ``[frm, to)`` are a numeric literal expression: only numbers, operators, parentheses and ``COLLATE name`` (no name, no call, no
        parameter).  The tuple holds the value when it reduces to one integer, else ``None``; ``None`` itself: not numeric."""
        numbers = 0
        only: float | None = None
        simple = True
        k = frm
        while k < to:
            t = self.t[k]
            if t.kind == "literal":
                if t.value != "N":
                    return None
                numbers += 1
                only = float(t.raw) if _DIGITS.match(t.raw) else None
            elif t.kind == "punct":
                if t.value in ("+", "(", ")"):
                    k += 1
                    continue
                if t.value in (",", ".", ";", "[", "]", ":", "@", "$", "?"):
                    return None
                simple = False
            elif t.kind == "word" and t.value == "COLLATE":
                # `COLLATE name` (or `COLLATE "name"`): the collation is no value
                k += 1
                while k + 2 < to and self.t[k + 1].kind == "punct" and self.t[k + 1].value == ".":
                    k += 2
            else:
                return None
            k += 1
        if numbers == 0:
            return None
        return (only if simple and numbers == 1 else None,)

    def query_tail(self, info: SelectInfo | None) -> None:
        """ORDER BY, LIMIT, OFFSET, FETCH after a query (for a single select: its info, for positions)."""
        top = info is not None and self.depth == 0
        if self.word("ORDER") and self.word("BY", 1):
            self.p += 2
            self.with_clause("ORDER BY", lambda: self.order_or_group_list("ORDER BY", info, top))
            if self.word("WITH") and self.word("ROLLUP", 1):
                self.p += 2

        # LIMIT n [OFFSET m] | LIMIT m, n | LIMIT ALL; OFFSET n [ROW|ROWS]; FETCH {FIRST|NEXT} [n] [PERCENT] {ROW|ROWS} {ONLY|WITH TIES}
        def limits() -> None:
            if self.word("LIMIT") and not self.ms:
                self.p += 1
                if self.word("ALL"):
                    self.p += 1
                else:
                    self.expr()
                    if self.punct(",") and (self.my or self.lite):
                        self.p += 1
                        self.expr()
            if self.word("OFFSET"):
                self.p += 1
                self.expr()
                if self.word("ROW") or self.word("ROWS"):
                    self.p += 1
            if self.word("FETCH") and (self.word("FIRST", 1) or self.word("NEXT", 1)):
                self.p += 2
                if not (self.word("ROW") or self.word("ROWS")):
                    self.expr()
                    if self.word("PERCENT"):
                        self.p += 1
                if self.word("ROW") or self.word("ROWS"):
                    self.p += 1
                else:
                    self.fail("ROW or ROWS")
                if self.word("ONLY"):
                    self.p += 1
                elif self.word("WITH") and self.word("TIES", 1):
                    self.p += 2
                else:
                    self.fail("ONLY or WITH TIES")

        self.with_clause("LIMIT", limits)
        t = self.tok
        if _is_w(t, "FOR"):
            k = self.at(1)
            if _is_w(k, "JSON") or _is_w(k, "XML"):
                self.fail("no FOR JSON or FOR XML (select the columns and read the rows as they are)")
            # `FOR SHARE [OF t, ...] [NOWAIT | SKIP LOCKED]` (PostgreSQL, MySQL) reads the same rows; the read-only check decides whether a source may take locks
            if _is_w(k, "SHARE") and (self.pg or self.my):
                self.p += 2
                if self.word("OF"):
                    self.p += 1
                    while True:
                        if not _is_name_tok(self.tok):
                            self.fail("a table name after OF")
                        self.p += 1
                        while self.punct(".") and _is_name_tok(self.at(1)):
                            self.p += 2
                        if self.punct(","):
                            self.p += 1
                            continue
                        break
                if self.word("NOWAIT"):
                    self.p += 1
                elif self.word("SKIP") and self.word("LOCKED", 1):
                    self.p += 2
            else:
                self.fail("no FOR UPDATE locks (FOR SHARE is the lock that is followed)")
        elif _is_w(t, "LOCK") and self.my and self.word("IN", 1) and self.word("SHARE", 2) and self.word("MODE", 3):
            self.p += 4
        if _is_w(self.tok, "OPTION") and self.ms and self.depth == 0:
            self.tsql_query_hints()
        end = self.tok
        if _is_w(end, "OPTION") and self.ms:
            self.fail("OPTION (...) at the end of the statement only")
        if _is_w(end, "LOCK") or _is_w(end, "INTO"):
            self.fail("the end of the query")

    def tsql_query_hints(self) -> None:
        """SQL Server's ``OPTION (hint, ...)`` with the hints of ``TSQL_QUERY_HINTS`` (others are not followed)."""
        self.p += 1
        self.expect_punct("(", "`(` after OPTION")
        while True:
            matched = None
            for pattern in TSQL_QUERY_HINTS:
                ok = True
                for k, w in enumerate(pattern):
                    tk = self.at(k)
                    if w == "#":
                        good = tk is not None and tk.kind == "literal" and tk.value == "N" and _DIGITS.match(tk.raw) is not None
                    else:
                        good = _is_w(tk, w)
                    if not good:
                        ok = False
                        break
                if ok:
                    matched = pattern
                    break
            if matched is None:
                self.fail("a query hint (RECOMPILE, MAXDOP n, FAST n, FORCE ORDER, HASH JOIN, ...; other hints are not followed)")
            self.p += len(matched)  # type: ignore[arg-type]
            if self.punct(","):
                self.p += 1
                continue
            break
        self.expect_punct(")")

    # ── FROM ─────────────────────────────────────────────────────────

    def from_list(self, scope: Scope) -> None:
        while True:
            self.from_item(scope)
            if self.punct(","):
                self.p += 1
                continue
            break

    def from_item(self, scope: Scope) -> None:
        self.enter()
        self.table_primary(scope)
        while True:
            if not self.join_starts():
                break
            self.join(scope)
        self.leave()

    def join_starts(self) -> bool:
        t = self.tok
        if t is None or t.kind != "word":
            return False
        v = t.value
        if v in ("JOIN", "INNER", "LEFT", "RIGHT", "FULL", "NATURAL", "CROSS"):
            return True
        if v == "OUTER":
            return self.ms and self.word("APPLY", 1)
        if v == "STRAIGHT_JOIN":
            return self.my
        return False

    def join(self, scope: Scope) -> None:
        natural = False
        cross = False
        straight = False
        join_kind_written = False
        if self.word("STRAIGHT_JOIN"):
            straight = True
        if self.word("NATURAL"):
            natural = True
            self.p += 1
            if self.word("INNER"):
                self.p += 1
            elif self.word("LEFT") or self.word("RIGHT") or self.word("FULL"):
                self.p += 1
                if self.word("OUTER"):
                    self.p += 1
        elif self.word("CROSS"):
            self.p += 1
            if self.word("APPLY"):
                if not self.ms:
                    self.fail("JOIN after CROSS")
                self.p += 1
                self.apply(scope)
                return
            cross = True
        elif self.word("OUTER"):
            self.p += 1
            self.expect_word("APPLY")
            self.apply(scope)
            return
        elif self.word("INNER"):
            self.p += 1
            join_kind_written = True
        elif self.word("LEFT") or self.word("RIGHT") or self.word("FULL"):
            self.p += 1
            if self.word("OUTER"):
                self.p += 1
            join_kind_written = True
        t = self.tok
        if self.ms and t is not None and t.kind == "word" and t.value in ("LOOP", "HASH", "MERGE") and self.word("JOIN", 1) and join_kind_written:
            # `INNER HASH JOIN`, `LEFT OUTER LOOP JOIN`: the join algorithm, the same rows
            self.p += 1
        elif self.ms and t is not None and t.kind == "word" and t.value in ("LOOP", "HASH", "MERGE", "REMOTE") and self.word("JOIN", 1):
            self.fail("JOIN (a join hint is accepted after INNER, LEFT, RIGHT or FULL [OUTER] only; REMOTE is not followed)")
        if straight:
            self.p += 1
        else:
            self.expect_word("JOIN")
        self.table_primary(scope)
        # A join inside the right side without its own condition (`a JOIN b JOIN c ON .. ON ..`) is not followed
        if natural:
            # The caller refuses it on a source that masks columns (it merges columns by name)
            self.naturals.append(self.p - 1)
        elif self.word("ON"):
            self.p += 1
            self.with_clause("ON", lambda: self.expr())
        elif self.word("USING") and self.punct("(", 1):
            self.p += 2

            def using() -> None:
                while True:
                    n = self.tok
                    if not _is_name_tok(n):
                        self.fail("a column name in USING (...)")
                    self.mention(self.p, n.raw, "column")  # type: ignore[union-attr]
                    self.p += 1
                    if self.punct(","):
                        self.p += 1
                        continue
                    break

            self.with_clause("USING", using)
            self.expect_punct(")")
            # PostgreSQL 16: `USING (id) AS j`
            if self.pg and self.word("AS"):
                self.p += 1
                if not _is_name_tok(self.tok):
                    self.fail("an alias")
                self.p += 1
        elif not cross and not (self.my or self.lite):
            self.fail("ON <condition> or USING (<columns>) after the joined table")

    def apply(self, scope: Scope) -> None:
        """``CROSS APPLY (query) alias`` / ``OUTER APPLY (query) alias`` (SQL Server)."""
        if not self.punct("("):
            self.fail("a subquery in parentheses after APPLY (table functions are not followed)")
        self.derived(scope)

    def derived(self, scope: Scope) -> None:
        """``( query ) alias``: the subquery reads with the enclosing scopes visible (LATERAL, APPLY) and needs an alias."""
        self.expect_punct("(")
        if not (self.word("SELECT") or self.word("WITH") or self.punct("(")):
            self.fail("a subquery (SELECT ...; VALUES lists and table constructors are not followed)")
        self.with_clause("a subquery", lambda: self.query_sub())
        self.expect_punct(")")
        self.table_alias(scope, True)

    def table_primary(self, scope: Scope) -> None:
        t = self.tok
        if t is None:
            self.fail("a table name or a subquery")
        # LATERAL (PostgreSQL, MySQL): only with a subquery
        if _is_w(t, "LATERAL") and (self.pg or self.my):
            self.p += 1
            if not self.punct("("):
                self.fail("a subquery in parentheses after LATERAL (table functions are not followed)")
            self.derived(scope)
            return
        if _is_p(t, "("):
            # A subquery, or a parenthesised join
            k = 1
            while _is_p(self.at(k), "("):
                k += 1
                if k > MAX_DEPTH:
                    self.fail(f"nesting of at most {MAX_DEPTH} parentheses")
            first = self.at(k)
            if _is_w(first, "SELECT") or _is_w(first, "WITH"):
                self.derived(scope)
                return
            self.p += 1
            self.enter()
            self.from_item(scope)
            self.leave()
            self.expect_punct(")")
            if self.word("AS") or (self.is_alias_token(self.tok) and not self.join_starts()):
                self.fail("no alias on a parenthesised join (alias each table inside)")
            return
        if t.kind == "literal":  # type: ignore[union-attr]
            self.fail("a table name (VALUES lists and table constructors are not followed)")
        if _is_w(t, "ONLY"):
            self.fail("a table name (ONLY is not followed)")
        if _is_w(t, "TABLE") or _is_w(t, "VALUES") or _is_w(t, "ROWS"):
            self.fail("a table name or a subquery")
        # MySQL's `FROM DUAL`: no table (the word is reserved; `DUAL` is never a table there)
        if self.my and _is_w(t, "DUAL") and not self.punct(".", 1) and not self.punct("(", 1):
            self.p += 1
            return
        name_at = self.p
        parts = self.table_name()
        # A function in the FROM list, or a T-SQL table hint written in parentheses
        if self.punct("("):
            if self.legacy_hint():
                self.p += 3
                self.record_table(parts, name_at, scope)
                self.table_alias(scope, False, parts)
                self.table_trailers()
                return
            name = ".".join(x.text for x in parts)
            self.fail(f"a table name (the function call {name}(...) in FROM is not followed; table-valued functions are not accepted)", self.t[name_at])
        self.record_table(parts, name_at, scope)
        if self.my and self.word("PARTITION") and self.punct("(", 1):
            self.p += 2
            while True:
                if not _is_name_tok(self.tok):
                    self.fail("a partition name")
                self.p += 1
                if self.punct(","):
                    self.p += 1
                    continue
                break
            self.expect_punct(")")
        self.table_alias(scope, False, parts)
        self.table_trailers()

    def legacy_hint(self) -> bool:
        """SQL Server's table hint in parentheses without WITH: exactly one hint word (live: ``(NOLOCK)`` works, ``(NOLOCK, ROWLOCK)`` is a syntax error)."""
        if not (self.ms and self.punct("(")):
            return False
        a = self.at(1)
        return a is not None and a.kind == "word" and a.value in TSQL_TABLE_HINTS and self.punct(")", 2)

    def table_trailers(self) -> None:
        """Hints, sampling and index hints that follow a table and its alias."""
        while True:
            if self.legacy_hint():
                self.p += 3
                continue
            t = self.tok
            if t is None or t.kind != "word":
                return
            if self.ms and t.value == "WITH" and self.punct("(", 1):
                self.p += 2
                while True:
                    h = self.tok
                    if not (h is not None and h.kind == "word" and h.value in TSQL_TABLE_HINTS):
                        self.fail(f"a table hint ({', '.join(TSQL_TABLE_HINTS_LIST[:8])}, ...)")
                    self.p += 1
                    if self.punct(","):
                        self.p += 1
                        continue
                    break
                self.expect_punct(")")
                continue
            if t.value == "TABLESAMPLE" and (self.pg or self.ms):
                self.p += 1

                def sample() -> None:
                    if self.pg:
                        if not _is_name_tok(self.tok):
                            self.fail("a sampling method (BERNOULLI or SYSTEM)")
                        self.p += 1
                    elif self.word("SYSTEM"):
                        self.p += 1
                    self.expect_punct("(")
                    self.expr_list(")", self.ms)
                    if self.word("REPEATABLE"):
                        self.p += 1
                        self.expect_punct("(")
                        self.expr_list(")")

                self.with_clause("TABLESAMPLE", sample)
                continue
            if self.my and t.value in ("USE", "FORCE", "IGNORE") and (self.word("INDEX", 1) or self.word("KEY", 1)):
                self.p += 2
                if self.word("FOR"):
                    self.p += 1
                    if self.word("JOIN"):
                        self.p += 1
                    elif (self.word("ORDER") or self.word("GROUP")) and self.word("BY", 1):
                        self.p += 2
                    else:
                        self.fail("JOIN, ORDER BY or GROUP BY")
                self.expect_punct("(")
                if not self.punct(")"):
                    while True:
                        if not _is_name_tok(self.tok):
                            self.fail("an index name")
                        self.p += 1
                        if self.punct(","):
                            self.p += 1
                            continue
                        break
                self.expect_punct(")")
                continue
            if self.lite and t.value == "INDEXED" and self.word("BY", 1) and _is_name_tok(self.at(2)):
                self.p += 3
                continue
            if self.lite and t.value == "NOT" and self.word("INDEXED", 1):
                self.p += 2
                continue
            if t.value == "PIVOT" or t.value == "UNPIVOT":
                self.fail("no PIVOT or UNPIVOT")
            if t.value == "FOR" and self.word("SYSTEM_TIME", 1):
                self.fail("no FOR SYSTEM_TIME")
            return

    def table_alias(self, scope: Scope, required: bool, parts: list[NamePart] | None = None) -> None:
        """``[AS] alias``; ``required`` for a subquery.  A column alias list after it is not followed."""
        name: str | None = None
        if self.word("AS"):
            self.p += 1
            a = self.tok
            if a is None or not (a.kind == "ident" or (a.kind == "word" and not self.is_structural(a))):
                self.fail("an alias after AS")
            name = a.raw  # type: ignore[union-attr]
            self.name_mention(self.p, name)
            self.p += 1
        else:
            a = self.tok
            if a is not None and self.is_alias_token(a) and self.alias_word_ok(a, False) and not (self.ms and a.kind == "word" and (a.value == "WITH" or a.value == "TABLESAMPLE")):
                # A word that starts a join, a clause or a hint is no alias (structural words are excluded already; dialect words follow)
                if a.kind == "word" and self.is_trailer_word(a):
                    name = None
                else:
                    name = a.raw
                    self.name_mention(self.p, name)
                    self.p += 1
        if name is None:
            if required:
                self.fail("an alias after the subquery (`(SELECT ...) AS name`)")
        else:
            scope.rows.add(row_key(name))
            if self.punct("(") and not self.legacy_hint():
                self.fail("no column alias list after the alias (`AS x(a, b)` renames columns; alias the columns in the subquery instead)")

    def is_trailer_word(self, t: SqlToken) -> bool:
        """Dialect words that follow a table without being its alias (index hints, ``NATURAL``, ...)."""
        if self.my:
            return t.value in ("USE", "FORCE", "IGNORE", "PARTITION") or (t.value == "LOCK" and self.word("IN", 1) and self.word("SHARE", 2))
        if self.lite:
            return t.value == "INDEXED" or t.value == "NOT"
        return False

    def record_table(self, parts: list[NamePart], at: int, scope: Scope) -> None:
        scope.rows.add(row_key(parts[-1].text))
        if len(parts) == 1 and self.is_cte(parts[0]):
            return
        self.objects.append(ObjectRef(parts, at))

    def is_cte(self, part: NamePart) -> bool:
        key = cte_key(part.text, part.quoted)
        for level in reversed(self.cte_levels):
            if key in level:
                return True
        return False

    def table_name(self) -> list[NamePart]:
        """A table name: ``[[catalog.]schema.]name`` (an empty schema in SQL Server's ``db..table``; ``#temp`` tables in SQL Server)."""
        parts: list[NamePart] = []
        first = self.tok
        if self.ms and _is_p(first, "#"):
            # `#local`: a name of this session; `##global` is every session's and is refused
            second = self.at(1)
            if _is_p(second, "#") and self.adjacent(0):
                self.fail("a table name (global temporary tables `##name` are not accepted)")
            if not _is_name_tok(second) or not self.adjacent(0):
                self.fail("a table name")
            parts.append(NamePart(f"#{second.raw}", False))  # type: ignore[union-attr]
            self.p += 2
        elif first is not None and (first.kind == "ident" or (first.kind == "word" and first.value not in self.structural)):
            if self.ms and first.kind == "ident" and first.raw.startswith("##"):
                self.fail("a table name (global temporary tables `##name` are not accepted)")
            parts.append(NamePart(first.raw, first.kind == "ident"))
            self.p += 1
        else:
            self.fail("a table name (a plain or quoted name, optionally schema-qualified)")
        while self.punct("."):
            n = self.at(1)
            if self.ms and _is_p(n, "."):
                # `db..table`
                parts.append(NamePart("", False))
                self.p += 1
                continue
            if not (n is not None and (n.kind == "ident" or (n.kind == "word" and n.value not in self.structural))):
                if _is_p(n, "*"):
                    self.fail("a table name (`name.*` is not a table)")
                self.fail("a name after the dot")
            if len(parts) >= MAX_NAME_PARTS_FOLLOWED:
                self.fail(f"a table name of at most {MAX_NAME_PARTS_FOLLOWED} parts (catalog.schema.name; linked-server names are not accepted)", n)
            parts.append(NamePart(n.raw, n.kind == "ident"))  # type: ignore[union-attr]
            self.p += 2
        return parts

    # ── Expressions ──────────────────────────────────────────────────

    def expr(self, no_and: bool = False, no_in: bool = False) -> _Summary:
        """The summary of an expression: a lone column, a lone ``alias.*``, or anything else."""
        return self.expr_core(no_and, no_in)

    def expr_list(self, close: str, allow_tail: bool = False) -> None:
        self.enter()
        if self.punct(close):
            self.p += 1
            self.leave()
            return
        while True:
            self.expr()
            if allow_tail and (self.word("PERCENT") or self.word("ROWS")):
                self.p += 1
            if self.punct(","):
                self.p += 1
                continue
            break
        self.expect_punct(close)
        self.leave()

    def expr_core(self, no_and: bool, no_in: bool) -> _Summary:
        """Every production that can call itself goes through ``enter()``; this is the one entry of every expression (``BETWEEN a AND b`` re-enters it)."""
        self.enter()
        try:
            return self.expr_loop(no_and, no_in)
        finally:
            self.leave()

    def expr_loop(self, no_and: bool, no_in: bool) -> _Summary:
        summary = self.operand()
        while True:
            t = self.tok
            if t is None:
                break
            if t.kind == "punct":
                op = self.operator_at()
                if op is None:
                    break
                if op[0] in JSON_OPERATORS:
                    self.json.append(JsonFact(self.p, op[0]))
                self.p += op[1]
                # `= ANY (...)`, `<> ALL (...)`
                if op[0] in COMPARISONS and (self.word("ANY") or self.word("SOME") or self.word("ALL")) and self.punct("(", 1):
                    self.p += 2
                    self.subquery_or_list()
                    summary = OTHER
                    continue
                self.operand()
                summary = OTHER
                continue
            if t.kind != "word":
                break
            v = t.value
            if v == "AND" or v == "OR" or v == "XOR":
                if no_and and v != "XOR":
                    break
                self.p += 1
                self.operand()
                summary = OTHER
                continue
            if (v == "DIV" or v == "MOD") and self.my:
                self.p += 1
                self.operand()
                summary = OTHER
                continue
            if v == "IS":
                self.p += 1
                if self.word("NOT"):
                    self.p += 1
                if self.word("NULL") or self.word("TRUE") or self.word("FALSE") or self.word("UNKNOWN"):
                    self.p += 1
                elif self.word("DISTINCT") and self.word("FROM", 1):
                    self.p += 2
                    self.operand()
                elif self.lite and not self.word("JSON"):
                    self.operand()
                elif self.word("JSON"):
                    self.p += 1
                else:
                    self.fail("NULL, TRUE, FALSE, UNKNOWN or DISTINCT FROM after IS")
                summary = OTHER
                continue
            if v == "ISNULL" or v == "NOTNULL":
                if self.ms:
                    break
                self.p += 1
                summary = OTHER
                continue
            not_ = False
            k = 0
            if v == "NOT":
                not_ = True
                k = 1
            w = self.at(k)
            if w is not None and w.kind == "word":
                if w.value == "BETWEEN":
                    self.p += k + 1
                    if self.word("SYMMETRIC") or self.word("ASYMMETRIC"):
                        self.p += 1
                    self.expr_core(True, no_in)
                    self.expect_word("AND", "AND in BETWEEN ... AND ...")
                    self.expr_core(True, no_in)
                    summary = OTHER
                    continue
                if w.value == "IN" and not no_in:
                    self.p += k + 1
                    if not self.punct("("):
                        self.fail("a list or a subquery in parentheses after IN (`IN <table>` is not followed)")
                    self.p += 1
                    self.subquery_or_list()
                    summary = OTHER
                    continue
                if w.value in ("LIKE", "ILIKE", "RLIKE", "REGEXP", "GLOB", "MATCH"):
                    self.p += k + 1
                    self.operand()
                    if self.word("ESCAPE"):
                        self.p += 1
                        self.operand()
                    summary = OTHER
                    continue
                if w.value == "SIMILAR" and self.word("TO", k + 1):
                    self.p += k + 2
                    self.operand()
                    if self.word("ESCAPE"):
                        self.p += 1
                        self.operand()
                    summary = OTHER
                    continue
                if w.value == "MEMBER" and self.my:
                    self.fail("a plain expression (MEMBER OF is not followed)")
            if not_:
                self.fail("LIKE, IN, BETWEEN or SIMILAR TO after NOT")
            break
        return summary

    def operator_at(self) -> tuple[str, int] | None:
        """The binary operator at the cursor: the longest known one made of adjacent punctuation tokens."""
        text = ""
        best: tuple[str, int] | None = None
        for k in range(4):
            t = self.at(k)
            if t is None or t.kind != "punct":
                break
            if k > 0 and not self.adjacent(k - 1):
                break
            text += t.value
            if text in OPERATORS:
                best = (text, k + 1)
        # `::` is a cast, `=>` a named argument: neither is a binary operator
        if best is not None and best[0] == "::":
            return None
        return best

    def subquery_or_list(self) -> None:
        """``( ... )`` after ``IN (`` or ``ANY (``: a subquery or an expression list; the open parenthesis is consumed."""
        if self.word("SELECT") or self.word("WITH") or self.word("VALUES"):
            self.with_clause("a subquery", lambda: self.query_sub())
            self.expect_punct(")")
        else:
            self.with_clause("an expression", lambda: self.expr_list(")"))

    def operand(self) -> _Summary:
        """One operand with its prefix operators and postfix forms."""
        # Prefix operators (a loop, so a long run of them cannot recurse)
        prefixed = False
        while True:
            t = self.tok
            if t is not None and t.kind == "punct" and t.value in PREFIX_OPERATORS:
                self.p += 1
                prefixed = True
                continue
            # PostgreSQL: `@` is the prefix operator "absolute value" (`@id` reads the column `id`); a parameter only where the binder will rewrite it
            if self.pg and t is not None and t.kind == "punct" and t.value in PG_PREFIX_OPERATORS and not self.is_bound_parameter():
                self.p += 1
                prefixed = True
                continue
            if _is_w(t, "NOT") and not self.word("LIKE", 1):
                self.p += 1
                prefixed = True
                continue
            if _is_w(t, "BINARY") and self.my:
                self.p += 1
                prefixed = True
                continue
            break
        summary = self.primary()
        summary = self.postfix(summary)
        return OTHER if prefixed else summary

    def postfix(self, summary: _Summary) -> _Summary:
        while True:
            t = self.tok
            if t is None:
                return summary
            if t.kind == "punct":
                if t.value == ":" and self.punct(":", 1) and self.adjacent(0):
                    self.p += 2
                    self.cast_type()
                    summary = OTHER
                    continue
                if t.value == "[" and self.pg:
                    self.p += 1
                    self.enter()
                    while True:
                        if not self.punct(":") and not self.punct("]"):
                            self.expr()
                        if self.punct(":"):
                            self.p += 1
                            continue
                        break
                    self.leave()
                    self.expect_punct("]")
                    summary = OTHER
                    continue
                if t.value == "." and self.after_close():
                    # `(expression).field` or `call(...).method(...)`
                    n = self.at(1)
                    if _is_p(n, "*"):
                        self.fail("no `(expression).*` (a whole row used as a value)")
                    if not _is_name_tok(n):
                        self.fail("a field name after the dot")
                    self.mention(self.p + 1, n.raw, "field")  # type: ignore[union-attr]
                    self.p += 2
                    if self.punct("("):
                        self.p += 1
                        self.call_args(ascii_lower(n.raw))  # type: ignore[union-attr]
                    summary = OTHER
                    continue
                return summary
            if t.kind == "word":
                if t.value == "COLLATE":
                    self.p += 1
                    if not _is_name_tok(self.tok) and (self.tok is None or self.tok.kind != "literal"):
                        self.fail("a collation name")
                    self.p += 1
                    while self.punct(".") and _is_name_tok(self.at(1)):
                        self.p += 2
                    summary = OTHER
                    continue
                if t.value == "AT" and self.word("TIME", 1) and self.word("ZONE", 2):
                    self.p += 3
                    self.enter()
                    self.operand()
                    self.leave()
                    summary = OTHER
                    continue
                if t.value == "AT" and self.word("LOCAL", 1):
                    self.p += 2
                    summary = OTHER
                    continue
            return summary

    def after_close(self) -> bool:
        """Whether the token before the cursor closes an expression (``)`` or ``]``)."""
        before = self.at(-1)
        return _is_p(before, ")") or _is_p(before, "]")

    def primary(self) -> _Summary:
        t = self.tok
        if t is None:
            return self.fail("an expression")
        kind = t.kind
        if kind == "literal":
            self.p += 1
            return OTHER
        if kind == "punct":
            return self.primary_punct(t)
        if kind == "ident":
            if t.dq and not self.punct(".", 1) and not self.punct("(", 1):
                # A string where a value stands (MySQL without ANSI_QUOTES); the ANSI reading reads a name and is checked too
                self.p += 1
                return OTHER
            return self.name_or_call()
        return self.primary_word(t)

    def primary_punct(self, t: SqlToken) -> _Summary:
        v = t.value
        if v == "(":
            self.p += 1
            self.enter()
            try:
                if self.word("SELECT") or self.word("WITH"):
                    self.with_clause("a subquery", lambda: self.query_sub())
                    self.expect_punct(")")
                    return OTHER
                if self.punct(")"):
                    # `()`: an empty grouping set
                    self.p += 1
                    return OTHER

                def items() -> None:
                    while True:
                        self.expr()
                        if self.punct(","):
                            self.p += 1
                            continue
                        break

                self.with_clause("an expression", items)
                if self.word("UNION") or self.word("INTERSECT") or self.word("EXCEPT"):
                    self.fail("a plain expression in parentheses (a set operation of parenthesised queries is not followed inside an expression)")
                self.expect_punct(")")
            finally:
                self.leave()
            return OTHER
        if v == "?":
            self.p += 1
            if self.tok is not None and self.tok.kind == "literal" and self.tok.value == "N" and self.adjacent(-1):
                self.p += 1
            return OTHER
        if v == ":" or v == "$":
            # SQL Server has no `$name` parameters: `$IDENTITY`, `$ROWGUID` and `$action` read the identity column, the rowguid column or the MERGE action under another name
            if self.ms:
                return self.fail("an expression (`$IDENTITY`, `$ROWGUID` and `$action` stand for columns under another name and are not followed)")
            if _is_name_tok(self.at(1)) and self.adjacent(0):
                self.p += 2
                return OTHER
            return self.fail("a value")
        if v == "@":
            return self.parameter()
        if v == "*":
            return self.fail("an expression (`*` stands only as a whole select item or inside COUNT(...))")
        return self.fail("an expression")

    def is_bound_parameter(self) -> bool:
        """PostgreSQL: whether the ``@`` at the cursor starts ``@name`` with ``name`` one of the request's parameters (the binder rewrites it to ``$n``: the
        server never sees the ``@``).  Exact name, no space between."""
        n = self.at(1)
        return self.parameter_names is not None and n is not None and _is_name_tok(n) and n.kind == "word" and self.adjacent(0) and n.raw in self.parameter_names

    def parameter(self) -> _Summary:
        """``@name``, ``@@name``, ``@@global.name`` (variables and parameters)."""
        self.p += 1
        if self.punct("@") and self.adjacent(-1):
            self.p += 1
        if not _is_name_tok(self.tok) or not self.adjacent(-1):
            self.fail("a parameter name after `@`")
        self.p += 1
        while self.punct(".") and _is_name_tok(self.at(1)) and self.my:
            self.p += 2
        return OTHER

    def primary_word(self, t: SqlToken) -> _Summary:
        v = t.value
        nxt = self.at(1)
        # Prefixed strings, only where the dialect has the form (`n'x'` elsewhere is the name `n` with the alias `'x'`)
        if nxt is not None and nxt.kind == "literal" and nxt.value == "S" and self.adjacent(0) and self.prefixed_string(t):
            self.p += 2
            return OTHER
        # A word the engine can read as a column of that name stays a column here (a mask rule on that name applies); live per dialect
        if v in COLUMN_WORDS[self.dialect] and not _is_p(nxt, "(") and not (nxt is not None and nxt.kind == "literal" and nxt.value == "S" and self.typed_literal_word(v)):
            return self.name_or_call()
        if v in ("NULL", "TRUE", "FALSE", "UNKNOWN"):
            self.p += 1
            return OTHER
        if v == "CASE":
            return self.case_expression()
        if v == "EXISTS":
            if self.punct("(", 1):
                self.p += 2
                self.enter()
                if not (self.word("SELECT") or self.word("WITH") or self.word("VALUES")):
                    self.fail("a subquery (SELECT ...) after EXISTS (")
                self.with_clause("a subquery", lambda: self.query_sub(True))
                self.leave()
                self.expect_punct(")")
                return OTHER
        elif v == "GROUPING":
            if self.word("SETS", 1) and self.punct("(", 2):
                self.p += 2
                return self.primary_punct(self.tok)  # type: ignore[arg-type]
        elif v == "ARRAY":
            if self.punct("[", 1) and self.pg:
                self.p += 2
                self.enter()
                self.expr_list("]")
                self.leave()
                return OTHER
        elif v == "INTERVAL":
            # `INTERVAL '1 day'` is PostgreSQL's, `INTERVAL expr unit` MySQL's; SQL Server and SQLite have none
            if (self.pg or self.my) and (
                (nxt is not None and nxt.kind == "literal")
                or (self.my and nxt is not None and not _is_p(nxt, "(") and not _is_p(nxt, ".") and not (nxt.kind == "punct"))
            ):
                self.p += 1
                self.enter()
                self.operand()
                self.leave()
                if self.tok is not None and self.tok.kind == "word" and self.tok.value in INTERVAL_UNITS:
                    self.p += 1
                    if self.word("TO") and self.at(1) is not None and self.at(1).kind == "word" and self.at(1).value in INTERVAL_UNITS:  # type: ignore[union-attr]
                        self.p += 2
                return OTHER
        # Typed literal: `date '2020-01-01'`
        if nxt is not None and nxt.kind == "literal" and nxt.value == "S" and not _is_p(self.at(1), "("):
            if self.typed_literal_word(v):
                self.p += 2
                return OTHER
            if self.pg and REG_TYPE.match(t.raw):
                self.fail(f"no cast to {t.raw.lower()} (it resolves an object by name)")
        if _is_p(nxt, "(") and not (v in self.structural and not self.is_function_word(v)):
            return self.name_or_call()
        if v in CONSTANT_WORDS:
            self.p += 1
            return OTHER
        if v in self.structural and v not in self.alias:
            return self.fail("an expression (a column name, a literal, a function call, CASE, EXISTS or a subquery)")
        return self.name_or_call()

    def typed_literal_word(self, v: str) -> bool:
        """Whether the word is a typed-literal type of the dialect (``date '2020-01-01'``): PostgreSQL all of them, MySQL ``DATE``, ``TIME``, ``TIMESTAMP``, the others none."""
        return v in TYPED_LITERAL_WORDS if self.pg else v in MYSQL_TYPED_LITERALS if self.my else False

    def prefixed_string(self, t: SqlToken) -> bool:
        """Whether the word is the prefix of a string literal written right after it (``N'x'``, ``X'1F'``, ``B'01'``, ``E'x'``, ``_utf8'x'``) in this dialect."""
        v = t.value
        if v == "N":
            return t.raw == "N" if self.ms else (self.my or self.pg)
        if v == "X":
            return self.my or self.pg or self.lite
        if v == "B":
            return self.my or self.pg
        if v == "E":
            return self.pg
        return self.my and _MYSQL_CHARSET_PREFIX.match(v) is not None

    @staticmethod
    def is_function_word(v: str) -> bool:
        """Structural words that are functions too (``LEFT(x, 2)``, ``REPLACE``, ``IF``, ``INSERT(...)``, ``VALUES(col)``, ``COALESCE``)."""
        return v in ("LEFT", "RIGHT", "INSERT", "REPLACE", "VALUES", "IF", "DEFAULT", "USER", "COALESCE", "NULLIF", "CONVERT", "TRY_CONVERT", "DATABASE", "SCHEMA", "ROW")

    def case_expression(self) -> _Summary:
        self.p += 1
        self.enter()
        try:
            if not self.word("WHEN"):
                self.expr()
            whens = 0
            while self.word("WHEN"):
                self.p += 1
                self.expr()
                self.expect_word("THEN")
                self.expr()
                whens += 1
            if not whens:
                self.fail("WHEN after CASE")
            if self.word("ELSE"):
                self.p += 1
                self.expr()
            self.expect_word("END")
        finally:
            self.leave()
        return OTHER

    def name_or_call(self) -> _Summary:
        """A dotted name (column, table alias, schema) or a function call: ``a``, ``a.b``, ``a.b.c``, ``a.*``, ``f(...)``, ``s.f(...)``."""
        start_at = self.p
        parts: list[SqlToken] = []
        first = self.tok
        parts.append(first)  # type: ignore[arg-type]
        self.p += 1
        star = False
        while self.punct("."):
            n = self.at(1)
            if _is_p(n, "*"):
                star = True
                self.p += 2
                break
            if not _is_name_tok(n):
                self.fail("a name after the dot")
            # A keyword that cannot be a name, written after a dot
            parts.append(n)  # type: ignore[arg-type]
            self.p += 2
            if len(parts) > 4:
                self.fail("a name of at most four parts", n)
        if star:
            fact = self.star_fact(start_at, f"{'.'.join(x.raw for x in parts)}.*", False)
            # The qualifier of `alias.*`
            for q in parts:
                self.qualifier(q)
            return _Summary("star", star=fact)
        if self.punct("("):
            # A function call: the parts are its (schema) qualifier and name
            name = parts[-1]
            for i in range(len(parts) - 1):
                self.qualifier(parts[i], start_at + i * 2)
            self.p += 1
            lname = ascii_lower(name.raw)
            if _is_json_function(lname):
                self.json.append(JsonFact(start_at, f"{name.raw}(...)"))
            self.call_args(lname)
            return OTHER
        last = parts[-1]
        for i in range(len(parts) - 1):
            self.qualifier(parts[i], start_at + i * 2)
        mention = self.mention(start_at + (len(parts) - 1) * 2, last.raw, "column")
        if len(parts) > 1:
            mention.qual = parts[-2].raw
            mention.scope = self.scope
        if len(parts) == 1:
            self.bare_refs.append(BareRef(first.raw, start_at, self.scope))  # type: ignore[union-attr]
        return _Summary("col", mention=mention)

    def qualifier(self, t: SqlToken, at: int | None = None) -> None:
        """A name used before a dot: a table, alias or schema, or (not in scope) a masked column whose method or field is used."""
        self.qualifiers.append(BareRef(t.raw, self.p if at is None else at, self.scope))

    def mention(self, at: int, name: str, use: str | None) -> Mention:
        m = Mention(name, False, at, self.clause, use)
        self.mentions.append(m)
        return m

    def call_args(self, name: str) -> None:
        """After ``(`` of a function call: the arguments and what may follow the call."""
        self.enter()
        try:
            self.arg_list(name)
            # After the call: FILTER (WHERE ...), WITHIN GROUP (ORDER BY ...), OVER (...), IGNORE|RESPECT NULLS
            while True:
                t = self.tok
                if t is None or t.kind != "word":
                    break
                if t.value == "FILTER" and self.punct("(", 1) and self.word("WHERE", 2):
                    self.p += 3
                    self.with_clause("FILTER", lambda: self.expr())
                    self.expect_punct(")")
                    continue
                if t.value == "WITHIN" and self.word("GROUP", 1) and self.punct("(", 2):
                    self.p += 3
                    self.expect_word("ORDER")
                    self.expect_word("BY")
                    self.with_clause("ORDER BY", lambda: self.order_or_group_list("ORDER BY", None, False))
                    self.expect_punct(")")
                    continue
                if t.value == "OVER":
                    self.p += 1
                    if self.punct("("):
                        self.p += 1
                        self.window_spec()
                    elif _is_name_tok(self.tok):
                        self.p += 1
                    else:
                        self.fail("a window name or `(...)` after OVER")
                    continue
                if (t.value == "IGNORE" or t.value == "RESPECT") and self.word("NULLS", 1):
                    self.p += 2
                    continue
                break
        finally:
            self.leave()

    def arg_list(self, fname: str) -> None:
        if self.punct(")"):
            self.p += 1
            return
        # A subquery as the only argument: ARRAY(SELECT ...), EXISTS-like calls
        if self.word("SELECT") or self.word("WITH"):
            self.with_clause("a subquery", lambda: self.query_sub())
            self.expect_punct(")")
            return
        if self.word("DISTINCT") or self.word("ALL"):
            self.p += 1
        if fname == "trim" and (self.word("BOTH") or self.word("LEADING") or self.word("TRAILING")) and not self.punct(",", 1):
            self.p += 1
        is_count = fname == "count" or fname == "count_big"
        while True:
            if self.punct("*"):
                if not (is_count and self.punct(")", 1)):
                    self.fail("an argument (`*` stands only inside COUNT(*))")
                self.star_fact(self.p, "*", False, True)
                self.p += 1
            else:
                # Named arguments: `name => value`, `name := value`
                n = self.tok
                if n is not None and _is_name_tok(n) and ((self.punct("=", 1) and self.punct(">", 2)) or (self.punct(":", 1) and self.punct("=", 2))) and self.adjacent(1):
                    self.p += 3
                summary = self.with_clause(self.clause_of_call(fname), lambda: self.expr(False, fname == "position"))
                if summary.k == "star" and is_count:
                    # count(u.*): the star is exempt
                    summary.star.exempt = True
                self.arg_trailers()
            if self.punct(","):
                self.p += 1
                continue
            break
        if self.word("ORDER") and self.word("BY", 1):
            self.p += 2
            self.with_clause("ORDER BY", lambda: self.order_or_group_list("ORDER BY", None, False))
        if self.word("SEPARATOR"):
            self.p += 1
            if self.tok is None or self.tok.kind != "literal":
                self.fail("a string after SEPARATOR")
            self.p += 1
        if self.word("LIMIT") and self.my:
            self.p += 1
            self.expr()
        self.expect_punct(")")

    def clause_of_call(self, _fname: str) -> str:
        return "an expression in the select list" if self.clause == "the select list" else self.clause

    def arg_trailers(self) -> None:
        """What may follow an argument: ``AS type``, ``FROM x``, ``FOR x``, ``IN x``, ``PLACING x``, ``USING name``, ``IGNORE NULLS``."""
        while True:
            t = self.tok
            if t is None or t.kind != "word":
                return
            if t.value == "AS":
                self.p += 1
                self.cast_type_in_parentheses()
            elif t.value == "FROM" or t.value == "FOR" or t.value == "PLACING":
                self.p += 1
                self.expr()
            elif t.value == "IN":
                self.p += 1
                self.expr()
            elif t.value == "USING":
                self.p += 1
                if not _is_name_tok(self.tok):
                    self.fail("a character set name after USING")
                self.p += 1
            elif (t.value == "IGNORE" or t.value == "RESPECT") and self.word("NULLS", 1):
                self.p += 2
            else:
                return

    # ── Types ────────────────────────────────────────────────────────

    def cast_type(self) -> None:
        """The type after ``::``: ``name``, ``schema.name``, ``name(n, m)``, ``name[]``, and the multi-word types."""
        t = self.tok
        if t is None or not _is_name_tok(t) or (t.kind == "word" and t.value in self.structural and t.value not in self.alias and t.value != "ROW"):
            self.fail("a type name after `::`")
        if REG_TYPE.match(t.raw):  # type: ignore[union-attr]
            self.fail(f"no cast to {t.raw.lower()} (it resolves an object by name)")  # type: ignore[union-attr]
        last = t
        self.p += 1
        while self.punct(".") and _is_name_tok(self.at(1)):
            last = self.at(1)
            if REG_TYPE.match(last.raw):  # type: ignore[union-attr]
                self.fail(f"no cast to {last.raw.lower()} (it resolves an object by name)")  # type: ignore[union-attr]
            self.p += 2
        v = last.value if last.kind == "word" else ""  # type: ignore[union-attr]
        # Multi-word types
        if v == "DOUBLE" and self.word("PRECISION"):
            self.p += 1
        elif (v == "CHARACTER" or v == "CHAR" or v == "BIT") and self.word("VARYING"):
            self.p += 1
        self.type_args()
        if (v == "TIMESTAMP" or v == "TIME") and (self.word("WITH") or self.word("WITHOUT")) and self.word("TIME", 1) and self.word("ZONE", 2):
            self.p += 3
        while self.pg and self.punct("["):
            self.p += 1
            if self.tok is not None and self.tok.kind == "literal":
                self.p += 1
            self.expect_punct("]")

    def type_args(self) -> None:
        if not self.punct("("):
            return
        self.p += 1
        while True:
            a = self.tok
            if a is not None and (a.kind == "literal" or (a.kind == "word" and a.value in ("MAX", "CHAR", "BYTE"))):
                self.p += 1
            else:
                self.fail("a number in the type arguments")
            if self.punct(","):
                self.p += 1
                continue
            break
        self.expect_punct(")")

    def cast_type_in_parentheses(self) -> None:
        """The type in ``CAST(x AS type)``: words, optional arguments, up to ``)`` or ``,``."""
        words = 0
        while True:
            t = self.tok
            if t is None or _is_p(t, ")") or _is_p(t, ","):
                break
            if t.kind == "word" or t.kind == "ident":
                if REG_TYPE.match(t.raw):
                    self.fail(f"no cast to {t.raw.lower()} (it resolves an object by name)")
                self.p += 1
                while self.punct(".") and _is_name_tok(self.at(1)):
                    if REG_TYPE.match(self.at(1).raw):  # type: ignore[union-attr]
                        self.fail(f"no cast to {self.at(1).raw.lower()} (it resolves an object by name)")  # type: ignore[union-attr]
                    self.p += 2
                words += 1
                if words > 8:
                    self.fail("a type name")
                continue
            if _is_p(t, "("):
                self.type_args()
                continue
            if _is_p(t, "[") and self.pg:
                self.p += 1
                if self.tok is not None and self.tok.kind == "literal":
                    self.p += 1
                self.expect_punct("]")
                continue
            self.fail("a type name")
        if not words:
            self.fail("a type name")

    # ── Windows ──────────────────────────────────────────────────────

    def window_spec(self) -> None:
        """``[name] [PARTITION BY ...] [ORDER BY ...] [ROWS|RANGE|GROUPS frame] )``: the open parenthesis is consumed."""
        self.enter()
        try:
            if _is_name_tok(self.tok) and not self.word("PARTITION") and not self.word("ORDER") and not self.word("ROWS") and not self.word("RANGE") and not self.word("GROUPS"):
                self.p += 1
            if self.word("PARTITION") and self.word("BY", 1):
                self.p += 2
                self.with_clause("PARTITION BY", lambda: self.expr_list0())
            if self.word("ORDER") and self.word("BY", 1):
                self.p += 2
                self.with_clause("ORDER BY", lambda: self.order_or_group_list("ORDER BY", None, False))
            if self.word("ROWS") or self.word("RANGE") or self.word("GROUPS"):
                self.p += 1

                def frame() -> None:
                    if self.word("BETWEEN"):
                        self.p += 1
                        self.frame_bound()
                        self.expect_word("AND")
                        self.frame_bound()
                    else:
                        self.frame_bound()
                    if self.word("EXCLUDE"):
                        self.p += 1
                        if self.word("CURRENT"):
                            self.p += 2
                        elif self.word("NO"):
                            self.p += 2
                        elif self.word("GROUP") or self.word("TIES"):
                            self.p += 1
                        else:
                            self.fail("CURRENT ROW, GROUP, TIES or NO OTHERS")

                self.with_clause("a window frame", frame)
            self.expect_punct(")")
        finally:
            self.leave()

    def expr_list0(self) -> None:
        while True:
            self.expr()
            if self.punct(","):
                self.p += 1
                continue
            break

    def frame_bound(self) -> None:
        if self.word("UNBOUNDED") and (self.word("PRECEDING", 1) or self.word("FOLLOWING", 1)):
            self.p += 2
        elif self.word("CURRENT") and self.word("ROW", 1):
            self.p += 2
        else:
            self.expr()
            if self.word("PRECEDING") or self.word("FOLLOWING"):
                self.p += 1
            else:
                self.fail("PRECEDING or FOLLOWING")

    # ── Writes ───────────────────────────────────────────────────────

    def target(self, scope: Scope) -> None:
        at = self.p
        if self.word("ONLY"):
            self.fail("a table name (ONLY is not followed)")
        parts = self.table_name()
        self.record_table(parts, at, scope)

    def target_alias(self, scope: Scope) -> None:
        """``[AS] alias`` of a write's target that is no SET, FROM, WHERE, USING or OUTPUT."""
        if self.word("AS"):
            self.p += 1
            if not _is_name_tok(self.tok):
                self.fail("an alias after AS")
            scope.rows.add(row_key(self.tok.raw))  # type: ignore[union-attr]
            self.name_mention(self.p, self.tok.raw)  # type: ignore[union-attr]
            self.p += 1
            return
        a = self.tok
        if a is not None and self.is_alias_token(a) and not (a.kind == "word" and a.value in ("SET", "WHERE", "FROM", "USING", "VALUES", "OUTPUT", "DEFAULT", "ON")):
            scope.rows.add(row_key(a.raw))
            self.name_mention(self.p, a.raw)
            self.p += 1

    def write_top(self) -> None:
        """SQL Server's ``TOP (n) [PERCENT]`` after INSERT, UPDATE or DELETE."""
        if not (self.ms and self.word("TOP")):
            return
        self.p += 1

        def count() -> None:
            if self.punct("("):
                self.p += 1
                self.expr()
                self.expect_punct(")")
            elif self.tok is not None and self.tok.kind == "literal":
                self.p += 1
            else:
                self.fail("a number or `(expression)` after TOP")

        self.with_clause("TOP", count)
        if self.word("PERCENT"):
            self.p += 1

    def insert(self) -> None:
        self.write = True
        scope = self.scope
        self.p += 1
        self.write_top()
        # INSERT OR REPLACE / IGNORE (SQLite, MySQL)
        if self.word("OR") and self.at(1) is not None and self.at(1).kind == "word":  # type: ignore[union-attr]
            self.p += 2
        if self.word("IGNORE") and self.my:
            self.p += 1
        if self.word("INTO"):
            self.p += 1
        elif not self.ms:
            self.fail("INTO after INSERT")
        self.target(scope)
        if self.word("AS") and not self.ms:
            self.target_alias(scope)
        if self.punct("(") and not (self.word("SELECT", 1) or self.word("WITH", 1) or self.punct("(", 1)):
            # The column list (a name is a mention of the column, which a masked column is refused in)
            self.p += 1

            def columns() -> None:
                while True:
                    n = self.tok
                    if not _is_name_tok(n):
                        self.fail("a column name")
                    self.mention(self.p, n.raw, "column")  # type: ignore[union-attr]
                    self.p += 1
                    if self.punct(".") and _is_name_tok(self.at(1)):
                        self.mentions.pop()
                        self.mention(self.p + 1, self.at(1).raw, "column")  # type: ignore[union-attr]
                        self.p += 2
                    if self.punct(","):
                        self.p += 1
                        continue
                    break

            self.with_clause("the INSERT column list", columns)
            self.expect_punct(")")
        if self.word("OUTPUT") and self.ms:
            self.output_items()
        if self.word("DEFAULT") and self.word("VALUES", 1):
            self.p += 2
        elif self.word("VALUES") or self.word("SELECT") or self.word("WITH") or self.punct("("):
            self.insert_source()
        else:
            self.fail("VALUES, SELECT or DEFAULT VALUES")
        # Upserts
        if self.word("ON"):
            if self.word("CONFLICT", 1) and (self.pg or self.lite):
                self.p += 2
                if self.punct("("):
                    self.p += 1
                    self.with_clause("ON CONFLICT", lambda: self.expr_list(")"))
                    if self.word("WHERE"):
                        self.p += 1
                        self.with_clause("ON CONFLICT", lambda: self.expr())
                elif self.word("ON") and self.word("CONSTRAINT", 1):
                    self.p += 3
                self.expect_word("DO")
                if self.word("NOTHING"):
                    self.p += 1
                else:
                    self.expect_word("UPDATE")
                    self.expect_word("SET")
                    self.assignments()
                    if self.word("WHERE"):
                        self.p += 1
                        self.with_clause("WHERE", lambda: self.expr())
            elif self.word("DUPLICATE", 1) and self.word("KEY", 2) and self.word("UPDATE", 3) and self.my:
                self.p += 4
                self.assignments()
            else:
                self.fail("ON CONFLICT or ON DUPLICATE KEY UPDATE")
        if self.word("RETURNING") and not self.ms and not self.my:
            self.returning()

    def insert_source(self) -> None:
        self.with_clause("the inserted rows", lambda: self.query_sub())

    def returning(self) -> None:
        self.p += 1
        info = SelectInfo()
        # PostgreSQL 18: `old` and `new` are rows (the whole row before and after) in a RETURNING list: a bare use of either is a whole row
        outer = self.scope
        if self.pg:
            self.scope = Scope(outer)
            self.scope.rows.add("old")
            self.scope.rows.add("new")
        try:
            self.with_clause("RETURNING", lambda: self.select_items(info, True, False, []))
        finally:
            self.scope = outer

    def output_items(self) -> None:
        self.p += 1
        info = SelectInfo()
        self.with_clause("OUTPUT", lambda: self.select_items(info, True, False, ["FROM", "WHERE", "VALUES", "SELECT", "DEFAULT", "WITH"]))
        if self.word("INTO"):
            self.fail("no OUTPUT ... INTO (it copies values into a table)")

    def assignments(self) -> None:
        def run() -> None:
            while True:
                if self.punct("("):
                    self.p += 1
                    while True:
                        if not _is_name_tok(self.tok):
                            self.fail("a column name")
                        self.mention(self.p, self.tok.raw, "column")  # type: ignore[union-attr]
                        self.p += 1
                        if self.punct(","):
                            self.p += 1
                            continue
                        break
                    self.expect_punct(")")
                else:
                    # `col`, `alias.col`, `schema.alias.col`
                    if not _is_name_tok(self.tok):
                        self.fail("a column name before `=`")
                    last = self.tok
                    at = self.p
                    self.p += 1
                    while self.punct(".") and _is_name_tok(self.at(1)):
                        last = self.at(1)
                        at = self.p + 1
                        self.p += 2
                    self.mention(at, last.raw, "column")  # type: ignore[union-attr]
                if not self.punct("="):
                    self.fail("`=` in an assignment")
                self.p += 1
                self.expr()
                if self.punct(","):
                    self.p += 1
                    continue
                break

        self.with_clause("SET", run)

    def update(self) -> None:
        self.write = True
        scope = self.scope
        self.p += 1
        self.write_top()
        if self.word("OR") and self.at(1) is not None and self.at(1).kind == "word":  # type: ignore[union-attr]
            self.p += 2
        if self.word("IGNORE") and self.my:
            self.p += 1
        if self.my and (self.word("LOW_PRIORITY") or self.word("IGNORE")):
            self.p += 1
        # SQL Server: `UPDATE u SET ... FROM users u JOIN ...`: the target may be an alias of the FROM list, so it is recorded after that list is read
        deferred = self.defer_target() if self.ms else None
        if deferred is None:
            self.target(scope)
        self.target_alias(scope)
        before = set(scope.rows)
        # MySQL: `UPDATE a JOIN b ON ... SET ...`
        while self.my and self.join_starts():
            self.join(scope)
        self.expect_word("SET")
        self.assignments()
        if self.word("OUTPUT") and self.ms:
            self.output_items()
        if self.word("FROM"):
            self.p += 1
            self.with_clause("FROM", lambda: self.from_list(scope))
        if deferred is not None:
            # The target is an alias of the FROM list only when that list (not the target's own alias) introduced the name
            key = row_key(deferred[0][0].text) if len(deferred[0]) == 1 else None
            if not (key is not None and key in scope.rows and key not in before):
                self.record_table(deferred[0], deferred[1], scope)
        if self.word("WHERE"):
            self.p += 1
            self.with_clause("WHERE", lambda: self.expr())
        self.query_tail(None)
        if self.word("RETURNING") and not self.ms and not self.my:
            self.returning()

    def defer_target(self) -> tuple[list[NamePart], int]:
        """SQL Server's UPDATE target, read but not recorded yet."""
        at = self.p
        if self.word("ONLY"):
            self.fail("a table name (ONLY is not followed)")
        parts = self.table_name()
        return parts, at

    def delete(self) -> None:
        self.write = True
        scope = self.scope
        self.p += 1
        self.write_top()
        if self.my and (self.word("LOW_PRIORITY") or self.word("QUICK") or self.word("IGNORE")):
            self.p += 1
        # `DELETE a[, b] FROM list` (MySQL, SQL Server): the targets are tables or aliases of the FROM list
        if (self.my or self.ms) and _is_name_tok(self.tok) and not self.word("FROM") and (self.word("FROM", 1) or self.punct(",", 1)):
            targets: list[SqlToken] = []
            while True:
                if not _is_name_tok(self.tok):
                    self.fail("a table or alias name")
                targets.append(self.tok)  # type: ignore[arg-type]
                self.p += 1
                if self.punct(",") and self.my:
                    self.p += 1
                    continue
                break
            self.expect_word("FROM")
            self.with_clause("FROM", lambda: self.from_list(scope))
            for t in targets:
                if row_key(t.raw) not in scope.rows:
                    self.fail("a delete target that is a table or alias of the FROM list", t)
            if self.word("WHERE"):
                self.p += 1
                self.with_clause("WHERE", lambda: self.expr())
            self.query_tail(None)
            return
        if self.word("FROM"):
            self.p += 1
        elif not self.ms:
            self.fail("FROM after DELETE")
        self.target(scope)
        self.target_alias(scope)
        if self.word("OUTPUT") and self.ms:
            self.output_items()
        if self.word("USING") and (self.pg or self.my):
            self.p += 1
            self.with_clause("USING", lambda: self.from_list(scope))
        elif self.word("FROM") and self.ms:
            self.p += 1
            self.with_clause("FROM", lambda: self.from_list(scope))
        if self.word("WHERE"):
            self.p += 1
            self.with_clause("WHERE", lambda: self.expr())
        self.query_tail(None)
        if self.word("RETURNING") and not self.ms and not self.my:
            self.returning()


#: The productions of the recogniser that recurse, each through ``self.enter()`` (one counter, ``MAX_DEPTH``): the entry of every expression (``expr_core``,
#: which ``BETWEEN`` re-enters), expression lists, subqueries, FROM items, ``CASE``, call arguments, window specifications, parentheses, ``ARRAY[...]``,
#: subscripts, ``EXISTS``, ``AT TIME ZONE`` and ``INTERVAL`` operands, ``TOP (...)``.  Python and Node refuse the same shapes at the same depth.
RECURSIVE_PRODUCTIONS: tuple[str, ...] = ("expr_core", "expr_list", "query_sub", "from_item", "case_expression", "call_args", "window_spec", "primary_punct", "primary_word", "postfix")
