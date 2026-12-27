"""The one reader of a Redis command line, shared by the Redis provider and the data explorer policy."""

from __future__ import annotations

import re

from .data_explorer_js import JS_WS_CHARS, js_trim

_WS = frozenset(JS_WS_CHARS)
_HEX_PAIR = re.compile(r"[0-9a-fA-F]{2}")
_SIMPLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "a": "\x07"}


def _bytes_text(data: list[int]) -> str:
    """What a ``\\xHH`` run stands for: the bytes read as UTF-8 when they are valid, else one character per byte."""
    try:
        return bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        return "".join(chr(b) for b in data)


def redis_words(query: str) -> list[str]:
    """The words of a Redis command, split with redis-cli's quoting rules (the provider and the policy both read a command
    with this one function).

    Blanks separate words; a quote groups and its text is joined with what touches it.  In double quotes a backslash
    escapes: ``\\"``, ``\\\\``, ``\\n``, ``\\r``, ``\\t``, ``\\b``, ``\\a`` and ``\\xHH`` (a byte, two hex digits; a run of them is
    read as UTF-8), and any other backslash pair is the character after it.  In single quotes everything is literal
    except ``\\'`` (a quote) and ``\\\\`` (a backslash).  Outside quotes a backslash is literal.  An unterminated quote runs
    to the end of the text, and an empty word (``""``) is left out."""
    words: list[str] = []
    text = js_trim(query)
    word: list[str] = []
    quote: str | None = None
    data: list[int] = []

    def flush() -> None:
        nonlocal data
        if data:
            word.append(_bytes_text(data))
            data = []

    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == quote:
                flush()
                quote = None
            elif c == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if quote == "'":
                    if nxt in ("'", "\\"):
                        word.append(nxt)
                        i += 1
                    else:
                        word.append(c)
                elif nxt == "x" and _HEX_PAIR.fullmatch(text[i + 2 : i + 4]):
                    data.append(int(text[i + 2 : i + 4], 16))
                    i += 3
                else:
                    flush()
                    i += 1
                    word.append(_SIMPLE_ESCAPES.get(nxt, nxt))
            else:
                flush()
                word.append(c)
        elif c in ('"', "'"):
            quote = c
        elif c in _WS:
            if word:
                words.append("".join(word))
            word = []
        else:
            word.append(c)
        i += 1
    flush()
    if word:
        words.append("".join(word))
    return words


__all__ = ["redis_words"]
