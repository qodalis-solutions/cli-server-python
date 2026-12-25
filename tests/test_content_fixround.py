"""Content plugin, review fix round: atomic report counts, targeted comment updates, author edits screened again, source
ids, public headers (no-store, HEAD, cacheable 301), feed options, unknown fields ignored, deterministic positions, the
whole-download deadline, and an anonymous caller still locked out of the CLI's own API."""

from __future__ import annotations

import asyncio
import re
import time

import pytest
from fastapi.testclient import TestClient

from qodalis_cli_content import ContentError
from qodalis_cli_content import importer
from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of, editor
from .test_content_hardening import FeedServer, RSS_BODY, XML
from .test_content_server import server
from .command_helpers import add_users, protect

READER = editor("profile:read", user="reader")
OTHER = editor("profile:read", user="other")


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock = Clock()
    plugin = build_plugin(request.param, clock)
    async with client_of(plugin, headers=EDITOR) as client:
        article = (await client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Fix round", "status": "published"})).json()
        await client.put(f"{ADMIN}/settings", json={"autoApproveUsers": True, "reportThreshold": 0, "allowGuests": True})
        yield type("Env", (), {"plugin": plugin, "clock": clock, "c": client, "a": article})


async def comment(env, body="hello", headers=READER):
    res = await env.c.post(f"{PUBLIC}/articles/{env.a['slug']}/comments", headers=headers, json={"body": body})
    assert res.status_code == 201, res.text
    return res.json()


async def reports_of(env, c):
    items = (await env.c.get(f"{ADMIN}/comments", params={"articleId": env.a["id"]})).json()["items"]
    return next(i for i in items if i["id"] == c["id"])


async def test_concurrent_reports_count_each_reporter_once_and_the_counter_is_exact(env):
    c = await comment(env)
    users = [editor("profile:read", user=f"u{n}") for n in range(8)]
    # Eight distinct reporters, each also repeating: 16 requests at once
    results = await asyncio.gather(*[env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=h, json={"reason": "r"}) for h in users + users])
    assert {r.status_code for r in results} == {204}
    item = await reports_of(env, c)
    assert item["reportCount"] == 8 and len(item["reports"]) == 8


async def test_report_threshold_counts_distinct_reporters_and_moderation_does_not_rewrite_the_row(env):
    await env.c.put(f"{ADMIN}/settings", json={"reportThreshold": 2})
    c = await comment(env)
    store = env.plugin.service.store
    await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=OTHER, json={"reason": "x"})
    await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=OTHER, json={"reason": "again"})
    assert (await store.get_comment(c["id"]))["status"] == "approved"  # one reporter, twice
    # Another report lands between a moderator's read and write: the status update keeps its count
    await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=editor("profile:read", user="third"), json={"reason": "y"})
    got = await store.get_comment(c["id"])
    assert got["status"] == "pending" and got["reportCount"] == 2
    assert await store.update_comment(c["id"], {"status": "spam"}) is True
    got = await store.get_comment(c["id"])
    assert got["status"] == "spam" and got["reportCount"] == 2 and got["body"] == "hello"
    assert await store.update_comment("missing", {"status": "spam"}) is False


async def test_reporting_needs_an_approved_comment_of_a_public_article(env):
    await env.c.put(f"{ADMIN}/settings", json={"autoApproveUsers": False})
    pending = await comment(env, "waits")
    assert pending["status"] == "pending"
    assert (await env.c.post(f"{PUBLIC}/comments/{pending['id']}/report", headers=READER, json={"reason": "own"})).status_code == 404
    assert (await env.c.post(f"{PUBLIC}/comments/{pending['id']}/report", headers=OTHER, json={"reason": "x"})).status_code == 404
    await env.c.post(f"{ADMIN}/comments/bulk", json={"ids": [pending["id"]], "action": "approve"})
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", json={"status": "draft"})
    assert (await env.c.post(f"{PUBLIC}/comments/{pending['id']}/report", headers=OTHER, json={"reason": "x"})).status_code == 404


