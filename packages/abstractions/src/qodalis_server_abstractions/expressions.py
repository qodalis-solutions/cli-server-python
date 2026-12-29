"""The flows expression language (contract section 5): a hand-written tokenizer, a recursive-descent parser and an evaluator.
No ``eval``, no ``exec``, no ``compile``.  Parsing can fail (:class:`FlowExpressionError`); evaluating never does.

JavaScript's semantics are kept where the contract names them: numbers are IEEE doubles printed as ``String(number)``, positions
and the length limit count UTF-16 code units, strings compare by UTF-16 code units, and objects list their keys in ECMAScript's
order.  Values are the JSON ones (``None``, ``bool``, ``int``/``float``, ``str``, ``list``, ``dict``); a ``bool`` is never a number.
The parser recurses only for nesting, which the contract limits to 32, and never for the left-associative operators or for the
members of a postfix chain, so Python's own recursion limit is not what stops an expression."""

from __future__ import annotations

import json
import math
import re
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from .js_compat import is_number, js_number_to_string, ordered_keys, to_double, utf16_compare, utf16_length, utf16_offset

__all__ = [
    "FlowExpressionError",
    "SECRET_EXPRESSION_MESSAGE",
    "is_bare_secret_reference",
    "secret_name_read",
    "reads_secrets",
    "MAX_EXPRESSION_DEPTH",
    "MAX_EXPRESSION_LENGTH",
    "check_expression",
    "check_template",
    "clear_expression_caches",
    "expression_cache_stats",
    "compact_json",
    "evaluate",
    "expression_roots",
    "is_truthy",
    "parse_expression",
    "parse_template",
    "render_config",
    "render_command_template",
    "render_template",
    "to_text",
]

MAX_EXPRESSION_LENGTH = 2000
MAX_EXPRESSION_DEPTH = 32
_CACHE_SIZE = 1000


