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
        assert any(e.data["kind"] == "article" for e in seen)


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


def test_a_comment_posted_by_a_reader_which_writes_no_audit_entry_drops_the_cached_public_answers():
    cli, plugin = make()
    with TestClient(cli.app) as c:
        article = c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Commented", "status": "published"}).json()
        c.put(f"{CONTENT_PREFIX}/settings", json={"allowGuests": True})
        listing = f"{CONTENT_PUBLIC_PREFIX}/articles"
        c.get(listing)
        assert c.get(listing).headers["x-cache"] == "HIT"
        posted = c.post(f"{CONTENT_PUBLIC_PREFIX}/articles/{article['slug']}/comments", json={"body": "hello", "authorName": "Ann"})
        assert posted.status_code == 201
        assert c.get(listing).headers["x-cache"] == "MISS"


def test_a_cache_hit_carries_the_cors_headers_of_the_server_the_response_cache_sits_inside_cors_and_authentication():
    from qodalis_cli import CliServerOptions

    plugin = CliContentBuilder().use_store(MemoryContentStore()).build()
    cli = create_cli_server(CliServerOptions(allowed_origins=["https://site.example"]))
    cli.mount_plugin(plugin)
    cli.cache.attach_bus(cli.event_bus)
    with TestClient(cli.app) as c:
        c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Hello", "status": "published"})
        url = f"{CONTENT_PUBLIC_PREFIX}/articles"
        headers = {"Origin": "https://site.example"}
        miss = c.get(url, headers=headers)
        hit = c.get(url, headers=headers)
        assert miss.headers["access-control-allow-origin"] == "https://site.example"
        assert hit.headers["x-cache"] == "HIT" and hit.headers["access-control-allow-origin"] == "https://site.example"


def test_the_cache_key_uses_the_forwarded_host_only_when_the_proxy_is_trusted():
    from qodalis_cli_server_abstractions import CliResponseCacheMiddleware

    class App:
        class state:
            qcli_trust_proxy = True

    scope = {"app": App}
    headers = {"host": "internal:8080", "x-forwarded-host": "site.example, other"}
    assert CliResponseCacheMiddleware.request_host(scope, headers) == "site.example"
    App.state.qcli_trust_proxy = False
    assert CliResponseCacheMiddleware.request_host(scope, headers) == "internal"


async def test_an_answer_that_will_not_be_stored_is_streamed_at_once_not_held_until_its_end():
    import asyncio

    from qodalis_cli_server_abstractions import CliResponseCacheMiddleware
    from qodalis_cli_server_abstractions.cache import MemoryCacheStore
    from qodalis_cli.cache import CliCache

    release = asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": b"data: 1\n\n", "more_body": True})
        await release.wait()
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    sent: list = []

    async def send(message):
        sent.append(message)

    cache = CliCache(MemoryCacheStore())
    middleware = CliResponseCacheMiddleware(app, cache=cache, ttl=60)
    scope = {"type": "http", "method": "GET", "path": "/events", "raw_path": b"/events", "query_string": b"", "headers": [(b"host", b"h")]}
    task = asyncio.ensure_future(middleware(scope, None, send))
    await asyncio.sleep(0.05)
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]  # before the answer ended
    release.set()
    await task


def test_without_trust_proxy_a_forwarded_host_selects_and_poisons_nothing():
    cli, plugin = make()
    with TestClient(cli.app) as c:
        c.post(f"{CONTENT_PREFIX}/articles", json={"kind": "article", "title": "Hello", "status": "published"})
        url = f"{CONTENT_PUBLIC_PREFIX}/articles"
        assert cli.app.state.qcli_trust_proxy is False
        assert c.get(url).headers["x-cache"] == "MISS"
        # the forged forwarded host is not the key's host: the answer for the real Host is a hit, and nothing is stored under the forged one
        forged = c.get(url, headers={"X-Forwarded-Host": "evil.example"})
        assert forged.status_code == 200 and forged.headers["x-cache"] == "HIT"
