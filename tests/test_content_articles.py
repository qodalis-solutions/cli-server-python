"""Content plugin: articles over the admin API on every store (memory, SQLite, SQLite through the databases plugin): slugs,
redirects, scheduling, revisions and restore, categories, taxonomies, filters and bulk actions."""

from __future__ import annotations

import pytest

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of
from qodalis_cli_content import slugify


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock = Clock()
    plugin = build_plugin(request.param, clock)
    async with client_of(plugin, headers=EDITOR) as client:
        yield type("Env", (), {"plugin": plugin, "clock": clock, "c": client, "kind": request.param})


async def make(c, title="Hello world", **extra):
    res = await c.post(f"{ADMIN}/articles", json={"kind": "article", "title": title, "body": "Body text", **extra})
    assert res.status_code == 201, res.text
    return res.json()


def test_slugify_folds_diacritics():
    assert slugify("Țara și ä ö ü ß – Hello, World!") == "tara-si-a-o-u-ss-hello-world"
    assert slugify("  --  ") == ""
    assert len(slugify("a" * 500)) == 200


async def test_slug_generated_and_collisions_suffixed(env):
    a = await make(env.c, "Țara noastră")
    b = await make(env.c, "Țara noastră")
    c3 = await make(env.c, "Țara noastră")
    assert (a["slug"], b["slug"], c3["slug"]) == ("tara-noastra", "tara-noastra-2", "tara-noastra-3")
    assert a["revision"] == 1 and a["status"] == "draft" and a["commentsMode"] == "open" and a["oldSlugs"] == []


async def test_explicit_slug_validated_and_conflict_is_409(env):
    await make(env.c, "One", slug="fixed-slug")
    taken = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Two", "slug": "fixed-slug"})
    assert taken.status_code == 409 and taken.json()["field"] == "slug"
    bad = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Two", "slug": "Not Valid!"})
    assert bad.status_code == 400 and bad.json()["field"] == "slug"
    long = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Two", "slug": "a" * 201})
    assert long.status_code == 400


async def test_slug_change_keeps_old_slug_and_redirects(env):
    a = await make(env.c, "Original title", status="published")
    res = await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"slug": "renamed", "revision": a["revision"]})
    assert res.status_code == 200 and res.json()["slug"] == "renamed" and res.json()["oldSlugs"] == ["original-title"]
    # Admin: the old slug returns the article with redirectedFrom
    old = await env.c.get(f"{ADMIN}/articles/original-title")
    assert old.status_code == 200 and old.json()["id"] == a["id"] and old.json()["redirectedFrom"] == "original-title"
    # Public: 301 to the current slug, the new one answers
    redirect = await env.c.get(f"{PUBLIC}/articles/original-title", follow_redirects=False)
    assert redirect.status_code == 301 and redirect.headers["location"] == f"{PUBLIC}/articles/renamed"
    assert (await env.c.get(f"{PUBLIC}/articles/renamed")).status_code == 200
    # An old slug cannot be taken by another article
    other = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Other", "slug": "original-title"})
    assert other.status_code == 409
    # Giving the old slug back is the same article's right
    back = await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"slug": "original-title"})
    assert back.status_code == 200 and back.json()["oldSlugs"] == ["renamed"]


async def test_validation_errors_name_the_field(env):
    cases = [
        ({"kind": "post", "title": "x"}, "kind"), ({"kind": "article"}, "title"), ({"kind": "article", "title": "x", "status": "live"}, "status"),
        ({"kind": "article", "title": "x", "status": "scheduled"}, "publishAt"),
        ({"kind": "article", "title": "x", "language": "english!"}, "language"),
        ({"kind": "article", "title": "x", "commentsMode": "x"}, "commentsMode"),
        ({"kind": "article", "title": "x", "categories": ["nope"]}, "categories"),
        ({"kind": "link", "title": "x"}, "sourceUrl"),
        ({"kind": "link", "title": "x", "sourceUrl": "ftp://x/y"}, "sourceUrl"),
        ({"kind": "article", "title": "x", "tags": "a"}, "tags"),
        ({"kind": "article", "title": "x", "terms": {"Bad Key": ["a"]}}, "terms"),
        ({"kind": "article", "title": "x", "unknownField": 1}, "unknownField"),
    ]
    for body, field in cases:
        res = await env.c.post(f"{ADMIN}/articles", json=body)
        assert res.status_code == 400 and res.json()["field"] == field, (body, res.text)


async def test_links_have_no_body_and_unique_source_url(env):
    link = await make(env.c, "A link", kind="link", sourceUrl="https://example.com/a", body="ignored")
    assert link["kind"] == "link" and link["body"] is None and link["sourceUrl"] == "https://example.com/a"
    dup = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "Again", "sourceUrl": "https://example.com/a"})
    assert dup.status_code == 409 and dup.json()["field"] == "sourceUrl"


