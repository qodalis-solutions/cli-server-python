"""The contract, part 9 (dynamic data, the first half): collections, the rows preview, list regions filled on every request, sources that are down, uploaded
builds with regions, and the coercion of values.  Ported from the Node tests 9.1 to 9.5 and 9.11 (``site-dynamic.test.ts``); the list regions the real engine writes
are put into the files by hand (this server does not render)."""

from __future__ import annotations

import asyncio
import json
import re

import pytest

from qodalis_server_site.data import coerce_row
from tests.site_helpers import Api, STORES, fake_build_site, publish_on_client, start_site

ROWS = [
    {"title": "Alpha", "slug": "alpha", "n": 5, "publishedAt": "2026-01-05", "tags": ["a", "x"], "body": "Body **of** alpha", "secret": "hide-1"},
    {"title": "Bravo", "slug": "bravo", "n": 4, "publishedAt": "2026-01-04", "tags": ["b"], "secret": "hide-2"},
    {"title": "Charlie", "slug": "charlie", "n": 3, "publishedAt": "2026-01-03", "tags": ["a"], "secret": "hide-3"},
    {"title": "Delta", "slug": "delta", "n": 2, "publishedAt": "2026-01-02", "tags": [], "secret": "hide-4"},
    {"title": "Echo <b>", "slug": "echo", "n": "not a number", "publishedAt": "2026-01-01", "tags": ["a"], "secret": "hide-5"},
]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class State:
    def __init__(self) -> None:
        self.down = False
        self.row_calls = 0
        self.get_calls = 0
        self.rows = [dict(r) for r in ROWS]


class Source:
    id = "fake"
    label = "Fake"

    def __init__(self, state: State) -> None:
        self.state = state

    async def collections(self):
        return [
            {"id": "posts", "label": "Posts", "keyField": "slug",
             "fields": [{"name": "title", "label": "Title", "type": "text"}, {"name": "slug", "label": "Slug", "type": "text"}, {"name": "n", "label": "N", "type": "number"},
                        {"name": "publishedAt", "label": "Date", "type": "date"}, {"name": "tags", "label": "Tags", "type": "list"}, {"name": "body", "label": "Body", "type": "markdown"}]},
            {"id": "plain", "label": "Plain", "fields": [{"name": "name", "label": "Name", "type": "text"}]},
        ]

    async def rows(self, collection, limit):
        self.state.row_calls += 1
        if self.state.down:
            raise RuntimeError("boom")
        return list(self.state.rows[:limit]) if collection == "posts" else [{"name": "one"}]

    async def get(self, collection, key):
        self.state.get_calls += 1
        if self.state.down:
            raise RuntimeError("boom")
        return next((r for r in self.state.rows if r["slug"] == key), None) if collection == "posts" else None


class Services:
    def __init__(self, source: Source) -> None:
        self.items = {"site.sources:fake": source}

    def get(self, name):
        return self.items.get(name)

    def has(self, name):
        return name in self.items

    def set(self, name, value):
        self.items[name] = value

    def names(self, prefix=""):
        return [n for n in self.items if n.startswith(prefix)]


def list_block(**settings) -> dict:
    return {"id": "l1", "type": "data-list", "settings": {"collection": "fake/posts", "titleField": "title", "layout": "list", **settings}}


def doc_of(*blocks) -> dict:
    return {"version": 1, "blocks": list(blocks)}


def region(spec: dict, inner: str = "<!--qs:each--><li>{{title}}</li><!--/qs:each-->") -> str:
    """A list region as the engine writes it (in JSON `-`, `<` and `>` are \\u-escaped)."""
    body = json.dumps(spec, separators=(",", ":")).replace("-", "\\u002d").replace(">", "\\u003e").replace("<", "\\u003c")
    return f"<!--qs:list {body}-->{inner}<!--/qs:list-->"


def spec(**kw) -> dict:
    return {"collection": "fake/posts", "filters": [], "sort": None, "size": 5, "paged": False, "months": MONTHS, "unavailable": "Not available", **kw}


def publish_with(a: Api, site_id: str, ids: list, contents: dict) -> None:
    """The client path of publishing, with the content of some files replaced by what the real engine would write for the regions."""
    res = a.post(f"/sites/{site_id}/bundle", {"publish": ids})
    assert res.status_code == 200, res.text
    made = res.json()
    built = fake_build_site(made["bundle"])
    files = [{**f, "content": contents[f["path"]]} if f["path"] in contents else f for f in built["files"]]
    res = a.post(f"/sites/{site_id}/versions", {"stamp": made["stamp"], "publish": ids, "files": files, "routes": built["routes"]})
    assert res.status_code == 201, res.text


