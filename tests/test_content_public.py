"""Content plugin: the public API (published only, shapes, filters), ETag and 304, the RSS and Atom feeds and the sitemap."""

from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of

ATOM = "{http://www.w3.org/2005/Atom}"
SITEMAP = "{http://www.sitemaps.org/schemas/sitemap/0.9}"


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock = Clock()
    plugin = build_plugin(request.param, clock, public_base_url="https://ratebell.app/blog/")
    async with client_of(plugin) as client:
        async def make(title, **extra):
            res = await client.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": title, "body": f"Body of {title}", **extra})
            assert res.status_code == 201, res.text
            return res.json()

        cat = (await client.post(f"{ADMIN}/categories", headers=EDITOR, json={"name": "Guides"})).json()
        a = await make("Public one", status="published", language="en", excerpt="First excerpt", authors=["Ann"], tags=["x"],
                       terms={"currencies": ["EUR"]}, categories=[cat["id"]], metaTitle="Meta", canonicalUrl="https://ratebell.app/blog/public-one")
        clock.advance(hours=1)
        b = await make("Zeta article", status="published", language="ro", excerpt="Al doilea")
        await make("A draft")
        await make("Hidden", status="hidden")
        await make("Archived", status="archived")
        future = await make("Future", status="published")
        # Published later than now: not public yet
        await client.put(f"{ADMIN}/articles/{future['id']}", headers=EDITOR, json={"publishAt": "2027-01-01T00:00:00Z"})
        store = plugin.service.store
        stored = await store.get_article(future["id"])
        stored["publishedAt"] = clock.now().replace(year=2027)
        await store.save_article(stored)
        yield type("Env", (), {"plugin": plugin, "clock": clock, "c": client, "a": a, "b": b, "cat": cat})


async def test_list_shows_published_only_newest_first_with_the_public_shape(env):
    res = await env.c.get(f"{PUBLIC}/articles")
    assert res.status_code == 200 and res.headers["cache-control"] == "public, max-age=60" and res.headers["etag"].startswith('"')
    body = res.json()
    assert body["total"] == 2 and [i["title"] for i in body["items"]] == ["Zeta article", "Public one"]
    item = body["items"][1]
    assert set(item) == {"id", "kind", "slug", "title", "excerpt", "language", "publishedAt", "sourceUrl", "coverUrl", "commentCount",
                         "categories", "tags", "terms", "authors", "source"}
    assert item["authors"] == ["Ann"] and item["terms"] == {"currencies": ["EUR"]} and item["categories"] == [env.cat["id"]]
    for private in ("status", "publishAt", "sourceId", "updatedAt", "body"):
        assert private not in item


async def test_detail_has_body_and_seo_fields_and_unknown_or_unpublished_are_404(env):
    res = await env.c.get(f"{PUBLIC}/articles/public-one")
    body = res.json()
    assert res.status_code == 200 and body["body"] == "Body of Public one" and body["metaTitle"] == "Meta"
    assert body["canonicalUrl"] == "https://ratebell.app/blog/public-one" and body["commentsMode"] == "open"
    assert set(body) >= {"metaDescription", "ogImageUrl", "commentsMode", "authors"}
    for slug in ("a-draft", "hidden", "archived", "future", "nope"):
        assert (await env.c.get(f"{PUBLIC}/articles/{slug}")).status_code == 404, slug
    # Not even an old slug of an unpublished article redirects
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", headers=EDITOR, json={"slug": "moved"})
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", headers=EDITOR, json={"status": "hidden"})
    assert (await env.c.get(f"{PUBLIC}/articles/public-one", follow_redirects=False)).status_code == 404


async def test_filters_paging_and_search(env):
    async def titles(**params):
        res = await env.c.get(f"{PUBLIC}/articles", params=params)
        assert res.status_code == 200, res.text
        return [i["title"] for i in res.json()["items"]]

    assert await titles(language="ro") == ["Zeta article"]
    assert await titles(category=env.cat["id"]) == ["Public one"] and await titles(category="guides") == ["Public one"]
    assert await titles(tag="x") == ["Public one"]
    assert await titles(**{"taxonomy.currencies": "EUR"}) == ["Public one"]
    assert await titles(q="doilea") == ["Zeta article"] and await titles(q="BODY OF PUBLIC") == ["Public one"]
    assert await titles(kind="link") == []
    assert await titles(size=1) == ["Zeta article"] and await titles(size=1, page=2) == ["Public one"]
    assert await titles(**{"from": "2026-12-14T10:30:00Z"}) == ["Zeta article"]
    assert await titles(to="2026-12-14T10:30:00Z") == ["Public one"]
    assert (await env.c.get(f"{PUBLIC}/articles", params={"from": "yesterday"})).status_code == 400
    # Admin-only filters are ignored: the public list never shows other statuses
    assert await titles(status="draft") == ["Zeta article", "Public one"]
    # A size outside 1..100 is a 400, never clamped
    for size in (0, 101, 5000, -1):
        res = await env.c.get(f"{PUBLIC}/articles", params={"size": size})
        assert res.status_code == 400 and res.json()["field"] == "size", size
    assert (await env.c.get(f"{ADMIN}/articles", headers=EDITOR, params={"size": 101})).status_code == 400


