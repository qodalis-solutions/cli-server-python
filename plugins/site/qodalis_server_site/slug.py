"""Slugs of pages."""

from __future__ import annotations

import re
import unicodedata
from typing import Awaitable, Callable, Union

_FOLDS = {"ß": "ss", "æ": "ae", "Æ": "ae", "œ": "oe", "Œ": "oe", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d", "ł": "l", "Ł": "l",
          "ħ": "h", "ı": "i", "þ": "th"}
_FOLD_RE = re.compile("[" + "".join(_FOLDS) + "]")
_COMBINING = re.compile("[\u0300-\u036f]")

SLUG_PATTERN = re.compile(r"[a-z0-9-]{1,100}", re.ASCII)


def slugify(text: str) -> str:
    """A slug from text: ASCII-folded (``ț`` -> ``t``, ``ä`` -> ``a``), lowercase, ``[a-z0-9-]``, at most 100 characters.
    Empty when nothing is usable."""
    s = _FOLD_RE.sub(lambda m: _FOLDS[m.group(0)], text)
    s = _COMBINING.sub("", unicodedata.normalize("NFKD", s)).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"^-+|-+$", "", s)[:100]
    return re.sub(r"-+$", "", s)


async def unique_slug(base: str, taken: Callable[[str], Union[bool, Awaitable[bool]]]) -> str:
    """``base``, ``base-2``, ``base-3``, ... the first one ``taken`` does not refuse (a number is added within the 100
    characters)."""
    root = re.sub(r"-+$", "", base[:100]) or "page"
    slug = root
    n = 2
    while True:
        result = taken(slug)
        if hasattr(result, "__await__"):
            result = await result  # type: ignore[misc]
        if not result:
            return slug
        suffix = f"-{n}"
        slug = re.sub(r"-+$", "", root[: 100 - len(suffix)]) + suffix
        n += 1
