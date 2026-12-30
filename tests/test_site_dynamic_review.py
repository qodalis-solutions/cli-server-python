"""Port of the Node contract part 12 (and 13h): the review rules of the dynamic data (`site-dynamic.test.ts`, 'dynamic data, review rules').  A fake
source and a fake data explorer are shared through the plugin services; this server does not render, so the pages are published through a small
build of this file (the page files of the Node engine's regions: a `data-list` block is a list region, an item page a `[key]` file with an item region)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_site.migrations import site_migrations, table_names

from tests.site_helpers import PUBLIC, STORES, Api, fake_build_site, start_site

ROWS = [
    {"title": "Alpha", "slug": "alpha", "n": 5, "publishedAt": "2026-01-05", "tags": ["a", "x"], "body": "Body **of** alpha", "secret": "hide-1"},
    {"title": "Bravo", "slug": "bravo", "n": 4, "publishedAt": "2026-01-04", "tags": ["b"], "secret": "hide-2"},
    {"title": "Charlie", "slug": "charlie", "n": 3, "publishedAt": "2026-01-03", "tags": ["a"], "secret": "hide-3"},
    {"title": "Delta", "slug": "delta", "n": 2, "publishedAt": "2026-01-02", "tags": [], "secret": "hide-4"},
    {"title": "Echo <b>", "slug": "echo", "n": "not a number", "publishedAt": "2026-01-01", "tags": ["a"], "secret": "hide-5"},
]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class Source:
    id = "fake"
    label = "Fake"

    def __init__(self, state: SimpleNamespace) -> None:
        self.state = state

    def collections(self):
        return [
            {"id": "posts", "label": "Posts", "keyField": "slug",
             "fields": [{"name": "title", "label": "Title", "type": "text"}, {"name": "slug", "label": "Slug", "type": "text"}, {"name": "n", "label": "N", "type": "number"},
                        {"name": "publishedAt", "label": "Date", "type": "date"}, {"name": "tags", "label": "Tags", "type": "list"}, {"name": "body", "label": "Body", "type": "markdown"}]},
            {"id": "plain", "label": "Plain", "fields": [{"name": "name", "label": "Name", "type": "text"}]},
        ]

    async def rows(self, collection, limit):
        self.state.rowCalls += 1
        if self.state.down:
            raise RuntimeError("boom")
        return list(self.state.rows)[:limit] if collection == "posts" else [{"name": "one"}]

    async def get(self, collection, key):
        self.state.getCalls += 1
        if self.state.down:
            raise RuntimeError("boom")
        return next((r for r in self.state.rows if r["slug"] == key), None) if collection == "posts" else None


class Explorer:
    def __init__(self, state: SimpleNamespace) -> None:
        self.state = state
        self.can_query = lambda caller, source: True

    def sources(self):
        return [SimpleNamespace(name="db", kind="sql", read_only=True, description="")]

    async def schema(self, *_a, **_k):
        return {}

    async def execute(self, request):
        self.state.lastRequest = request
        if self.state.queryFails:
            return SimpleNamespace(success=False, error="no such table", columns=None, rows=[])
        return SimpleNamespace(success=True, error=None, columns=["name", "age", "id"], rows=[["Ann", 31, 1], ["Bob", "40", 2], ["Cy", "x", 3]])


class Services:
    def __init__(self, names: dict) -> None:
        self.items = names

    def get(self, name):
        return self.items.get(name)

    def has(self, name):
        return name in self.items

    def names(self, prefix=""):
        return [n for n in self.items if n.startswith(prefix)]


def fakes() -> SimpleNamespace:
    state = SimpleNamespace(down=False, rowCalls=0, getCalls=0, rows=list(ROWS), queryFails=False, lastRequest=None)
    source, explorer = Source(state), Explorer(state)
    names: dict = {"site.sources:fake": source}
    return SimpleNamespace(state=state, source=source, explorer=explorer, names=names, services=Services(names))


def list_block(**settings) -> dict:
    return {"id": "l1", "type": "data-list", "settings": {"collection": "fake/posts", "titleField": "title", "layout": "list", **settings}}


def doc_of(*blocks) -> dict:
    return {"version": 1, "blocks": list(blocks)}


def rich(block_id: str, body: str) -> dict:
    return {"id": block_id, "type": "richText", "settings": {"body": body}}


def _text(block: dict) -> str:
    body = (block.get("settings") or {}).get("body")
    return f"<p>{body}</p>" if isinstance(body, str) else ""


def build_dynamic(bundle: dict) -> dict:
    """The fake build plus the regions of the engine: a page with a data-list block is a list file, an item page the `<parent>/[key]` file with an
    item region of its collection."""
    built = fake_build_site(bundle)
    by_path = {p["path"]: p for p in bundle["pages"]}
    files, routes = [], []
    for f in built["files"]:
        page = by_path.get(f["path"])
        if page and page.get("kind") == "item":
            parent = page["path"].rsplit("/", 1)[0]
            body = "".join(_text(b) for b in page["document"]["blocks"])
            spec = json.dumps({"collection": page["itemCollection"], "months": MONTHS})
            f = {**f, "path": f"{parent}/[key]", "content": f"<!--qs:item {spec}-->{body}"}
        elif page:
            lists = [b for b in page["document"]["blocks"] if b["type"] == "data-list"]
            if lists:
                spec = json.dumps({"collection": lists[0]["settings"]["collection"], "filters": [], "sort": None, "size": 20, "paged": False, "months": MONTHS,
                                   "unavailable": "Not available"})
                f = {**f, "content": f"<!doctype html><title>{page['title']}</title><!--qs:list {spec}--><!--qs:each--><li>{{{{title}}}}</li><!--/qs:each-->"
                                     f"<!--qs:empty-->none<!--/qs:empty--><!--/qs:list-->"}
        files.append(f)
    for r in built["routes"]:
        page = by_path.get(r["path"])
        routes.append({**r, "path": r["path"].rsplit("/", 1)[0] + "/[key]"} if page and page.get("kind") == "item" else r)
    return {"files": files, "routes": routes, "warnings": []}


def publish(a: Api, site_id: str, pages: list) -> dict:
    res = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": []})
    assert res.status_code == 200, res.text
    body = res.json()
    built = build_dynamic(body["bundle"])
    res = a.post(f"/sites/{site_id}/versions", {"stamp": body["stamp"], "publish": pages, "unpublish": [], "files": built["files"], "routes": built["routes"]})
    assert res.status_code == 201, res.text
    return res.json()


DATASET = {"id": "people", "name": "People", "source": "db", "query": "select name, age, id from people", "keyField": "id",
           "fields": [{"name": "name", "type": "text"}, {"name": "age", "type": "number"}, {"name": "id", "type": "number"}]}


class Ctx:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.h = None
        self.f = None
        self.a: Api = None  # type: ignore[assignment]
        #: What the plugin logged as a warning.
        self.warnings: list[str] = []

    def start(self, cache: float = 0, logger: Any = None) -> Api:
        self.f = fakes()
        self.f.names["data-explorer"] = self.f.explorer

        def configure(b):
            b.use_services(self.f.services).data_cache_seconds(cache)
            b.set_logger(logger or SimpleNamespace(warning=lambda m, *a: self.warnings.append(str(m)), info=lambda *a: None, error=lambda *a: None, debug=lambda *a: None))

        self.h = start_site(self.kind, configure=configure)
        self.a = Api(self.h)
        return self.a

    def get(self, path: str):
        return self.h.client.get(path, follow_redirects=False)

    def call(self, fn, *args):
        """Runs an async function on the server's event loop."""
        return self.h.client.portal.call(fn, *args)

    def publish_event(self, data: dict) -> None:
        self.call(self.h.cli.event_bus.publish, "site:data-changed", data)

    def allow(self, site_id: str, collections=("fake/posts",)):
        res = self.a.put(f"/sites/{site_id}", {"dataCollections": list(collections)})
        assert res.status_code == 200, res.text
        return res.json()

    def blog_site(self):
        a = self.a
        site = a.site()
        self.allow(site["id"])
        blog = a.page(site["id"], title="Blog", slug="blog")
        item = a.page(site["id"], title="Post", slug="post", parentId=blog["id"], kind="item", itemCollection="fake/posts", document=doc_of(rich("r1", "Post {{title}}")))
        upd = a.put(f"/pages/{blog['id']}", {"revision": blog["revision"], "document": doc_of(list_block(linkTo="item", itemPage={"type": "page", "pageId": item["id"]}))})
        assert upd.status_code == 200, upd.text
        publish(a, site["id"], [site["homePageId"], blog["id"], item["id"]])
        return site, blog, item

    def advance(self, **delta) -> None:
        self.h.clock.now = self.h.clock.now + timedelta(**delta)


