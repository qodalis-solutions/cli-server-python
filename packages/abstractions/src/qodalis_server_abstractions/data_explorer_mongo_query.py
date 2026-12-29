"""The reader of Mongo shell-like queries: the one list of operations the server's policy and the provider share."""

from __future__ import annotations

import re
from typing import Any

from .data_explorer_js import JS_WS_CLASS, js_number_to_string, js_trim, utf16_offset

#: Read operations of a Mongo source.
MONGO_READ_OPERATIONS: tuple[str, ...] = (
    "find",
    "findOne",
    "aggregate",
    "countDocuments",
    "estimatedDocumentCount",
    "distinct",
)

#: Write operations of a Mongo source (refused on a read-only source).
MONGO_WRITE_OPERATIONS: tuple[str, ...] = (
    "insertOne",
    "insertMany",
    "updateOne",
    "updateMany",
    "deleteOne",
    "deleteMany",
)

#: Nesting deeper than this is refused, so a hostile query cannot overflow the stack.
MAX_DEPTH = 64

_IDENTIFIER_START = re.compile(r"[A-Za-z_$]")
_IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_WHITESPACE = re.compile(JS_WS_CLASS + "*")
_HEX4 = re.compile(r"[0-9a-fA-F]{4}\Z")
_PLAIN = {'"': re.compile(r'[^\\\n"]+'), "'": re.compile(r"[^\\\n']+")}
_CONSTRUCTORS = frozenset({"ObjectId", "ISODate", "NumberLong", "NumberDecimal"})


class RelaxedJsonSyntaxError(ValueError):
    """Text that is not relaxed JSON or not a Mongo shell-like query; the message names the position."""


