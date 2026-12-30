"""Names: the comparison rule, duplicate names and the JavaScript string order (the same on the three servers)."""

from __future__ import annotations

import unicodedata
from typing import Iterable

from .inputs import JS_WS


def clean_name(name: str) -> str:
    """A name as it is stored: trimmed, NFC."""
    return unicodedata.normalize("NFC", name.strip(JS_WS))


def name_key(name: str) -> str:
    """What two names are compared by: trimmed, NFC, lower-cased (no case folding: `Straße` != `STRASSE`)."""
    return unicodedata.normalize("NFC", name.strip(JS_WS)).lower()


def _with_suffix(base: str, suffix: str, limit: int) -> str:
    # The base is cut by code points; the suffix is never cut (a Python str holds code points, so no pair is split)
    room = max(0, limit - len(suffix))
    return (base[:room] if len(base) > room else base) + suffix


def copy_name(base: str, taken: Iterable[str], limit: int, suffix: str = " (copy)") -> str:
    """`<base> (copy)`, then `<base> (copy 2)`, `(copy 3)` ...: the first one free by the name rule.

    `taken` holds names (or their keys); the whole result has at most `limit` code points.
    """
    keys = {name_key(t) for t in taken}
    name = _with_suffix(base, suffix, limit)
    stem = suffix[:-1] if suffix.endswith(")") else suffix
    n = 2
    while name_key(name) in keys:
        name = _with_suffix(base, f"{stem} {n})" if suffix.endswith(")") else f"{suffix} {n}", limit)
        n += 1
    return name


def code_unit_key(s: str) -> bytes:
    """A sort key equal to JavaScript's string order (UTF-16 code units, lone surrogates kept)."""
    return s.encode("utf-16-be", "surrogatepass")
