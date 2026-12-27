"""Named ``@parameter`` binding for the SQL data explorer sources (the same rules as the Node and .NET servers, pinned
by the shared test vectors ``2026-12-19-reports-param-binding-vectors.json``)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping

from .data_explorer_js import ascii_upper, is_js_space

#: How a SQL driver takes parameters.  The first three are the shared ones: ``dollar`` (``$1, $2…``, Postgres: asyncpg),
#: ``question`` (``?``, MySQL's and SQLite's own placeholder) and ``named`` (``@name`` by name, SQL Server and SQLite).
#: Python's MySQL and SQL Server drivers take another form, so two more styles read the same SQL (``question`` and
#: ``named`` rules) and write the driver's placeholders: ``format`` (``%s`` with a list of values: aiomysql) and
#: ``pyformat`` (``%(name)s`` with a dict: pymssql).  Both double every literal ``%`` of the SQL, as those drivers
#: apply ``%`` formatting to the text.
SqlParameterStyle = Literal["dollar", "question", "named", "format", "pyformat"]

# What the quoting rules follow: the style, or the dialect the driver style reads.
_READS = {"dollar": "dollar", "question": "question", "named": "named", "format": "question", "pyformat": "named"}

def _is_letter_or_number(ch: str) -> bool:
    """``/[\\p{L}\\p{N}]/u`` tested on ONE UTF-16 code unit of JavaScript: a character outside the BMP is two units, and
    each half alone is no letter, so it ends the run."""
    return ord(ch) <= 0xFFFF and unicodedata.category(ch)[0] in "LN"


_NAME_START = re.compile(r"[A-Za-z_]")
_NAME_PART = re.compile(r"[A-Za-z0-9_]")
_DOLLAR_QUOTE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


class MissingParameterError(ValueError):
    """A name the query uses has no value (``code == "missing_parameter"``)."""

    code = "missing_parameter"

    def __init__(self, parameter: str) -> None:
        super().__init__(f"Missing parameter: @{parameter}")
        self.parameter = parameter


@dataclass
class BoundSqlQuery:
    """A query with its placeholders rewritten for a driver."""

    sql: str
    #: ``dollar``, ``question`` and ``format``: the values in placeholder order (a list).  ``named`` and
    #: ``pyformat``: the values by the names the SQL uses (a dict).
    values: Any
    #: The names the statement declares or assigns itself (``DECLARE @x``, ``SET @x = 1``, ``@x := 1``), as the SQL
    #: writes them first.  They are not parameters: the SQL keeps them as they are and no value is bound.
    declared: list[str] = field(default_factory=list)
    #: The supplied parameters that name a declared variable, as the caller wrote them: their value is not used.
    ignored: list[str] = field(default_factory=list)


def escape_percent(text: str) -> str:
    """A fragment of SQL (a quoted name, a literal) made safe to pass through a driver that applies ``%`` formatting to the
    whole statement when it has arguments (``aiomysql``, ``pymssql``): every ``%`` is doubled.  Use it on the names and
    literals a provider writes into a statement that also has ``%s`` placeholders."""
    return text.replace("%", "%%")


def has_parameters(parameters: Any) -> bool:
    """Whether ``parameters`` holds something to bind (a query without parameters runs untouched).  Only a mapping is
    bound: a list is the driver's own positional form."""
    return isinstance(parameters, Mapping) and len(parameters) > 0


def _skip_quoted(sql: str, i: int, quote: str, backslash: bool) -> int:
    """The index after the ``quote``-delimited text starting at ``i`` (a doubled quote is an escape; ``backslash`` also escapes)."""
    j = i + 1
    n = len(sql)
    while j < n:
        if backslash and sql[j] == "\\":
            j += 2
        elif sql[j] == quote and j + 1 < n and sql[j + 1] == quote:
            j += 2
        elif sql[j] == quote:
            return j + 1
        else:
            j += 1
    return n


def _skip_bracket(sql: str, i: int) -> int:
    """The index after the ``[name]`` starting at ``i`` (``]]`` is an escape)."""
    j = i + 1
    n = len(sql)
    while j < n:
        if sql[j] == "]" and j + 1 < n and sql[j + 1] == "]":
            j += 2
        elif sql[j] == "]":
            return j + 1
        else:
            j += 1
    return n