class _Reader:
    """A hand-written reader over the query text.  It never evaluates anything: arguments are data.
    It reads JSON extended with unquoted keys, single-quoted strings, trailing commas and the
    constructors ``ObjectId``, ``ISODate``, ``NumberLong`` and ``NumberDecimal``."""

    __slots__ = ("text", "pos", "length")

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.length = len(text)

    def fail(self, message: str, at: int | None = None) -> Any:
        # Offsets are UTF-16 code units, as in the Node reference
        raise RelaxedJsonSyntaxError(f"{message} at position {utf16_offset(self.text, self.pos if at is None else at)}")

    def skip_space(self) -> None:
        self.pos = _WHITESPACE.match(self.text, self.pos).end()  # type: ignore[union-attr]

    def peek(self) -> str | None:
        self.skip_space()
        return self.text[self.pos] if self.pos < self.length else None

    def eat(self, char: str) -> bool:
        if self.peek() == char:
            self.pos += 1
            return True
        return False

    def expect(self, char: str) -> None:
        if not self.eat(char):
            self.fail(f"Expected '{char}'")

    def at_end(self) -> bool:
        self.skip_space()
        return self.pos >= self.length

    def identifier(self) -> str:
        self.skip_space()
        match = _IDENTIFIER.match(self.text, self.pos)
        if not match:
            self.fail("Expected a name")
        self.pos = match.end()  # type: ignore[union-attr]
        return match.group()  # type: ignore[union-attr]

    def string(self) -> str:
        self.skip_space()
        start = self.pos
        quote = self.text[self.pos] if self.pos < self.length else None
        if quote != '"' and quote != "'":
            self.fail("Expected a string")
        plain = _PLAIN[quote]  # type: ignore[index]
        self.pos += 1
        out: list[str] = []
        surrogates = False
        text = self.text
        while self.pos < self.length:
            chunk = plain.match(text, self.pos)
            if chunk:
                out.append(chunk.group())
                self.pos = chunk.end()
                if self.pos >= self.length:
                    break
            c = text[self.pos]
            self.pos += 1
            if c == quote:
                result = "".join(out)
                if surrogates:
                    # Two \\u escapes of a surrogate pair make one character, as in JavaScript
                    result = result.encode("utf-16", "surrogatepass").decode("utf-16", "surrogatepass")
                return result
            if c == "\n":
                break
            e = text[self.pos] if self.pos < self.length else None
            self.pos += 1
            if e == "n":
                out.append("\n")
            elif e == "t":
                out.append("\t")
            elif e == "r":
                out.append("\r")
            elif e == "b":
                out.append("\b")
            elif e == "f":
                out.append("\f")
            elif e is not None and e in "/\\\"'":
                out.append(e)
            elif e == "u":
                hex_text = text[self.pos:self.pos + 4]
                if not _HEX4.match(hex_text):
                    self.fail("Invalid \\u escape", self.pos - 2)
                code = int(hex_text, 16)
                out.append(chr(code))
                surrogates = surrogates or 0xD800 <= code <= 0xDFFF
                self.pos += 4
            else:
                self.fail("Invalid escape", self.pos - 2)
        return self.fail("Unterminated string", start)

    def number(self) -> int | float:
        self.skip_space()
        match = _NUMBER.match(self.text, self.pos)
        if not match:
            self.fail("Expected a value")
        start = self.pos
        self.pos = match.end()  # type: ignore[union-attr]
        value = float(match.group())  # type: ignore[union-attr]
        # `1e400` reads as Infinity, which a count query or a driver would write as null
        if value in (float("inf"), float("-inf")):
            self.fail("Number is out of range", start)
        # JavaScript has no difference between 1 and 1.0: a whole number is an int (up to what it prints in full)
        if value.is_integer() and abs(value) < 1e21:
            return int(value)
        return value

    def value(self, depth: int) -> Any:
        if depth > MAX_DEPTH:
            self.fail("Nesting is too deep")
        c = self.peek()
        if c is None:
            return self.fail("Unexpected end of text")
        if c == "{":
            return self.object(depth)
        if c == "[":
            return self.array(depth)
        if c == '"' or c == "'":
            return self.string()
        if c == "-" or ("0" <= c <= "9"):
            return self.number()
        if _IDENTIFIER_START.match(c):
            start = self.pos
            name = self.identifier()
            if name == "true":
                return True
            if name == "false":
                return False
            if name == "null":
                return None
            if self.peek() == "(" and name in _CONSTRUCTORS:
                return self.constructor_call(name)
            return self.fail(f"Unexpected '{name}'", start)
        return self.fail(f"Unexpected '{c}'")

    def constructor_call(self, name: str) -> Any:
        self.expect("(")
        start = self.pos
        has_arg = self.peek() != ")"
        arg = self.value(MAX_DEPTH) if has_arg else None
        self.expect(")")
        is_string = has_arg and isinstance(arg, str)
        if name == "ObjectId":
            if not is_string:
                self.fail("ObjectId expects a string", start)
            return {"$oid": arg}
        if name == "ISODate":
            if not is_string:
                self.fail("ISODate expects a string", start)
            return {"$date": arg}
        if name == "NumberDecimal":
            if not is_string:
                self.fail("NumberDecimal expects a string", start)
            return {"$numberDecimal": arg}
        is_number = has_arg and isinstance(arg, (int, float)) and not isinstance(arg, bool)
        if not is_string and not is_number:
            self.fail("NumberLong expects a number or a string", start)
        return {"$numberLong": arg if is_string else js_number_to_string(arg)}

    def array(self, depth: int) -> list[Any]:
        self.expect("[")
        items: list[Any] = []
        while self.peek() != "]":
            items.append(self.value(depth + 1))
            if not self.eat(","):
                break
        self.expect("]")
        return items

    def object(self, depth: int) -> dict[str, Any]:
        self.expect("{")
        out: dict[str, Any] = {}
        while self.peek() != "}":
            c = self.peek()
            key = self.string() if c == '"' or c == "'" else self.identifier()
            self.expect(":")
            out[key] = self.value(depth + 1)
            if not self.eat(","):
                break
        self.expect("}")
        return out


def parse_relaxed_json(text: str) -> Any:
    """Read relaxed JSON as data, never as code.

    Accepts unquoted keys, single-quoted strings, trailing commas and the constructors ``ObjectId``,
    ``ISODate``, ``NumberLong`` and ``NumberDecimal``, which become extended JSON (``{"$oid"}``,
    ``{"$date"}``, ``{"$numberLong"}``, ``{"$numberDecimal"}``).  A whole number reads as an ``int``,
    any other number as a ``float``.

    Raises:
        RelaxedJsonSyntaxError: naming the position, for anything else (identifiers, calls, ``new``,
            template strings, operators).
    """
    reader = _Reader(text)
    value = reader.value(0)
    if not reader.at_end():
        reader.fail("Unexpected text after the value")
    return value


_SHOW = re.compile("show" + JS_WS_CLASS + "+(collections|dbs|databases)" + JS_WS_CLASS + "*;?" + JS_WS_CLASS + "*")
_COLLECTION_NAME = re.compile(r"[A-Za-z0-9_.\-]+\Z")
_NAME_RUN = re.compile(r"[A-Za-z0-9_.\-]*")
_OPERATION = re.compile(r"[A-Za-z]+\Z")