@pytest.fixture(params=STORES)
def ctx(request):
    c = Ctx(request.param)
    yield c
    if c.h is not None:
        c.h.dispose()


@pytest.mark.parametrize("cache", [0, 30])
def test_12a_a_data_set_needs_a_source_the_caller_may_query(ctx, cache):
    a = ctx.start(cache)
    asked: list = []
    ctx.f.explorer.can_query = lambda caller, source: (asked.append((caller, source)), source != "db")[1]
    for res in (a.post("/datasets", DATASET), a.post("/datasets/test", {"source": "db", "query": "select 1"})):
        body = res.json()
        assert [res.status_code, body["code"], body["field"]] == [403, "source_forbidden", "source"]
    assert len(asked) > 1
    assert a.get("/datasets").json()["total"] == 0
    # an unknown source is still 400 unknown_source
    assert a.post("/datasets", {**DATASET, "source": "nope"}).json()["code"] == "unknown_source"
    # allowed: created; then the right is taken away: updating to or with the source is refused, the stored data set still serves its rows
    ctx.f.explorer.can_query = lambda caller, source: True
    assert a.post("/datasets", DATASET).status_code == 201
    site = a.site()
    ctx.allow(site["id"], ["datasets/people"])
    ctx.f.explorer.can_query = lambda caller, source: False
    assert a.put("/datasets/people", {"name": "X"}).status_code == 403
    rows = a.post(f"/sites/{site['id']}/data/rows", {"collection": "datasets/people"})
    assert rows.status_code == 200
    assert ctx.f.state.lastRequest.caller is None


