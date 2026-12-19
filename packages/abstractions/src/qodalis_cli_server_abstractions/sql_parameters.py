"""Named ``@parameter`` binding for the SQL data explorer sources (the same rules as the Node and .NET servers, pinned
by the shared test vectors ``2026-12-19-reports-param-binding-vectors.json``)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

#: How a SQL driver takes parameters.  The first three are the shared ones: ``dollar`` (``$1, $2…``, Postgres: asyncpg),
#: ``question`` (``?``, MySQL's and SQLite's own placeholder) and ``named`` (``@name`` by name, SQL Server and SQLite).
#: Python's MySQL and SQL Server drivers take another form, so two more styles read the same SQL (``question`` and
#: ``named`` rules) and write the driver's placeholders: ``format`` (``%s`` with a list of values: aiomysql) and
#: ``pyformat`` (``%(name)s`` with a dict: pymssql).  Both double every literal ``%`` of the SQL, as those drivers
#: apply ``%`` formatting to the text.
SqlParameterStyle = Literal["dollar", "question", "named", "format", "pyformat"]

# What the quoting rules follow: the style, or the dialect the driver style reads.
_READS = {"dollar": "dollar", "question": "question", "named": "named", "format": "question", "pyformat": "named"}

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


def bind_named_parameters(query: str, parameters: Mapping[str, Any] | None, style: SqlParameterStyle) -> BoundSqlQuery:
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

    Raises :class:`MissingParameterError` when a name the query uses has no value.
    """
    reads = _READS[style]
    postgres = reads == "dollar"
    mysql = reads == "question"
    sql_server = reads == "named"
    escape_percent = style in ("format", "pyformat")
    params = parameters if parameters is not None else {}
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
    return BoundSqlQuery("".join(out), named if style in ("named", "pyformat") else values)


__all__ = [
    "BoundSqlQuery",
    "MissingParameterError",
    "SqlParameterStyle",
    "bind_named_parameters",
    "has_parameters",
]
