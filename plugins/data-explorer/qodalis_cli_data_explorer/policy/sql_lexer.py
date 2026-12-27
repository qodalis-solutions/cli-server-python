"""SQL tokens: words, quoted identifiers and punctuation, read under the quoting rules of each dialect."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower, ascii_upper, utf16_offset

from .sql_lists import SQL_BEGIN_TRANSACTION_WORDS, SQL_NOT_ROUTINE_WORDS, SQL_ROUTINE_WORDS

__all__ = ["ascii_lower", "ascii_upper"]

# ── SQL tokens ───────────────────────────────────────────────────────


class SqlToken:
    """A word, a quoted identifier or a punctuation character of a query."""

    __slots__ = ("kind", "value", "raw", "start", "end", "string_next", "literal_before", "literal_next", "tsql", "dq")

    def __init__(
        self,
        kind: str,
        value: str,
        raw: str,
        start: int = -1,
        end: int = -1,
        string_next: bool = False,
        literal_before: bool = False,
        literal_next: bool = False,
        tsql: bool = False,
        dq: bool = False,
    ) -> None:
        #: ``word``, ``ident`` or ``punct``; ``literal`` only with ``keep_literals`` of :func:`tokenize_sql` (``value`` ``S`` is a
        #: string, ``N`` a number, ``raw`` the text).
        self.kind = kind
        #: Upper-case (ASCII letters only, see :func:`ascii_upper`) for words, as written for quoted identifiers.
        self.value = value
        #: As written (words keep their case for object names).
        self.raw = raw
        #: Where the token starts in the query (a code point offset; ``-1`` when unknown).
        self.start = start
        #: The index after the token in the query.
        self.end = end
        #: A string literal follows this token, with only blanks and comments between them (set by the tokenizer, so
        #: no check scans ahead for it).
        self.string_next = string_next
        #: A number or a string literal comes before this token, with only blanks and comments between them: a
        #: complete operand stands before it, so a word here is no column name that follows an operator.
        self.literal_before = literal_before
        #: A number or a string literal follows this token, with only blanks and comments between them: it is no alias
        #: or name that ends a list (``KILL 53``).
        self.literal_next = literal_next
        #: The token was read the way SQL Server reads (``tsql_literals``): the one reading whose tokens a T-SQL rule may judge.
        self.tsql = tsql
        #: An identifier that was written with double quotes under a reading where they are a string (MySQL without ``ANSI_QUOTES``): a name
        #: where a name stands, a string where a value stands.
        self.dq = dq

    def __repr__(self) -> str:
        return f"SqlToken({self.kind!r}, {self.value!r}, {self.raw!r})"


class TokenList(list):
    """The tokens of one text.  Holds the object walk of the tokens once it was made (the checks of one query share it), the
    reading the text was read under, and ``unclassified``: the first character outside strings, quoted names and comments that
    no database reads the same way, as ``(index in UTF-16 code units, code point)`` (see :func:`unclassified_character`)."""

    __slots__ = ("walk", "reading", "unclassified")

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.walk = None
        self.reading: SqlReading | None = None
        self.unclassified: tuple[int, int] | None = None


@dataclass(frozen=True)
class SqlReading:
    """How a dialect reads quotes and comments.  The data explorer does not know which database a ``sql`` source
    is, so a query is checked under the reading of each dialect (see :data:`SQL_READINGS`): a quote or comment
    one dialect skips cannot hide a statement another one runs."""

    #: ``\\'`` escapes a quote in strings (MySQL; Postgres without ``standard_conforming_strings``).
    backslash_escapes: bool = False
    #: ``"..."`` is a string, not an identifier (MySQL without ``ANSI_QUOTES``).
    double_quoted_strings: bool = False
    #: ``E'...'`` strings take backslash escapes (Postgres).
    e_strings: bool = False
    #: ``$tag$ ... $tag$`` strings (Postgres).
    dollar_quotes: bool = False
    #: ``/* /* */ */`` comments nest (Postgres, SQL Server).
    nested_comments: bool = False
    #: ``#`` starts a comment, ``--`` only before a space, a control character or the end (never before a non-ASCII space), a
    #: name may start with digits (``9logs``), and the text of ``/*! ... */`` runs (MySQL).
    mysql_comments: bool = False
    #: ``[name]`` is a quoted identifier (SQL Server, SQLite).
    brackets: bool = False
    #: A character from U+0080 up starts a name only when it is a letter (SQL Server).
    unicode_letters_only: bool = False
    #: T-SQL literals (SQL Server): the exponent digits of a float are optional (``1e``, ``1e+`` and ``1.5e-`` are complete
    #: numbers, so ``1eSELECT 2`` is two statements), and every currency symbol is a money prefix (``£5``, ``€.5``, ``$5``).
    tsql_literals: bool = False


#: MySQL (with and without ``ANSI_QUOTES`` and ``NO_BACKSLASH_ESCAPES``), Postgres (with and without
#: ``standard_conforming_strings``), SQL Server and SQLite.
SQL_READINGS: tuple[SqlReading, ...] = (
    SqlReading(backslash_escapes=True, double_quoted_strings=True, mysql_comments=True),
    SqlReading(backslash_escapes=True, double_quoted_strings=False, mysql_comments=True),
    SqlReading(backslash_escapes=False, double_quoted_strings=True, mysql_comments=True),
    SqlReading(backslash_escapes=False, double_quoted_strings=False, mysql_comments=True),
    SqlReading(backslash_escapes=False, e_strings=True, dollar_quotes=True, nested_comments=True),
    SqlReading(backslash_escapes=True, e_strings=True, dollar_quotes=True, nested_comments=True),
    SqlReading(nested_comments=True, brackets=True, unicode_letters_only=True, tsql_literals=True),
    SqlReading(brackets=True),
)

#: How a SQL text is read when the dialect is not known: doubled quotes only, ``--`` and ``/* ... */`` comments.
STANDARD_READING = SqlReading()


def sql_reading_for(dialect: str | None) -> SqlReading:
    """The one reading that splits a batch of a dialect: Postgres with ``standard_conforming_strings`` (the
    default), SQL Server, MySQL with its default ``sql_mode``, SQLite; the standard reading for no dialect."""
    if dialect == "postgres":
        return SQL_READINGS[4]
    if dialect == "mssql":
        return SQL_READINGS[6]
    if dialect == "mysql":
        return SQL_READINGS[0]
    if dialect == "sqlite":
        return SQL_READINGS[7]
    return STANDARD_READING


def sql_readings_for(dialect: str | None) -> tuple[SqlReading, ...]:
    """The readings a source of this dialect is read under: the one of SQL Server for ``mssql``, the two PostgreSQL ones, the four
    MySQL ones, SQLite's, and every reading when the dialect is not known.  What a database runs is what ITS readings see; a character
    that only another dialect's reading reads as part of a name or a comment is no hit for it."""
    if dialect == "mssql":
        return (SQL_READINGS[6],)
    if dialect == "postgres":
        return (SQL_READINGS[4], SQL_READINGS[5])
    if dialect == "mysql":
        return SQL_READINGS[:4]
    if dialect == "sqlite":
        return (SQL_READINGS[7],)
    return SQL_READINGS


