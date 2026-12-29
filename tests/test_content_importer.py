"""Content plugin: the feed importer on recorded RSS and Atom files (never the network), on every store."""

from __future__ import annotations

import pytest

from qodalis_server_content import ContentError, parse_feed

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, Feeds, build_plugin, client_of, fixture_bytes

RSS = "https://ecb.example/feed.xml"
ATOM = "https://bnr.example/atom.xml"
FILES = {RSS: "rss.xml", ATOM: "atom.xml", "https://dtd.example/feed.xml": "rss-dtd.xml"}


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock, feeds = Clock(), Feeds(FILES)
    plugin = build_plugin(request.param, clock, feeds)
    async with client_of(plugin, headers=EDITOR) as client:
        yield type("Env", (), {"plugin": plugin, "clock": clock, "feeds": feeds, "c": client})


async def add_source(env, **fields):
    body = {"name": "ECB", "feedUrl": RSS, "requireApproval": False, **fields}
    res = await env.c.post(f"{ADMIN}/sources", json=body)
    assert res.status_code == 201, res.text
    return res.json()


async def fetch(env, source):
    res = await env.c.post(f"{ADMIN}/sources/{source['id']}/fetch")
    assert res.status_code == 200, res.text
    return res.json()


async def articles(env, **params):
    return (await env.c.get(f"{ADMIN}/articles", params=params)).json()["items"]


def test_parse_rss_and_atom_fixtures():
    rss = parse_feed(fixture_bytes("rss.xml"))
    assert [i["link"] for i in rss] == ["https://ecb.example/press/2026-12-10-rates", "https://ecb.example/press/2026-12-11-notes", "",
                                       "https://ecb.example/press/2026-12-10-rates"]
    assert rss[0]["image"] == "https://ecb.example/img/rates.jpg" and rss[1]["image"] == "https://ecb.example/img/notes.png"
    assert rss[1]["date"].hour == 7 and rss[1]["date"].utcoffset().total_seconds() == 0  # 09:30 +02:00
    atom = parse_feed(fixture_bytes("atom.xml"))
    assert [i["link"] for i in atom] == ["https://bnr.example/news/1", "https://bnr.example/news/2"]
    assert atom[0]["date"].isoformat().startswith("2026-12-12T09:00:00") and atom[1]["date"].hour == 6
    assert "strengthened" in atom[0]["summary"] and atom[1]["summary"] == "Quarterly inflation report is out."


def test_feeds_with_a_dtd_or_entities_are_refused():
    with pytest.raises(ContentError, match="entities"):
        parse_feed(fixture_bytes("rss-dtd.xml"))
    # Whatever the encoding: a UTF-16 bomb is refused as well (a byte search would not see it)
    bomb = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE rss [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
            '<rss><channel><item><title>&b;</title></item></channel></rss>').encode("utf-16")
    with pytest.raises(ContentError, match="entities"):
        parse_feed(bomb)
    # A DOCTYPE alone (RSS 0.91 has one) is read past, never fetched
    ok = b'<?xml version="1.0"?><!DOCTYPE rss PUBLIC "-//Netscape Communications//DTD RSS 0.91//EN" "http://my.netscape.com/publish/formats/rss-0.91.dtd"><rss version="0.91"><channel><item><title>T</title><link>https://e.com/a</link></item></channel></rss>'
    assert parse_feed(ok)[0]["title"] == "T"
    # XML-invalid control characters are dropped, not fatal
    assert parse_feed(b'<rss><channel><item><title>A\x01B</title></item></channel></rss>')[0]["title"] == "AB"
    # Image URLs: http(s) only and at most 700 characters
    img = lambda u: parse_feed(f'<rss><channel><item><title>T</title><enclosure url="{u}" type="image/png"/></item></channel></rss>'.encode())[0]["image"]  # noqa: E731
    assert img("https://e.com/a.png") == "https://e.com/a.png" and img("javascript:alert(1)") is None and img("https://e.com/" + "a" * 700) is None
    with pytest.raises(ContentError, match="not a valid RSS/Atom feed"):
        parse_feed(b"<rss><channel>")
    with pytest.raises(ContentError, match="not a valid RSS/Atom feed"):
        parse_feed(b"<html><body/></html>")