@pytest.mark.parametrize("cache", [0, 30])
def test_12b_the_order_of_serving_is_file_child_redirect_item_404(ctx, cache):
    a = ctx.start(cache)
    site, _, _ = ctx.blog_site()
    assert ctx.get("/demo/blog/alpha").status_code == 200
    assert ctx.get("/demo/blog/old-alpha").status_code == 404
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/blog/old-alpha", "toPath": "/blog/alpha"}).status_code == 201
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/blog/bravo", "toPath": "/blog/alpha"}).status_code == 201
    old = ctx.get("/demo/blog/old-alpha")
    assert [old.status_code, old.headers.get("location")] == [301, "/demo/blog/alpha"]
    shadow = ctx.get("/demo/blog/bravo")
    assert [shadow.status_code, shadow.headers.get("location")] == [301, "/demo/blog/alpha"]
    assert ctx.get("/demo/blog/charlie").status_code == 200


@pytest.mark.parametrize("cache", [0, 30])
def test_12c_single_flight_twenty_requests_make_one_call_to_the_source(ctx, cache):
    ctx.start(cache)
    ctx.blog_site()
    source = ctx.f.names["site.sources:fake"]
    original = source.rows

    async def slow(*args):
        await asyncio.sleep(0.06)
        return await original(*args)

    source.rows = slow
    if cache:
        ctx.publish_event({})
    before = ctx.f.state.rowCalls
    with ThreadPoolExecutor(max_workers=20) as pool:
        responses = list(pool.map(lambda _: ctx.get("/demo/blog"), range(20)))
    assert [r.status_code for r in responses] == [200] * 20
    assert [cache, ctx.f.state.rowCalls - before] == [cache, 1]