def _skip_block_comment(sql: str, i: int, nested: bool) -> int:
    """The index after the block comment starting at ``i``; they nest where ``nested``."""
    depth = 0
    j = i
    n = len(sql)
    while j < n:
        if sql.startswith("/*", j) and (nested or depth == 0):
            depth += 1
            j += 2
        elif sql.startswith("*/", j):
            depth -= 1
            j += 2
            if depth == 0:
                return j
        else:
            j += 1
    return n


def _line_end(sql: str, i: int) -> int:
    end = sql.find("\n", i)
    return len(sql) if end < 0 else end



# ── Names the statement declares itself ─────────────────────────────────────────────────────────────────────────────

#: Words that start a statement (or end the list a ``DECLARE``, ``SET`` or ``SELECT`` is reading).
_STATEMENT_WORDS = frozenset((
    "SELECT SET INSERT UPDATE DELETE MERGE EXEC EXECUTE IF ELSE WHILE BEGIN END RETURN PRINT WITH DECLARE CREATE ALTER DROP "
    "TRUNCATE THROW RAISERROR USE GO OPEN CLOSE FETCH DEALLOCATE FOR CALL PREPARE WAITFOR BACKUP RESTORE"
).split())
#: What also ends the list of a ``SET`` (``UPDATE t SET @a = x, b = y WHERE ...``) or of a ``SELECT``.
_SET_END_WORDS = _STATEMENT_WORDS | {"FROM", "WHERE", "OUTPUT", "OPTION", "ORDER", "LIMIT"}
_SELECT_END_WORDS = _STATEMENT_WORDS | {
    "FROM", "WHERE", "GROUP", "HAVING", "ORDER", "UNION", "INTERSECT", "EXCEPT", "INTO", "OPTION", "LIMIT", "OFFSET", "WINDOW",
}
#: What may stand between ``SELECT`` and its first item.
_SELECT_PREFIX_WORDS = frozenset({"ALL", "DISTINCT", "TOP", "PERCENT", "TIES"})
#: Operators that assign: ``=``, ``:=`` and the compound forms.
_ASSIGN_OPERATORS = frozenset({"=", ":=", "+=", "-=", "*=", "/=", "%=", "&=", "^=", "|="})
_OPERATOR_PAIRS = frozenset({":=", "+=", "-=", "*=", "/=", "%=", "&=", "^=", "|=", "<=", ">=", "<>", "!="})


@dataclass
class _Token:
    kind: str  # word, var, sysvar, num, str, op, punct
    text: str


def _tokens(sql: str, style: SqlParameterStyle) -> list[_Token]:
    """The tokens of a statement for the declared-name reading: words, ``@name`` variables, numbers, operators and
    punctuation.  Strings, quoted identifiers and comments are skipped by the binder's own rules (a string is one ``str``
    token, a comment none)."""
    reads = _READS[style]
    mysql = reads == "question"
    sql_server = reads == "named"
    n = len(sql)
    out: list[_Token] = []
    i = 0
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        end = -1
        kind = "str"
        if c == "'":
            end = _skip_quoted(sql, i, "'", mysql)
        elif c == '"':
            end = _skip_quoted(sql, i, '"', mysql)
        elif c == "`":
            end = _skip_quoted(sql, i, "`", False)
        elif c == "[" and sql_server:
            end = _skip_bracket(sql, i)
        elif c == "-" and nxt == "-":
            end, kind = _line_end(sql, i), "comment"
        elif c == "#" and mysql:
            end, kind = _line_end(sql, i), "comment"
        elif c == "/" and nxt == "*":
            end, kind = _skip_block_comment(sql, i, sql_server), "comment"
        if end >= 0:
            if kind == "str":
                out.append(_Token("str", sql[i:end]))
            i = end
            continue
        if is_js_space(c):
            i += 1
        elif c == "@":
            if nxt == "@":
                j = i + 2
                while j < n and _NAME_PART.match(sql[j]):
                    j += 1
                out.append(_Token("sysvar", sql[i:j]))
                i = max(j, i + 2)
            elif nxt and _NAME_START.match(nxt) and not (i > 0 and _NAME_PART.match(sql[i - 1])):
                j = i + 2
                while j < n and _NAME_PART.match(sql[j]):
                    j += 1
                out.append(_Token("var", sql[i + 1 : j]))
                i = j
            else:
                out.append(_Token("punct", "@"))
                i += 1
        elif _NAME_START.match(c):
            j = i + 1
            while j < n and _NAME_PART.match(sql[j]):
                j += 1
            out.append(_Token("word", sql[i:j]))
            i = j
        elif "0" <= c <= "9":
            j = i + 1
            while j < n and (_is_letter_or_number(sql[j]) or sql[j] == "."):
                j += 1
            out.append(_Token("num", sql[i:j]))
            i = j
        elif sql[i : i + 2] in _OPERATOR_PAIRS:
            out.append(_Token("op", sql[i : i + 2]))
            i += 2
        elif c in "=+-*/%&|^<>!:~":
            out.append(_Token("op", c))
            i += 1
        else:
            out.append(_Token("punct", c))
            i += 1
    return out


