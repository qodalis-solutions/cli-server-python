"""THE CONTRACT, part 16 (Node: site-contract-16.test.ts and the 16e test of site-permissions.test.ts; rules 16a, 16e, 16f and 16g of CHOICES.md):
regions are scanned in linear time and a malformed marker is refused, page writes are serialised per site with the permission checked first, an
external redirect target is http(s) as written, and its Location is the WHATWG serialisation.  Both stores."""

from __future__ import annotations

import asyncio
import re
import time

import pytest

from qodalis_server_site.inputs import whatwg_href
from qodalis_server_site.model import SiteError
from qodalis_server_site.regions import scan_regions
from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_helpers import STORES, Api, fake_build_site, publish, start_site
from .site_helpers_auth import seed, start_protected


@pytest.fixture(params=STORES)
def started(request):
    h = start_site(request.param)
    try:
        yield Api(h), h
    finally:
        h.dispose()


def _scan_adversarial_pages(size: int, *, timed: bool) -> None:
    """Pages of *size* characters of unclosed or repeated markers are scanned (at most 1.5 s when *timed*), well-formed regions are found
    and every malformed marker has an error."""
    started_at = time.time()
    for page in ["<!--qs:list {" * (size // 13), "<!--qs:" * (size // 7), '<!--qs:list {"a":1}-->' * (size // 22), "x<!--qs:item {" * (size // 14)]:
        scan_regions(page)
    if timed:
        assert time.time() - started_at < 1.5
    ok = scan_regions('a<!--qs:list {"collection":"c/d"}-->b<!--qs:item {"collection":"e/f"}-->')
    assert ok.error is None
    assert [[r.kind, r.json] for r in ok.regions] == [["list", '{"collection":"c/d"}'], ["item", '{"collection":"e/f"}']]
    for bad in ["<!--qs:list {", '<!--qs:list {"a":1}', "<!--qs:list []-->", "<!--qs:list {not json}-->", "<!--qs:list{}-->", "<!--qs:list {NaN}-->", '<!--qs:list {"a":NaN}-->']:
        assert [bad, bool(scan_regions(bad).error)] == [bad, True]
    assert scan_regions("<!-- a comment --> <!--qs ... --><!--qs:each--><!--/qs:each--><!--qs:if x--><!--qs:pager--><!--qs:empty-->").regions == []
    assert scan_regions("<!--qs:each--><!--qs:grid {}-->").error is None


def test_16a_a_page_of_unclosed_or_repeated_markers_is_scanned_well_formed_regions_are_found_and_every_malformed_marker_has_an_error():
    _scan_adversarial_pages(64 * 1024, timed=False)


@pytest.mark.heavy
def test_16a_a_2_mb_page_of_unclosed_or_repeated_markers_is_judged_in_well_under_a_second_well_formed_regions_are_found_and_every_malformed_marker_has_an_error():
    _scan_adversarial_pages(2 * 1024 * 1024, timed=True)


def test_16a_an_uploaded_build_whose_page_has_an_unclosed_or_malformed_region_marker_is_400_invalid_build(started):
    a, _ = started
    site = a.site()
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
    built = fake_build_site(res["bundle"])

    def send(suffix: str):
        files = [{**f, "content": f["content"].replace("</body>", f"{suffix}</body>")} if f["path"] == "/" else f for f in built["files"]]
        return a.post(f"/sites/{site['id']}/versions", {"stamp": res["stamp"], "publish": [site["homePageId"]], "unpublish": [], "routes": built["routes"], "files": files})

    for bad in ["<!--qs:list {", '<!--qs:list {"collection":"a/b"}', "<!--qs:item []-->", "<!--qs:list{}-->"]:
        r = send(bad)
        assert [bad, r.status_code, r.json()["code"]] == [bad, 400, "invalid_build"]
        assert re.match(r"the page /: ", r.json()["error"])
    assert send('<!--qs:list {"collection":"a/b"}-->').status_code == 201


def test_16a_the_collections_of_a_file_are_parsed_once_for_requests_that_arrive_together():
    import asyncio as aio
    from qodalis_server_site import serve

    calls: list[str] = []
    original = serve._collections_of

    def counting(text: str):
        calls.append(text)
        return original(text)

    serve._collections_of = counting
    try:
        file = {"etag": "W/16a-shared", "content": '<!--qs:list {"collection":"a/b"}-->x<!--/qs:list-->'}

        async def together():
            return await aio.gather(*(serve.region_collections(file) for _ in range(5)))

        results = aio.run(together())
        assert results == [["a/b"]] * 5 and len(calls) == 1
        assert aio.run(serve.region_collections(file)) == ["a/b"] and len(calls) == 1
    finally:
        serve._collections_of = original
        serve._REGION_CACHE.pop("W/16a-shared", None)


def test_16e_two_creates_of_an_item_page_under_one_parent_at_the_same_moment_give_one_201_and_the_rest_409_item_page_exists(started):
    a, h = started
    site = a.site()
    parent = a.page(site["id"], title="P", slug="p")
    form = a.post(f"/sites/{site['id']}/forms", {"name": "G", "fields": [{"name": "who", "label": "Who", "type": "text"}], "publicFields": ["who"]}).json()
    collection = f"forms/{form['id'].lower()}"
    service = h.plugin.service
    # a store that yields between the check and the write, so that the race is real on every store
    original_save = service.store.save_page

    async def slow_save(*args, **kwargs):
        await asyncio.sleep(0.02)
        return await original_save(*args, **kwargs)

    service.store.save_page = slow_save

    async def make(slug: str):
        try:
            await service.create_page(site["id"], {"title": slug, "slug": slug, "parentId": parent["id"], "kind": "item", "itemCollection": collection}, SYSTEM_CALLER)
            return 201
        except SiteError as err:
            return [err.status, err.code]

    async def three():
        return await asyncio.gather(make("one"), make("two"), make("three"))

    results = h.client.portal.call(three)
    assert sorted(results, key=str) == sorted([201, [409, "item_page_exists"], [409, "item_page_exists"]], key=str)
    pages = h.client.portal.call(lambda: service.store.list_pages(site["id"]))
    assert len([p for p in pages if p["kind"] == "item" and p["parentId"] == parent["id"]]) == 1


def test_16e_the_permission_is_checked_before_anything_about_a_page_is_looked_up_a_reader_gets_403_for_an_existing_and_a_missing_id_alike():
    p = start_protected()
    try:
        data = seed(p)
        site, page, tokens = data["site"], data["page"], p.tokens
        missing = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
        for page_id in (page["id"], missing):
            for method, path, body in (("put", f"/pages/{page_id}", {"revision": 1, "title": "x"}), ("post", f"/pages/{page_id}/move", {"parentId": None}),
                                       ("post", f"/pages/{page_id}/duplicate", None)):
                for role in ("reader", "publisher"):
                    res = p.call(method, path, tokens[role], body)
                    assert [method, path, res.status_code, res.json()["code"]] == [method, path, 403, "forbidden"]
        assert p.call("post", f"/sites/{site['id']}/pages", tokens["reader"], {"title": "x"}).status_code == 403
        # the editor sees the difference only after the permission passed
        assert p.call("put", f"/pages/{missing}", tokens["editor"], {"revision": 1, "title": "x"}).status_code == 404
    finally:
        p.dispose()


def test_16f_an_external_redirect_target_must_start_with_http_or_https_as_written_a_path_or_an_absolute_url_is_fine(started):
    a, _ = started
    site = a.site()
    for to_path in ["http:evil.com", "https:/evil.com", "HTTP:evil.com", "ftp://x.example/", "javascript:alert(1)", "//evil.com", "evil.com"]:
        res = a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": to_path})
        assert [to_path, res.status_code, res.json().get("field")] == [to_path, 400, "toPath"]
    for from_path, to_path in [("/a", "/b"), ("/c", "https://ok.example/x"), ("/d", "HTTP://ok.example/y")]:
        assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": from_path, "toPath": to_path}).status_code == 201


def test_16g_the_location_of_an_external_redirect_is_the_whatwg_serialisation_punycode_host_percent_encoded_path(started):
    a, h = started
    site = a.site()
    publish(a, site["id"], [site["homePageId"]])
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/books", "toPath": "https://bücher.example/päth?q=ä"}).status_code == 201
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/in", "toPath": "/about"}).status_code == 201
    res = h.client.get("/demo/books", follow_redirects=False)
    assert [res.status_code, res.headers["location"]] == [301, "https://xn--bcher-kva.example/p%C3%A4th?q=%C3%A4"]
    inner = h.client.get("/demo/in", follow_redirects=False)
    assert [inner.status_code, inner.headers["location"]] == [301, "/demo/about"]


# Derived by running ``new URL(x).href`` in Node 
WHATWG_TABLE = [
    ("https://bücher.example/päth?q=ä", "https://xn--bcher-kva.example/p%C3%A4th?q=%C3%A4"),
    ("HTTP://Ex.COM:80/a/./b/../c", "http://ex.com/a/c"),
    ("https://ex.com:443", "https://ex.com/"),
    ("https://u:p@ex.com/x y?a b#f g", "https://u:p@ex.com/x%20y?a%20b#f%20g"),
    ("http://ex.com\\a\\b", "http://ex.com/a/b"),
    ("https://faß.de/", "https://xn--fa-hia.de/"),
    ("http://0x7f.1/", "http://127.0.0.1/"),
    ("http://[::1]:8080/x", "http://[::1]:8080/x"),
    ("https://ex.com/a%2e/b/%2E%2e/c", "https://ex.com/a%2e/c"),
    ("https://ex.com/?q='x\"<>", "https://ex.com/?q=%27x%22%3C%3E"),
    ("https://ex.com/a{b}`c|d", "https://ex.com/a%7Bb%7D%60c|d"),
    ("http://ex.com:0080/", "http://ex.com/"),
    ("https://ex.com?x", "https://ex.com/?x"),
    ("https://ex.com#h", "https://ex.com/#h"),
    ("  https://ex.com/a\tb  ", "https://ex.com/ab"),
    ("https://EX.com./x", "https://ex.com./x"),
    ("https://日本語.jp/パス", "https://xn--wgv71a119e.jp/%E3%83%91%E3%82%B9"),
    ("https://ex.com/a/..", "https://ex.com/"),
    ("https://ex.com/a/.", "https://ex.com/a/"),
    ("http://192.168.0.1.:81/", "http://192.168.0.1:81/"),
    ("https://ex.com//x//y", "https://ex.com//x//y"),
    ("https:///ex.com/z", "https://ex.com/z"),
    ("https:ex.com/z", "https://ex.com/z"),
    ("https://ex.com/%zz/a%41", "https://ex.com/%zz/a%41"),
    ("https://[2001:DB8:0:0::1]/", "https://[2001:db8::1]/"),
]


@pytest.mark.parametrize("value,expected", WHATWG_TABLE)
def test_16g_whatwg_href_matches_new_url_href_in_node(value, expected):
    assert whatwg_href(value) == expected


def test_16g_whatwg_href_is_none_for_what_the_url_parser_rejects():
    for value in ["ftp://x.example/", "http://", "http://exa mple.com/", "javascript:alert(1)", "http://ex.com:99999/", "evil.com"]:
        assert whatwg_href(value) is None