def test_12d_what_a_site_may_use_is_worked_out_once_per_request_and_kept(ctx):
    a = ctx.start(30)
    site, _, _ = ctx.blog_site()
    store = ctx.h.plugin.service.store
    reads = 0

    def count(name):
        original = getattr(store, name)

        async def wrapped(*args, **kw):
            nonlocal reads
            reads += 1
            return await original(*args, **kw)

        setattr(store, name, wrapped)

    for name in ("all_datasets", "list_forms", "get_site"):
        count(name)
    ctx.get("/demo/blog")
    reads = 0
    for _ in range(5):
        ctx.get("/demo/blog")
    for _ in range(5):
        ctx.get("/demo/blog/alpha")
    assert reads <= 10
    # changing the allow-list, a data set or a form shows at once
    ctx.allow(site["id"], [])
    assert "qs-data-unavailable" in ctx.get("/demo/blog").text
    ctx.allow(site["id"], ["fake/posts"])
    assert "Alpha" in ctx.get("/demo/blog").text


def test_12e_a_drop_of_the_cache_during_a_fetch_is_not_lost(ctx):
    ctx.start(30)
    ctx.blog_site()
    ctx.publish_event({})
    source = ctx.f.names["site.sources:fake"]
    original = source.rows
    gate = threading.Event()

    async def gated(*args):
        old = await original(*args)
        await asyncio.get_running_loop().run_in_executor(None, gate.wait)
        return old

    source.rows = gated
    result: list = []
    first = threading.Thread(target=lambda: result.append(ctx.get("/demo/blog")))
    first.start()
    threading.Event().wait(0.1)
    ctx.f.state.rows = [{"title": "Zulu", "slug": "zulu", "n": 9, "publishedAt": "2026-02-01", "tags": []}]
    ctx.publish_event({"source": "fake", "collection": "posts"})
    gate.set()
    first.join(10)
    assert not first.is_alive()
    source.rows = original
    nxt = ctx.get("/demo/blog")
    assert "Zulu" in nxt.text
    assert "Alpha" not in nxt.text


def test_12f_a_data_set_id_is_1_to_32_characters(ctx):
    a = ctx.start()
    bad = a.post("/datasets", {**DATASET, "id": "a" * 33})
    assert [bad.status_code, bad.json()["field"]] == [400, "id"]
    assert a.post("/datasets", {**DATASET, "id": "a" * 32}).status_code == 201


@pytest.mark.parametrize("cache", [0, 30])
def test_12g_item_keys_never_reach_the_source_and_misses_are_cached(ctx, cache):
    ctx.start(cache)
    site, _, _ = ctx.blog_site()
    before = ctx.f.state.getCalls
    for key in ("%00", "a%2Fb", "x" * 201):
        assert [key, ctx.get(f"/demo/blog/{key}").status_code] == [key, 404]
    # a key of dots is a path segment: it never reaches a source (asked of the data layer, since an HTTP client cuts such a segment itself)
    service = ctx.h.plugin.service
    site_record = ctx.call(service.store.get_site, site["id"])
    for key in (".", "..", "", "a\u0001b"):
        assert [key, ctx.call(service.data.row, site_record, "fake/posts", key)] == [key, None]
    assert ctx.f.state.getCalls == before
    miss = ctx.get("/demo/blog/none")
    assert [miss.status_code, miss.headers.get("cache-control")] == [404, f"public, max-age={cache}"]
    ctx.get("/demo/blog/none")
    ctx.get("/demo/blog/alpha")
    ctx.get("/demo/blog/alpha")
    assert ctx.f.state.getCalls - before == (2 if cache else 4)
    if cache:
        ctx.advance(seconds=31)
        ctx.get("/demo/blog/alpha")
        assert ctx.f.state.getCalls - before == 3


