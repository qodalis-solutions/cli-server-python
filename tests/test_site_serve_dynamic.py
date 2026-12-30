"""Smoke checks of serving regions at request time (item pages, `?p=`, ETag, 503 when a source is down, 404 for no row).  The
HTTP-level port of the Node tests comes later."""

import re

import pytest

from tests.site_helpers import Api, start_site, fake_build_site

LIST = ('<!doctype html><title>Blog</title><!--qs:list {"collection":"content/articles","filters":[],"sort":null,"size":1,"paged":true,'
        '"months":["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"],"unavailable":"Not available"}-->'
        '<!--qs:each--><li>{{title}}</li><!--/qs:each--><!--qs:empty-->none<!--/qs:empty--><!--/qs:list-->')
ITEM = '<!--qs:item {"collection":"content/articles","months":["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]}--><h1>{{title}}</h1>'


class Source:
    id = "content"

    def __init__(self):
        self.down = False
        self.data = [{"slug": "a", "title": "Alpha"}, {"slug": "b", "title": "Beta <b>"}]

    async def collections(self):
        return [{"id": "articles", "label": "Articles", "keyField": "slug",
                 "fields": [{"name": "slug", "label": "Slug", "type": "text"}, {"name": "title", "label": "Title", "type": "text"}]}]

    async def rows(self, collection, limit):
        if self.down:
            raise RuntimeError("down")
        return list(self.data)[:limit]


class Services:
    def __init__(self, source):
        self.items = {"site.sources:content": source}

    def get(self, name):
        return self.items.get(name)

    def has(self, name):
        return name in self.items

    def names(self, prefix=""):
        return [n for n in self.items if n.startswith(prefix)]


@pytest.fixture
def env():
    source = Source()
    h = start_site("memory", server={"allowed_hosts": ["127.0.0.1"]}, configure=lambda b: b.use_services(Services(source)).data_cache_seconds(0), base_url="http://127.0.0.1")
    a = Api(h)
    site = a.site()
    assert a.put(f"/sites/{site['id']}", {"dataCollections": ["content/articles"]}).status_code == 200
    blog = a.page(site["id"], title="Blog", slug="blog")
    post = a.page(site["id"], title="Post", slug="post", parentId=blog["id"], kind="item", itemCollection="content/articles")
    ids = [site["homePageId"], blog["id"], post["id"]]
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": ids})
    assert res.status_code == 200, res.text
    made = res.json()
    built = fake_build_site(made["bundle"])
    files = []
    for f in built["files"]:
        if f["path"] == "/blog":
            f = {**f, "content": LIST}
        elif f["path"] == "/blog/post":  # the real engine names an item page's file `<parent>/[key]`
            f = {**f, "path": "/blog/[key]", "content": ITEM}
        files.append(f)
    assert any(f["path"] == "/blog/[key]" for f in files), [f["path"] for f in files]
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": ids, "files": files, "routes": [{**r, "path": "/blog/[key]"} if r["path"] == "/blog/post" else r for r in built["routes"]]})
    assert res.status_code == 201, res.text
    yield h, source
    h.dispose()


def test_a_list_region_is_filled_with_rows_and_the_pager(env):
    h, _ = env
    res = h.client.get("/demo/blog")
    assert res.status_code == 200
    assert "<li>Alpha</li>" in res.text and "Beta" not in res.text
    assert re.fullmatch(r'"[0-9a-f]{32}"', res.headers["etag"])
    assert res.headers["cache-control"] == "public, max-age=0"
    assert "<li>Beta &lt;b&gt;</li>" in h.client.get("/demo/blog?p=2").text
    assert h.client.get("/demo/blog", headers={"If-None-Match": res.headers["etag"]}).status_code == 304
    head = h.client.head("/demo/blog")
    assert head.status_code == 200 and head.content == b""


def test_an_item_page_serves_the_row_and_the_template_itself_is_never_sent(env):
    h, _ = env
    res = h.client.get("/demo/blog/b")
    assert res.status_code == 200 and "<h1>Beta &lt;b&gt;</h1>" in res.text
    assert h.client.get("/demo/blog/%5Bkey%5D").status_code == 404


def test_no_row_is_a_404_and_a_source_that_is_down_a_503(env):
    h, source = env
    missing = h.client.get("/demo/blog/zzz")
    assert missing.status_code == 404
    source.down = True
    down = h.client.get("/demo/blog/a")
    assert down.status_code == 503 and down.headers["retry-after"] == "30" and down.headers["cache-control"] == "no-store"
    unavailable = h.client.get("/demo/blog")
    assert unavailable.status_code == 200 and "Not available" in unavailable.text
