"""``fill_template``: fills the regions of a built file with rows.

A port of the engine's ``fillTemplate`` (vectors: ``tests/fixtures/site/template``).  Pure, no I/O, no locale (month
names come from the file).  The context is a dict with, all optional:

- ``collections``: ``{id: {"fields": [...], "rows": [...]} | None}`` (a missing id or None is an unavailable source), or
  ``rows``: a callable ``collection id -> {"fields", "rows"} | None`` (used when ``collections`` is absent);
- ``row``: the row of an item file (a file that starts with ``<!--qs:item {json}-->``);
- ``page``: the visitor's page number (an integer from 1; anything else is 1);
- ``url``: the request's path and query (``/blog?tag=a&p=2``), the pager's addresses are made from it (absent: ``/``).
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Callable

from .dynamic import (ENGLISH_MONTHS, compare_code_points, encode_segment, esc, format_date, format_number, pager_url,
                      query_rows, read_months, row_value, value_text)
from .mdlite import is_lite_url, plain_text_html, render_markdown_lite

__all__ = ["fill_template", "compare_code_points", "format_number"]

_TOKEN = re.compile(r"\{\{([A-Za-z][A-Za-z0-9_]{0,63})(?:\|([a-z]+))?\}\}")
_IF_OPEN = re.compile(r"<!--qs:if ([A-Za-z][A-Za-z0-9_]{0,63})-->")
_IF_CLOSE = "<!--/qs:if-->"

Scope = Callable[[str], Any]


def _token_value(v: Any, mod: str | None, months: list[str]) -> str:
    if mod is None:
        if v is None:
            return ""
        if isinstance(v, str):
            return esc(v)
        if isinstance(v, list):
            return ", ".join(esc(x) for x in v)
        return esc(value_text(v))
    if mod == "date":
        return (format_date(v, months) or "") if isinstance(v, str) else ""
    if mod == "url":
        return esc(v) if isinstance(v, str) and is_lite_url(v, False) else ""
    if mod == "seg":
        return encode_segment(value_text(v))
    if mod == "text":
        return plain_text_html(value_text(v))
    if mod == "md":
        return render_markdown_lite(value_text(v))
    return ""


def _truthy(v: Any) -> bool:
    return not (v is None or (isinstance(v, str) and v == "") or v is False or (isinstance(v, list) and not v))


def _tokens(s: str, scope: Scope, months: list[str]) -> str:
    return _TOKEN.sub(lambda m: _token_value(scope(m.group(1)), m.group(2), months), s)


def _scoped(s: str, scope: Scope, months: list[str]) -> str:
    """Tokens and ``qs:if`` of a piece of template.  ``qs:if`` does not nest: the first closing marker ends it."""
    out: list[str] = []
    i = 0
    closeless = False
    while i < len(s):
        at = -1 if closeless else s.find("<!--qs:if ", i)
        if at == -1:
            out.append(_tokens(s[i:], scope, months))
            break
        m = _IF_OPEN.match(s, at)
        end = s.find(_IF_CLOSE, at + len(m.group(0))) if m else -1
        if m and end == -1:
            closeless = True
        if not m or end == -1:
            out.append(_tokens(s[i:at + 1], scope, months))
            i = at + 1
            continue
        out.append(_tokens(s[i:at], scope, months))
        if _truthy(scope(m.group(1))):
            out.append(_tokens(s[at + len(m.group(0)):end], scope, months))
        i = end + len(_IF_CLOSE)
    return "".join(out)


def _is_int(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and float(v).is_integer()


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def _loads(text: str) -> Any:
    return json.loads(text, parse_int=float, parse_constant=_reject_constant)


def _parse_spec(text: str) -> dict | None:
    try:
        r = _loads(text)
    except Exception:  # noqa: BLE001 - any invalid JSON (also too deep) gives no list
        return None
    if not isinstance(r, dict):
        return None
    collection, size = r.get("collection"), r.get("size")
    if not isinstance(collection, str) or collection == "" or not _is_int(size) or size < 1 or size > 1000:
        return None
    filters: list[dict] = []
    raw = r.get("filters")
    if raw is not None:
        if not isinstance(raw, list) or len(raw) > 5:
            return None
        for f in raw:
            if not isinstance(f, dict) or not isinstance(f.get("field"), str) or not isinstance(f.get("op"), str) \
                    or ("value" in f and not isinstance(f["value"], str)):
                return None
            filters.append({"field": f["field"], "op": f["op"], "value": f.get("value", "")})
    sort = None
    if r.get("sort") is not None:
        s = r["sort"]
        if not isinstance(s, dict) or not isinstance(s.get("field"), str) or s.get("dir") not in ("asc", "desc"):
            return None
        sort = {"field": s["field"], "dir": s["dir"]}
    if "paged" in r and not isinstance(r["paged"], bool):
        return None
    if "unavailable" in r and not isinstance(r["unavailable"], str):
        return None
    return {"collection": collection, "filters": filters, "sort": sort, "size": int(size),
            "paged": r.get("paged") is True, "months": read_months(r.get("months")),
            "unavailable": r.get("unavailable", "")}


def _source(context: dict, collection: str) -> Any:
    cols = context.get("collections")
    if isinstance(cols, dict):
        return cols.get(collection)
    rows = context.get("rows")
    return rows(collection) if callable(rows) else None


def _fill_list(spec: dict, body: str, context: dict) -> str:
    source = _source(context, spec["collection"])
    if not isinstance(source, dict):
        return "" if spec["unavailable"] == "" else f'<p class="qs-data-unavailable">{esc(spec["unavailable"])}</p>'
    fields = source.get("fields")
    fields = fields if isinstance(fields, list) else []
    rows = source.get("rows")
    base = {"filters": spec["filters"], "sort": spec["sort"], "fields": fields}
    size = spec["size"]
    total = query_rows(rows, {**base, "take": 0})["total"]
    pages = max(1, -(-total // size))
    wanted_raw = context.get("page")
    wanted = int(wanted_raw) if _is_int(wanted_raw) and wanted_raw >= 1 else 1
    page = min(wanted, pages) if spec["paged"] else 1
    items = query_rows(rows, {**base, "skip": (page - 1) * size, "take": size})["items"]
    pager = {"page": str(page), "pages": str(pages),
             "prevUrl": pager_url(context.get("url"), page - 1) if page > 1 else "",
             "nextUrl": pager_url(context.get("url"), page + 1) if page < pages else ""}

    used: set[str] = set()
    out: list[str] = []
    i = 0
    months = spec["months"]
    while i < len(body):
        best, kind = -1, ""
        for k in ("each", "empty", "pager"):
            at = -1 if k in used else body.find(f"<!--qs:{k}-->", i)
            if at != -1 and (best == -1 or at < best):
                best, kind = at, k
        if best == -1:
            out.append(body[i:])
            break
        used.add(kind)
        open_end = best + len(f"<!--qs:{kind}-->")
        close = body.find(f"<!--/qs:{kind}-->", open_end)
        if close == -1:
            out.append(body[i:open_end])
            i = open_end
            continue
        out.append(body[i:best])
        inner = body[open_end:close]
        if kind == "each":
            for row in items:
                out.append(_scoped(inner, lambda n, row=row: row_value(row, n), months))
        elif kind == "empty":
            out.append(inner if not items else "")
        elif spec["paged"] and pages > 1:
            out.append(_scoped(inner, lambda n: pager.get(n), months))
        i = close + len(f"<!--/qs:{kind}-->")
    return "".join(out)


def fill_template(html: str, context: dict | None = None) -> str:
    """Fills the regions of a built file (see the engine's README, "Dynamic data").

    A file that starts with ``<!--qs:item {json}-->`` is an item file: the marker is removed and the text outside list
    regions is filled with ``context["row"]``.  A list region is ``<!--qs:list {json}-->`` ... ``<!--/qs:list-->`` (the
    first closing marker ends it; regions do not nest) with the sub-regions ``qs:each``, ``qs:empty`` and ``qs:pager``.
    An opening marker without its closing marker is left as it is; a list whose JSON is invalid gives nothing; an
    unavailable source gives its ``unavailable`` text in ``<p class="qs-data-unavailable">``; values are inserted once
    and never read again as a template; the text outside regions of a file that is not an item file is left as it is.
    """
    context = context if isinstance(context, dict) else {}
    s = html if isinstance(html, str) else ""
    scope: Scope | None = None
    months = ENGLISH_MONTHS
    if s.startswith("<!--qs:item "):
        end = s.find("-->")
        if end != -1:
            try:
                o = _loads(s[len("<!--qs:item "):end])
                months = read_months(o.get("months") if isinstance(o, dict) else None)
            except Exception:  # noqa: BLE001
                months = ENGLISH_MONTHS
            s = s[end + 3:]
            row = context.get("row")
            scope = lambda n: row_value(row, n)  # noqa: E731

    def text(t: str) -> str:
        return _scoped(t, scope, months) if scope else t

    out: list[str] = []
    i = 0
    while i < len(s):
        at = s.find("<!--qs:list ", i)
        if at == -1:
            out.append(text(s[i:]))
            break
        mark_end = s.find("-->", at)
        close = -1 if mark_end == -1 else s.find("<!--/qs:list-->", mark_end + 3)
        if close == -1:
            out.append(text(s[i:at]) + s[at:])
            break
        out.append(text(s[i:at]))
        spec = _parse_spec(s[at + len("<!--qs:list "):mark_end])
        if spec:
            out.append(_fill_list(spec, s[mark_end + 3:close], context))
        i = close + len("<!--/qs:list-->")
    return "".join(out)