def test_12h_expiry_and_site_data_changed_drop_a_list(ctx):
    ctx.start(30)
    ctx.blog_site()
    ctx.get("/demo/blog")
    calls = ctx.f.state.rowCalls
    ctx.get("/demo/blog")
    assert ctx.f.state.rowCalls == calls
    ctx.advance(seconds=29)
    ctx.get("/demo/blog")
    assert ctx.f.state.rowCalls == calls
    ctx.advance(seconds=2)
    ctx.get("/demo/blog")
    assert ctx.f.state.rowCalls == calls + 1
    for data in ({}, {"source": "fake"}, {"source": "fake", "collection": "posts"}):
        n = ctx.f.state.rowCalls
        ctx.publish_event(data)
        ctx.get("/demo/blog")
        assert [json.dumps(data), ctx.f.state.rowCalls] == [json.dumps(data), n + 1]
    # another source's drop leaves it alone
    n = ctx.f.state.rowCalls
    ctx.publish_event({"source": "other"})
    ctx.get("/demo/blog")
    assert ctx.f.state.rowCalls == n


def test_12i_a_data_set_query_is_one_statement(ctx):
    a = ctx.start()
    made = a.post("/datasets", {**DATASET, "query": "select 1;  "})
    assert [made.status_code, made.json()["query"]] == [201, "select 1"]
    for query in ("select 1; select 2", "select ';' as x", ";"):
        res = a.post("/datasets", {**DATASET, "id": "two", "query": query})
        assert [query, res.status_code, res.json()["field"]] == [query, 400, "query"]
    test = a.post("/datasets/test", {"source": "db", "query": "select 1; select 2"})
    assert [test.status_code, test.json()["field"]] == [400, "query"]
    assert a.post("/datasets/test", {"source": "db", "query": "select 1;"}).status_code == 200


def test_12j_a_source_that_fails_is_logged_once_a_minute_and_never_shown(ctx):
    ctx.start(0)
    warnings = ctx.warnings
    ctx.blog_site()
    ctx.f.state.down = True
    for _ in range(3):
        res = ctx.get("/demo/blog")
        assert "boom" not in res.text
    assert len([w for w in warnings if "fake/posts" in w]) == 1
    assert "boom" in "\n".join(warnings)
    ctx.advance(seconds=61)
    ctx.get("/demo/blog")
    assert len([w for w in warnings if "fake/posts" in w]) == 2


