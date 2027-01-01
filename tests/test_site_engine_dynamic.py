"""The vectors of the site engine's dynamic data (query, numbers, dates, segments, markdown-lite, templates) run through
the Python port, byte for byte, and the linear-time cases of the engine's ``test/linear.test.ts``."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from qodalis_server_site.dynamic import encode_segment, format_date, format_number, query_rows
from qodalis_server_site.mdlite import render_markdown_lite
from qodalis_server_site.template import fill_template

FIXTURES = Path(__file__).parent / "fixtures" / "site"
COUNTS: dict[str, int] = {}


def _bad_constant(name: str):
    raise ValueError(name)


def load(name: str) -> list:
    """JSON with every number read as an IEEE double."""
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"), parse_int=float, parse_constant=_bad_constant)
    COUNTS[name] = len(data)
    return data


def same(a, b) -> bool:
    """Equality that tells a boolean from a number and None from anything else."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return list(a) == list(b) and all(same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b


def ids(cases: list) -> list[str]:
    return [f"{i}-{c['name'][:60]}" for i, c in enumerate(cases)]


QUERY = load("data/query.json")
NUMBERS = load("data/numbers.json")
DATES = load("data/dates.json")
SEGMENTS = load("data/segments.json")
MARKDOWN = load("markdown-lite.json")
TEMPLATES = {f: load(f"template/{f}.json") for f in ("regions", "tokens", "pager", "item", "security")}


@pytest.mark.parametrize("case", QUERY, ids=ids(QUERY))
def test_query_rows(case):
    r = query_rows(case["rows"], case["options"])
    assert r["total"] == case["total"]
    assert same(r["items"], case["items"])


def test_query_rows_does_not_change_its_input():
    rows = [{"a": 2.0}, {"a": 1.0}]
    copy = json.dumps(rows)
    query_rows(rows, {"sort": {"field": "a", "dir": "asc"}, "filters": [{"field": "a", "op": "gt", "value": "0"}],
                      "fields": ["a"]})
    assert json.dumps(rows) == copy


@pytest.mark.parametrize("case", NUMBERS, ids=ids(NUMBERS))
def test_format_number(case):
    assert format_number(case["value"]) == case["text"]
    if "json" in case:
        assert format_number(json.loads(case["json"], parse_int=float)) == case["text"]


def test_format_number_not_finite():
    assert format_number(float("inf")) == ""
    assert format_number(float("nan")) == ""
    assert format_number(-0.0) == "0"
    assert format_number(12345678901234567890) == "12345678901234567000"


@pytest.mark.parametrize("case", DATES, ids=ids(DATES))
def test_format_date(case):
    assert format_date(case["value"], case.get("months")) == case["text"]


@pytest.mark.parametrize("case", SEGMENTS, ids=ids(SEGMENTS))
def test_encode_segment(case):
    assert encode_segment(case["value"]) == case["text"]


@pytest.mark.parametrize("case", MARKDOWN, ids=ids(MARKDOWN))
def test_markdown_lite(case):
    assert render_markdown_lite(case["markdown"]) == case["html"]


def run_template(case: dict) -> str:
    c = case["context"]
    return fill_template(case["html"], {"collections": c.get("collections") or {}, "row": c.get("row"),
                                        "page": c.get("page"), "url": c.get("url")})


def _template_params():
    for f, cases in TEMPLATES.items():
        for i, c in enumerate(cases):
            yield pytest.param(c, id=f"{f}-{i}-{c['name'][:60]}")


@pytest.mark.parametrize("case", list(_template_params()))
def test_fill_template(case):
    assert run_template(case) == case["output"]


def test_fill_template_with_a_rows_callable():
    c = TEMPLATES["regions"][0]
    cols = c["context"].get("collections") or {}
    out = fill_template(c["html"], {"rows": lambda cid: cols.get(cid), "row": c["context"].get("row"),
                                    "page": c["context"].get("page"), "url": c["context"].get("url")})
    assert out == c["output"]


def test_vector_counts():
    # Guards against a fixture that shrank: the counts the engine's tests demand.
    assert len(QUERY) >= 70
    assert len(MARKDOWN) >= 100
    print("vectors:", COUNTS)


N = 1_000_000
NAMED = ["[", "![", "[a](", "a, spaces, b", "`", "*"]


def _inputs(n: int) -> dict[str, str]:
    return {
        "[": "[" * n, "![": "![" * (n // 2), "[a](": "[a](" * (n // 4), "[a](x ": "[a](x " * (n // 6),
        "[a]": "[a]" * (n // 3), "a, spaces, b": "a" + " " * n + "b", "tabs and spaces": " \t" * (n // 2) + "x",
        "`": "`" * n, "`a ": "`a " * (n // 3), "*": "*" * n, "*a ": "*a " * (n // 3), "**a ": "**a " * (n // 4),
        "\\": "\\" * n, "# lines": "# a\n" * (n // 4), "- lines": "- a\n" * (n // 4), "> lines": "> a\n" * (n // 4),
        "blank lines": " \n" * (n // 2), "<": "<" * n,
    }


INPUTS = _inputs(N)

def _scales(small, full):
    """``small``: the same checks on a small input, no clock (every PR); ``full`` (heavy): the input at the size that is measured."""
    return [pytest.param(small, id="small"), pytest.param(full, id="full", marks=pytest.mark.heavy)]

LIST = ('<!--qs:list {"collection":"c/a","filters":[],"sort":null,"size":1,"paged":false}-->'
        "<!--qs:each-->{{v|%s}}<!--/qs:each--><!--/qs:list-->")


@pytest.mark.parametrize("mod", ["md", "text"])
@pytest.mark.parametrize("name", list(INPUTS))
@pytest.mark.parametrize("n", _scales(1_000, N))
def test_linear_time(name, mod, n):
    # The engine's budget is 200/600 ms; the port gets a safety factor (CPython is slower than V8).
    cols = {"c/a": {"fields": ["v"], "rows": [{"v": _inputs(n)[name]}]}}
    started = time.perf_counter()
    out = fill_template(LIST % mod, {"collections": cols})
    if n == N:
        assert time.perf_counter() - started < 1.5
    assert isinstance(out, str)


@pytest.mark.parametrize("n", _scales(1_000, 1_000_000))
def test_markdown_lite_alone_is_linear(n):
    started = time.perf_counter()
    render_markdown_lite("[a](" * n)
    if n == 1_000_000:
        assert time.perf_counter() - started < 4.0
