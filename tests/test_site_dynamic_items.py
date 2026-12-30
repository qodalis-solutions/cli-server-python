"""Contract part 9 (dynamic data), item pages, bundle, data sets and form collections: port of the Node ``site-dynamic.test.ts`` tests
9.6 to 9.10 on both stores.

This server does not render: the client builds with the engine.  Where Node renders (``publish`` / ``engine.buildSite``) these tests build
with ``fake_build_site`` and put the text the engine would write (``<!--qs:item ...-->`` / ``<!--qs:list ...-->``) into the files of the
item and list pages by hand, which is what the serve step then fills.  Not ported: the "both publish paths give the same files" part of
9.8 (there is only the client path here)."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from tests.site_helpers import PUBLIC, STORES, Api, fake_build_site, start_site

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
        self.rows = list(ROWS)
        self.query_fails = False
        self.last_request: Any = None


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
        return list(self.state.rows)[:limit] if collection == "posts" else [{"name": "one"}]

    async def get(self, collection, key):
        self.state.get_calls += 1
        if self.state.down:
            raise RuntimeError("boom")
        return next((r for r in self.state.rows if r["slug"] == key), None) if collection == "posts" else None


class Explorer:
    def __init__(self, state: State) -> None:
        self.state = state

    def sources(self):
        return [SimpleNamespace(name="db", kind="sql", read_only=True, description="")]

    async def schema(self, *a, **k):
        return {}

    def can_query(self, *a, **k):
        return True

    async def execute(self, request):
        self.state.last_request = request
        if self.state.query_fails:
            return SimpleNamespace(success=False, error="no such table", error_code="query", columns=None, rows=[])
        return SimpleNamespace(success=True, error=None, columns=["name", "age", "id"], rows=[["Ann", 31, 1], ["Bob", "40", 2], ["Cy", "x", 3]])


class Services:
    def __init__(self) -> None:
        self.items: dict[str, Any] = {}

    def get(self, name):
        return self.items.get(name)

    def has(self, name):
        return name in self.items

    def set(self, name, value):
        self.items[name] = value

    def names(self, prefix=""):
        return [n for n in self.items if n.startswith(prefix)]


def doc_of(*blocks):
    return {"version": 1, "blocks": list(blocks)}


def item_file(collection: str, body: str) -> str:
    return f'<!--qs:item {json.dumps({"collection": collection, "months": MONTHS}, separators=(",", ":"))}-->{body}'


def list_file(collection: str, title_field: str) -> str:
    spec = {"collection": collection, "filters": [], "sort": None, "size": 20, "paged": False, "months": MONTHS, "unavailable": "Not available"}
    return (f'<!--qs:list {json.dumps(spec, separators=(",", ":"))}--><!--qs:each--><li>{{{{{title_field}}}}}</li><!--/qs:each--><!--qs:empty-->none<!--/qs:empty--><!--/qs:list-->')


def item_path(path: str) -> str:
    return path.rsplit("/", 1)[0] + "/[key]" if path.count("/") > 1 else "/[key]"


class Env:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.h = None
        self.f: Optional[State] = None
        self.services: Optional[Services] = None

    def start(self, explorer: bool = True, cache: float = 0) -> Api:
        self.f = State()
        self.services = Services()
        self.services.set("site.sources:fake", Source(self.f))
        if explorer:
            self.services.set("data-explorer", Explorer(self.f))
        services = self.services
        self.h = start_site(self.kind, configure=lambda b: b.use_services(services).data_cache_seconds(cache))
        self.a = Api(self.h)
        return self.a

    def get(self, path: str):
        return self.h.client.get(path, follow_redirects=False)

    def allow(self, a: Api, site_id: str, collections=("fake/posts",)) -> dict:
        res = a.put(f"/sites/{site_id}", {"dataCollections": list(collections)})
        assert res.status_code == 200, res.text
        return res.json()

    def build(self, a: Api, site_id: str, pages: list, files: Optional[dict] = None) -> dict:
        """The client path with the fake engine; ``files`` maps a path to the content the real engine would have written."""
        res = a.post(f"/sites/{site_id}/bundle", {"publish": pages})
        assert res.status_code == 200, res.text
        body = res.json()
        built = fake_build_site(body["bundle"])
        # the real engine names the file of an item page `<parent path>/[key]`
        rename = {p["path"]: item_path(p["path"]) for p in body["bundle"]["pages"] if p.get("kind") == "item"}
        out = [{**f, "path": rename.get(f["path"], f["path"])} for f in built["files"]]
        out = [{**f, "content": files[f["path"]]} if files and f["path"] in files else f for f in out]
        routes = [{**r, "path": rename.get(r["path"], r["path"])} for r in built["routes"]]
        return {"stamp": body["stamp"], "bundle": body["bundle"], "files": out, "routes": routes}

    def publish(self, a: Api, site_id: str, pages: list, files: Optional[dict] = None):
        b = self.build(a, site_id, pages, files)
        return a.post(f"/sites/{site_id}/versions", {"stamp": b["stamp"], "publish": pages, "files": b["files"], "routes": b["routes"]})


@pytest.fixture(params=STORES)
def env(request):
    e = Env(request.param)
    yield e
    if e.h is not None:
        e.h.dispose()


def codes(res) -> list:
    return [e["code"] for e in res.json()["errors"]]


def test_9_6_item_pages_are_addressed_under_their_parent(env):
    a = env.start()
    site = a.site()
    env.allow(a, site["id"])
    blog = a.page(site["id"], title="Blog", slug="blog")
    a.page(site["id"], title="About", slug="about", parentId=blog["id"])
    item = a.page(site["id"], title="Post", slug="post", parentId=blog["id"], kind="item", itemCollection="fake/posts",
                  document=doc_of({"id": "t1", "type": "data-text", "settings": {"field": "body"}},
                                  {"id": "r1", "type": "richText", "settings": {"body": "Post {{title}} of {{publishedAt|date}}"}}))
    assert [item["kind"], item["itemCollection"], item["path"]] == ["item", "fake/posts", "/blog/[key]"]
    about = next(p for p in a.get(f"/sites/{site['id']}/pages").json()["items"] if p["slug"] == "about")
    res = env.publish(a, site["id"], [site["homePageId"], blog["id"], about["id"], item["id"]],
                      {"/blog/[key]": item_file("fake/posts", "<div>{{body|md}}</div><p>Post {{title}} of {{publishedAt|date}}</p>")})
    assert res.status_code == 201, res.text
    ok = env.get("/demo/blog/alpha")
    assert ok.status_code == 200
    assert "<strong>of</strong>" in ok.text and "Post Alpha of 5 Jan 2026" in ok.text
    assert ok.headers["cache-control"] == "public, max-age=0"
    assert env.f.get_calls > 0
    assert env.get("/demo/blog/none").status_code == 404
    # the parent page is a page of its own; the item page's slug is in no address
    assert env.get("/demo/blog").status_code == 200
    assert env.get("/demo/blog/").status_code == 301
    assert env.get("/demo/post/alpha").status_code == 404
    assert env.get("/demo/blog/about").status_code == 200
    assert env.get("/demo/blog/[key]").status_code == 404
    assert env.get("/demo/blog/%5Bkey%5D").status_code == 404
    assert env.get("/demo/blog/a%20b").status_code == 404
    assert env.get(f"/demo/blog/{'k' * 201}").status_code == 404
    env.f.down = True
    down = env.get("/demo/blog/alpha")
    assert [down.status_code, down.headers.get("retry-after"), down.headers.get("cache-control")] == [503, "30", "no-store"]
    env.f.down = False
    # not allowed any more: the item answers 503 (the site cannot tell a row from a missing source)
    env.allow(a, site["id"], [])
    assert env.get("/demo/blog/alpha").status_code == 503


def test_9_7_item_page_rules(env):
    a = env.start()
    site = a.site()
    sid = site["id"]
    env.allow(a, sid, ["fake/posts", "fake/plain"])
    home = a.put(f"/pages/{site['homePageId']}", {"revision": 1, "kind": "item", "itemCollection": "fake/posts"})
    assert [home.status_code, home.json()["code"]] == [400, "home_page"]
    no_key = a.post(f"/sites/{sid}/pages", {"title": "X", "kind": "item", "itemCollection": "fake/plain"})
    assert [no_key.status_code, no_key.json()["code"], codes(no_key)] == [400, "invalid_document", ["not_an_item_collection"]]
    unknown = a.post(f"/sites/{sid}/pages", {"title": "X", "kind": "item", "itemCollection": "fake/nope"})
    assert codes(unknown) == ["unknown_collection"]
    none = a.post(f"/sites/{sid}/pages", {"title": "X", "kind": "item"})
    assert codes(none) == ["required"]
    assert a.post(f"/sites/{sid}/pages", {"title": "X", "kind": "nope"}).status_code == 400
    parent = a.page(sid, title="Parent", slug="parent")
    a.page(sid, title="Child", slug="child", parentId=parent["id"])
    with_children = a.put(f"/pages/{parent['id']}", {"revision": 1, "kind": "item", "itemCollection": "fake/posts"})
    assert [with_children.status_code, with_children.json()["code"]] == [409, "has_children"]
    item = a.page(sid, title="Item", slug="item", kind="item", itemCollection="fake/posts")
    under = a.post(f"/sites/{sid}/pages", {"title": "Under", "parentId": item["id"]})
    assert [under.status_code, under.json()["code"]] == [400, "invalid_parent"]
    moved = a.post(f"/pages/{parent['id']}/move", {"parentId": item["id"]})
    assert [moved.status_code, moved.json()["code"]] == [400, "invalid_parent"]
    # data-text outside an item page
    bad = a.post(f"/sites/{sid}/pages", {"title": "Y", "document": doc_of({"id": "d", "type": "data-text", "settings": {"field": "title"}})})
    assert codes(bad) == ["item_block_outside_item_page"]
    # one item page per parent
    second = a.post(f"/sites/{sid}/pages", {"title": "Item 2", "slug": "item-2", "kind": "item", "itemCollection": "fake/posts"})
    assert [second.status_code, second.json()["code"]] == [409, "item_page_exists"]
    plain = a.page(sid, title="Plain", slug="plain")
    to_item = a.put(f"/pages/{plain['id']}", {"revision": 1, "kind": "item", "itemCollection": "fake/posts"})
    assert [to_item.status_code, to_item.json()["code"]] == [409, "item_page_exists"]
    elsewhere = a.page(sid, title="Else", slug="else")
    nested = a.page(sid, title="Nested item", slug="nested", parentId=elsewhere["id"], kind="item", itemCollection="fake/posts")
    assert nested["path"] == "/else/[key]"
    move_here = a.post(f"/pages/{nested['id']}/move", {"parentId": None})
    assert [move_here.status_code, move_here.json()["code"]] == [409, "item_page_exists"]
    # an ordinary page again
    back = a.put(f"/pages/{item['id']}", {"revision": 1, "kind": "page"})
    assert [back.status_code, back.json()["kind"], back.json()["itemCollection"]] == [200, "page", None]


def test_9_8_the_bundle_carries_the_collections_and_the_page_kinds(env):
    a = env.start()
    site = a.site()
    sid = site["id"]
    env.allow(a, sid)
    blog = a.page(sid, title="Blog", slug="blog")
    item = a.page(sid, title="Post", slug="post", parentId=blog["id"], kind="item", itemCollection="fake/posts",
                  document=doc_of({"id": "t1", "type": "data-text", "settings": {"field": "body"}}))
    pages = [site["homePageId"], blog["id"], item["id"]]
    res = a.post(f"/sites/{sid}/bundle", {"publish": pages})
    assert res.status_code == 200
    body = res.json()
    assert list(body["bundle"]["collections"]) == ["fake/posts"]
    assert body["bundle"]["collections"]["fake/posts"]["keyField"] == "slug"
    kinds = [[p["kind"], p["itemCollection"]] for p in body["bundle"]["pages"]]
    assert ["item", "fake/posts"] in kinds and ["page", None] in kinds
    built = env.build(a, sid, pages)
    assert "/blog/[key]" in [r["path"] for r in built["routes"]]
    assert "/blog/[key]" in [f["path"] for f in built["files"]]
    # the client path (the only one here); the file of the item page is what the engine would have written
    client = env.publish(a, sid, [site["homePageId"], item["id"]], {"/blog/[key]": item_file("fake/posts", "<div>{{body|md}}</div>")})
    assert client.status_code == 201, client.text
    assert "<strong>of</strong>" in env.get("/demo/blog/alpha").text
    assert env.get("/demo/blog/bravo").status_code == 200
    # a route without its file
    stamp = body["stamp"]
    missing = a.post(f"/sites/{sid}/versions", {"stamp": stamp, "publish": pages, "files": [f for f in built["files"] if f["path"] != "/blog/[key]"], "routes": built["routes"]})
    assert [missing.status_code, missing.json()["code"]] == [400, "invalid_build"]
    # brackets anywhere but the last segment are not a path
    odd = a.post(f"/sites/{sid}/versions", {"stamp": stamp, "publish": pages, "files": [*built["files"], {"path": "/[key]/x", "content": "x", "contentType": "text/html"}], "routes": built["routes"]})
    assert [odd.status_code, odd.json()["code"]] == [400, "invalid_build"]
    # the stamp covers the collections: another allow-list is another stamp
    env.allow(a, sid, ["fake/posts", "fake/plain"])
    other = a.post(f"/sites/{sid}/bundle", {"publish": pages}).json()["stamp"]
    assert other != stamp


def test_9_9_data_sets(env):
    a = env.start(explorer=False)
    for res in (a.get("/datasets"), a.post("/datasets", {}), a.post("/datasets/test", {})):
        assert [res.status_code, res.json()["code"]] == [409, "no_data_explorer"]
    env.h.dispose()
    b = env.start()
    body = {"id": "people", "name": "People", "source": "db", "query": "select name, age, id from people", "keyField": "id",
            "fields": [{"name": "name", "type": "text"}, {"name": "age", "label": "Age", "type": "number"}, {"name": "id", "type": "number"}]}
    created = b.post("/datasets", body)
    assert created.status_code == 201
    c = created.json()
    assert {k: c[k] for k in ("id", "name", "source", "keyField", "collection")} == {"id": "people", "name": "People", "source": "db", "keyField": "id", "collection": "datasets/people"}
    assert c["fields"][0] == {"name": "name", "label": "name", "type": "text"}
    assert sorted(c) == ["collection", "createdAt", "fields", "id", "keyField", "name", "query", "source", "updatedAt"]
    dup = b.post("/datasets", body)
    assert [dup.status_code, dup.json()["code"]] == [409, "conflict"]
    bad_cases = [
        ("bad id", {"id": "Bad Id"}, "id"),
        ("unknown source", {"source": "nope"}, "source"),
        ("key not a field", {"keyField": "zzz"}, "keyField"),
        ("no fields", {"fields": []}, "fields"),
        ("bad field name", {"fields": [{"name": "1x", "type": "text"}]}, "fields[0].name"),
        ("repeated field", {"fields": [{"name": "a", "type": "text"}, {"name": "a", "type": "text"}], "keyField": None}, "fields[1].name"),
        ("bad type", {"fields": [{"name": "a", "type": "blob"}], "keyField": None}, "fields[0].type"),
        ("no name", {"name": ""}, "name"),
        ("long query", {"query": "x" * 20001}, "query"),
    ]
    for label, patch, field in bad_cases:
        res = b.post("/datasets", {**body, "id": "other", **patch})
        assert [label, res.status_code, res.json().get("field")] == [label, 400, field]
    listed = b.get("/datasets").json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == "people"
    assert b.get("/datasets/people").json()["query"] == body["query"]
    assert b.get("/datasets/nope").status_code == 404
    updated = b.put("/datasets/people", {"name": "Humans"})
    assert [updated.status_code, updated.json()["name"], updated.json()["query"]] == [200, "Humans", body["query"]]
    tested = b.post("/datasets/test", {"source": "db", "query": "select 1"})
    assert tested.status_code == 200
    assert tested.json() == {"columns": ["name", "age", "id"], "rows": [{"name": "Ann", "age": 31, "id": 1}, {"name": "Bob", "age": "40", "id": 2}, {"name": "Cy", "age": "x", "id": 3}]}
    assert env.f.last_request.source == "db" and env.f.last_request.origin == "site"
    assert env.f.last_request.caller is None
    env.f.query_fails = True
    failed = b.post("/datasets/test", {"source": "db", "query": "select 1"})
    assert [failed.status_code, failed.json()["code"]] == [400, "query_failed"]
    env.f.query_fails = False
    # the data set is a collection of every site; a site shows its rows (numbers in text are numbers, anything else null)
    site = b.site()
    sid = site["id"]
    assert ["datasets/people", False] in [[c["id"], c["allowed"]] for c in b.get(f"/sites/{sid}/data/collections").json()["items"]]
    env.allow(b, sid, ["datasets/people"])
    rows = b.post(f"/sites/{sid}/data/rows", {"collection": "datasets/people"})
    assert rows.json()["rows"] == [{"name": "Ann", "age": 31, "id": 1}, {"name": "Bob", "age": 40, "id": 2}, {"name": "Cy", "age": None, "id": 3}]
    assert env.f.last_request.max_rows == 1000
    page = b.page(sid, title="People", slug="people", document=doc_of({"id": "l", "type": "data-list", "settings": {"collection": "datasets/people", "titleField": "name"}}))
    res = env.publish(b, sid, [site["homePageId"], page["id"]], {"/people": list_file("datasets/people", "name")})
    assert res.status_code == 201, res.text
    assert "Bob" in env.get("/demo/people").text
    # deleting it makes the collection unavailable
    assert b.delete("/datasets/people").status_code == 204
    assert b.get("/datasets/people").status_code == 404
    assert "qs-data-unavailable" in env.get("/demo/people").text


def test_9_10_forms_as_collections(env):
    a = env.start(cache=30)
    site = a.site()
    sid = site["id"]
    bad = a.post(f"/sites/{sid}/forms", {"name": "Guestbook", "fields": [{"name": "who", "label": "Who", "type": "text"}], "publicFields": ["nope"]})
    assert [bad.status_code, bad.json()["field"]] == [400, "publicFields"]
    form = a.post(f"/sites/{sid}/forms", {"name": "Guestbook", "retentionDays": 1, "publicFields": ["who", "msg"],
                                          "fields": [{"name": "who", "label": "Who", "type": "text"}, {"name": "msg", "label": "Message", "type": "textarea"}, {"name": "mail", "label": "Mail", "type": "email"}]}).json()
    assert form["publicFields"] == ["who", "msg"]
    cid = f"forms/{form['id'].lower()}"
    found = next(c for c in a.get(f"/sites/{sid}/data/collections").json()["items"] if c["id"] == cid)
    assert (found["source"], found["keyField"], found["allowed"]) == ("forms", "id", True)
    assert [[f["name"], f["type"]] for f in found["fields"]] == [["who", "text"], ["msg", "longtext"], ["id", "text"], ["createdAt", "date"]]

    def post(body):
        return env.h.client.post(f"{PUBLIC}/forms/{form['id']}", data=body, follow_redirects=False)

    post({"who": "Ann", "msg": "Hello", "mail": "a@b.co"})
    post({"who": "Bob", "msg": "Hi", "mail": "b@b.co"})
    subs = a.get(f"/forms/{form['id']}/submissions").json()["items"]
    assert a.post(f"/sites/{sid}/data/rows", {"collection": cid}).json()["rows"] == []
    target = next(s for s in subs if s["data"]["who"] == "Ann")
    approved = a.patch(f"/submissions/{target['id']}", {"status": "approved"})
    assert [approved.status_code, approved.json()["status"]] == [200, "approved"]
    rows = a.post(f"/sites/{sid}/data/rows", {"collection": cid}).json()["rows"]
    assert len(rows) == 1
    assert rows[0]["who"] == "Ann" and rows[0]["msg"] == "Hello" and rows[0]["id"] == target["id"]
    assert sorted(rows[0]) == ["createdAt", "id", "msg", "who"]
    assert "a@b.co" not in json.dumps(rows)
    # a page lists them; approve and unapprove drop the cached rows at once
    list1 = a.page(sid, title="Guests", slug="guests", document=doc_of({"id": "g", "type": "data-list", "settings": {"collection": cid, "titleField": "who"}}))
    res = env.publish(a, sid, [site["homePageId"], list1["id"]], {"/guests": list_file(cid, "who")})
    assert res.status_code == 201, res.text
    assert "Ann" in env.get("/demo/guests").text
    assert "Bob" not in env.get("/demo/guests").text
    other = next(s for s in subs if s["data"]["who"] == "Bob")
    a.patch(f"/submissions/{other['id']}", {"status": "approved"})
    assert "Bob" in env.get("/demo/guests").text
    a.patch(f"/submissions/{other['id']}", {"status": "read"})
    assert "Bob" not in env.get("/demo/guests").text
    # the audit trail shows who approved
    assert any(e["event"] == "site.submission.approve" for e in env.h.audit)
    # approved submissions survive the purge of old ones
    env.h.clock.now = env.h.clock.now + timedelta(days=3)
    env.h.client.portal.call(env.h.plugin.service.purge_submissions)
    left = a.get(f"/forms/{form['id']}/submissions").json()["items"]
    assert [s["status"] for s in left] == ["approved"]
    # a form of another site is not a collection of this one
    site2 = a.site(name="Two", pathPrefix="/two")
    assert not any(c["id"] == cid for c in a.get(f"/sites/{site2['id']}/data/collections").json()["items"])
    assert a.post(f"/sites/{site2['id']}/data/rows", {"collection": cid}).json()["code"] == "collection_not_allowed"
