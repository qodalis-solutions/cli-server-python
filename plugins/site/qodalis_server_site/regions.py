"""The data regions of a built page: ``<!--qs:list {json}-->`` and ``<!--qs:item {json}-->``.  The JSON escapes ``-``, ``<`` and ``>``, so a region never holds
``-->`` itself and ends at the first ``-->`` after it.  Found with ``str.find`` (never a lazy regular expression, which is quadratic on a page of unclosed
markers): one pass, linear in the page."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

_MARKER = "<!--qs:"


@dataclass
class Region:
    kind: str  # "list" or "item"
    json: str  # the text of the JSON object between the kind and ``-->``


@dataclass
class RegionScan:
    regions: list[Region] = field(default_factory=list)
    #: The first problem: a ``<!--qs:list`` or ``<!--qs:item`` marker that is not followed by `` {``, has no closing ``-->``, or holds JSON that is not an
    #: object.  None: every marker is well formed.
    error: Optional[str] = None


def scan_regions(text: str) -> RegionScan:
    regions: list[Region] = []
    start_at = text.find(_MARKER)
    while start_at != -1:
        kind_end = start_at + len(_MARKER)
        word = "list" if text.startswith("list", kind_end) else "item" if text.startswith("item", kind_end) else None
        if word is None:
            # another directive of the engine (``if``, ``each``, ``empty``, ``pager`` and their closers): not a region
            start_at = text.find(_MARKER, kind_end)
            continue
        if not text.startswith(" {", kind_end + 4):
            return RegionScan(regions, f"a data region marker at offset {_utf16_offset(text, start_at)} is not <!--qs:list {{...}}--> or <!--qs:item {{...}}-->")
        start = kind_end + 5
        end = text.find("-->", start)
        if end == -1:
            return RegionScan(regions, f"the data region at offset {_utf16_offset(text, start_at)} has no closing -->")
        body = text[start:end]
        try:
            value = json.loads(body, parse_constant=_no_constant)
            if not isinstance(value, dict):
                raise ValueError("not an object")
        except ValueError:
            return RegionScan(regions, f"the data region at offset {_utf16_offset(text, start_at)} does not hold a JSON object")
        regions.append(Region(word, body))
        start_at = text.find(_MARKER, end + 3)
    return RegionScan(regions)


def _no_constant(name: str) -> None:
    raise ValueError(name)  # JSON has no NaN or Infinity (Python would accept them)


def _utf16_offset(text: str, index: int) -> int:
    """The offset Node reports (UTF-16 units); only computed for the one message of an error."""
    return index + sum(1 for ch in text[:index] if ord(ch) > 0xFFFF)
