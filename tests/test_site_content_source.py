"""The content plugin as a data source of the site plugin (``site.sources:content``): the articles collection, the item row, and the cache drop on
``site:data-changed`` (port of Node's ``site-content-source.test.ts``; the HTTP layer of the site plugin is tested with the service layer)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server_content import CONTENT_PREFIX, QdContentBuilder
from qodalis_server_site.data import SiteData, SiteDataOptions, sources_of
from qodalis_server_site.memory_store import MemorySiteStore

KEYS = ["authors", "body", "categories", "coverUrl", "excerpt", "language", "publishedAt", "slug", "sourceUrl", "tags", "title"]


def make():
    cli = create_qd_server()
    plugin = QdContentBuilder().build()
    cli.mount_plugin(plugin)
    changes: list = []
    cli.event_bus.subscribe("site:data-changed", lambda e: changes.append(e.data))
    data = SiteData(SiteDataOptions(store=MemorySiteStore(), sources=sources_of(cli.builder.plugin_services), cache_seconds=lambda: 300))
    return cli, plugin, data, changes


def site(collections):
    return {"id": "S1", "dataCollections": collections}


def post(c, path, body):
    r = c.post(f"{CONTENT_PREFIX}{path}", json=body)
    assert r.status_code < 300, r.text
    return r.json()


def test_the_source_is_shared_and_offers_the_articles_collection():
    cli, _, data, _ = make()
    with TestClient(cli.app) as c:
        assert cli.builder.plugin_services.has("site.sources:content")
        offered = c.portal.call(data.offered, "S1")
        assert [(o.id, o.keyField) for o in offered] == [("content/articles", "slug")]
        assert [f["name"] for f in offered[0].fields] == ["title", "slug", "excerpt", "body", "coverUrl", "publishedAt", "authors", "categories", "tags", "language", "sourceUrl"]
        # a site sees it only when its list names it
        assert c.portal.call(data.allowed, site([])) == {}
        assert list(c.portal.call(data.allowed, site(["content/articles"]))) == ["content/articles"]


def test_rows_are_the_published_articles_newest_first_with_category_names_and_a_change_reaches_the_cache_through_the_event():
    cli, _, data, changes = make()
    with TestClient(cli.app) as c:
        category = post(c, "/categories", {"name": "Rates & FX"})
        first = post(c, "/articles", {"kind": "article", "title": "First", "body": "Hello **world**", "excerpt": "Ex", "status": "published", "tags": ["x"], "categories": [category["id"]]})
        post(c, "/articles", {"kind": "article", "title": "Draft one", "status": "draft"})
        s = site(["content/articles"])
        rows = c.portal.call(data.rows, s, "content/articles")["rows"]
        assert [r["title"] for r in rows] == ["First"]
        assert rows[0]["slug"] == first["slug"] and rows[0]["body"] == "Hello **world**" and rows[0]["excerpt"] == "Ex" and rows[0]["tags"] == ["x"]
        assert rows[0]["categories"] == ["Rates & FX"]
        assert sorted(rows[0]) == KEYS
        assert isinstance(rows[0]["publishedAt"], str) and rows[0]["publishedAt"].endswith("Z")
        # a change in content reaches the site's cache through site:data-changed
        post(c, "/articles", {"kind": "article", "title": "Second", "status": "published"})
        c.portal.call(asyncio.sleep, 0.05)
        assert {"source": "content", "collection": "articles"} in changes
        for event in changes:
            data.invalidate(event["source"], event.get("collection"))
        after = c.portal.call(data.rows, s, "content/articles")["rows"]
        assert sorted(r["title"] for r in after) == ["First", "Second"]
        # newest first
        assert [r["title"] for r in after][0] == "Second" or after[0]["publishedAt"] >= after[1]["publishedAt"]


def test_an_item_row_by_slug_only_for_a_published_article_and_the_old_slug_of_a_renamed_article_is_no_row():
    cli, _, data, _ = make()
    with TestClient(cli.app) as c:
        a = post(c, "/articles", {"kind": "article", "title": "Hello", "status": "published"})
        draft = post(c, "/articles", {"kind": "article", "title": "Secret", "status": "draft"})
        s = site(["content/articles"])
        assert c.portal.call(data.row, s, "content/articles", a["slug"])["title"] == "Hello"
        assert c.portal.call(data.row, s, "content/articles", draft["slug"]) is None
        assert c.portal.call(data.row, s, "content/articles", "nothing-here") is None
        r = c.put(f"{CONTENT_PREFIX}/articles/{a['id']}", json={"slug": "renamed"})
        assert r.status_code < 300, r.text
        data.invalidate()
        assert c.portal.call(data.row, s, "content/articles", "renamed")["title"] == "Hello"
        assert c.portal.call(data.row, s, "content/articles", a["slug"]) is None


def test_the_source_answers_nothing_for_another_collection():
    cli, _, _, _ = make()
    with TestClient(cli.app) as c:
        source = cli.builder.plugin_services.get("site.sources:content")
        assert c.portal.call(source.rows, "other", 10) == []
        assert c.portal.call(source.get, "other", "x") is None