def declared_names(query: str, style: SqlParameterStyle) -> list[str]:
    """The ``@name`` variables a statement (or a whole script) declares or assigns itself, in order of first appearance, as the
    SQL writes them.  Such a name is the statement's own variable, not a parameter.  Only the styles that read ``@name``
    (``named``, ``pyformat``: T-SQL; ``question``, ``format``: MySQL) have any; ``dollar`` (PostgreSQL) has none.

    A name is declared or assigned by one of these, wherever it stands in the text (names compare without regard to case):

    1. T-SQL ``DECLARE``: the name that follows ``DECLARE`` and each one that follows a comma at the list's own parenthesis
       depth (``DECLARE @a int, @b int = @p``).  The list ends at ``;`` or at a word that starts another statement
       (``SELECT``, ``SET``, ``FOR``, ``END`` outside a ``CASE``, ...).
    2. ``SET``: an item of the ``SET`` list that starts with the name followed by an assignment operator (``=``, ``:=``,
       ``+=``, ``-=``, ``*=``, ``/=``, ``%=``, ``&=``, ``^=``, ``|=``): ``SET @x = 1``, ``SET @a = 1, @b = 2``,
       ``UPDATE t SET @v = col``.  The list ends at ``;``, at ``FROM``, ``WHERE``, ``OUTPUT``, ``OPTION``, ``ORDER``, ``LIMIT``
       or at a word that starts another statement.
    3. T-SQL ``SELECT``: an item of the select list that starts with the name followed by an assignment operator
       (``SELECT @a = 1, @b = col FROM t``); ``ALL``, ``DISTINCT`` and ``TOP n [PERCENT] [WITH TIES]`` may come first.  The
       list ends at ``;``, ``FROM``, ``WHERE``, ``GROUP``, ``HAVING``, ``ORDER``, ``UNION``, ``INTERSECT``, ``EXCEPT``, ``INTO``,
       ``OPTION``, ``LIMIT``, ``OFFSET``, ``WINDOW`` or a word that starts another statement.  (In MySQL ``SELECT @x = 1`` is a
       comparison, so this rule is T-SQL's only.)
    4. MySQL ``:=``: any name directly followed by ``:=`` (``SELECT @n := @n + 1``).
    5. ``INTO``: the names of the list that follows ``INTO`` (``SELECT 1 INTO @a, @b``, ``FETCH c INTO @a, @b``).

    Parentheses nest: a ``SET`` or ``SELECT`` inside ``( ... )`` does not end or start a list of the outer one, and the items of
    a list are found only at the depth where the list began.  A name in ``@@name`` is a system variable and never a parameter."""
    reads = _READS[style]
    tsql = reads == "named"
    mysql = reads == "question"
    if not (tsql or mysql):
        return []
    tokens = _tokens(query, style)
    found: dict[str, str] = {}

    def add(name: str) -> None:
        found.setdefault(name.lower(), name)

    def assigns(index: int) -> bool:
        return index + 1 < len(tokens) and tokens[index + 1].kind == "op" and tokens[index + 1].text in _ASSIGN_OPERATORS

    depth = 0
    mode: str | None = None  # declare, set, select
    mode_depth = 0
    expect_item = False
    prefix = False
    cases = 0
    for index, token in enumerate(tokens):
        if token.kind == "punct" and token.text == "(":
            depth += 1
            continue
        if token.kind == "punct" and token.text == ")":
            depth -= 1
            continue
        upper = ascii_upper(token.text) if token.kind == "word" else ""
        if mode is not None and depth == mode_depth:
            if token.kind == "punct" and token.text == ";":
                mode, cases = None, 0
            elif upper == "CASE":
                cases += 1
            elif upper == "END" and cases > 0:
                cases -= 1
            elif upper and cases == 0 and not (mode == "select" and prefix and (upper in _SELECT_PREFIX_WORDS or (upper == "WITH" and index + 1 < len(tokens) and ascii_upper(tokens[index + 1].text) == "TIES"))):
                ends = _STATEMENT_WORDS if mode == "declare" else _SET_END_WORDS if mode == "set" else _SELECT_END_WORDS
                if upper in ends:
                    mode, cases = None, 0
        if upper == "INTO" or (token.kind == "word" and upper == "INTO"):
            j = index + 1
            while j < len(tokens) and tokens[j].kind == "var":
                add(tokens[j].text)
                if j + 1 < len(tokens) and tokens[j + 1].kind == "punct" and tokens[j + 1].text == ",":
                    j += 2
                else:
                    break
        if token.kind == "var" and mysql and index + 1 < len(tokens) and tokens[index + 1].kind == "op" and tokens[index + 1].text == ":=":
            add(token.text)
        if mode is not None and depth > mode_depth and upper in ("DECLARE", "SET", "SELECT"):
            # A statement inside parentheses (a subquery) does not start a list of its own
            continue
        if upper == "DECLARE" and tsql:
            mode, mode_depth, expect_item, prefix, cases = "declare", depth, True, False, 0
            continue
        if upper == "SET":
            mode, mode_depth, expect_item, prefix, cases = "set", depth, True, False, 0
            continue
        if upper == "SELECT" and tsql:
            mode, mode_depth, expect_item, prefix, cases = "select", depth, True, True, 0
            continue
        if mode is None or depth != mode_depth:
            continue
        if token.kind == "punct" and token.text == ",":
            expect_item, prefix = True, False
            continue
        if not expect_item:
            continue
        if mode == "select" and prefix and (upper in _SELECT_PREFIX_WORDS or token.kind == "num" or (upper == "WITH" and index + 1 < len(tokens) and ascii_upper(tokens[index + 1].text) == "TIES")):
            continue
        if token.kind == "var" and (mode == "declare" or assigns(index)):
            add(token.text)
        expect_item, prefix = False, False
    return list(found.values())