class FlowExpressionError(Exception):
    """A parse failure: ``code`` is ``expression_syntax`` or ``expression_limit``; ``position`` is the 1-based index (in UTF-16
    code units) of the first character of the offending token (length + 1 at the end)."""

    def __init__(self, code: str, message: str, position: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.position = position


# ---------------------------------------------------------------------------------------------------------------------
# Tokens

_PUNCT_TWO = frozenset(["<=", ">=", "==", "!=", "&&", "||"])
_PUNCT_ONE = frozenset("()[],.?:!-+*/%<>")
_HEX = frozenset("0123456789abcdefABCDEF")


def _is_digit(c: str) -> bool:
    return "0" <= c <= "9"


def _is_name_start(c: str) -> bool:
    return ("A" <= c <= "Z") or ("a" <= c <= "z") or c == "_"


def _is_name_char(c: str) -> bool:
    return _is_name_start(c) or _is_digit(c)


class _Token:
    __slots__ = ("kind", "text", "value", "start")

    def __init__(self, kind: str, text: str, start: int, value: Any = None) -> None:
        self.kind = kind  # number, string, name, punct, end
        self.text = text
        self.value = value
        self.start = start  # 0-based code point index


class _Source:
    """The text of an expression and the mapping of its code point indexes to 1-based UTF-16 positions."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._offsets: Optional[list[int]] = None
        if any(ch > "\uffff" for ch in text):
            offsets = []
            unit = 0
            for ch in text:
                offsets.append(unit)
                unit += 2 if ch > "\uffff" else 1
            offsets.append(unit)
            self._offsets = offsets

    def position(self, index: int) -> int:
        return (index if self._offsets is None else self._offsets[index]) + 1


def _syntax(source: _Source, message: str, index: int) -> FlowExpressionError:
    return FlowExpressionError("expression_syntax", message, source.position(index))


def _join_surrogates(text: str) -> str:
    """Escapes such as ``\\ud83d\\ude00`` produce two surrogate code points: join each valid pair, as JavaScript's string does."""
    if not any("\ud800" <= ch <= "\udfff" for ch in text):
        return text
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _tokenize(src: _Source) -> list[_Token]:
    source = src.text
    tokens: list[_Token] = []
    n = len(source)
    i = 0
    while i < n:
        c = source[i]
        if c in " \t\r\n":
            i += 1
            continue
        start = i
        if _is_digit(c):
            while i < n and _is_digit(source[i]):
                i += 1
            if i < n and source[i] == "." and i + 1 < n and _is_digit(source[i + 1]):
                i += 1
                while i < n and _is_digit(source[i]):
                    i += 1
            if i < n and source[i] in "eE":
                j = i + 1
                if j < n and source[j] in "+-":
                    j += 1
                if j < n and _is_digit(source[j]):
                    while j < n and _is_digit(source[j]):
                        j += 1
                    i = j
            value = float(source[start:i])
            if not math.isfinite(value):
                raise _syntax(src, "the number is too large", start)
            tokens.append(_Token("number", source[start:i], start, whole_number(value)))
            continue
        if _is_name_start(c):
            while i < n and _is_name_char(source[i]):
                i += 1
            tokens.append(_Token("name", source[start:i], start))
            continue
        if c == '"' or c == "'":
            i += 1
            parts: list[str] = []
            closed = False
            while i < n:
                ch = source[i]
                if ch == c:
                    closed = True
                    i += 1
                    break
                if ch == "\\":
                    if i + 1 >= n:
                        break
                    e = source[i + 1]
                    if e in "\\'\"":
                        parts.append(e)
                    elif e == "n":
                        parts.append("\n")
                    elif e == "r":
                        parts.append("\r")
                    elif e == "t":
                        parts.append("\t")
                    elif e == "u":
                        hex_digits = source[i + 2:i + 6]
                        if len(hex_digits) != 4 or any(h not in _HEX for h in hex_digits):
                            raise _syntax(src, "a \\u escape needs four hexadecimal digits", start)
                        parts.append(chr(int(hex_digits, 16)))
                        i += 4
                    else:
                        raise _syntax(src, f"unknown escape \\{e}", start)
                    i += 2
                    continue
                parts.append(ch)
                i += 1
            if not closed:
                raise _syntax(src, "the string is not closed", start)
            tokens.append(_Token("string", source[start:i], start, _join_surrogates("".join(parts))))
            continue
        two = source[i:i + 2]
        if two in _PUNCT_TWO:
            tokens.append(_Token("punct", two, start))
            i += 2
            continue
        if c in _PUNCT_ONE:
            tokens.append(_Token("punct", c, start))
            i += 1
            continue
        raise _syntax(src, f"unexpected character {json.dumps(c)}", i)
    tokens.append(_Token("end", "", n))
    return tokens


# ---------------------------------------------------------------------------------------------------------------------
# Parser (the AST is made of tuples: ("lit", v), ("name", n), ("postfix", base, ops), ("call", fn, args), ("array", items),
# ("not", x), ("neg", x), ("or", xs), ("and", xs), ("chain", first, [(op, x)...]), ("cond", test, then, else))

_FUNCTIONS: dict[str, tuple[int, float]] = {
    "len": (1, 1), "contains": (2, 2), "startsWith": (2, 2), "endsWith": (2, 2), "lower": (1, 1), "upper": (1, 1), "trim": (1, 1),
    "number": (1, 1), "string": (1, 1), "bool": (1, 1), "coalesce": (1, math.inf), "exists": (1, 1), "now": (0, 0), "json": (1, 1),
    "parseJson": (1, 1),
}

_CHAIN_OPS = {
    "equal": ("==", "!="),
    "compare": ("<", "<=", ">", ">="),
    "add": ("+", "-"),
    "mul": ("*", "/", "%"),
}
_CHAIN_NEXT = {"equal": "compare", "compare": "add", "add": "mul", "mul": None}

Node = tuple


class _Parser:
    def __init__(self, src: _Source, tokens: list[_Token]) -> None:
        self.src = src
        self.tokens = tokens
        self.index = 0
        self.depth = 0

    @property
    def token(self) -> _Token:
        return self.tokens[self.index]

    def fail(self, message: str, token: Optional[_Token] = None) -> Any:
        raise _syntax(self.src, message, (token or self.token).start)

    def is_(self, text: str) -> bool:
        t = self.token
        return t.kind == "punct" and t.text == text

    def expect(self, text: str) -> None:
        if not self.is_(text):
            self.fail(f"expected {text}")
        self.index += 1

    def enter(self) -> None:
        """Raises the nesting depth by one; the limit is raised where it is reached."""
        self.depth += 1
        if self.depth > MAX_EXPRESSION_DEPTH:
            raise FlowExpressionError("expression_limit", f"the expression is nested deeper than {MAX_EXPRESSION_DEPTH}", 1)

    def leave(self) -> None:
        self.depth -= 1

    def parse(self) -> Node:
        node = self.expr(False)
        if self.token.kind != "end":
            self.fail("unexpected token")
        return node

    def expr(self, in_branch: bool) -> Node:
        """``in_branch``: this expression is a branch of another ternary (a ternary here raises the depth)."""
        test = self.or_()
        if not self.is_("?"):
            return test
        if in_branch:
            self.enter()
        self.index += 1
        then = self.expr(True)
        self.expect(":")
        otherwise = self.expr(True)
        if in_branch:
            self.leave()
        return ("cond", test, then, otherwise)

    def or_(self) -> Node:
        first = self.and_()
        if not self.is_("||"):
            return first
        operands = [first]
        while self.is_("||"):
            self.index += 1
            operands.append(self.and_())
        return ("or", operands)

    def and_(self) -> Node:
        first = self.chain("equal")
        if not self.is_("&&"):
            return first
        operands = [first]
        while self.is_("&&"):
            self.index += 1
            operands.append(self.chain("equal"))
        return ("and", operands)

    def chain(self, level: str) -> Node:
        ops = _CHAIN_OPS[level]
        following = _CHAIN_NEXT[level]
        first = self.chain(following) if following else self.unary()
        rest: list[tuple[str, Node]] = []
        while self.token.kind == "punct" and self.token.text in ops:
            op = self.token.text
            self.index += 1
            rest.append((op, self.chain(following) if following else self.unary()))
        return first if not rest else ("chain", first, rest)

    def unary(self) -> Node:
        if self.is_("!") or self.is_("-"):
            op = self.token.text
            self.index += 1
            self.enter()
            operand = self.unary()
            self.leave()
            return ("not", operand) if op == "!" else ("neg", operand)
        return self.postfix()

    def postfix(self) -> Node:
        base = self.primary()
        ops: list[tuple[str, Any]] = []
        while True:
            if self.is_("."):
                self.index += 1
                t = self.token
                if t.kind != "name":
                    self.fail("a name must follow the dot")
                self.index += 1
                ops.append(("member", t.text))
            elif self.is_("["):
                self.index += 1
                self.enter()
                key = self.expr(False)
                self.leave()
                self.expect("]")
                ops.append(("index", key))
            else:
                break
        return base if not ops else ("postfix", base, ops)

    def primary(self) -> Node:
        t = self.token
        if t.kind in ("number", "string"):
            self.index += 1
            return ("lit", t.value)
        if t.kind == "name":
            self.index += 1
            if t.text == "true":
                return ("lit", True)
            if t.text == "false":
                return ("lit", False)
            if t.text == "null":
                return ("lit", None)
            if self.is_("("):
                spec = _FUNCTIONS.get(t.text)
                if spec is None:
                    self.fail(f"unknown function {t.text}", t)
                self.index += 1
                self.enter()
                args: list[Node] = []
                if not self.is_(")"):
                    args.append(self.expr(False))
                    while self.is_(","):
                        self.index += 1
                        args.append(self.expr(False))
                self.leave()
                self.expect(")")
                low, high = spec
                if len(args) < low or len(args) > high:
                    count = int(low) if low == high else f"{int(low)} or more"
                    self.fail(f"{t.text} takes {count} argument(s)", t)
                return ("call", t.text, args)
            return ("name", t.text)
        if self.is_("("):
            self.index += 1
            self.enter()
            inner = self.expr(False)
            self.leave()
            self.expect(")")
            return inner
        if self.is_("["):
            self.index += 1
            self.enter()
            items: list[Node] = []
            if not self.is_("]"):
                items.append(self.expr(False))
                while self.is_(","):
                    self.index += 1
                    items.append(self.expr(False))
            self.leave()
            self.expect("]")
            return ("array", items)
        return self.fail("the expression ends too soon" if t.kind == "end" else "unexpected token")


# ---------------------------------------------------------------------------------------------------------------------
# Parse and cache

_cache: "OrderedDict[str, Node]" = OrderedDict()
_parse_hits = 0
_parse_misses = 0


def expression_cache_stats() -> dict:
    """What the parse caches hold (parsed expressions and templates) and how often they answered; for the Cache tab, never the text."""
    return {"entries": len(_cache) + len(_template_cache), "hits": _parse_hits, "misses": _parse_misses}


def clear_expression_caches() -> None:
    """Empties the parse caches (they fill again on use)."""
    _cache.clear()
    _template_cache.clear()


def parse_expression(source: str) -> Node:
    """Parses an expression (a small LRU keeps the last 1000).  Raises :class:`FlowExpressionError`."""
    global _parse_hits, _parse_misses
    hit = _cache.get(source)
    if hit is not None:
        _parse_hits += 1
        _cache.move_to_end(source)
        return hit
    _parse_misses += 1
    if utf16_length(source) > MAX_EXPRESSION_LENGTH:
        raise FlowExpressionError("expression_limit", f"the expression is longer than {MAX_EXPRESSION_LENGTH} characters", 1)
    src = _Source(source)
    ast = _Parser(src, _tokenize(src)).parse()
    _cache[source] = ast
    if len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return ast


def check_expression(source: str) -> Optional[FlowExpressionError]:
    """The parse error of an expression, or ``None`` when it parses."""
    try:
        parse_expression(source)
        return None
    except FlowExpressionError as err:
        return err


# ---------------------------------------------------------------------------------------------------------------------
# Evaluation

def is_truthy(value: Any) -> bool:
    """False, null, 0, NaN and the empty string are false; everything else is true (empty arrays and objects too)."""
    if value is None or value is False or value == "":
        return False
    if is_number(value):
        return not (value == 0 or (isinstance(value, float) and math.isnan(value)))
    return True


def _member(obj: Any, key: Any) -> Any:
    if isinstance(obj, list):
        if not is_number(key):
            return None
        if isinstance(key, float):
            if not key.is_integer():
                return None
            key = int(key)
        if key < 0 or key >= len(obj):
            return None
        return obj[key]
    if isinstance(obj, dict):
        if not isinstance(key, str):
            return None
        return obj.get(key)
    return None


def _json_string(text: str) -> str:
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif code < 0x20:
            out.append({8: "\\b", 12: "\\f", 10: "\\n", 13: "\\r", 9: "\\t"}.get(code) or f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def compact_json(value: Any) -> str:
    """Compact JSON: no spaces, keys in ECMAScript's order, numbers as JavaScript prints them, only ``"``, ``\\`` and the
    characters below U+0020 escaped.  Iterative: a value nested a thousand deep (``parseJson`` accepts it) never meets
    Python's recursion limit."""
    out: list[str] = []
    # Work items: a value to write, or a literal piece of text
    stack: list[Any] = [("v", value)]
    while stack:
        kind, item = stack.pop()
        if kind == "t":
            out.append(item)
            continue
        if item is None:
            out.append("null")
        elif isinstance(item, bool):
            out.append("true" if item else "false")
        elif is_number(item):
            d = to_double(item)
            out.append(js_number_to_string(d) if math.isfinite(d) else "null")
        elif isinstance(item, str):
            out.append(_json_string(item))
        elif isinstance(item, (list, tuple)):
            stack.append(("t", "]"))
            for i in range(len(item) - 1, -1, -1):
                stack.append(("v", item[i]))
                if i:
                    stack.append(("t", ","))
            out.append("[")
        elif isinstance(item, dict):
            keys = ordered_keys(item)
            stack.append(("t", "}"))
            for i in range(len(keys) - 1, -1, -1):
                stack.append(("v", item[keys[i]]))
                stack.append(("t", _json_string(keys[i]) + ":"))
                if i:
                    stack.append(("t", ","))
            out.append("{")
        else:
            out.append("null")
    return "".join(out)


def to_text(value: Any) -> str:
    """The "to string" conversion: null is empty, numbers as JavaScript prints them, arrays and objects as compact JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return js_number_to_string(value)
    return compact_json(value)


def _deep_equal(a: Any, b: Any) -> bool:
    """Deep equality of JSON values (objects regardless of key order, numbers by value, a bool is not a number); iterative."""
    stack: list[tuple[Any, Any]] = [(a, b)]
    while stack:
        x, y = stack.pop()
        if x is None or y is None:
            if not (x is None and y is None):
                return False
        elif isinstance(x, bool) or isinstance(y, bool):
            if not (isinstance(x, bool) and isinstance(y, bool) and x == y):
                return False
        elif is_number(x) or is_number(y):
            if not (is_number(x) and is_number(y) and to_double(x) == to_double(y)):
                return False
        elif isinstance(x, str) or isinstance(y, str):
            if not (isinstance(x, str) and isinstance(y, str) and x == y):
                return False
        elif isinstance(x, list) or isinstance(y, list):
            if not isinstance(x, list) or not isinstance(y, list) or len(x) != len(y):
                return False
            stack.extend(zip(x, y))
        elif isinstance(x, dict) and isinstance(y, dict):
            if len(x) != len(y):
                return False
            for key in x:
                if key not in y:
                    return False
                stack.append((x[key], y[key]))
        else:
            return False
    return True


MAX_SAFE_INTEGER = 9007199254740991


def whole_number(n: Any) -> Any:
    """A float that is integral and within the safe integer range as an ``int`` (JavaScript has one number type: ``1400`` is never ``1400.0``);
    anything else as it is."""
    if isinstance(n, float) and n.is_integer() and abs(n) <= MAX_SAFE_INTEGER:
        return int(n)
    return n


def whole_numbers(value: Any) -> Any:
    """:func:`whole_number` through the lists and objects of a JSON value."""
    if isinstance(value, float):
        return whole_number(value)
    if isinstance(value, list):
        return [whole_numbers(v) for v in value]
    if isinstance(value, dict):
        return {k: whole_numbers(v) for k, v in value.items()}
    return value


def _finite(n: float) -> Any:
    return whole_number(n) if math.isfinite(n) else None


_TRIM = "\t\n\v\f\r "
_NUMERIC = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?\Z", re.ASCII)


def _binary(op: str, left: Any, right: Any) -> Any:
    if op == "==":
        return _deep_equal(left, right)
    if op == "!=":
        return not _deep_equal(left, right)
    if op in ("<", "<=", ">", ">="):
        if is_number(left) and is_number(right):
            a, b = to_double(left), to_double(right)
            return a < b if op == "<" else a <= b if op == "<=" else a > b if op == ">" else a >= b
        if isinstance(left, str) and isinstance(right, str):
            c = utf16_compare(left, right)
            return c < 0 if op == "<" else c <= 0 if op == "<=" else c > 0 if op == ">" else c >= 0
        return False
    if op == "+":
        if is_number(left) and is_number(right):
            return _finite(to_double(left) + to_double(right))
        if isinstance(left, str) or isinstance(right, str):
            return to_text(left) + to_text(right)
        return None
    if not is_number(left) or not is_number(right):
        return None
    a, b = to_double(left), to_double(right)
    if op == "-":
        return _finite(a - b)
    if op == "*":
        return _finite(a * b)
    if b == 0:
        return None
    if op == "/":
        return _finite(a / b)
    return _finite(math.fmod(a, b))


def _has_non_finite(value: Any) -> bool:
    stack = [value]
    while stack:
        v = stack.pop()
        if is_number(v):
            if not math.isfinite(to_double(v)):
                return True
        elif isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, dict):
            stack.extend(v.values())
    return False


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _parse_json(text: str) -> Any:
    """``JSON.parse``: RFC 8259, white space around the value allowed; numbers are doubles, ``NaN`` and ``Infinity`` are errors."""
    return whole_numbers(json.loads(text, parse_int=float, parse_constant=_reject_constant))


def iso_utc(moment: datetime) -> str:
    """``Date.prototype.toISOString``: ``YYYY-MM-DDTHH:mm:ss.sssZ``."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


Clock = Callable[[], datetime]


def _call(fn: str, args: list[Any], now: Optional[Clock]) -> Any:
    a = args[0] if args else None
    b = args[1] if len(args) > 1 else None
    if fn == "len":
        if isinstance(a, str):
            return len(a)
        if isinstance(a, list):
            return len(a)
        return len(a) if isinstance(a, dict) else None
    if fn == "contains":
        if isinstance(a, str):
            return isinstance(b, str) and b in a
        if isinstance(a, list):
            return any(_deep_equal(item, b) for item in a)
        return isinstance(a, dict) and isinstance(b, str) and b in a
    if fn == "startsWith":
        return isinstance(a, str) and isinstance(b, str) and a.startswith(b)
    if fn == "endsWith":
        return isinstance(a, str) and isinstance(b, str) and a.endswith(b)
    if fn == "lower":
        return a.lower() if isinstance(a, str) else None
    if fn == "upper":
        return a.upper() if isinstance(a, str) else None
    if fn == "trim":
        return a.strip(_TRIM) if isinstance(a, str) else None
    if fn == "number":
        if is_number(a):
            return a
        if isinstance(a, str):
            t = a.strip(_TRIM)
            return _finite(float(t)) if _NUMERIC.match(t) else None
        if a is True:
            return 1
        if a is False:
            return 0
        return None
    if fn == "string":
        return to_text(a)
    if fn == "bool":
        return is_truthy(a)
    if fn == "coalesce":
        return next((x for x in args if x is not None), None)
    if fn == "exists":
        return a is not None
    if fn == "now":
        return iso_utc(now() if now is not None else datetime.now(timezone.utc))
    if fn == "json":
        return compact_json(a)
    if fn == "parseJson":
        if not isinstance(a, str):
            return None
        try:
            parsed = _parse_json(a)
        except (ValueError, RecursionError):
            return None
        return None if _has_non_finite(parsed) else parsed
    return None


def expression_roots(node: Node, into: Optional[set] = None) -> set:
    """Every root name an expression reads (``input``, ``result``, ...)."""
    into = set() if into is None else into
    kind = node[0]
    if kind == "name":
        into.add(node[1])
    elif kind == "postfix":
        expression_roots(node[1], into)
        for op, arg in node[2]:
            if op != "member":
                expression_roots(arg, into)
    elif kind == "call":
        for a in node[2]:
            expression_roots(a, into)
    elif kind == "array":
        for a in node[1]:
            expression_roots(a, into)
    elif kind in ("not", "neg"):
        expression_roots(node[1], into)
    elif kind in ("or", "and"):
        for a in node[1]:
            expression_roots(a, into)
    elif kind == "chain":
        expression_roots(node[1], into)
        for _op, right in node[2]:
            expression_roots(right, into)
    elif kind == "cond":
        for a in node[1:]:
            expression_roots(a, into)
    return into


def _run(node: Node, context: Any, now: Optional[Clock]) -> Any:
    kind = node[0]
    if kind == "lit":
        return node[1]
    if kind == "name":
        return _member(context, node[1])
    if kind == "postfix":
        field = _secret_field_of(node)
        if field is not None:
            # A field of a secret is read from the secrets view as ``name#field``
            return _member(_member(context, "secrets"), f"{field[0]}#{field[1]}")
        value = _run(node[1], context, now)
        for op, arg in node[2]:
            value = _member(value, arg if op == "member" else _run(arg, context, now))
        return value
    if kind == "call":
        return _call(node[1], [_run(arg, context, now) for arg in node[2]], now)
    if kind == "array":
        return [_run(item, context, now) for item in node[1]]
    if kind == "not":
        return not is_truthy(_run(node[1], context, now))
    if kind == "neg":
        v = _run(node[1], context, now)
        if not is_number(v):
            return None
        return 0 if v == 0 else -v
    if kind == "or":
        v: Any = None
        for operand in node[1]:
            v = _run(operand, context, now)
            if is_truthy(v):
                return v
        return v
    if kind == "and":
        v = None
        for operand in node[1]:
            v = _run(operand, context, now)
            if not is_truthy(v):
                return v
        return v
    if kind == "chain":
        acc = _run(node[1], context, now)
        for op, right in node[2]:
            acc = _binary(op, acc, _run(right, context, now))
        return acc
    # cond
    return _run(node[2] if is_truthy(_run(node[1], context, now)) else node[3], context, now)


SECRET_EXPRESSION_MESSAGE = 'secrets can only be read as secrets.NAME or secrets["NAME"], alone inside its {{ }}: no function, operator or index around it'


def _literal_key(op: str, arg: Any) -> Optional[str]:
    """The key of one step of a postfix chain when it is written out: ``.name`` or ``["text"]``."""
    if op == "member":
        return arg
    return arg[1] if arg[0] == "lit" and isinstance(arg[1], str) else None


def _secret_name_of(node: Node) -> Optional[str]:
    """``secrets.NAME`` or ``secrets["NAME"]``: the name."""
    if node[0] != "postfix" or node[1] != ("name", "secrets") or len(node[2]) != 1:
        return None
    return _literal_key(*node[2][0])


def _secret_field_of(node: Node) -> Optional[tuple[str, str]]:
    """``secrets["a/b"].field`` or ``secrets["a/b"]["field"]``: the secret's name and the field (the lookup key of the secrets view is ``name#field``)."""
    if node[0] != "postfix" or node[1] != ("name", "secrets") or len(node[2]) != 2:
        return None
    name = _literal_key(*node[2][0])
    field = _literal_key(*node[2][1])
    return None if name is None or field is None else (name, field)


def is_bare_secret_reference(node: Node) -> bool:
    """Whether an expression is exactly ``secrets.<name>`` or ``secrets["<name>"]``, or one field of it (``secrets["a/b"].password``): the one way to read a
    secret (contract section 22.2).  A secret never goes through a function, an operator, a filter or an index, so a value derived from it cannot slip past
    the masking."""
    return _secret_name_of(node) is not None or _secret_field_of(node) is not None


def secret_name_read(node: Node) -> Optional[str]:
    """The name of the secret a bare reference reads (``secrets.NAME``, ``secrets["NAME"]`` or one field of it), or ``None`` for any other expression."""
    name = _secret_name_of(node)
    if name is not None:
        return name
    field = _secret_field_of(node)
    return field[0] if field is not None else None


def reads_secrets(node: Node) -> bool:
    """Whether an expression reads the root ``secrets`` at all."""
    return "secrets" in expression_roots(node)


def evaluate(expression: Any, context: Any, now: Optional[Clock] = None) -> Any:
    """Evaluates an expression (its text, or an AST from :func:`parse_expression`) on a context.  Raises only for a read of ``secrets`` that is not a
    bare reference.  ``now`` is the engine clock ``now()`` reads (default: the system clock)."""
    ast = parse_expression(expression) if isinstance(expression, str) else expression
    if reads_secrets(ast) and not is_bare_secret_reference(ast):
        raise FlowExpressionError("expression_syntax", SECRET_EXPRESSION_MESSAGE, 1)
    return _run(ast, context, now)


# ---------------------------------------------------------------------------------------------------------------------
# Templates

_template_cache: "OrderedDict[str, tuple[list[tuple[Optional[str], Optional[Node]]], bool]]" = OrderedDict()


def parse_template(template: str) -> tuple[list[tuple[Optional[str], Optional[Node]]], bool]:
    """Splits a string at its ``{{ expr }}`` placeholders and parses each; errors carry positions in the whole string.  Answers the
    parts (``(text, None)`` or ``(None, node)``) and whether the whole string is exactly one placeholder."""
    global _parse_hits, _parse_misses
    hit = _template_cache.get(template)
    if hit is not None:
        _parse_hits += 1
        _template_cache.move_to_end(template)
        return hit
    _parse_misses += 1
    parts: list[tuple[Optional[str], Optional[Node]]] = []
    text: list[str] = []
    i = 0
    n = len(template)
    while i < n:
        if template[i] == "\\" and template.startswith("{{", i + 1):
            text.append("{{")
            i += 3
            continue
        if not template.startswith("{{", i):
            text.append(template[i])
            i += 1
            continue
        open_at = i
        j = i + 2
        quote = ""
        end = -1
        while j < n:
            c = template[j]
            if quote:
                if c == "\\":
                    j += 1
                elif c == quote:
                    quote = ""
            elif c in "\"'":
                quote = c
            elif c == "}" and j + 1 < n and template[j + 1] == "}":
                end = j
                break
            j += 1
        if end < 0:
            raise FlowExpressionError("expression_syntax", "the {{ is not closed", utf16_offset(template, open_at) + 1)
        source = template[open_at + 2:end]
        try:
            node = parse_expression(source)
        except FlowExpressionError as err:
            at = utf16_offset(template, open_at)
            raise FlowExpressionError(err.code, err.message, at + 1 if err.code == "expression_limit" else at + 2 + err.position) from None
        if text:
            parts.append(("".join(text), None))
        text = []
        parts.append((None, node))
        i = end + 2
    if text:
        parts.append(("".join(text), None))
    parsed = (parts, len(parts) == 1 and parts[0][1] is not None)
    _template_cache[template] = parsed
    if len(_template_cache) > _CACHE_SIZE:
        _template_cache.popitem(last=False)
    return parsed


def check_template(template: str) -> Optional[FlowExpressionError]:
    """The parse error of a template, or ``None``."""
    try:
        parse_template(template)
        return None
    except FlowExpressionError as err:
        return err


def render_template(template: str, context: Any, now: Optional[Clock] = None) -> Any:
    """Renders a template: a string that is exactly one placeholder answers the value itself, any other joins the texts."""
    if "{{" not in template and "\\" not in template:
        return template
    parts, single = parse_template(template)
    if single:
        return evaluate(parts[0][1], context, now)
    return "".join(text if node is None else to_text(evaluate(node, context, now)) for text, node in parts)


def render_command_template(template: str, context: Any, now: Optional[Clock] = None) -> str:
    """Renders a command line (a field with ``format: command``): the line is split into words before any value is put in, so a value never adds a word, and a
    word that is one value alone cannot be a flag (contract section 22.3).  Raises when it would be one."""
    from .command_line import COMMAND_FLAG_MESSAGE, COMMAND_MARK, assemble_command_line

    if "{{" not in template and "\\" not in template:
        return template
    parts, _whole = parse_template(template)
    skeleton = ""
    values: list[str] = []
    for text, node in parts:
        if node is None:
            if COMMAND_MARK in (text or ""):
                raise ValueError("the command contains a control character")
            skeleton += text or ""
        else:
            skeleton += COMMAND_MARK
            values.append(to_text(evaluate(node, context, now)))
    if not values:
        return skeleton
    line, flag = assemble_command_line(skeleton, values)
    if flag:
        raise ValueError(COMMAND_FLAG_MESSAGE)
    return line


# ---------------------------------------------------------------------------------------------------------------------
# Rendering a step's config

def render_config(config: Any, schema: Optional[dict[str, Any]], context: Any, now: Optional[Clock] = None) -> Any:
    """Renders a step's config before it runs: every string anywhere in it is a template, except a field whose schema says
    ``format: expression``, which is evaluated as one expression.  Keys are not rendered.  Raises :class:`FlowExpressionError`."""
    if isinstance(config, str):
        if isinstance(schema, dict) and schema.get("verbatim") is True:
            return config
        if isinstance(schema, dict) and schema.get("format") == "expression":
            return evaluate(config, context, now)
        if isinstance(schema, dict) and schema.get("format") == "command":
            return render_command_template(config, context, now)
        return render_template(config, context, now)
    if isinstance(config, list):
        items = schema.get("items") if isinstance(schema, dict) else None
        return [render_config(item, items if isinstance(items, dict) else None, context, now) for item in config]
    if isinstance(config, dict):
        properties = schema.get("properties") if isinstance(schema, dict) else None
        out: dict[str, Any] = {}
        for key in ordered_keys(config):
            sub = properties.get(key) if isinstance(properties, dict) else None
            out[key] = render_config(config[key], sub if isinstance(sub, dict) else None, context, now)
        return out
    return config