@pytest.fixture(params=STORES)
def env(request):
    holder: dict = {}

    def start(cache: float = 0):
        state = State()
        source = Source(state)
        h = start_site(request.param, configure=lambda b: b.use_services(Services(source)).data_cache_seconds(cache))
        holder["h"] = h
        return h, Api(h), state

    yield start
    if "h" in holder:
        holder["h"].dispose()


def allow(a: Api, site_id: str, collections=("fake/posts",)) -> dict:
    res = a.put(f"/sites/{site_id}", {"dataCollections": list(collections)})
    assert res.status_code == 200, res.text
    return res.json()


def test_9_1_collections_with_fields_and_allowed_and_the_allowed_list(env):
    h, a, _ = env()
    site = a.site()
    assert site["dataCollections"] == []
    before = a.get(f"/sites/{site['id']}/data/collections")
    assert before.status_code == 200
    body = before.json()
    assert body["total"] == 2
    assert [[c["id"], c["source"], c["collection"], c["label"], c["keyField"], c["allowed"]] for c in body["items"]] == [
        ["fake/plain", "fake", "plain", "Plain", None, False],
        ["fake/posts", "fake", "posts", "Posts", "slug", False],
    ]
    assert body["items"][1]["fields"][2] == {"name": "n", "label": "N", "type": "number"}
    assert sorted(body["items"][1]) == ["allowed", "collection", "fields", "id", "keyField", "label", "source"]
    updated = allow(a, site["id"], ["fake/posts", "fake/posts"])
    assert updated["dataCollections"] == ["fake/posts"]
    assert [c["allowed"] for c in a.get(f"/sites/{site['id']}/data/collections").json()["items"]] == [False, True]
    paged = a.get(f"/sites/{site['id']}/data/collections?size=1&page=2").json()
    assert paged["total"] == 2 and [c["id"] for c in paged["items"]] == ["fake/posts"]
    for bad in (["posts"], ["Fake/posts"], "fake/posts", [1], [f"fake/c{i}" for i in range(101)]):
        res = a.put(f"/sites/{site['id']}", {"dataCollections": bad})
        assert (res.status_code, res.json()["field"]) == (400, "dataCollections")
    # an unknown source or collection may be listed: a source can load later
    assert a.put(f"/sites/{site['id']}", {"dataCollections": ["fake/posts", "later/things"]}).status_code == 200
    assert a.get("/sites/01ARZ3NDEKTSV4RRFFQ69G5FAV/data/collections").status_code == 404


def test_9_2_rows_preview(env):
    h, a, state = env()
    site = a.site()
    rows_url = f"/sites/{site['id']}/data/rows"
    denied = a.post(rows_url, {"collection": "fake/posts"})
    assert (denied.status_code, denied.json()["code"], denied.json()["field"]) == (400, "collection_not_allowed", "collection")
    allow(a, site["id"])
    res = a.post(rows_url, {"collection": "fake/posts", "limit": 3})
    assert res.status_code == 200
    assert sorted(res.json()) == ["collection", "fields", "keyField", "rows"]
    assert res.json()["rows"] == [{"body": None, **{k: v for k, v in r.items() if k != "secret"}} for r in ROWS[:3]]
    assert len(a.post(rows_url, {"collection": "fake/posts"}).json()["rows"]) == 5
    assert a.post(rows_url, {"collection": "fake/posts", "limit": 4}).json()["rows"][3]["title"] == "Delta"
    assert a.post(rows_url, {"collection": "fake/posts", "limit": 51}).status_code == 400
    assert a.post(rows_url, {"collection": "fake/posts", "limit": 0}).status_code == 400
    assert a.post(rows_url, {}).json()["field"] == "collection"
    # 'not a number' in a number field is null
    assert a.post(rows_url, {"collection": "fake/posts", "limit": 50}).json()["rows"][4]["n"] is None
    state.down = True
    down = a.post(rows_url, {"collection": "fake/posts"})
    assert (down.status_code, down.json()["code"]) == (503, "source_unavailable")


