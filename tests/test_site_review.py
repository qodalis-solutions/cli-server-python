"""The review of the Python site plugin: linear build checks, 413 on too many form fields, locks that do not pile up, the visitor's
address behind several proxy hops, the host behind a proxy, URL verdicts equal to Node's, and real engine output through the
build checks."""

import json
import os
import time

import pytest

from qodalis_server.services.qd_shell_session_manager import QdShellOptions
from qodalis_server_site.inputs import is_absolute_http_url, page_params
from qodalis_server_site.model import SiteError
from qodalis_server_site.service_publish import expected_content_type, unsafe_html
from tests.site_helpers import Api, PUBLIC, start_site

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "site")


def fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return json.load(f)


# ------------------------------------------------------------------ build checks


def _scales(small, full):
    """``small``: the same checks on a small input, no clock (every PR); ``full`` (heavy): the input at the size that is measured."""
    return [pytest.param(small, id="small"), pytest.param(full, id="full", marks=pytest.mark.heavy)]


@pytest.mark.parametrize("unit", ["a-", "<meta ", "<iframe ", "javascript: ", "a=javascript:x", "<", "= ", "<script", "<base", "src="])
@pytest.mark.parametrize("size", _scales(20_000, 2_000_000))
def test_the_html_checks_take_linear_time(unit, size):
    page = unit * (size // len(unit))
    started = time.monotonic()
    unsafe_html(page)
    if size > 100_000:
        assert time.monotonic() - started < 1.5
    started = time.monotonic()
    unsafe_html(page + " ")
    if size > 100_000:
        assert time.monotonic() - started < 1.5


def test_the_html_checks_give_the_verdicts_of_node():
    """700 pages of fragments (tags, attributes, unicode look-alikes) with the verdict of Node's ``unsafeHtml``."""
    for html, verdict in fixture("unsafe_html.json"):
        assert (html, unsafe_html(html)) == (html, verdict)


def test_real_engine_output_passes_the_build_checks(started_memory):
    """The files the real site engine built from a bundle (committed in ``engine_build.json``) are not refused: a change of a check
    that refuses engine output fails here."""
    data = fixture("engine_build.json")
    files = data["files"]
    assert len(files) > 30
    for f in files:
        assert expected_content_type(f["path"]) == f["contentType"].split(";")[0], f["path"]
        if f["contentType"] == "text/html":
            assert unsafe_html(f["content"]) is None, f["path"]
    started_memory.plugin.service._check_build(files, data["routes"], data["bundle"])


@pytest.fixture
def started_memory():
    h = start_site("memory")
    try:
        yield h
    finally:
        h.dispose()


# ------------------------------------------------------------------ URLs


def test_url_verdicts_are_the_ones_of_the_node_url_parser():
    cases = fixture("urls.json")
    assert len(cases) > 4000
    wrong = [(url, expected) for url, expected in cases if is_absolute_http_url(url) != expected]
    assert wrong == []


@pytest.mark.parametrize("url,expected", [
    ("http://exa mple.com/", False), ("http://a<b>.com/", False), ("https://exa%20mple.com", False), ("http://example.com:99999/", False),
    ("http:evil.com", True), ("http:\\\\evil.com", True), ("http://[::1]/", True), ("https://例え.jp/", True), ("http://", False),
])
def test_url_verdicts_listed_by_the_review(url, expected):
    assert is_absolute_http_url(url) is expected


def test_a_repeated_page_or_size_is_refused():
    from starlette.datastructures import QueryParams

    with pytest.raises(SiteError):
        page_params(QueryParams("page=1&page=2"))
    with pytest.raises(SiteError):
        page_params(QueryParams("size=5&size=6"))
    assert page_params(QueryParams("page=2&size=5"))["skip"] == 5


# ------------------------------------------------------------------ forms


def _form(a, site_id):
    return a.post(f"/sites/{site_id}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()


def test_a_form_post_with_too_many_fields_is_413_not_a_crash(started_memory):
    h = started_memory
    a = Api(h)
    site = a.site()
    form = _form(a, site["id"])
    for count, status in [(200, 201), (201, 413), (250, 413), (5000, 413)]:
        body = "&".join(f"f{i}=x" for i in range(count))
        res = h.client.post(f"{PUBLIC}/forms/{form['id']}", content=body, headers={"content-type": "application/x-www-form-urlencoded", "accept": "application/json"})
        assert (count, res.status_code) == (count, status)
    assert res.json()["code"] == "too_large"


def test_the_locks_of_form_posts_do_not_pile_up(started_memory):
    h = started_memory
    a = Api(h)
    site = a.site()
    form = _form(a, site["id"])
    service = h.plugin.service

    async def run():
        for i in range(500):
            try:
                await service.submit_form(form["id"], {"a": "x"}, f"10.1.{i // 250}.{i % 250}")
            except SiteError:
                pass

    h.client.portal.call(run)
    assert service._locks == {}


def test_the_lock_of_a_key_is_one_at_a_time_and_is_removed_after_the_last_holder(started_memory):
    import asyncio

    service = started_memory.plugin.service
    order = []

    async def worker(n):
        async with service.locked("k"):
            order.append(("in", n))
            await asyncio.sleep(0.01)
            order.append(("out", n))

    async def run():
        await asyncio.gather(*(worker(n) for n in range(5)))
        return dict(service._locks)

    left = started_memory.client.portal.call(run)
    assert left == {}
    assert [e[0] for e in order] == ["in", "out"] * 5


def _rate_limited(server, forwarded):
    h = start_site("memory", server=server)
    try:
        a = Api(h)
        form = _form(a, a.site()["id"])
        return [h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x"},
                              headers={"accept": "application/json", "x-forwarded-for": forwarded(i)}).status_code for i in range(12)]
    finally:
        h.dispose()


def test_the_visitor_is_the_address_before_the_configured_number_of_proxy_hops():
    # CDN -> nginx -> app: the app sees "<visitor>, <cdn>" appended with the address nginx saw
    two = _rate_limited({"shell": QdShellOptions(trust_proxy=2)}, lambda i: f"203.0.113.{i}, 198.51.100.9")
    assert two == [201] * 12  # twelve visitors
    one = _rate_limited({"shell": QdShellOptions(trust_proxy=1)}, lambda i: f"203.0.113.{i}, 198.51.100.9")
    assert one.count(429) == 2  # with one hop the address is the CDN's: one visitor
    two_hops_same = _rate_limited({"shell": QdShellOptions(trust_proxy=2)}, lambda i: "203.0.113.1, 198.51.100.9")
    assert two_hops_same.count(429) == 2


# ------------------------------------------------------------------ host behind a proxy


def test_a_site_is_chosen_by_the_forwarded_host_behind_a_trusted_proxy_and_by_host_otherwise():
    for trust, expected in [(True, 200), (False, 404)]:
        h = start_site("memory", server={"shell": QdShellOptions(trust_proxy=trust), "allowed_hosts": ["internal.local", "blog.example.com"]})
        try:
            a = Api(h)
            site = a.site(name="Hosted", pathPrefix="/h", hosts=["blog.example.com"])
            from tests.site_helpers import publish

            publish(a, site["id"], [site["homePageId"]])
            res = h.client.get("/h", headers={"host": "internal.local", "x-forwarded-host": "blog.example.com, proxy.local"})
            assert (trust, res.status_code) == (trust, expected)
            own = h.client.get("/h", headers={"host": "blog.example.com"})
            assert own.status_code == 200
        finally:
            h.dispose()


# ------------------------------------------------------------------ contract 11a


def _reference_unsafe_html(html):
    """The first implementation (regular expressions, ASCII classes): the reference of the verdicts."""
    import re

    wsc = r" \t\n\r\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"  # the scanner's _WS (service_publish.py): the JS whitespace set
    ws = f"[{wsc}]"
    flags = re.I | re.A
    hosts = ("https://www.youtube-nocookie.com/", "https://player.vimeo.com/")
    if re.search(rf"<script(?:{ws}|[>/]|$)", html, flags):
        return "<script>"
    if re.search(r"<meta\b[^>]*\bhttp-equiv", html, flags):
        return "http-equiv"
    if re.search(rf"<base(?:{ws}|[>/])", html, flags):
        return "<base>"
    if re.search(rf"\b[\w:-]+{ws}*={ws}*[\"']?{ws}*javascript:", html, flags):
        return "a javascript: address"
    # the tag's attributes (14d): whole names (to whitespace, "=", "/" or ">"), values "..." / '...' / a run without whitespace; the first
    # attribute named src counts
    attribute = re.compile(rf"(?:{ws}|/)*([^{wsc}=/>]*){ws}*(?:=({ws}*)(?:\"([^\"]*)\"?|'([^']*)'?|([^{wsc}]*)))?", flags)
    for m in re.finditer(r"<iframe\b[^>]*>", html, flags):
        tag = m.group(0)[len("<iframe"):-1]
        value, pos = "", 0
        while pos < len(tag):
            found = attribute.match(tag, pos)
            if found is None or found.end() == pos:
                pos += 1
                continue
            if found.group(1).lower() == "src":
                value = next((g for g in found.groups()[2:] if g is not None), "")
                break
            pos = found.end()
        if not value.strip().lower().startswith(hosts):
            return "an <iframe> outside the video hosts"
    return None


@pytest.mark.parametrize("big", _scales(20 * 1024, 2 * 1024 * 1024))
def test_11a_a_2_mb_adversarial_page_is_judged_quickly_and_the_verdicts_are_the_first_implementations(big):
    pages = {
        "a-a-a-": "a-" * (big // 2), "a:a:a: =": "a:" * (big // 2) + " =", "words and spaces then =": "a " * (big // 2) + "=",
        "<meta without >": "<meta " * (big // 6), "<meta http-equiv without >": "<meta http-equiv" * (big // 16),
        "<iframe without >": "<iframe " * (big // 8), "<iframe src= many": "<iframe src=" * (big // 12) + ">",
        "javascript: many": "javascript:" * (big // 11), "javascript: after spaces": ("x=" + " " * (big // 2) + "javascript:") * 2,
        "= and quotes": "=\"' " * (big // 4) + "javascript:", "<scrip<scrip": "<scrip" * (big // 6),
    }
    for label, html in pages.items():
        started = time.monotonic()
        unsafe_html(html)
        assert (label, big < 100_000 or time.monotonic() - started < 1.5) == (label, True)
    import random

    pieces = ["<meta ", "http-equiv", "=", "\"", "'", " ", ">", "<base", "<base ", "<script", "<iframe ", "src=", "https://player.vimeo.com/v",
              "https://evil.example/", "javascript:", "JavaScript:", "a", "x-y", ":", "-", "\n", "<", "href", "onclick", "\u00a0", "\ufeff", "\u2028", "\u3000", "\x0b"]
    rng = random.Random(12345)
    unsafe = 0
    for _ in range(1000):
        html = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 14)))
        expected = _reference_unsafe_html(html)
        unsafe += expected is not None
        assert (html, unsafe_html(html)) == (html, expected)
    assert unsafe > 100
