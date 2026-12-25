"""How a plain scalar reads and when the writer must quote a string: one source of truth for both (contract section 8)."""

from __future__ import annotations

import re
from typing import Any, Optional, Tuple

_NULLS = {"null", "Null", "NULL", "~", ""}
_TRUES = {"true", "True", "TRUE"}
_FALSES = {"false", "False", "FALSE"}
_DECIMAL = re.compile(r"[-+]?[0-9]+")
_OCTAL = re.compile(r"0o[0-7]+")
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_FLOAT = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?")
_INF_NAN = re.compile(r"[-+]?\.(inf|Inf|INF)|\.(nan|NaN|NAN)")

#: ``(kind, value)``: kind is ``null``, ``boolean``, ``number``, ``string`` or ``invalid`` (``.inf`` and ``.nan``).
PlainValue = Tuple[str, Any]


def _number(text: str, value: float) -> Any:  # noqa: ARG001
    """A JavaScript number: a whole value within the exact range of a double is an ``int``."""
    if value == value and abs(value) != float("inf") and value == int(value) and abs(value) <= 2 ** 53:
        return int(value)
    return value


def resolve_plain(text: str) -> PlainValue:
    """Resolves an unquoted scalar: null, booleans, integers (decimal, ``0o``, ``0x``), floats; ``.inf`` and ``.nan`` are invalid;
    everything else is a string."""
    if text in _NULLS:
        return ("null", None)
    if text in _TRUES:
        return ("boolean", True)
    if text in _FALSES:
        return ("boolean", False)
    if _DECIMAL.fullmatch(text):
        return ("number", _number(text, float(text)))
    if _OCTAL.fullmatch(text):
        return ("number", _number(text, float(int(text[2:], 8))))
    if _HEX.fullmatch(text):
        return ("number", _number(text, float(int(text[2:], 16))))
    if _INF_NAN.fullmatch(text):
        return ("invalid", None)
    if _FLOAT.fullmatch(text):
        return ("number", _number(text, float(text)))
    return ("string", text)


_KEYWORDS = {"null", "~", "true", "false", "yes", "no", "on", "off"}
_STARTS = "-?:,[]{}#&*!|>'\"%@`"
# Any of the spellings the writer quotes although the reader takes them as strings: 0X1F, 0O17, signed .inf, .NaN in any case
_NUMBER_LOOKALIKE = re.compile(r"0[xX][0-9a-fA-F]+|0[oO][0-7]+|[-+]?\.(inf|nan)", re.IGNORECASE)
_FLOW_SPECIALS = re.compile(r"[,\[\]{}]")


def is_control(c: str) -> bool:
    """A control character the writer escapes (below U+0020, U+007F to U+009F, U+2028, U+2029, U+FEFF)."""
    code = ord(c)
    return code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029, 0xFEFF)


def _has_control(s: str) -> bool:
    return any(is_control(c) for c in s)


def needs_quotes(s: str, in_flow_list: bool = False) -> bool:
    """True when a string must be double-quoted: it would not read back as the same string, or is awkward to read plain (rule 5)."""
    if s == "":
        return True
    if s.startswith(" ") or s.endswith(" "):
        return True
    if s[0] in _STARTS:
        return True
    if ": " in s or " #" in s or s.endswith(":"):
        return True
    if _has_control(s):
        return True
    if s.lower() in _KEYWORDS:
        return True
    if resolve_plain(s)[0] != "string" or _NUMBER_LOOKALIKE.fullmatch(s):
        return True
    if in_flow_list and _FLOW_SPECIALS.search(s):
        return True
    return False


def double_quoted(s: str) -> str:
    """A string in double quotes: ``\\\\``, ``\\"``, ``\\n``, ``\\r``, ``\\t`` and ``\\uXXXX`` (lower-case hexadecimal) for the other control characters."""
    out = ['"']
    for c in s:
        if c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif is_control(c):
            out.append("\\u%04x" % ord(c))
        else:
            out.append(c)
    out.append('"')
    return "".join(out)
