"""Content plugin: one article per address (canonical sourceUrl), in the importer and the admin API, on every store."""

from __future__ import annotations

import pytest

from qodalis_server_content import canonical_source_url

from .content_helpers import ADMIN, EDITOR, STORE_KINDS, Clock, Feeds, build_plugin, client_of

FEED = "https://ecb.example/feed.xml"


@pytest.mark.parametrize("url,expected", [
    ("http://example.com/a", "https://example.com/a"),
    ("https://www.ecb.europa.eu//press/x", "https://www.ecb.europa.eu/press/x"),
    ("https://Example.COM/A", "https://example.com/A"),
    ("https://example.com:443/a", "https://example.com/a"),
    ("http://example.com:80/a", "https://example.com/a"),
    ("http://example.com:8080/a", "https://example.com:8080/a"),
    ("https://example.com/a#frag", "https://example.com/a"),
    ("https://example.com/a?x=1&y=//2", "https://example.com/a?x=1&y=//2"),
    ("https://example.com", "https://example.com/"),
    ("ftp://example.com//a", "ftp://example.com//a"),
    ("not a url", "not a url"),
])
def test_canonical_source_url(url, expected):
    assert canonical_source_url(url) == expected


def rss(*links: str) -> bytes:
    items = "".join(f"<item><title>Item {i}</title><link>{l}</link><pubDate>Mon, 14 Dec 2026 09:00:00 GMT</pubDate></item>"
                    for i, l in enumerate(links))
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>{items}</channel></rss>'.encode()


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock, feeds = Clock(), Feeds()
    plugin = build_plugin(request.param, clock, feeds)
    async with client_of(plugin, headers=EDITOR) as client:
        yield type("Env", (), {"plugin": plugin, "feeds": feeds, "c": client})


async def import_feed(env, *links):
    env.feeds.inline[FEED] = rss(*links)
    res = await env.c.post(f"{ADMIN}/sources", json={"name": "S", "feedUrl": FEED, "requireApproval": False})
    assert res.status_code == 201, res.text
    res = await env.c.post(f"{ADMIN}/sources/{res.json()['id']}/fetch")
    assert res.status_code == 200, res.text
    return res.json()


async def urls(env):
    return sorted(a["sourceUrl"] for a in (await env.c.get(f"{ADMIN}/articles")).json()["items"])


async def test_importer_stores_canonical_and_skips_twins(env):
    result = await import_feed(env, "https://ecb.example//press/a", "http://ecb.example/press/a", "http://ECB.example/press/b#x")
    assert result["added"] == 2 and result["skipped"] == 1
    assert await urls(env) == ["https://ecb.example/press/a", "https://ecb.example/press/b"]


async def test_importer_skips_twin_of_a_non_canonical_stored_article(env):
    svc = env.plugin.service
    created = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "Old", "sourceUrl": "https://ecb.example/press/x"})
    assert created.status_code == 201
    # a row from before canonical addresses: the stored address is rewritten to a raw one
    row = await svc.store.get_article(created.json()["id"])
    row["sourceUrl"] = "http://ecb.example//press/old"
    await svc.store.save_article(row)
    result = await import_feed(env, "https://ecb.example//press/old")
    assert result["added"] == 0 and result["skipped"] == 1


async def test_admin_create_and_update_use_canonical_urls_and_conflict(env):
    first = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "A", "sourceUrl": "http://Example.com//a#x"})
    assert first.status_code == 201 and first.json()["sourceUrl"] == "https://example.com/a"
    dup = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "B", "sourceUrl": "https://example.com/a"})
    assert dup.status_code == 409
    other = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "C", "sourceUrl": "https://example.com/c"})
    assert other.status_code == 201
    upd = await env.c.put(f"{ADMIN}/articles/{other.json()['id']}", json={"sourceUrl": "http://example.com//a"})
    assert upd.status_code == 409
