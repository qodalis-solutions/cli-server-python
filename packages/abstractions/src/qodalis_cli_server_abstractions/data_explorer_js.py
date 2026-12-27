"""Small helpers that make Python read text the way the Node reference does.

The data explorer's parsers and policy were written and tested in TypeScript, and the shared test
vectors pin their results.  JavaScript and Python differ in a few places that change results: what
counts as white space, how a number prints, and which unit offsets count (UTF-16 code units in
JavaScript, code points in Python).  These helpers settle those once.  They are internal to the data
explorer packages.
"""

from __future__ import annotations

import math
import re

#: The characters of a JavaScript ``\\s`` (also what ``String.prototype.trim`` removes).  Python's
#: ``str.isspace`` differs (it has U+001C to U+001F and U+0085, and lacks U+FEFF).
JS_WS_CHARS = (
    " \t\n\x0b\x0c\r             "
    "    　﻿"
)

#: Regular expression source for one JavaScript white space character, and for one that is not.
JS_WS_CLASS = (
    "[ \\t\\n\\x0b\\x0c\\r\\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff]"
)
JS_NOT_WS_CLASS = "[^" + JS_WS_CLASS[1:]

_JS_WS_SET = frozenset(JS_WS_CHARS)


def is_js_space(char: str) -> bool:
    """Whether one character is JavaScript white space."""
    return char in _JS_WS_SET


def js_trim(text: str) -> str:
    """``text.trim()`` of JavaScript."""
    return text.strip(JS_WS_CHARS)


def js_trim_start(text: str) -> str:
    """``text.trimStart()`` of JavaScript."""
    return text.lstrip(JS_WS_CHARS)


def utf16_offset(text: str, index: int) -> int:
    """The offset of code point ``index`` of ``text`` in UTF-16 code units, which is what an offset in
    a JavaScript message counts.  Linear in ``index``; call it when a message is made, not per character."""
    return index + sum(1 for ch in text[:index] if ord(ch) > 0xFFFF)


def js_number_to_string(value: float | int) -> str:
    """``String(number)`` of JavaScript: ``1e+21``, ``1e-7``, ``0`` for ``-0``, integers in full below 1e21."""
    if isinstance(value, bool):
        raise TypeError("a bool is no number")
    if isinstance(value, int):
        value = float(value)
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    value = abs(value)
    # The shortest digits that read back as the same double (as JavaScript does), from repr
    text = repr(value)
    mantissa, _, exp_text = text.partition("e")
    exponent = int(exp_text) if exp_text else 0
    whole, _, frac = mantissa.partition(".")
    if frac == "0":
        frac = ""
    digits = (whole + frac).lstrip("0")
    # n: the position of the decimal point relative to the digits, as in the ECMAScript algorithm
    n = len(whole.lstrip("0")) + exponent if whole.strip("0") else exponent - (len(frac) - len(frac.lstrip("0")))
    digits = digits.rstrip("0") or "0"
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * (-n) + digits
    e = n - 1
    exp = ("+" if e >= 0 else "-") + str(abs(e))
    if k == 1:
        return sign + digits + "e" + exp
    return sign + digits[0] + "." + digits[1:] + "e" + exp


_LONE_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")
_PERCENT_RUN = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def decode_uri_component(text: str) -> str:
    """``decodeURIComponent`` of JavaScript: raises ``ValueError`` for a ``%`` not followed by two hex
    digits and for bytes that are not valid UTF-8.  Linear in the length of the text."""
    if "%" not in text:
        return text
    if _LONE_PERCENT.search(text):
        raise ValueError("URI malformed")
    out: list[str] = []
    last = 0
    for match in _PERCENT_RUN.finditer(text):
        out.append(text[last:match.start()])
        raw = bytes.fromhex(match.group().replace("%", ""))
        try:
            out.append(raw.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise ValueError("URI malformed") from error
        last = match.end()
    out.append(text[last:])
    return "".join(out)


_ASCII_UPPER = {c: c - 32 for c in range(ord("a"), ord("z") + 1)}
_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}


def ascii_upper(text: str) -> str:
    """Upper-cases ``a`` to ``z`` only, the ONE fold every keyword comparison of the SQL policy uses.  SQL Server,
    PostgreSQL, MySQL and SQLite match keywords on ASCII letters only, so ``ſ`` (U+017F), ``ı`` (U+0131), ``ﬁ`` and
    the Kelvin sign are ordinary letters of a name there and must never fold to ``S``, ``I``, ``FI`` or ``K`` here
    (``str.upper()`` does that, and ``Aſ`` would read as ``AS``)."""
    return text.upper() if text.isascii() else text.translate(_ASCII_UPPER)


def ascii_lower(text: str) -> str:
    """Lower-cases ``A`` to ``Z`` only (function and procedure names): see :func:`ascii_upper`."""
    return text.lower() if text.isascii() else text.translate(_ASCII_LOWER)