def parse_mongo_query(text: str) -> dict[str, Any]:
    """Parse a Mongo shell-like query.

    ``show collections``, ``show dbs`` (also ``show databases``),
    ``db.<name>.<op>(<args>)[.sort(<doc>)][.skip(<n>)][.limit(<n>)]`` (the chain only after ``find``) or
    ``db.getCollection('<name>').<op>(...)``.  Arguments are read as data by :func:`parse_relaxed_json`'s reader.

    Returns:
        ``{"kind": "show", "what": "collections" | "dbs"}``, or ``{"kind": "call", "collection", "operation",
        "args", "sort"?, "skip"?, "limit"?}``, or ``{"error": message}`` when the text is not one of those forms.
    """
    try:
        return _parse(text)
    except RelaxedJsonSyntaxError as error:
        return {"error": str(error)}


def _parse(text: str) -> dict[str, Any]:
    show = _SHOW.fullmatch(js_trim(text))
    if show:
        return {"kind": "show", "what": "collections" if show.group(1) == "collections" else "dbs"}

    r = _Reader(text)
    if not r.eat("d") or text[r.pos:r.pos + 1] != "b" or text[r.pos + 1:r.pos + 2] != ".":
        r.fail("A query starts with db. or is show collections or show dbs", 0)
    r.pos += 2

    if text.startswith("getCollection(", r.pos):
        r.pos += len("getCollection")
        r.expect("(")
        collection = r.string()
        if not _COLLECTION_NAME.match(collection):
            r.fail("Collection names use letters, digits, _, - and .")
        r.expect(")")
        if text[r.pos:r.pos + 1] != ".":
            r.fail("Expected '.'")
        r.pos += 1
        operation = r.identifier()
    else:
        start = r.pos
        r.pos = _NAME_RUN.match(text, r.pos).end()  # type: ignore[union-attr]
        dotted = text[start:r.pos]
        dot = dotted.rfind(".")
        if dot <= 0 or text[r.pos:r.pos + 1] != "(":
            r.fail("Expected db.<collection>.<operation>(...)", r.pos)
        collection = dotted[:dot]
        operation = dotted[dot + 1:]
        if not _OPERATION.match(operation):
            r.fail(f"Unexpected operation '{operation}'", start + dot + 1)
    if operation not in MONGO_READ_OPERATIONS and operation not in MONGO_WRITE_OPERATIONS:
        r.fail(
            f"Unsupported operation: {operation}. Supported: "
            + ", ".join([*MONGO_READ_OPERATIONS, *MONGO_WRITE_OPERATIONS])
        )

    args = _read_arguments(r)
    query: dict[str, Any] = {"kind": "call", "collection": collection, "operation": operation, "args": args}

    while r.eat("."):
        at = r.pos
        name = r.identifier()
        if operation != "find":
            r.fail(f".{name}() is only allowed after find", at)
        if name not in ("sort", "skip", "limit"):
            r.fail(f"Unsupported call .{name}()", at)
        if name in query:
            r.fail(f".{name}() is given twice", at)
        call_args = _read_arguments(r)
        if len(call_args) != 1:
            r.fail(f".{name}() takes one argument", at)
        arg = call_args[0]
        if name == "sort":
            if not isinstance(arg, dict) or len(arg) == 0:
                r.fail(".sort() takes a document such as {field: 1}", at)
            for direction in arg.values():
                if isinstance(direction, bool) or not isinstance(direction, (int, float)) or direction not in (1, -1):
                    r.fail(".sort() directions are 1 or -1", at)
            query["sort"] = arg
        else:
            if (
                isinstance(arg, bool)
                or not isinstance(arg, (int, float))
                or (isinstance(arg, float) and not arg.is_integer())
                or arg < 0
            ):
                r.fail(f".{name}() takes a whole number of at least 0", at)
            query[name] = int(arg)
    r.eat(";")
    if not r.at_end():
        r.fail("Unexpected text after the query")
    return query


def _read_arguments(r: _Reader) -> list[Any]:
    """Read ``(<value>, ...)``, trailing comma allowed."""
    r.expect("(")
    args: list[Any] = []
    while r.peek() != ")":
        args.append(r.value(0))
        if not r.eat(","):
            break
    r.expect(")")
    return args