async def test_rss_import_creates_published_links_with_source_fields(env):
    cats = (await env.c.post(f"{ADMIN}/categories", json={"name": "Rates"})).json()
    source = await add_source(env, language="en", terms={"currencies": ["EUR"]}, categories=[cats["id"]])
    assert source["enabled"] and source["requireApproval"] is False and source["summaryLength"] == 300 and source["intervalMinutes"] == 60
    result = await fetch(env, source)
    assert result == {"fetched": 4, "added": 2, "skipped": 2}
    items = await articles(env, source=source["id"], sort="title")
    assert len(items) == 2
    rates, notes = sorted(items, key=lambda i: i["sourceUrl"])  # not by title: collations order differently
    assert rates["kind"] == "link" and rates["status"] == "published" and rates["language"] == "en"
    assert rates["terms"] == {"currencies": ["EUR"]} and rates["categories"] == [cats["id"]]
    assert rates["sourceUrl"] == "https://ecb.example/press/2026-12-10-rates" and rates["publishedAt"].startswith("2026-12-10T12:00:00")
    assert rates["coverUrl"] is None  # images are off
    assert notes["slug"] == "tara-agypten-euro-notes"
    full = (await env.c.get(f"{ADMIN}/articles/{rates['id']}")).json()
    assert full["createdBy"] == f"importer:{source['id']}" and full["body"] is None and full["revision"] == 1
    assert "<" not in full["excerpt"] and full["excerpt"].startswith("The Governing Council decided to keep")
    listed = (await env.c.get(f"{ADMIN}/sources/{source['id']}")).json()
    assert listed["lastFetchedAt"].startswith("2026-12-14T10:00:00") and listed["lastError"] is None
    assert (await env.c.get(f"{ADMIN}/stats")).json()["lastImport"].startswith("2026-12-14T10:00:00")
    # Imported links are public
    pub = (await env.c.get(f"{PUBLIC}/articles")).json()
    assert pub["total"] == 2


async def test_second_fetch_dedupes_and_a_tombstone_is_never_reimported(env):
    source = await add_source(env)
    await fetch(env, source)
    again = await fetch(env, source)
    assert again == {"fetched": 4, "added": 0, "skipped": 4}
    rates = next(a for a in await articles(env) if a["sourceUrl"].endswith("rates"))
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [rates["id"]], "action": "hide"})).json() == {"updated": 1}
    assert (await fetch(env, source))["added"] == 0
    assert (await env.c.get(f"{PUBLIC}/articles")).json()["total"] == 1
    # Deleting it for good lets the importer bring it back
    assert (await env.c.delete(f"{ADMIN}/articles/{rates['id']}")).status_code == 204
    assert (await fetch(env, source)) == {"fetched": 4, "added": 1, "skipped": 3}


async def test_require_approval_imports_drafts(env):
    source = await add_source(env, requireApproval=True)
    assert (await fetch(env, source))["added"] == 2
    items = await articles(env)
    assert {a["status"] for a in items} == {"draft"}
    assert (await env.c.get(f"{PUBLIC}/articles")).json()["total"] == 0
    assert (await env.c.post(f"{ADMIN}/articles/bulk", json={"ids": [items[0]["id"]], "action": "publish"})).json() == {"updated": 1}
    assert (await env.c.get(f"{PUBLIC}/articles")).json()["total"] == 1


async def test_summary_is_cut_at_a_word_boundary_and_images_follow_the_flag(env):
    source = await add_source(env, summaryLength=40, allowImages=True)
    await fetch(env, source)
    rates = next(a for a in await articles(env) if a["sourceUrl"].endswith("rates"))
    assert rates["excerpt"] == "The Governing Council decided to keep…" and len(rates["excerpt"]) <= 41
    assert rates["coverUrl"] == "https://ecb.example/img/rates.jpg"
    notes = next(a for a in await articles(env) if a["sourceUrl"].endswith("notes"))
    assert notes["coverUrl"] == "https://ecb.example/img/notes.png" and notes["excerpt"] == "New banknotes."


async def test_atom_import(env):
    source = await add_source(env, name="BNR", feedUrl=ATOM, language="ro")
    assert await fetch(env, source) == {"fetched": 2, "added": 2, "skipped": 0}
    items = await articles(env, sort="title")
    assert [a["title"] for a in items] == ["Exchange rate update", "Inflation report"]
    assert items[0]["publishedAt"].startswith("2026-12-12T09:00:00") and items[1]["publishedAt"].startswith("2026-12-13T06:00:00")