def bind_named_parameters(
    query: str, parameters: Mapping[str, Any] | None, style: SqlParameterStyle, declared: list[str] | None = None,
) -> BoundSqlQuery:
    """Binds ``@name`` parameters of a SQL query to a driver's placeholders.

    ``@name`` (``[A-Za-z_][A-Za-z0-9_]*``) outside single-quoted strings, quoted identifiers (``"x"``, `` `x` ``, and
    ``[x]`` for ``named``), ``--`` and ``/* */`` comments (and MySQL's ``#``, Postgres' ``$$…$$``) is a parameter;
    ``@@x`` (SQL Server variables) and an ``@`` that is not followed by a name are left alone.  The quoting follows the
    style: ``dollar`` reads Postgres (``E'…'`` strings take backslashes), ``question`` MySQL (backslash escapes,
    ``"…"`` strings), ``named`` SQL Server and SQLite (``[x]`` identifiers).

    - ``dollar``: ``$1, $2…``; the same name reuses its number.
    - ``question``: ``?``, the value repeated per occurrence.  ``format``: the same with ``%s``.
    - ``named``: ``@name`` stays and ``values`` is a dict by name.  ``pyformat``: ``%(name)s``, the same dict.
    - An array (list or tuple) value expands to a comma list (``IN (@ids)`` becomes ``IN ($1, $2, $3)``; for ``named``:
      ``@ids_0, @ids_1, …``); an empty array becomes ``NULL``, so ``IN (NULL)`` matches nothing.
    - Values nothing uses are ignored; dates and other values pass through unchanged (``None`` is a value).
    - A name the statement declares or assigns itself (:func:`declared_names`: ``DECLARE @x int``, ``SET @x = 1``,
      ``SELECT @x := 1``) is its own variable, not a parameter: it stays in the SQL as written, needs no value, and a value
      supplied for it is not used (``BoundSqlQuery.ignored``).  ``declared`` adds names from the rest of a script whose
      statements are bound one by one.

    Raises :class:`MissingParameterError` when a name the query uses has no value.
    """
    reads = _READS[style]
    postgres = reads == "dollar"
    mysql = reads == "question"
    sql_server = reads == "named"
    escape_percent = style in ("format", "pyformat")
    params = parameters if parameters is not None else {}
    own = declared_names(query, style)
    own_keys = {name.lower() for name in [*own, *(declared or [])]}
    values: list[Any] = []
    named: dict[str, Any] = {}
    numbers: dict[str, list[int]] = {}
    out: list[str] = []
    sql = query
    n = len(sql)
    i = 0

    def literal(text: str) -> None:
        out.append(text.replace("%", "%%") if escape_percent else text)

    def value_of(name: str) -> Any:
        if name not in params:
            raise MissingParameterError(name)
        return params[name]

    def is_array(value: Any) -> bool:
        return isinstance(value, (list, tuple))

    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        end = -1

        if c == "'":
            end = _skip_quoted(sql, i, "'", mysql)
        elif c == '"':
            # MySQL: a string (backslash escapes); everywhere else a quoted identifier
            end = _skip_quoted(sql, i, '"', mysql)
        elif c == "`":
            end = _skip_quoted(sql, i, "`", False)
        elif c == "[" and sql_server:
            end = _skip_bracket(sql, i)
        elif c == "-" and nxt == "-":
            end = _line_end(sql, i)
        elif c == "#" and mysql:
            end = _line_end(sql, i)
        elif c == "/" and nxt == "*":
            end = _skip_block_comment(sql, i, postgres or sql_server)
        elif postgres and c in "Ee" and nxt == "'" and not (i > 0 and _NAME_PART.match(sql[i - 1])):
            end = _skip_quoted(sql, i + 1, "'", True)
        elif postgres and c == "$":
            tag = _DOLLAR_QUOTE.match(sql[i : i + 64])
            if tag and not (i > 0 and _NAME_PART.match(sql[i - 1])):
                close = sql.find(tag.group(0), i + len(tag.group(0)))
                end = n if close < 0 else close + len(tag.group(0))
        elif c == "@":
            if nxt == "@":
                # SQL Server variable (@@ROWCOUNT): left alone
                j = i + 2
                while j < n and _NAME_PART.match(sql[j]):
                    j += 1
                end = j
            elif nxt and _NAME_START.match(nxt) and not (i > 0 and _NAME_PART.match(sql[i - 1])):
                j = i + 2
                while j < n and _NAME_PART.match(sql[j]):
                    j += 1
                name = sql[i + 1 : j]
                if name.lower() in own_keys:
                    # The statement's own variable: left as it is
                    literal(sql[i:j])
                    i = j
                    continue
                value = value_of(name)
                if style == "dollar":
                    numbered = numbers.get(name)
                    if numbered is None:
                        numbered = []
                        for item in (value if is_array(value) else [value]):
                            values.append(item)
                            numbered.append(len(values))
                        numbers[name] = numbered
                    out.append(", ".join(f"${k}" for k in numbered) if numbered else "NULL")
                elif style in ("question", "format"):
                    marker = "?" if style == "question" else "%s"
                    if is_array(value):
                        if len(value) == 0:
                            out.append("NULL")
                        else:
                            out.append(", ".join(marker for _ in value))
                            values.extend(value)
                    else:
                        out.append(marker)
                        values.append(value)
                else:
                    # named / pyformat
                    def put(placeholder: str) -> str:
                        return f"@{placeholder}" if style == "named" else f"%({placeholder})s"

                    if is_array(value):
                        if len(value) == 0:
                            out.append("NULL")
                        else:
                            out.append(", ".join(put(f"{name}_{k}") for k in range(len(value))))
                            for k, item in enumerate(value):
                                named[f"{name}_{k}"] = item
                    else:
                        out.append(put(name))
                        named[name] = value
                i = j
                continue
            else:
                end = i + 1

        if end >= 0:
            literal(sql[i:end])
            i = end
        else:
            literal(c)
            i += 1
    ignored = [key for key in params if str(key).lower() in own_keys]
    return BoundSqlQuery("".join(out), named if style in ("named", "pyformat") else values, own, ignored)


def ignored_parameter_messages(query: str, parameters: Mapping[str, Any] | None, style: SqlParameterStyle) -> list[str]:
    """The messages for the supplied parameters that name a variable the statement declares or assigns itself: one per name, in
    the order the statement first writes it.  Their values are not used (see :func:`bind_named_parameters`)."""
    if not has_parameters(parameters):
        return []
    supplied = {str(key).lower(): str(key) for key in parameters}  # type: ignore[union-attr]
    return [
        f"The value given for @{supplied[name.lower()]} is not used: the statement declares or assigns @{name} itself."
        for name in declared_names(query, style)
        if name.lower() in supplied
    ]


__all__ = [
    "BoundSqlQuery",
    "declared_names",
    "ignored_parameter_messages",
    "MissingParameterError",
    "SqlParameterStyle",
    "bind_named_parameters",
    "escape_percent",
    "has_parameters",
]