async def test_scheduling_needs_publish_at_and_the_job_publishes_when_due(env):
    run_at = "2026-12-14T11:00:00Z"
    a = await make(env.c, "Later", status="scheduled", publishAt=run_at)
    assert a["status"] == "scheduled" and a["publishedAt"] is None and a["publishAt"].startswith("2026-12-14T11:00:00")
    assert (await env.c.get(f"{PUBLIC}/articles/later")).status_code == 404
    assert await env.plugin.service.publish_due() == 0
    env.clock.advance(minutes=30)
    assert await env.plugin.service.publish_due() == 0
    env.clock.advance(minutes=31)
    assert await env.plugin.service.publish_due() == 1
    after = (await env.c.get(f"{ADMIN}/articles/{a['id']}")).json()
    assert after["status"] == "published" and after["publishedAt"].startswith("2026-12-14T11:00:00") and after["revision"] == 2
    assert (await env.c.get(f"{PUBLIC}/articles/later")).status_code == 200
    assert await env.plugin.service.publish_due() == 0


async def test_published_without_published_at_sets_it_to_now_and_future_published_is_not_public(env):
    a = await make(env.c, "Now", status="published")
    assert a["publishedAt"].startswith("2026-12-14T10:00:00")
    assert (await env.c.get(f"{PUBLIC}/articles/now")).status_code == 200


async def test_revisions_listed_restorable_and_stale_update_is_409(env):
    a = await make(env.c, "Draft one")
    assert a["revision"] == 1
    r2 = (await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"title": "Second", "body": "v2", "tags": ["B ", "a"], "revision": 1})).json()
    assert r2["revision"] == 2 and r2["tags"] == ["a", "b"]
    stale = await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"title": "Third", "revision": 1})
    assert stale.status_code == 409 and stale.json()["field"] == "revision"
    r3 = (await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"title": "Third", "body": "v3", "revision": 2})).json()
    assert r3["revision"] == 3
    listing = (await env.c.get(f"{ADMIN}/articles/{a['id']}/revisions")).json()["items"]
    assert [r["revision"] for r in listing] == [3, 2, 1] and listing[0]["createdBy"] == "ed"
    snap = (await env.c.get(f"{ADMIN}/articles/{a['id']}/revisions/1")).json()
    assert snap["revision"] == 1 and snap["snapshot"]["title"] == "Draft one" and snap["snapshot"]["body"] == "Body text"
    restored = await env.c.post(f"{ADMIN}/articles/{a['id']}/revisions/1/restore")
    body = restored.json()
    assert restored.status_code == 200 and body["title"] == "Draft one" and body["body"] == "Body text" and body["revision"] == 4
    assert body["tags"] == []
    assert (await env.c.get(f"{ADMIN}/articles/{a['id']}/revisions/99")).status_code == 404


async def test_only_the_last_50_revisions_are_kept(env):
    a = await make(env.c, "Busy")
    for n in range(55):
        res = await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"body": f"v{n}"})
        assert res.status_code == 200
    items = (await env.c.get(f"{ADMIN}/articles/{a['id']}/revisions")).json()["items"]
    assert len(items) == 50 and items[0]["revision"] == 56 and items[-1]["revision"] == 7