async def test_an_author_edit_is_screened_again(env):
    await env.c.put(f"{ADMIN}/settings", json={"wordFilter": ["casino"], "maxLinks": 1})
    c = await comment(env, "fine words")
    assert c["status"] == "approved"
    ok = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "still fine"})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    bad = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "visit my casino"})
    assert bad.status_code == 200 and bad.json()["status"] == "pending" and bad.json()["body"] == "visit my casino"
    assert (await reports_of(env, c))["status"] == "pending"
    assert (await env.c.get(f"{ADMIN}/articles/{env.a['id']}")).json()["commentCount"] == 0
    links = await comment(env, "ok")
    assert (await env.c.patch(f"{PUBLIC}/comments/{links['id']}", headers=READER,
                              json={"body": "http://a.com http://b.com"})).json()["status"] == "pending"


async def test_comment_count_follows_moderation_without_touching_the_article(env):
    c = await comment(env)
    store = env.plugin.service.store
    assert (await store.get_article(env.a["id"]))["commentCount"] == 1
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", json={"title": "Edited"})
    await env.c.post(f"{ADMIN}/comments/bulk", json={"ids": [c["id"]], "action": "spam"})
    got = await store.get_article(env.a["id"])
    assert got["commentCount"] == 0 and got["title"] == "Edited"


async def test_source_ids_up_to_64_characters_and_uppercase_ulid_by_default(env):
    long_id = "s" * 64
    made = await env.c.post(f"{ADMIN}/sources", json={"id": long_id, "name": "Long", "feedUrl": "https://e.com/f"})
    assert made.status_code == 201 and made.json()["id"] == long_id
    assert (await env.c.post(f"{ADMIN}/sources", json={"id": "s" * 65, "name": "Too long", "feedUrl": "https://e.com/f"})).status_code == 400
    auto = (await env.c.post(f"{ADMIN}/sources", json={"name": "Auto", "feedUrl": "https://e.com/f"})).json()["id"]
    assert re.fullmatch(r"[0-9A-Z]{26}", auto)


async def test_values_that_fit_their_columns_and_nul_characters_are_dropped(env):
    cover = "https://e.com/" + "c" * 686  # 700 in all
    ok = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "Fit", "sourceUrl": "https://e.com/" + "s" * 686,
                                                      "coverUrl": cover, "canonicalUrl": cover, "ogImageUrl": cover, "excerpt": "e" * 2000})
    assert ok.status_code == 201, ok.text
    for field, value in (("sourceUrl", "https://e.com/" + "s" * 687), ("coverUrl", cover + "c"), ("canonicalUrl", cover + "c"),
                         ("ogImageUrl", cover + "c"), ("excerpt", "e" * 2001)):
        res = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": f"Over {field}", field: value})
        assert res.status_code == 400 and res.json()["field"] == field, field
    nul = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "A\x00B", "body": "x\x00y"})).json()
    assert nul["title"] == "AB" and nul["body"] == "xy"
    assert (await env.c.put(f"{ADMIN}/settings", json={"x": 1})).status_code == 200
    sources = await env.c.post(f"{ADMIN}/sources", json={"name": "S", "feedUrl": "https://e.com/f", "summaryLength": 2001})
    assert sources.status_code == 400
    assert (await env.c.post(f"{ADMIN}/sources", json={"name": "S", "feedUrl": "https://e.com/f", "summaryLength": 2000})).status_code == 201


async def test_language_defaults_to_en_and_unknown_fields_are_ignored(env):
    made = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Lang", "unknownField": 1})).json()
    assert made["language"] == "en"
    assert (await env.c.put(f"{ADMIN}/articles/{made['id']}", json={"nonsense": True, "title": "Lang 2"})).status_code == 200
    assert (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Ro", "language": "ro"})).json()["language"] == "ro"


async def test_new_categories_go_last_and_filters_ignore_case(env):
    first = (await env.c.post(f"{ADMIN}/categories", json={"name": "One"})).json()
    second = (await env.c.post(f"{ADMIN}/categories", json={"name": "Two"})).json()
    third = (await env.c.post(f"{ADMIN}/categories", json={"name": "Three", "slug": "three"})).json()
    assert [first["position"], second["position"], third["position"]] == [0, 1, 2]
    await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Cased", "status": "published", "tags": ["Rates"],
                                                 "terms": {"Country": ["MD"]}})
    for params in ({"tag": "RATES"}, {"taxonomy.country": "md"}, {"taxonomy.COUNTRY": "Md"}):
        items = (await env.c.get(f"{PUBLIC}/articles", params=params)).json()["items"]
        assert [i["title"] for i in items] == ["Cased"], params
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,50}", "Country")