_STRING_STOP = {
    (False): re.compile(r"'"),
    (True): re.compile(r"['\\]"),
}
_STRING_STOP_DOUBLE = {
    (False): re.compile(r'"'),
    (True): re.compile(r'["\\]'),
}
_COMMENT_TOKEN = re.compile(r"/\*|\*/")


def skip_string(sql: str, i: int, quote: str, backslash_escapes: bool) -> int:
    """The index after the string whose opening quote is at ``i`` (a doubled quote is an escape); the end when not closed."""
    stop = (_STRING_STOP if quote == "'" else _STRING_STOP_DOUBLE)[backslash_escapes] if quote in "'\"" else re.compile(
        "[" + re.escape(quote) + ("\\\\" if backslash_escapes else "") + "]"
    )
    n = len(sql)
    i += 1
    while True:
        match = stop.search(sql, i)
        if match is None:
            return n
        j = match.start()
        if sql[j] == "\\":
            i = j + 2
            continue
        if j + 1 < n and sql[j + 1] == quote:
            i = j + 2
            continue
        return j + 1


def skip_block_comment(sql: str, i: int, nested: bool) -> int:
    """The index after the ``/* ... */`` comment starting at ``i``."""
    depth = 0
    n = len(sql)
    while i < n:
        match = _COMMENT_TOKEN.search(sql, i)
        if match is None:
            return n
        if match.group() == "/*":
            if nested or depth == 0:
                depth += 1
                i = match.end()
            else:
                i = match.start() + 1
        else:
            depth -= 1
            i = match.end()
            if depth == 0:
                return i
    return n