async def test_12k_migration_step_2_can_run_again_after_a_part_way_failure():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        conn = sqlite_connection(raw)
        names = table_names()
        one, two, _three, _four = await site_migrations(names).load()

        async def columns(db, base="SitePages"):
            return [r["name"] for r in await db.query(f'PRAGMA table_info("{names[base]}")')]

        async with conn.session() as db:
            await one.up(db)
            await two.up(db)
            await two.up(db)
            cols = await columns(db)
            assert [c for c in cols if c == "Kind"] == ["Kind"]
            assert "ItemCollection" in cols
            await two.down(db)
            assert "Kind" not in await columns(db)
            await two.up(db)

        # a part-way failure: the failure comes after the first column was added (and a table of step 2 was made); the run again keeps what is there
        raw2 = sqlite3.connect(":memory:", check_same_thread=False)
        try:
            conn2 = sqlite_connection(raw2)
            one2, two2, _three2, _four2 = await site_migrations(names).load()
            async with conn2.session() as db:
                await one2.up(db)
                await db.exec(f'INSERT INTO "{names["SiteSites"]}" ("Id","Name","PathPrefix","Hosts","BaseUrl","Language","Title","Description","FooterText","Indexable","Theme","HomePageId","Revision","CreatedAt","UpdatedAt") '
                              "VALUES ('S1','n','/s1','[]','','en','','','',1,'{}','',1,'2026-12-14T10:00:00.000Z','2026-12-14T10:00:00.000Z')")
                await db.exec(f'ALTER TABLE "{names["SitePages"]}" ADD "Kind" TEXT NULL')
                original = db.exec
                state = {"n": 0}

                async def failing(sql, *args, **kw):
                    state["n"] += 1
                    if state["n"] == 2:
                        raise RuntimeError("part way")
                    return await original(sql, *args, **kw)

                db.exec = failing  # type: ignore[method-assign]
                with pytest.raises(RuntimeError):
                    await two2.up(db)
                db.exec = original  # type: ignore[method-assign]
                await two2.up(db)
                cols = await columns(db)
                assert [c for c in cols if c == "Kind"] == ["Kind"] and "ItemCollection" in cols
                assert "DataCollections" in await columns(db, "SiteSites") and "PublicFields" in await columns(db, "SiteForms")
                assert [r["Id"] for r in await db.query(f'SELECT "Id" FROM "{names["SiteSites"]}"')] == ["S1"]
        finally:
            raw2.close()
    finally:
        raw.close()


def test_13h_dataset_queries_run_with_origin_site_and_an_item_page_of_a_form_answers_only_approved_submissions(ctx):
    a = ctx.start(0)
    assert a.post("/datasets", DATASET).status_code == 201
    site = a.site()
    ctx.allow(site["id"], ["datasets/people"])
    a.post(f"/sites/{site['id']}/data/rows", {"collection": "datasets/people"})
    last = ctx.f.state.lastRequest
    assert (last.source, last.origin, last.max_rows) == ("db", "site", 1000)
    assert last.caller is None

    def mk(name: str, who: str = "who") -> dict:
        res = a.post(f"/sites/{site['id']}/forms", {"name": name, "fields": [{"name": who, "label": "Who", "type": "text"}], "publicFields": [who]})
        assert res.status_code == 201, res.text
        return res.json()

    guests, other = mk("Guests"), mk("Other")
    guests_id = f"forms/{guests['id'].lower()}"
    for form, who in ((guests, "ann"), (guests, "bob"), (guests, "cy"), (other, "dee")):
        assert ctx.h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"who": who}, follow_redirects=False).status_code in (200, 201, 303)

    def find(form: dict, who: str) -> dict:
        items = a.get(f"/forms/{form['id']}/submissions").json()["items"]
        return next(s for s in items if s["data"]["who"] == who)

    ann, bob, cy, dee = find(guests, "ann"), find(guests, "bob"), find(guests, "cy"), find(other, "dee")
    for s, status in ((ann, "approved"), (bob, "read"), (cy, "spam"), (dee, "approved")):
        assert a.patch(f"/submissions/{s['id']}", {"status": status}).status_code == 200
    parent = a.page(site["id"], title="Guests", slug="guests")
    item = a.page(site["id"], title="Guest", slug="guest", parentId=parent["id"], kind="item", itemCollection=guests_id, document=doc_of(rich("r1", "Guest {{who}}")))
    publish(a, site["id"], [site["homePageId"], parent["id"], item["id"]])
    statuses = [ctx.get(f"/demo/guests/{i}").status_code for i in (ann["id"], bob["id"], cy["id"], dee["id"], "nope")]
    assert statuses == [200, 404, 404, 404, 404]
    assert "Guest ann" in ctx.get(f"/demo/guests/{ann['id']}").text
    # another site never sees it: the form's collection is not allowed there
    site2 = a.site(name="Two", pathPrefix="/two")
    assert a.post(f"/sites/{site2['id']}/data/rows", {"collection": guests_id}).json()["code"] == "collection_not_allowed"