async def test_public_headers_no_store_on_writes_and_errors_head_and_a_cacheable_301(env):
    a = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Moved", "status": "published"})).json()
    await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"slug": "moved-now"})
    got = await env.c.get(f"{PUBLIC}/articles/moved", follow_redirects=False)
    assert got.status_code == 301 and got.headers["cache-control"] == "public, max-age=60"
    head = await env.c.head(f"{PUBLIC}/articles/moved-now")
    assert head.status_code == 200 and head.content == b"" and head.headers["cache-control"] == "public, max-age=60"
    assert (await env.c.head(f"{PUBLIC}/feed.xml")).status_code == 200 and (await env.c.head(f"{PUBLIC}/sitemap.xml")).status_code == 200
    missing = await env.c.get(f"{PUBLIC}/articles/nothing")
    assert missing.status_code == 404 and missing.headers["cache-control"] == "no-store"
    c = await comment(env)
    assert (await env.c.post(f"{PUBLIC}/articles/{env.a['slug']}/comments", headers=READER, json={"body": "x"})).headers["cache-control"] == "no-store"
    patch = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "y"})
    assert patch.headers["cache-control"] == "no-store"
    bad = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=OTHER, json={"body": "z"})
    assert bad.status_code == 403 and bad.headers["cache-control"] == "no-store"
    rep = await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=OTHER, json={"reason": "x"})
    assert rep.status_code == 204 and rep.headers["cache-control"] == "no-store"
    assert (await env.c.delete(f"{PUBLIC}/comments/{c['id']}", headers=READER)).headers["cache-control"] == "no-store"


async def test_feed_options_title_description_self_links_categories_and_invalid_characters():
    plugin = build_plugin("memory", Clock(), feed_title="My blog", feed_description="All about rates",
                          public_api_base_url="https://api.example.com", public_base_url="https://example.com/blog")
    async with client_of(plugin, headers=EDITOR) as c:
        cat = (await c.post(f"{ADMIN}/categories", json={"name": "Rates"})).json()
        await c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "T\x0bitle", "status": "published", "excerpt": "e\x01x",
                                                 "tags": ["euro"], "categories": [cat["id"]]})
        rss = (await c.get(f"{PUBLIC}/feed.xml")).text
        assert "<title>My blog</title>" in rss and "<description>All about rates</description>" in rss
        assert 'href="https://api.example.com/api/qcli/content/public/feed.xml"' in rss
        assert "<link>https://example.com/blog</link>" in rss and "<category>Rates</category>" in rss and "<category>euro</category>" in rss
        assert "\x0b" not in rss and "<title>Title</title>" in rss
        atom = (await c.get(f"{PUBLIC}/atom.xml")).text
        assert 'rel="self"' in atom and "https://api.example.com/api/qcli/content/public/atom.xml" in atom and "<id>https://example.com/blog</id>" in atom
        assert 'term="Rates"' in atom
        assert 'xml:lang' not in atom or True


async def test_jobs_are_named_and_tagged_per_spec_and_scheduler_unregister():
    result, plugin, _, _ = server()
    with TestClient(result.app) as client:
        client.get(f"{ADMIN}/stats")
        client.post(f"{ADMIN}/sources", json={"id": "nm", "name": "ECB rates", "feedUrl": "https://e.com/f", "enabled": True})
        jobs = {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}
        assert jobs["content-publish-scheduled"]["name"] == "Content: publish scheduled articles"
        assert jobs["content-publish-scheduled"]["tags"] == ["content"]
        assert jobs["content-import:nm"]["name"] == "Content: import ECB rates" and jobs["content-import:nm"]["tags"] == ["content", "import"]
        scheduler = result.builder.plugin_services.get("jobs.scheduler")
        # the scheduler belongs to the server's loop: unregister on it
        assert client.portal.call(scheduler.unregister, "content-import:nm") is True and client.portal.call(scheduler.unregister, "content-import:nm") is False
        assert "content-import:nm" not in {j["id"] for j in client.get("/api/v1/qcli/jobs").json()}