def quoted_identifier(sql: str, i: int, close: str) -> tuple[str, int]:
    """The name quoted at ``i`` (``"a""b"``, ``[a]]b]``: a doubled closing character is an escape) and the index after it."""
    parts: list[str] = []
    j = i + 1
    n = len(sql)
    while j < n:
        end = sql.find(close, j)
        if end < 0:
            parts.append(sql[j:])
            return "".join(parts), n
        parts.append(sql[j:end])
        if end + 1 < n and sql[end + 1] == close:
            parts.append(close)
            j = end + 2
            continue
        return "".join(parts), end + 1
    return "".join(parts), n


_SPACE_RUN = re.compile(r"[ \t\n\r]+")
_WORD_ASCII = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
_WORD_PART_RUN = re.compile(r"[A-Za-z0-9_$]+")
_MYSQL_EXECUTABLE_COMMENT_AT = re.compile(r"/\*M?!(?:[0-9]{5})?")
_DOLLAR_QUOTE_AT = re.compile("\\$(?:[A-Za-z_\u0080-\U0010ffff][A-Za-z0-9_\u0080-\U0010ffff]*)?\\$")
_ASCII_SPACE = frozenset(" \t\n\r")


def is_space_code(c: int) -> bool:
    """ASCII white space for a character code: space, tab, line feed, vertical tab, form feed, carriage return.  (Never a
    Unicode space: databases disagree on those, and the policy refuses a text that holds one outside a string.)"""
    return c == 32 or 9 <= c <= 13


def _is_letter(ch: str) -> bool:
    return unicodedata.category(ch)[0] == "L"


def _is_letter_or_number(ch: str) -> bool:
    return unicodedata.category(ch)[0] in "LN"


def _is_currency(ch: str) -> bool:
    """Whether the character is a currency symbol (Unicode category Sc)."""
    return unicodedata.category(ch) == "Sc"


def _is_fullwidth(ch: str) -> bool:
    """The fullwidth and halfwidth forms (U+FF00 to U+FFEF): SQL Server (width-insensitive collations) resolves them to the
    plain letter, other databases do not."""
    return "\uff00" <= ch <= "\uffef"