async def test_failures_are_recorded_and_returned(env):
    source = await add_source(env, feedUrl="https://missing.example/feed.xml")
    result = await fetch(env, source)
    assert result["fetched"] == 0 and "no recorded feed" in result["error"]
    assert (await env.c.get(f"{ADMIN}/sources/{source['id']}")).json()["lastError"] == result["error"]
    dtd = await add_source(env, name="Evil", feedUrl="https://dtd.example/feed.xml")
    assert "entities" in (await fetch(env, dtd))["error"]
    # A later good fetch clears the error
    await env.c.put(f"{ADMIN}/sources/{source['id']}", json={"feedUrl": RSS})
    assert (await fetch(env, source)).get("error") is None
    assert (await env.c.get(f"{ADMIN}/sources/{source['id']}")).json()["lastError"] is None


async def test_non_http_urls_are_refused(env):
    for url in ("file:///etc/passwd", "ftp://x.example/feed", "javascript:alert(1)"):
        res = await env.c.post(f"{ADMIN}/sources", json={"name": "x", "feedUrl": url})
        assert res.status_code == 400 and res.json()["field"] == "feedUrl"
    # Even a source written straight to the store is refused at fetch time
    await env.plugin.service.store.save_source({"id": "raw", "name": "raw", "feedUrl": "file:///etc/passwd", "enabled": True,
                                                "requireApproval": False, "summaryLength": 300, "allowImages": False, "language": None,
                                                "terms": {}, "categories": [], "intervalMinutes": 60, "lastFetchedAt": None, "lastError": None})
    result = (await env.c.post(f"{ADMIN}/sources/raw/fetch")).json()
    assert "http" in result["error"] and env.feeds.calls == []


async def test_source_crud_validation(env):
    source = await add_source(env, id="ecb")
    assert source["id"] == "ecb"
    assert (await env.c.post(f"{ADMIN}/sources", json={"id": "ecb", "name": "x", "feedUrl": RSS})).status_code == 409
    for body, field in (({"summaryLength": 5}, "summaryLength"), ({"intervalMinutes": 0}, "intervalMinutes"), ({"enabled": "yes"}, "enabled"),
                        ({"categories": ["nope"]}, "categories"), ({"language": "!!"}, "language")):
        res = await env.c.put(f"{ADMIN}/sources/ecb", json=body)
        assert res.status_code == 400 and res.json()["field"] == field, body
    updated = (await env.c.put(f"{ADMIN}/sources/ecb", json={"enabled": False, "intervalMinutes": 15})).json()
    assert updated["enabled"] is False and updated["intervalMinutes"] == 15 and updated["feedUrl"] == RSS
    assert [s["id"] for s in (await env.c.get(f"{ADMIN}/sources")).json()["items"]] == ["ecb"]
    assert (await env.c.delete(f"{ADMIN}/sources/ecb")).status_code == 204
    assert (await env.c.get(f"{ADMIN}/sources/ecb")).status_code == 404
    assert (await env.c.post(f"{ADMIN}/sources/ecb/fetch")).status_code == 404


async def test_a_source_without_require_approval_defaults_to_true(env):
    res = await env.c.post(f"{ADMIN}/sources", json={"name": "Default", "feedUrl": RSS})
    assert res.json()["requireApproval"] is True
    assert (await env.c.post(f"{ADMIN}/sources/{res.json()['id']}/fetch")).json()["added"] == 2
    assert {a["status"] for a in await articles(env)} == {"draft"}


async def test_feed_url_up_to_2000_characters_and_terms_dedupe_ignoring_case(env):
    long_url = "https://example.com/feed?" + "q" * 1900
    assert (await env.c.post(f"{ADMIN}/sources", json={"name": "Long", "feedUrl": long_url})).status_code == 201
    assert (await env.c.post(f"{ADMIN}/sources", json={"name": "Too long", "feedUrl": "https://e.com/" + "q" * 2000})).status_code == 400
    src = (await env.c.post(f"{ADMIN}/sources", json={"name": "T", "feedUrl": RSS, "terms": {"countries": ["md", "MD", "Md", "RO"]}})).json()
    assert src["terms"] == {"countries": ["md", "RO"]}