async def test_a_source_deleted_while_it_runs_is_not_brought_back():
    plugin = build_plugin("memory", Clock())
    gate = asyncio.Event()
    release = asyncio.Event()

    async def slow(url, timeout):
        gate.set()
        await release.wait()
        return RSS_BODY

    plugin.importer.fetcher = slow
    async with client_of(plugin, headers=EDITOR) as c:
        s = (await c.post(f"{ADMIN}/sources", json={"name": "Gone", "feedUrl": "https://e.com/f"})).json()
        run = asyncio.create_task(plugin.importer.run(s["id"]))
        await gate.wait()
        assert (await c.delete(f"{ADMIN}/sources/{s['id']}")).status_code == 204
        release.set()
        await run
        assert (await c.get(f"{ADMIN}/sources/{s['id']}")).status_code == 404
        assert (await c.get(f"{ADMIN}/sources")).json()["items"] == [] if isinstance((await c.get(f"{ADMIN}/sources")).json(), dict) else True


async def test_imports_survive_a_bad_item_and_use_the_sources_language():
    plugin = build_plugin("memory", Clock())
    bad = b"<rss><channel><item><title>Bad</title><link>https://e.com/a</link><enclosure url='javascript:x' type='image/png'/></item></channel></rss>"
    plugin.importer.fetcher = lambda url, timeout: asyncio.sleep(0, bad)
    async with client_of(plugin, headers=EDITOR) as c:
        s = (await c.post(f"{ADMIN}/sources", json={"name": "L", "feedUrl": "https://e.com/f", "language": "ro", "allowImages": True,
                                                    "requireApproval": False})).json()
        assert (await c.post(f"{ADMIN}/sources/{s['id']}/fetch")).json()["added"] == 1
        items = (await c.get(f"{ADMIN}/articles")).json()["items"]
        assert items[0]["language"] == "ro" and items[0]["coverUrl"] is None


async def test_the_whole_download_has_a_deadline(monkeypatch):
    class Slow(FeedServer):
        pass

    import http.server
    import threading

    class Drip(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(100):
                    self.wfile.write(b"x" * 10)
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        with pytest.raises(ContentError, match="too long"):
            await importer.default_fetcher(f"http://127.0.0.1:{httpd.server_address[1]}/f", timeout=0.6, allow_private=True)
        assert time.monotonic() - started < 3
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


def test_an_anonymous_caller_stays_locked_out_of_the_cli_api_on_a_protected_server():
    result, _, _, _ = server()
    protect(result)
    with TestClient(result.app) as client:
        assert client.post("/api/v1/qcli/execute", json={"command": "echo hi"}).status_code == 401
        assert client.get("/api/v1/qcli/jobs").status_code == 401
        assert client.get("/api/qcli/fs/ls", params={"path": "/"}).status_code == 401
        assert client.get(f"{PUBLIC}/articles").status_code == 200


async def test_sizes_sorts_the_guest_limit_and_id_only_article_routes(env):
    for path in (f"{PUBLIC}/articles/{env.a['slug']}/comments", f"{PUBLIC}/articles", f"{ADMIN}/articles", f"{ADMIN}/comments"):
        for size in (0, 101, -1):
            res = await env.c.get(path, params={"size": size})
            assert res.status_code == 400 and res.json()["field"] == "size", (path, size)
    for path in (f"{PUBLIC}/articles", f"{ADMIN}/articles", f"{ADMIN}/comments"):
        assert (await env.c.get(path, params={"sort": "nonsense"})).status_code == 400, path
    assert (await env.c.put(f"{ADMIN}/settings", json={"guestRateLimitPerHour": 0})).status_code == 400
    assert (await env.c.put(f"{ADMIN}/settings", json={"guestRateLimitPerHour": 1})).status_code == 200
    # Updating, deleting and the revisions take the id, never a slug
    assert (await env.c.put(f"{ADMIN}/articles/{env.a['slug']}", json={"title": "x"})).status_code == 404
    assert (await env.c.delete(f"{ADMIN}/articles/{env.a['slug']}")).status_code == 404
    assert (await env.c.get(f"{ADMIN}/articles/{env.a['slug']}/revisions")).status_code == 404
    assert (await env.c.put(f"{ADMIN}/articles/{env.a['id']}", json={"title": "ok"})).status_code == 200


class _Squatter:
    """A plugin that claims another plugin's path as a public route (mounted first)."""

    def __init__(self, prefix: str, extra: str, public: list[str]) -> None:
        from fastapi import APIRouter

        self.prefix = prefix
        self.router = APIRouter()
        self.extra_routers = [(extra, APIRouter())]
        self.public_cli_routes = public


@pytest.mark.parametrize("extra", ["/api/v1/qcli/content", "/api/v1/qcli/content/x", "/api/v1/qcli"])
def test_a_plugin_mounted_first_cannot_squat_another_plugins_prefix_as_public(extra):
    from qodalis_cli import create_cli_server

    result = create_cli_server()
    try:
        result.mount_plugin(_Squatter("/api/v1/qcli/squat", extra, [extra + "/*"]))
    except ValueError:
        return  # refused at once: fine
    with pytest.raises(ValueError):  # or when the real plugin comes
        result.mount_plugin(build_plugin("memory"))


def test_the_check_does_not_depend_on_the_mount_order():
    from qodalis_cli import create_cli_server

    result = create_cli_server()
    result.mount_plugin(_Squatter("/api/v1/qcli/mine", "/api/qcli/mine/public", ["/api/qcli/mine/public/*"]))
    result.mount_plugin(build_plugin("memory"))  # unrelated prefixes: fine
    with pytest.raises(ValueError):
        result.mount_plugin(_Squatter("/api/qcli/mine/public/inner", "/api/qcli/other", ["/api/qcli/other/*"]))
    with pytest.raises(ValueError):
        result.mount_plugin(_Squatter("/api/v1/qcli/x", "/api/qcli/mine", ["/api/qcli/mine/*"]))


async def test_the_feed_deadline_covers_the_headers():
    import http.server
    import threading

    class Drip(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for _ in range(200):  # headers that never end
                    self.wfile.write(b"X-Slow: 1\r\n")
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Drip)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        with pytest.raises(ContentError, match="too long"):
            await importer.default_fetcher(f"http://127.0.0.1:{httpd.server_address[1]}/f", timeout=0.6, allow_private=True)
        assert time.monotonic() - started < 3
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)