def tokenize_sql(sql: str, reading: SqlReading = SQL_READINGS[0], executable_comments: bool = True, keep_literals: bool = False) -> TokenList:
    """Split SQL into words, quoted identifiers and punctuation; comments and string literals are dropped, so
    keywords inside them do not count.  A ``"..."`` string (MySQL without ``ANSI_QUOTES``) stays a single name
    token, so it never hides a keyword and still names what it quotes.  ``executable_comments=False`` reads MySQL's
    ``/*! ... */`` as the comment it is to every other database (the splitter keeps one whole); the checks leave
    it on, since MySQL runs its text.  The first character no database reads the same way (outside strings, quoted
    names and comments) is recorded in ``tokens.unclassified`` and the text goes on being read.  ``keep_literals`` keeps the strings and
    numbers as ``literal`` tokens (``value`` ``S`` or ``N``, ``raw`` the text) for the recogniser of restricted sources; every other
    caller reads the tokens without them."""
    tokens = TokenList()
    tokens.reading = reading
    append = tokens.append
    length = len(sql)
    i = 0
    # A number or a string literal was skipped since the last token (the next token follows a complete operand)
    literal = False
    # Inside MySQL's /*! ... */: its closing `*/` is no punctuation (MySQL drops it, so `/*!LOAD_FILE*/(x)` calls LOAD_FILE)
    in_executable_comment = False
    mysql = reading.mysql_comments
    backslash = reading.backslash_escapes
    double_strings = reading.double_quoted_strings
    brackets = reading.brackets
    dollar = reading.dollar_quotes
    e_strings = reading.e_strings
    letters_only = reading.unicode_letters_only
    nested = reading.nested_comments
    tsql = reading.tsql_literals
    run_executable = mysql and executable_comments
    ascii_space = _ASCII_SPACE

    def flag(index: int) -> None:
        if tokens.unclassified is None:
            tokens.unclassified = (utf16_offset(sql, index), ord(sql[index]))

    while i < length:
        c = sql[i]
        if c in ascii_space:
            i = _SPACE_RUN.match(sql, i).end()  # type: ignore[union-attr]
            continue
        if c == "*":
            if in_executable_comment and i + 1 < length and sql[i + 1] == "/":
                in_executable_comment = False
                i += 2
                continue
        elif c == "-":
            if i + 1 < length and sql[i + 1] == "-" and (not mysql or _mysql_dash_comment(sql, i)):
                # Line comment (MySQL needs a space, a control character or the end of the text after `--`: `1--1` is 1 - -1, and
                # `--` before a non-ASCII space (U+00A0, U+3000, ...) is NOT a comment: MySQL reads that character as a name)
                end = sql.find("\n", i)
                i = length if end < 0 else end
                continue
        elif c == "#":
            if mysql:
                # MySQL line comment (`#t` is a SQL Server temp table, `#` a Postgres operator)
                end = sql.find("\n", i)
                i = length if end < 0 else end
                continue
        elif c == "/":
            if i + 1 < length and sql[i + 1] == "*":
                # MySQL runs the text of /*! ... */
                executable = _MYSQL_EXECUTABLE_COMMENT_AT.match(sql, i) if run_executable else None
                if executable:
                    in_executable_comment = True
                    i = executable.end()
                else:
                    i = skip_block_comment(sql, i, nested)
                continue
        elif c == '"':
            if double_strings:
                # A string here, but every other dialect reads a name, and a string cannot stand where a table or a
                # column does: kept as that name, so FROM "Users" u WHERE ... still names the table, not WHERE or u
                end = skip_string(sql, i, '"', backslash)
                name = sql[i + 1:max(i + 1, end - 1)].replace('""', '"')
                append(SqlToken("ident", name, name, i, end, False, literal, False, tsql, True))
                literal = False
                i = end
                continue
        elif c == "'":
            if tokens:
                tokens[-1].string_next = True
                tokens[-1].literal_next = True
            literal = True
            end = skip_string(sql, i, "'", backslash)
            if keep_literals:
                append(SqlToken("literal", "S", sql[i:end], i, end))
            i = end
            continue
        elif c == "$":
            if dollar:
                # Postgres dollar-quoted string: $tag$ ... $tag$
                match = _DOLLAR_QUOTE_AT.match(sql, i)
                if match:
                    if tokens:
                        tokens[-1].string_next = True
                        tokens[-1].literal_next = True
                    literal = True
                    tag = match.group()
                    end = sql.find(tag, i + len(tag))
                    stop = length if end < 0 else end + len(tag)
                    if keep_literals:
                        append(SqlToken("literal", "S", sql[i:stop], i, stop))
                    i = stop
                    continue
        if c == '"' or c == "`" or (c == "[" and brackets):
            name, end = quoted_identifier(sql, i, "]" if c == "[" else c)
            append(SqlToken("ident", name, name, i, end, False, literal, False, tsql))
            literal = False
            i = end
            continue
        # MySQL reads a `$` as the start of a name (`$1`, `$a` are columns), the others as a parameter, money or a dollar quote
        if ("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or (c == "$" and mysql) or (c >= "\x80" and (not letters_only or _is_letter(c))):
            # Names may hold non-ASCII letters (`café`): one name, not punctuation before a quote.  A character
            # outside the BMP (an emoji) is one character, one step.  A character from U+0080 up that is no letter (a no-break
            # space, a zero-width character, a symbol) or is a fullwidth form is no name character on every database alike (SQL
            # Server reads some of them as white space, MySQL and PostgreSQL as part of a name): unclassified
            if c == "$":
                j = i + 1
            elif c < "\x80":
                j = _WORD_ASCII.match(sql, i).end()  # type: ignore[union-attr]
            else:
                if not _is_letter(c) or _is_fullwidth(c):
                    flag(i)
                j = i + 1
            while j < length:
                ch = sql[j]
                if ch < "\x80":
                    match = _WORD_PART_RUN.match(sql, j)
                    if match is None:
                        break
                    j = match.end()
                elif _is_letter_or_number(ch):
                    if _is_fullwidth(ch):
                        flag(j)
                    j += 1
                else:
                    break
            raw = sql[i:j]
            if e_strings and (raw == "E" or raw == "e") and j < length and sql[j] == "'":
                # Postgres escape string: E'it\\'s'
                if tokens:
                    tokens[-1].string_next = True
                    tokens[-1].literal_next = True
                literal = True
                stop = skip_string(sql, j, "'", True)
                if keep_literals:
                    append(SqlToken("literal", "S", sql[i:stop], i, stop))
                i = stop
                continue
            append(SqlToken("word", ascii_upper(raw), raw, i, j, False, literal, False, tsql))
            literal = False
            i = j
            continue
        # The white space of every database: space, tab, line feed, carriage return.  Any other control character, and any
        # character from U+0080 up that no rule above took as part of a name, is read differently by the databases (SQL Server
        # skips most of them as white space, MySQL reads them as part of a name): unclassified
        code = ord(c)
        if code < 32:
            flag(i)
        elif code == 127 or code >= 0x80:
            if not (tsql and _is_currency(c) and _money_digits_follow(sql, i + 1, length)):
                flag(i)
        number_end = _number_at(sql, i, c, reading, length)
        if number_end > i and mysql and "0" <= c <= "9" and _digits_start_name(sql, i, number_end, length):
            # MySQL: a name may start with digits (`9logs`, `2fa_secret`, `1e`, `0x1Fz`) when they are not a whole number: one name
            j = number_end
            while j < length:
                ch = sql[j]
                if ch < "\x80":
                    match = _WORD_PART_RUN.match(sql, j)
                    if match is None:
                        break
                    j = match.end()
                elif _is_letter_or_number(ch):
                    j += 1
                else:
                    break
            raw = sql[i:j]
            append(SqlToken("word", ascii_upper(raw), raw, i, j, False, literal, False, tsql))
            literal = False
            i = j
            continue
        if number_end > i:
            # A numeric literal is ONE literal (`1.5`, `1.`, `.5`, `$1.5`, `1e5`, `0x1F`): no `.` token is left to look like a qualifier
            if tokens:
                tokens[-1].literal_next = True
            literal = True
            if keep_literals:
                append(SqlToken("literal", "N", sql[i:number_end], i, number_end))
            i = number_end
            continue
        append(SqlToken("punct", c, c, i, i + 1, False, literal, False, tsql))
        literal = False
        i += 1
    return tokens


def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _is_ascii_word_part(c: str) -> bool:
    return ("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or ("0" <= c <= "9") or c == "$"


_HEX_RUN = re.compile(r"[0-9a-fA-F]*")
_DIGITS_ONLY = re.compile(r"[0-9]+\Z")
_HEX_ONLY = re.compile(r"0[xX][0-9a-fA-F]*\Z")


def _money_digits_follow(sql: str, i: int, length: int) -> bool:
    """Whether digits follow at ``i`` (``5``, ``.5``): what makes a currency symbol a money prefix."""
    if i >= length:
        return False
    c = sql[i]
    return _is_digit(c) or (c == "." and i + 1 < length and _is_digit(sql[i + 1]))


def _mysql_dash_comment(sql: str, i: int) -> bool:
    """Whether the ``--`` at ``i`` starts a MySQL comment: at the end of the text, or before a character MySQL tests with
    ``my_isspace`` or ``my_iscntrl`` on the first BYTE: an ASCII space, tab, line feed, carriage return or other control
    character (up to U+0020, and U+007F).  A non-ASCII space (U+00A0, U+3000, U+FEFF, U+2028, ...) is no such character, so
    ``-- x UNION SELECT 2`` runs the UNION on MySQL."""
    if i + 2 >= len(sql):
        return True
    c = ord(sql[i + 2])
    return c <= 32 or c == 127


def _digits_start_name(sql: str, i: int, number_end: int, length: int) -> bool:
    """Whether ``sql[i:number_end]``, a number a MySQL reading found, is the start of a NAME instead: only digits (or ``0x``/``0b``
    and hex digits) followed by a name character (``9logs``, ``2fa_secret``, ``1e``, ``0x1Fz``).  A number with a fraction or an
    exponent (``1e5abc``, ``1.5abc``) is a number and an alias."""
    if number_end >= length:
        return False
    nxt = sql[number_end]
    if not (_is_ascii_word_part(nxt) or nxt >= "\x80"):
        return False
    text = sql[i:number_end]
    return bool(_DIGITS_ONLY.match(text) or _HEX_ONLY.match(text))


def _number_at(sql: str, i: int, c: str, reading: SqlReading, length: int) -> int:
    """The index after the numeric literal starting at ``i``, or ``i`` when none starts there: digits with an optional ``.`` and
    digits (``1.5``, ``1.``), a leading dot (``.5``, only where no name or closing bracket stands right before it: ``t.5`` is not a
    number), an exponent (``1e5``, ``1.5E-3``), hex (``0x1F``) and SQL Server money (``$1.5``).  The whole text is one literal, so the
    dot of a decimal is never punctuation that could read as the qualifier of the word after it.  Under ``tsql_literals`` (SQL
    Server) the exponent digits are optional (``1e``, ``1e+``, ``1.5e-`` are complete floats, verified on SQL Server: ``SELECT
    1eSELECT 2`` returns two result sets) and any currency symbol is a money prefix (``£5``, ``€.5``)."""
    nxt = sql[i + 1] if i + 1 < length else ""
    j = i
    if c == "$" or (reading.tsql_literals and c >= "\x80" and _is_currency(c)):
        # money, not the `$` of a name or a dollar quote (that one is read before)
        if not _money_digits_follow(sql, i + 1, length) or (c == "$" and i > 0 and _is_ascii_word_part(sql[i - 1])):
            return i
        j = i + 1
        if j < length and sql[j] == ".":
            # `$.5`
            j += 1
            while j < length and _is_digit(sql[j]):
                j += 1
            return j
    elif c == ".":
        if not (nxt and _is_digit(nxt)):
            return i
        before = sql[i - 1] if i > 0 else ""
        if before and (_is_ascii_word_part(before) or before in ')]"`' or before >= "\x80"):
            return i
    elif not _is_digit(c):
        return i
    if c == "0" and nxt in ("x", "X"):
        return _HEX_RUN.match(sql, i + 2).end()  # type: ignore[union-attr]
    while j < length and _is_digit(sql[j]):
        j += 1
    if j < length and sql[j] == "." and c != ".":
        j += 1
        while j < length and _is_digit(sql[j]):
            j += 1
    elif c == ".":
        j = i + 1
        while j < length and _is_digit(sql[j]):
            j += 1
    if j < length and sql[j] in ("e", "E"):
        k = j + 1
        if k < length and sql[k] in ("+", "-"):
            k += 1
        if k < length and _is_digit(sql[k]):
            while k < length and _is_digit(sql[k]):
                k += 1
            j = k
        elif reading.tsql_literals:
            j = k
    return j


#: Words that cannot be what a dot qualifies: an operator or clause word expects an operand after it.
_NOT_A_QUALIFIER_WORDS = frozenset([
    "SELECT", "DISTINCT", "ALL", "BY", "WHERE", "AND", "OR", "NOT", "ON", "HAVING", "WHEN", "THEN", "ELSE", "CASE", "BETWEEN",
    "LIKE", "ILIKE", "IS", "IN", "FROM", "JOIN", "AS", "UNION", "EXCEPT", "INTERSECT", "SET", "VALUES", "INTO", "TOP",
])


def is_qualifier_dot(tokens: list[SqlToken], k: int) -> bool:
    """Whether the token at ``k`` is a ``.`` that qualifies the name after it: it follows a name (a word that is no operator or
    clause word, a quoted identifier) or a closing ``)`` or ``]``, with no literal between (a ``.`` after a number or at the start of
    nothing qualifies nothing, so the word after it is no name).  The one rule every check that reads "the previous token is ``.``" uses."""
    if k < 0 or k >= len(tokens):
        return False
    dot = tokens[k]
    if dot.kind != "punct" or dot.value != "." or dot.literal_before or k < 1:
        return False
    before = tokens[k - 1]
    if before.kind == "ident":
        return True
    if before.kind == "punct":
        return before.value == ")" or before.value == "]"
    return before.value not in _NOT_A_QUALIFIER_WORDS


#: A carriage return not followed by a newline: Postgres ends a ``--`` comment there, the other databases do not.
LONE_CARRIAGE_RETURN = re.compile(r"\r(?!\n)")

_last_token_sets: tuple[str, list[TokenList]] | None = None


def sql_token_sets(query: str) -> list[TokenList]:
    """The tokens of a query under each of :data:`SQL_READINGS`, in that order (read once, shared by the checks of one query)."""
    global _last_token_sets
    # The checks of one request read the same text one after another: the last text read is kept (the tokens are never changed)
    cached = _last_token_sets
    if cached is not None and cached[0] == query:
        return cached[1]
    sets = [tokenize_sql(query, reading) for reading in SQL_READINGS]
    _last_token_sets = (query, sets)
    return sets


#: Postgres identifiers with Unicode escapes (``U&"\\0065mail"``, ``UESCAPE``).
UNICODE_IDENTIFIER = re.compile(r'[Uu]&"')


def is_blank_sql(sql: str, reading: SqlReading) -> bool:
    """Whether ``sql`` holds only whitespace and comments under ``reading`` (nothing a database would run)."""
    i = 0
    n = len(sql)
    mysql = reading.mysql_comments
    while i < n:
        c = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if is_space_code(ord(c)):
            i += 1
        elif c == "-" and nxt == "-" and (not mysql or _mysql_dash_comment(sql, i)):
            end = sql.find("\n", i)
            i = n if end < 0 else end
        elif c == "#" and mysql:
            end = sql.find("\n", i)
            i = n if end < 0 else end
        elif c == "/" and nxt == "*" and not (mysql and _MYSQL_EXECUTABLE_COMMENT_AT.match(sql, i)):
            i = skip_block_comment(sql, i, bool(reading.nested_comments))
        else:
            return False
    return True


def unclassified_character(token_sets: "list[TokenList] | tuple[TokenList, ...]", dialect: str | None = None) -> tuple[int, int] | None:
    """The first character of a text, under any reading, that no database reads the same way and the policy therefore cannot
    classify: a Unicode space or a zero-width character, a control character other than tab, line feed, carriage return and
    space, a fullwidth form, a symbol, a combining mark or any other non-letter from U+0080 up, outside strings, quoted names and
    comments, as ``(index in UTF-16 code units, code point)``.  With a ``dialect``, only the readings of that database count
    (:func:`sql_readings_for`).  Inside strings and quoted names they are fine.  ``None`` when there is none."""
    first: tuple[int, int] | None = None
    readings = sql_readings_for(dialect) if dialect else None
    for tokens in token_sets:
        # A plain list of tokens (the tokens of one statement of a text) carries neither the reading nor the character: it holds no verdict of its own
        reading = getattr(tokens, "reading", None)
        if readings is not None and reading is not None and not any(reading is r for r in readings):
            continue
        here = getattr(tokens, "unclassified", None)
        if here is not None and (first is None or here[0] < first[0]):
            first = here
    return first


_CHARACTER_NAMES = {
    0: "NUL", 0xA0: "NO-BREAK SPACE", 0xAD: "SOFT HYPHEN", 0x85: "NEXT LINE", 0x1680: "OGHAM SPACE MARK", 0x200B: "ZERO WIDTH SPACE",
    0x200C: "ZERO WIDTH NON-JOINER", 0x200D: "ZERO WIDTH JOINER", 0x2028: "LINE SEPARATOR", 0x2029: "PARAGRAPH SEPARATOR",
    0x202F: "NARROW NO-BREAK SPACE", 0x205F: "MEDIUM MATHEMATICAL SPACE", 0x2060: "WORD JOINER", 0x3000: "IDEOGRAPHIC SPACE",
    0xFEFF: "ZERO WIDTH NO-BREAK SPACE",
}


def describe_unclassified(found: tuple[int, int]) -> str:
    """The sentence that names an unclassified character and where it is (``U+00A0 (NO-BREAK SPACE) at position 13``)."""
    index, code = found
    name = _CHARACTER_NAMES.get(code)
    if name is None:
        if code < 32 or code == 127:
            name = "control character"
        elif 0xFF00 <= code <= 0xFFEF:
            name = "fullwidth form"
        elif 0x2000 <= code <= 0x200A:
            name = "SPACE"
    return f"U+{code:04X}{f' ({name})' if name else ''} at position {index + 1}"


def is_word(token: SqlToken | None, value: str) -> bool:
    """Whether the token is the word ``value`` (upper-case)."""
    return token is not None and token.kind == "word" and token.value == value


def is_punct_token(token: SqlToken | None, value: str) -> bool:
    """Whether the token is the punctuation ``value``."""
    return token is not None and token.kind == "punct" and token.value == value


def is_name_token(token: SqlToken | None) -> bool:
    """Whether the token is a word or a quoted name."""
    return token is not None and (token.kind == "ident" or token.kind == "word")


def is_tsql_tokens(tokens: list[SqlToken]) -> bool:
    """Whether these tokens (a statement, a whole text) were read the way SQL Server reads: the tokens of any other reading are no
    judge of what SQL Server runs."""
    return len(tokens) > 0 and tokens[0].tsql is True


def begin_opens_block(tokens: list[SqlToken], i: int) -> bool:
    """Whether the ``BEGIN`` at ``i`` opens a block rather than a transaction (``BEGIN TRAN``, ``BEGIN WORK``,
    ``BEGIN NOT DEFERRABLE``, a bare ``BEGIN``)."""
    nxt = tokens[i + 1] if i + 1 < len(tokens) else None
    if nxt is None or is_punct_token(nxt, ";"):
        return False
    if is_word(nxt, "NOT") and is_word(tokens[i + 2] if i + 2 < len(tokens) else None, "DEFERRABLE"):
        return False
    return not (nxt.kind == "word" and nxt.value in SQL_BEGIN_TRANSACTION_WORDS)


def starts_routine(head: list[SqlToken]) -> bool:
    """Whether the first tokens of a statement start a routine or a block: ``CREATE``/``ALTER`` (with ``OR REPLACE``,
    ``OR ALTER``, ``DEFINER=...``, ``TEMP``, ...) of a procedure, function, trigger, event, package or rule; ``BEGIN``
    that is not ``BEGIN TRANSACTION``, ``BEGIN TRAN``, ``BEGIN WORK`` or a bare ``BEGIN``.  The body of these holds
    ``;`` that do not end the statement, so splitting at them would run the rest of the body now, as statements of
    their own.  PostgreSQL's ``DO`` is not in the list: its body is a string (a dollar quote) the tokenizer already
    keeps whole, and the shared vector ``semicolon in a dollar-quoted string`` pins that a statement after a ``DO`` is
    split off."""
    if not head or head[0].kind != "word":
        return False
    first = head[0]
    if first.value == "BEGIN":
        return begin_opens_block(head, 0)
    if first.value != "CREATE" and first.value != "ALTER":
        return False
    for t in head[1:]:
        if is_punct_token(t, "("):
            return False
        if t.kind != "word":
            continue
        if t.value in SQL_ROUTINE_WORDS:
            return True
        if t.value in SQL_NOT_ROUTINE_WORDS:
            return False
    return False


def skip_parentheses(tokens: list[SqlToken], i: int) -> int:
    """The index after the parentheses opening at ``i``; -1 when they are not closed."""
    level = 0
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t.kind == "punct":
            if t.value == "(":
                level += 1
            elif t.value == ")":
                level -= 1
                if level == 0:
                    return i + 1
        i += 1
    return -1
