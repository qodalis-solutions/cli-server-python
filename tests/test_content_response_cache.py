"""The content plugin's public answers are cached (contract 12.1 and 13): a second read is a hit, a change anywhere drops them, credentials are never cached."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

from qodalis_cli import create_cli_server
from qodalis_cli_content import CONTENT_PREFIX, CONTENT_PUBLIC_PREFIX, CliContentBuilder, MemoryContentStore


def make(configure=None):
    builder = CliContentBuilder().set_store(MemoryContentStore()) if hasattr(CliContentBuilder(), "set_store") else CliContentBuilder()
    plugin = (configure(builder) or builder).build() if configure else builder.build()
    cli = create_cli_server()
    cli.mount_plugin(plugin)
    cli.cache.attach_bus(cli.event_bus)
    return cli, plugin


def test_public_answers_are_hits_until_a_change_drops_them_and_credentials_are_never_cached():
    cli, plugin = make()
    with TestClient(cli.app) as c:
        created = c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Hello", "status": "published"}).json()
        slug = created["slug"]
        url = f"{CONTENT_PUBLIC_PREFIX}/articles"
        assert c.get(url).headers["x-cache"] == "MISS"
        hit = c.get(url)
        assert hit.headers["x-cache"] == "HIT" and hit.json()["total"] == 1
        one = f"{url}/{slug}"
        assert c.get(one).headers["x-cache"] == "MISS" and c.get(one).headers["x-cache"] == "HIT"
        assert "x-cache" not in c.get(url, headers={"Authorization": "Bearer x"}).headers
        # a change drops every answer of this copy before it is reported done, and tells the other copies
        seen: list = []
        cli.event_bus.subscribe("content:changed", lambda e: seen.append(e))
        c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Second", "status": "published"})
        assert c.get(url).headers["x-cache"] == "MISS" and c.get(url).json()["total"] == 2
        assert c.get(one).headers["x-cache"] == "MISS"
        assert c.get(url).headers["x-cache"] == "HIT"
        c.portal.call(asyncio.sleep, 0.05)
        assert seen and seen[0].data["kind"] == "article"


def test_the_feeds_and_the_sitemap_hold_the_requests_own_address_unless_the_server_has_public_urls_without_them_they_are_no_store():
    def run(configure):
        cli, _ = make(configure)
        with TestClient(cli.app) as c:
            c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Hello", "status": "published"})
            out = {}
            for path in ("feed.xml", "atom.xml", "sitemap.xml"):
                c.get(f"{CONTENT_PUBLIC_PREFIX}/{path}")
                again = c.get(f"{CONTENT_PUBLIC_PREFIX}/{path}")
                out[path] = (again.headers["cache-control"], again.headers.get("x-cache"))
            return out

    without = run(None)
    assert all(v[0] == "no-store" and v[1] != "HIT" for v in without.values()), without
    with_urls = run(lambda b: b.public_base_url("https://example.com/blog").public_api_base_url("https://api.example.com"))
    assert all(v[0].startswith("public") and v[1] == "HIT" for v in with_urls.values()), with_urls