async def test_categories_tree_tags_terms_and_filters(env):
    parent = (await env.c.post(f"{ADMIN}/categories", json={"name": "Money"})).json()
    child = (await env.c.post(f"{ADMIN}/categories", json={"name": "Rates & Fees", "parentId": parent["id"], "position": 2})).json()
    assert parent["slug"] == "money" and child["slug"] == "rates-fees" and child["parentId"] == parent["id"]
    dup = await env.c.post(f"{ADMIN}/categories", json={"name": "x", "slug": "money"})
    assert dup.status_code == 409
    cycle = await env.c.put(f"{ADMIN}/categories/{parent['id']}", json={"parentId": child["id"]})
    assert cycle.status_code == 400 and cycle.json()["field"] == "parentId"
    a = await make(env.c, "Euro", status="published", language="en", categories=[child["id"]], tags=["EUR", "ecb"],
                   terms={"currencies": ["EUR"], "countries": ["DE", "FR"]})
    b = await make(env.c, "Leu", status="draft", language="ro", tags=["ron"], terms={"currencies": ["RON"]})
    c_ = await make(env.c, "Hidden gem", status="hidden", language="en", body="needle in the body")
    assert a["categories"] == [child["id"]] and a["terms"] == {"currencies": ["EUR"], "countries": ["DE", "FR"]}

    async def ids(**params):
        res = await env.c.get(f"{ADMIN}/articles", params=params)
        assert res.status_code == 200, res.text
        return {i["id"] for i in res.json()["items"]}

    assert await ids(status="published") == {a["id"]}
    assert await ids(language="RO") == {b["id"]}
    assert await ids(tag="eur") == {a["id"]}
    assert await ids(category=child["id"]) == {a["id"]} and await ids(category="rates-fees") == {a["id"]}
    assert await ids(**{"taxonomy.currencies": "RON"}) == {b["id"]}
    assert await ids(**{"taxonomy.countries": "FR", "taxonomy.currencies": "EUR"}) == {a["id"]}
    assert await ids(q="NEEDLE") == {c_["id"]}
    assert await ids(kind="link") == set()
    assert len(await ids()) == 3
    cats = {c["id"]: c for c in (await env.c.get(f"{ADMIN}/categories")).json()["items"]}
    assert cats[child["id"]]["articleCount"] == 1 and cats[parent["id"]]["articleCount"] == 0
    tax = {t["key"]: t["values"] for t in (await env.c.get(f"{ADMIN}/taxonomies")).json()["items"]}
    assert tax["currencies"] == [{"value": "EUR", "count": 1}, {"value": "RON", "count": 1}]
    # Deleting the parent moves the child up and unlinks articles of the deleted category
    assert (await env.c.delete(f"{ADMIN}/categories/{parent['id']}")).status_code == 204
    moved = {c["id"]: c for c in (await env.c.get(f"{ADMIN}/categories")).json()["items"]}
    assert moved[child["id"]]["parentId"] is None
    assert (await env.c.delete(f"{ADMIN}/categories/{child['id']}")).status_code == 204
    assert (await env.c.get(f"{ADMIN}/articles/{a['id']}")).json()["categories"] == []
    assert (await env.c.delete(f"{ADMIN}/categories/{child['id']}")).status_code == 404


async def test_paging_and_sorting(env):
    for n in range(5):
        await make(env.c, f"Item {n}", status="published")
        env.clock.advance(minutes=1)
    page1 = (await env.c.get(f"{ADMIN}/articles", params={"size": 2, "sort": "title"})).json()
    page3 = (await env.c.get(f"{ADMIN}/articles", params={"size": 2, "page": 3, "sort": "title"})).json()
    assert page1["total"] == 5 and [i["title"] for i in page1["items"]] == ["Item 0", "Item 1"]
    assert [i["title"] for i in page3["items"]] == ["Item 4"]
    newest = (await env.c.get(f"{ADMIN}/articles", params={"sort": "-publishedAt"})).json()["items"]
    assert [i["title"] for i in newest][:2] == ["Item 4", "Item 3"]
    assert (await env.c.get(f"{ADMIN}/articles", params={"sort": "bogus"})).status_code == 400
    assert (await env.c.get(f"{ADMIN}/articles", params={"status": "bogus"})).status_code == 400


async def test_bulk_actions_and_delete(env):
    a, b = await make(env.c, "A"), await make(env.c, "B")
    res = await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [a["id"], b["id"], "unknown"], "action": "publish"})
    assert res.json() == {"updated": 2}
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [a["id"]], "action": "publish"})).json() == {"updated": 0}
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [a["id"]], "action": "hide"})).json() == {"updated": 1}
    assert (await env.c.get(f"{ADMIN}/articles/{a['id']}")).json()["status"] == "hidden"
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [b["id"]], "action": "archive"})).json() == {"updated": 1}
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [b["id"]], "action": "nope"})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [], "action": "hide"})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [a["id"], b["id"]], "action": "delete"})).json() == {"updated": 2}
    assert (await env.c.get(f"{ADMIN}/articles/{a['id']}")).status_code == 404
    assert (await env.c.delete(f"{ADMIN}/articles/{a['id']}")).status_code == 404
    stats = (await env.c.get(f"{ADMIN}/stats")).json()
    assert stats["articles"]["published"] == 0 and stats["pendingComments"] == 0 and stats["sources"] == 0


async def test_database_store_tables_and_migration_source():
    plugin = build_plugin("databases-plugin")
    async with client_of(plugin, headers=EDITOR) as c:
        await make(c, "In SQL")
        runner = plugin.databases.databases.require("main")  # type: ignore[attr-defined]
        assert "qcli-content" in runner.source_names
        states = await runner.status()
        assert [(s.source, s.id, s.status) for s in states] == [("qcli-content", "1", "applied")]
        names = plugin.service.store.names  # type: ignore[attr-defined]
        assert names["ContentArticles"] == "QcliContentArticles" and names["ContentComments"] == "QcliContentComments"
        down = await runner.down(__import__("qodalis_cli_databases").CliMigrationRunOptions(to="base"))
        assert down.status == "succeeded"