async def test_etag_and_conditional_requests(env):
    first = await env.c.get(f"{PUBLIC}/articles")
    etag = first.headers["etag"]
    same = await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": etag})
    assert same.status_code == 304 and same.content == b"" and same.headers["etag"] == etag
    assert (await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": f'"other", {etag}'})).status_code == 304
    assert (await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": f"W/{etag}"})).status_code == 304
    assert (await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": "*"})).status_code == 304
    assert (await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": '"stale"'})).status_code == 200
    # A change gives a new tag
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", headers=EDITOR, json={"title": "Public one, edited"})
    changed = await env.c.get(f"{PUBLIC}/articles", headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag
    detail = await env.c.get(f"{PUBLIC}/articles/public-one")
    assert (await env.c.get(f"{PUBLIC}/articles/public-one", headers={"If-None-Match": detail.headers["etag"]})).status_code == 304
    for path in ("/feed.xml", "/atom.xml", "/sitemap.xml", "/articles/public-one/comments"):
        res = await env.c.get(f"{PUBLIC}{path}")
        # the feeds also hold their own address (rel="self"): without a public API URL they are not shared (contract 22)
        assert res.headers["cache-control"] == ("no-store" if path in ("/feed.xml", "/atom.xml") else "public, max-age=60")
        assert (await env.c.get(f"{PUBLIC}{path}", headers={"If-None-Match": res.headers["etag"]})).status_code == 304, path


async def test_rss_feed(env):
    res = await env.c.get(f"{PUBLIC}/feed.xml")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/rss+xml")
    root = ET.fromstring(res.content)
    assert root.tag == "rss" and root.attrib["version"] == "2.0"
    items = root.findall("./channel/item")
    assert [i.findtext("title") for i in items] == ["Zeta article", "Public one"]
    first = items[1]
    assert first.findtext("link") == "https://ratebell.app/blog/public-one" and first.find("guid").text == first.findtext("link")
    assert first.findtext("description") == "First excerpt" and first.findtext("pubDate").endswith("GMT")
    assert {c.text for c in first.findall("category")} == {"Guides", "x"} and first.findtext("author") == "Ann"
    ro = ET.fromstring((await env.c.get(f"{PUBLIC}/feed.xml", params={"language": "ro"})).content)
    assert [i.findtext("title") for i in ro.findall("./channel/item")] == ["Zeta article"] and ro.findtext("./channel/language") == "ro"
    cat = ET.fromstring((await env.c.get(f"{PUBLIC}/feed.xml", params={"category": "guides"})).content)
    assert [i.findtext("title") for i in cat.findall("./channel/item")] == ["Public one"]


async def test_feed_is_newest_50_and_escapes_markup(env):
    for n in range(55):
        await env.c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": f"Bulk <{n}> & \"q\"", "status": "published"})
    root = ET.fromstring((await env.c.get(f"{PUBLIC}/feed.xml")).content)
    items = root.findall("./channel/item")
    assert len(items) == 50 and items[0].findtext("title").startswith("Bulk <")


async def test_atom_feed(env):
    res = await env.c.get(f"{PUBLIC}/atom.xml")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/atom+xml")
    root = ET.fromstring(res.content)
    assert root.tag == f"{ATOM}feed"
    entries = root.findall(f"{ATOM}entry")
    assert [e.findtext(f"{ATOM}title") for e in entries] == ["Zeta article", "Public one"]
    e = entries[1]
    assert e.find(f"{ATOM}link").attrib["href"] == "https://ratebell.app/blog/public-one" and e.findtext(f"{ATOM}id") == "https://ratebell.app/blog/public-one"
    assert e.findtext(f"{ATOM}published").startswith("2026-12-14T10:00:00") and e.findtext(f"{ATOM}summary") == "First excerpt"
    assert e.find(f"{ATOM}author/{ATOM}name").text == "Ann"
    assert {c.attrib["term"] for c in e.findall(f"{ATOM}category")} == {"Guides", "x"}
    assert root.findtext(f"{ATOM}updated").endswith("Z")


async def test_sitemap(env):
    res = await env.c.get(f"{PUBLIC}/sitemap.xml")
    assert res.status_code == 200 and res.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(res.content)
    assert root.tag == f"{SITEMAP}urlset"
    urls = {u.findtext(f"{SITEMAP}loc"): u.findtext(f"{SITEMAP}lastmod") for u in root.findall(f"{SITEMAP}url")}
    assert set(urls) == {"https://ratebell.app/blog/public-one", "https://ratebell.app/blog/zeta-article"}
    assert all(v.endswith("Z") for v in urls.values())


async def test_links_fall_back_to_the_api_when_no_base_url_is_set():
    plugin = build_plugin("memory")
    async with client_of(plugin) as c:
        await c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Solo", "status": "published"})
        root = ET.fromstring((await c.get(f"{PUBLIC}/sitemap.xml")).content)
        assert root.find(f"{SITEMAP}url/{SITEMAP}loc").text == f"http://test{PUBLIC}/articles/solo"