def test_9_3_a_list_region_is_filled_on_every_request(env):
    h, a, state = env(cache=30)
    site = a.site()
    allow(a, site["id"])
    page = a.page(site["id"], title="News", slug="news", document=doc_of(list_block(sortField="n", sortDir="desc", size=2, paged=True, filters=[{"field": "tags", "op": "contains", "value": "a"}])))
    pager = "<!--qs:pager--><nav>[{{page}}/{{pages}}]<!--qs:if nextUrl--><a href=\"{{nextUrl}}\">next</a><!--/qs:if--></nav><!--/qs:pager-->"
    news = region(spec(filters=[{"field": "tags", "op": "contains", "value": "a"}], sort={"field": "n", "dir": "desc"}, size=2, paged=True),
                  "<!--qs:each--><li>{{title}}</li><!--/qs:each-->" + pager)
    publish_with(a, site["id"], [site["homePageId"], page["id"]], {"/news": f"<!doctype html><html><head><title>News</title></head><body>{news}</body></html>"})
    one = h.client.get("/demo/news")
    assert one.status_code == 200
    assert "Alpha" in one.text and "Charlie" in one.text
    assert "Bravo" not in one.text
    assert "hide-" not in one.text
    assert one.headers["cache-control"] == "public, max-age=30"
    assert re.match(r"text/html", one.headers["content-type"])
    assert "default-src 'none'" in one.headers["content-security-policy"]
    etag = one.headers["etag"]
    assert re.fullmatch(r'"[0-9a-f]{32}"', etag)
    assert h.client.get("/demo/news", headers={"If-None-Match": etag}).status_code == 304
    two = h.client.get("/demo/news?p=2")
    assert "Echo &lt;b&gt;" in two.text
    assert "Alpha" not in two.text
    assert two.headers["etag"] != etag
    assert "Echo &lt;b&gt;" in h.client.get("/demo/news?p=99").text
    assert "Alpha" in h.client.get("/demo/news?p=abc").text
    head = h.client.head("/demo/news")
    assert (head.status_code, head.headers["etag"], head.content) == (200, etag, b"")
    # the rows are cached for dataCacheSeconds: no second fetch
    calls = state.row_calls
    h.client.get("/demo/news")
    assert state.row_calls == calls
    # site:data-changed drops them
    asyncio.run(h.cli.event_bus.publish("site:data-changed", {"source": "fake", "collection": "posts"}))
    state.rows = [{"title": "Zulu", "slug": "zulu", "n": 9, "publishedAt": "2026-02-01", "tags": ["a"]}]
    fresh = h.client.get("/demo/news")
    assert "Zulu" in fresh.text
    assert "Alpha" not in fresh.text
    # a page without regions keeps its plain headers
    assert h.client.get("/demo/").headers["cache-control"] == "public, max-age=60"


def test_9_4_a_source_that_is_down_is_unavailable_in_a_list_region(env):
    h, a, state = env()
    site = a.site()
    allow(a, site["id"])
    page = a.page(site["id"], title="News", slug="news", document=doc_of(list_block(unavailableText="Back soon")))
    news = region(spec(unavailable="Back soon"))
    publish_with(a, site["id"], [site["homePageId"], page["id"]], {"/news": f"<!doctype html><html><body>{news}</body></html>"})
    state.down = True
    down = h.client.get("/demo/news")
    assert down.status_code == 200
    assert "qs-data-unavailable" in down.text
    assert "Back soon" in down.text
    state.down = False
    assert "Alpha" in h.client.get("/demo/news").text
    # allowed no more: the published file still names it, the server does not give rows
    allow(a, site["id"], [])
    denied = h.client.get("/demo/news")
    assert denied.status_code == 200
    assert "qs-data-unavailable" in denied.text
    assert "Alpha" not in denied.text
    # and a new publish is refused: the document names a collection the site may not use
    again = a.post(f"/sites/{site['id']}/bundle", {"publish": [page["id"]]})
    assert (again.status_code, again.json()["code"]) == (400, "invalid_document")
    assert "unknown_collection" in [e["code"] for e in again.json()["errors"]]


def test_9_5_an_uploaded_build_with_a_region_for_a_collection_the_site_may_not_use_is_accepted(env):
    h, a, _ = env()
    site = a.site()
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()
    built = fake_build_site(made["bundle"])
    extra = region(spec(unavailable="nope"), "<!--qs:each--><li>{{title}}</li><!--/qs:each-->")
    files = [{**f, "content": f["content"].replace("</body>", f"{extra}</body>")} if f["path"] == "/" else f for f in built["files"]]
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": [site["homePageId"]], "files": files, "routes": built["routes"]})
    assert res.status_code == 201, res.text
    home = h.client.get("/demo")
    assert "qs-data-unavailable" in home.text
    assert "Alpha" not in home.text
    allow(a, site["id"])
    assert "<li>Alpha</li>" in h.client.get("/demo").text


FIELDS = [{"name": "t", "label": "t", "type": "text"}, {"name": "n", "label": "n", "type": "number"}, {"name": "b", "label": "b", "type": "boolean"}, {"name": "l", "label": "l", "type": "list"}]


def test_9_11_values_are_coerced_to_the_declared_type():
    nulls = {"t": None, "n": None, "b": None, "l": None}
    assert coerce_row({"t": 5, "n": "5", "b": "true", "l": ["a", 1], "extra": 1}, FIELDS) == nulls
    assert coerce_row({"t": "x", "n": 1.5, "b": False, "l": ["a", "b"]}, FIELDS) == {"t": "x", "n": 1.5, "b": False, "l": ["a", "b"]}
    assert coerce_row(None, FIELDS) == nulls
    assert coerce_row({"n": float("inf")}, FIELDS)["n"] is None