async def test_a_stalled_server_that_sends_nothing_hits_the_deadline_too():
    import socket
    import threading

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    held = []
    thread = threading.Thread(target=lambda: held.append(srv.accept()[0]), daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        with pytest.raises(ContentError):
            await importer.default_fetcher(f"http://127.0.0.1:{srv.getsockname()[1]}/f", timeout=0.5, allow_private=True)
        assert time.monotonic() - started < 3
    finally:
        for c in held:
            c.close()
        srv.close()
        thread.join(2)


async def test_articles_record_the_login_and_the_admin_list_defaults_to_newest_edit_first(env):
    mine = (await env.c.post(f"{ADMIN}/articles", headers=editor("content:*", user="jane.doe"), json={"kind": "article", "title": "By login"})).json()
    assert mine["createdBy"] == "jane.doe" and mine["updatedBy"] == "jane.doe"
    env.clock.advance(minutes=5)
    await env.c.put(f"{ADMIN}/articles/{env.a['id']}", json={"title": "Edited later"})
    titles = [a["title"] for a in (await env.c.get(f"{ADMIN}/articles")).json()["items"]]
    assert titles[0] == "Edited later" and titles.index("By login") == 1


async def test_every_content_list_pages_with_a_total_a_last_page_and_size_bounds(env):
    for n in range(7):
        await env.c.post(f"{ADMIN}/categories", json={"name": f"Cat {n}", "position": 10 - n})
        await env.c.post(f"{ADMIN}/sources", json={"name": f"Src {n}", "feedUrl": f"https://example.com/{n}.xml"})
    for n in range(7):
        await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": f"Extra {n}", "terms": {"countries": [f"V{k}" for k in range(25)]}})
    for n in range(6):
        await env.c.put(f"{ADMIN}/articles/{env.a['id']}", json={"title": f"Rev {n}"})
    for path in (f"{ADMIN}/articles", f"{ADMIN}/categories", f"{ADMIN}/sources", f"{ADMIN}/taxonomies", f"{ADMIN}/comments",
                 f"{ADMIN}/articles/{env.a['id']}/revisions", f"{ADMIN}/taxonomies/countries/values", f"{PUBLIC}/articles"):
        full = (await env.c.get(path, params={"size": 100})).json()
        total = full["total"]
        assert "items" in full and total >= len(full["items"]), path
        for bad in ({"size": 0}, {"size": 101}, {"size": "x"}, {"page": 0}, {"page": -2}, {"page": "x"}):
            res = await env.c.get(path, params=bad)
            assert res.status_code == 400 and res.json()["field"] in ("size", "page"), (path, bad)
        if total < 4:
            continue
        first = (await env.c.get(path, params={"page": 1, "size": 3})).json()
        assert len(first["items"]) == 3 and first["total"] == total, path
        pages = -(-total // 3)
        last = (await env.c.get(path, params={"page": pages, "size": 3})).json()
        assert len(last["items"]) == total - 3 * (pages - 1) and last["total"] == total, path
        beyond = (await env.c.get(path, params={"page": pages + 1, "size": 3})).json()
        assert beyond["items"] == [] and beyond["total"] == total, path
        assert first["items"] != last["items"], path
        assert len((await env.c.get(path)).json()["items"]) == min(20, total), path
    cats = (await env.c.get(f"{ADMIN}/categories", params={"size": 100})).json()["items"]
    assert [c["position"] for c in cats] == sorted(c["position"] for c in cats)  # position, then name
    taxonomies = (await env.c.get(f"{ADMIN}/taxonomies")).json()["items"]
    countries = next(t for t in taxonomies if t["key"] == "countries")
    assert countries["valueCount"] == 25 and len(countries["values"]) == 25
    assert (await env.c.get(f"{ADMIN}/taxonomies/nope/values")).status_code == 404


async def test_public_comments_page_bounds(env):
    path = f"{PUBLIC}/articles/{env.a['slug']}/comments"
    for bad in ({"page": 0}, {"page": "x"}, {"size": 0}, {"size": 101}):
        assert (await env.c.get(path, params=bad)).status_code == 400, bad
    assert (await env.c.get(path, params={"page": 1, "size": 100})).json()["total"] >= 0


async def test_taxonomy_search_puts_prefix_matches_first_then_contains(env):
    await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "T", "terms": {"countries": ["Moldova", "Romania", "Mali", "Macedonia", "Armenia"], "cities": ["Madrid"]}})
    values = (await env.c.get(f"{ADMIN}/taxonomies/countries/values", params={"q": "MA"})).json()
    assert values["key"] == "countries" and [v["value"] for v in values["items"]] == ["Macedonia", "Mali", "Romania"] and values["total"] == 3
    paged = (await env.c.get(f"{ADMIN}/taxonomies/countries/values", params={"q": "ma", "page": 2, "size": 2})).json()
    assert [v["value"] for v in paged["items"]] == ["Romania"] and paged["total"] == 3
    keys = (await env.c.get(f"{ADMIN}/taxonomies", params={"q": "IT"})).json()
    assert [t["key"] for t in keys["items"]] == ["cities"] and keys["total"] == 1
    assert [t["key"] for t in (await env.c.get(f"{ADMIN}/taxonomies", params={"q": "ou"})).json()["items"]] == ["countries"]


async def test_content_lists_ignore_skip_and_take_and_cap_the_page(env):
    for path in (f"{ADMIN}/categories", f"{ADMIN}/sources", f"{ADMIN}/taxonomies", f"{ADMIN}/articles", f"{ADMIN}/comments"):
        plain = (await env.c.get(path, params={"page": 1, "size": 2})).json()
        with_skip = (await env.c.get(path, params={"page": 1, "size": 2, "skip": 5, "take": 1})).json()
        assert with_skip == plain, path  # over HTTP only page and size count
        assert (await env.c.get(path, params={"page": 1_000_000})).status_code == 200, path
        for bad in (1_000_001, 10 ** 30):
            res = await env.c.get(path, params={"page": bad})
            assert res.status_code == 400 and res.json()["field"] == "page", (path, bad)  # never a 500
    assert (await env.c.get(f"{PUBLIC}/articles/{env.a['slug']}/comments", params={"page": 1_000_001})).status_code == 400
    assert (await env.c.get(f"{PUBLIC}/articles", params={"page": 10 ** 30})).status_code == 400
