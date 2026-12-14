"""Content plugin: the importer's SSRF guard (private addresses, redirects, size), stale writes, restore rules, import jobs of
disabled sources, and the job filters' contract (states, 400, tags in search)."""

from __future__ import annotations

import asyncio
import http.server
import socket
import threading
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli_content import ContentError, importer
from qodalis_cli_content.importer import _blocked_address, default_fetcher, resolve_public
import ipaddress

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of, fixture_bytes
from .test_content_server import server


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fc00::1",
    "fd12:3456::1", "ff02::1", "::", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
])
def test_non_public_addresses_are_blocked(address):
    assert _blocked_address(ipaddress.ip_address(address))


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address):
    assert not _blocked_address(ipaddress.ip_address(address))


def test_a_host_resolving_to_a_private_address_is_refused_even_among_public_ones(monkeypatch):
    def fake(host, port, type=0):
        return [(2, 1, 6, "", ("8.8.8.8", port)), (2, 1, 6, "", ("10.0.0.5", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(ContentError, match="not a public address"):
        resolve_public("evil.example", 80, False)
    assert resolve_public("evil.example", 80, True) == "8.8.8.8"


class FeedServer:
    """A local HTTP server for the fetcher's tests: paths map to (status, headers, body)."""

    def __init__(self, routes: dict[str, tuple[int, dict[str, str], bytes]]) -> None:
        outer = routes

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                status, headers, body = outer.get(self.path, (404, {"Content-Type": "text/html"}, b"nope"))
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(5)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


RSS_BODY = fixture_bytes("rss.xml")
XML = {"Content-Type": "application/rss+xml"}


async def test_the_default_fetcher_refuses_loopback_unless_allowed_and_reads_feeds_when_allowed():
    routes = {"/feed": (200, XML, RSS_BODY)}
    with FeedServer(routes) as srv:
        with pytest.raises(ContentError, match="not a public address"):
            await default_fetcher(srv.url("/feed"))
        data = await default_fetcher(srv.url("/feed"), allow_private=True)
        assert bytes(data) == RSS_BODY and data.status == 200
        with pytest.raises(ContentError, match="http or https"):
            await default_fetcher("file:///etc/passwd", allow_private=True)


async def test_redirects_are_followed_by_hand_and_checked_at_every_hop(monkeypatch):
    routes: dict = {}
    with FeedServer(routes) as srv:
        routes["/a"] = (302, {"Location": "/b"}, b"")
        routes["/b"] = (301, {"Location": srv.url("/feed")}, b"")
        routes["/feed"] = (200, XML, RSS_BODY)
        routes["/loop"] = (302, {"Location": "/loop"}, b"")
        routes["/meta"] = (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b"")
        assert bytes(await default_fetcher(srv.url("/a"), allow_private=True)) == RSS_BODY
        with pytest.raises(ContentError, match="too many redirects"):
            await default_fetcher(srv.url("/loop"), allow_private=True)
        # A hop to a private address is refused although the first host was fine (here: allowed by name, blocked by address)
        real = importer.resolve_public

        def only_first_hop(host, port, allow):
            if host == "169.254.169.254":
                return real(host, port, False)
            return real(host, port, True)

        monkeypatch.setattr(importer, "resolve_public", only_first_hop)
        with pytest.raises(ContentError, match="not a public address"):
            await default_fetcher(srv.url("/meta"), allow_private=True)


async def test_error_texts_do_not_echo_the_body_and_the_size_is_capped(monkeypatch):
    secret = b"<html>internal admin page: password=hunter2</html>"
    routes = {"/404": (404, {"Content-Type": "text/html; charset=utf-8"}, secret), "/html": (200, {"Content-Type": "text/html"}, secret),
              "/big": (200, XML, b"<rss>" + b"x" * 5000 + b"</rss>")}
    with FeedServer(routes) as srv:
        with pytest.raises(ContentError) as err:
            await default_fetcher(srv.url("/404"), allow_private=True)
        assert err.value.message == "not a valid RSS/Atom feed (HTTP 404, content-type text/html)" and "hunter2" not in err.value.message
        monkeypatch.setattr(importer, "MAX_FEED_BYTES", 1000)
        with pytest.raises(ContentError, match="larger than 8 MB"):
            await default_fetcher(srv.url("/big"), allow_private=True)
        monkeypatch.undo()
        # Through a source: a 200 that is not a feed says where it came from, never what it said
        plugin = build_plugin("memory", Clock())
        plugin.importer.fetcher = lambda url, timeout: default_fetcher(url, timeout, allow_private=True)
        async with client_of(plugin, headers=EDITOR) as c:
            s = (await c.post(f"{ADMIN}/sources", json={"name": "x", "feedUrl": srv.url("/html")})).json()
            result = (await c.post(f"{ADMIN}/sources/{s['id']}/fetch")).json()
            assert result["error"] == "not a valid RSS/Atom feed (HTTP 200, content-type text/html)" and "hunter2" not in str(result)
            s2 = (await c.post(f"{ADMIN}/sources", json={"name": "y", "feedUrl": srv.url("/404")})).json()
            assert (await c.post(f"{ADMIN}/sources/{s2['id']}/fetch")).json()["error"] == "not a valid RSS/Atom feed (HTTP 404, content-type text/html)"


async def test_the_builder_default_refuses_private_feed_hosts_and_the_option_allows_them():
    routes = {"/feed": (200, XML, RSS_BODY)}
    with FeedServer(routes) as srv:
        for allow, expected in ((False, "not a public address"), (True, None)):
            from qodalis_cli_content import CliContentBuilder
            builder = CliContentBuilder().allow_private_feed_hosts(allow)
            plugin = builder.build()
            async with client_of(plugin, headers=EDITOR) as c:
                s = (await c.post(f"{ADMIN}/sources", json={"name": "L", "feedUrl": srv.url("/feed")})).json()
                result = (await c.post(f"{ADMIN}/sources/{s['id']}/fetch")).json()
                if expected:
                    assert expected in result["error"]
                else:
                    assert result["added"] == 2


# -- concurrency, restore, case ------------------------------------------------------------------------------------------


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock = Clock()
    plugin = build_plugin(request.param, clock)
    async with client_of(plugin, headers=EDITOR) as client:
        yield type("Env", (), {"plugin": plugin, "clock": clock, "c": client})


async def test_a_stale_write_is_refused_by_the_store_and_the_scheduler_skips_it(env):
    a = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Race", "status": "scheduled",
                                                      "publishAt": "2026-12-14T10:30:00Z"})).json()
    store = env.plugin.service.store
    loaded = await store.get_article(a["id"])
    # Someone edits between the load and the write
    assert (await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"body": "edited"})).status_code == 200
    loaded["revision"] += 1
    with pytest.raises(ContentError) as err:
        await store.save_article(loaded, expected_revision=1)
    assert err.value.status == 409 and err.value.field == "revision"
    assert (await store.get_article(a["id"]))["body"] == "edited"
    # The service's update with a stale revision in the body is 409 too; two writers from one load: one wins
    results = await asyncio.gather(*[env.c.put(f"{ADMIN}/articles/{a['id']}", json={"title": f"T{n}", "revision": 2}) for n in range(4)])
    assert sorted(r.status_code for r in results).count(200) == 1 and sorted(r.status_code for r in results).count(409) == 3
    # The scheduler: an article edited after it was read is skipped, not overwritten
    env.clock.advance(hours=1)
    original = store.due_scheduled

    async def due_then_edit(now):
        items = await original(now)
        await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"body": "edited again"})
        return items

    store.due_scheduled = due_then_edit  # type: ignore[method-assign]
    assert await env.plugin.service.publish_due() == 0
    store.due_scheduled = original  # type: ignore[method-assign]
    assert (await env.c.get(f"{ADMIN}/articles/{a['id']}")).json()["status"] == "scheduled"
    assert await env.plugin.service.publish_due() == 1


async def test_comment_count_updates_do_not_undo_an_edit(env):
    a = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Counted", "status": "published"})).json()
    store = env.plugin.service.store
    await store.set_comment_count(a["id"], 7)
    got = await store.get_article(a["id"])
    assert got["commentCount"] == 7 and got["title"] == "Counted" and got["revision"] == 1


async def test_restore_brings_back_content_but_keeps_status_and_schedule(env):
    a = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Old title", "body": "old", "tags": ["a"],
                                                      "terms": {"t": ["x"]}})).json()
    assert a["status"] == "draft"
    await env.c.put(f"{ADMIN}/articles/{a['id']}", json={"title": "New title", "body": "new", "tags": ["b"], "terms": {"t": ["y"]}, "status": "published"})
    published = (await env.c.get(f"{ADMIN}/articles/{a['id']}")).json()
    restored = (await env.c.post(f"{ADMIN}/articles/{a['id']}/revisions/1/restore")).json()
    assert restored["title"] == "Old title" and restored["body"] == "old" and restored["tags"] == ["a"] and restored["terms"] == {"t": ["x"]}
    assert restored["status"] == "published" and restored["publishedAt"] == published["publishedAt"] and restored["revision"] == 3
    snap = (await env.c.get(f"{ADMIN}/articles/{a['id']}/revisions/3")).json()
    assert set(snap) == {"revision", "createdAt", "createdBy", "snapshot"} and snap["createdBy"] == "id-ed"


async def test_slugs_and_source_urls_compare_case_sensitively_and_values_that_fit_the_columns(env):
    await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "x", "slug": "abc"})
    other = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "y", "slug": "abc"})
    assert other.status_code == 409
    one = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "l1", "sourceUrl": "https://e.com/Path"})
    two = await env.c.post(f"{ADMIN}/articles", json={"kind": "link", "title": "l2", "sourceUrl": "https://e.com/path"})
    assert one.status_code == 201 and two.status_code == 201
    # The tags are lowercase, a term keeps its first spelling
    a = (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "z", "tags": ["Tag", "TAG"], "terms": {"c": ["Md", "MD", "md"]}})).json()
    assert a["tags"] == ["tag"] and a["terms"] == {"c": ["Md"]}
    # CreatedBy fits its column whatever the user's name
    long_user = {"X-User": "u" * 150, "X-Perms": EDITOR["X-Perms"]}
    made = (await env.c.post(f"{ADMIN}/articles", headers=long_user, json={"kind": "article", "title": "long user"}))
    assert made.status_code == 201 and len(made.json()["createdBy"]) == 100
    ok = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "meta", "metaDescription": "m" * 1000})
    assert ok.status_code == 201
    assert (await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "meta", "metaDescription": "m" * 1001})).status_code == 400


async def test_an_author_email_up_to_320_characters_fits():
    plugin = build_plugin("sqlite", Clock())
    async with client_of(plugin, headers=EDITOR) as c:
        a = (await c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Mail", "status": "published"})).json()
        await c.put(f"{ADMIN}/settings", json={"allowGuests": True})
        email = "a" * 64 + "@" + "b" * 63 + "." + "c" * 63 + "." + "d" * 60 + ".com"
        assert len(email) <= 320
        res = await c.post(f"{PUBLIC}/articles/{a['slug']}/comments", headers={"X-User": ""}, json={"body": "x", "authorName": "G", "authorEmail": email})
        assert res.status_code == 201, res.text


# -- jobs ----------------------------------------------------------------------------------------------------------------


def test_the_import_job_of_a_disabled_source_is_paused_resumed_when_enabled_and_stopped_when_deleted():
    result, _, _, _ = server()
    with TestClient(result.app) as client:
        client.get(f"{ADMIN}/stats")

        def job(job_id: str):
            return {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}[job_id]

        client.post(f"{ADMIN}/sources", json={"id": "off", "name": "Off", "feedUrl": "https://e.com/f", "enabled": False})
        assert job("content-import:off")["status"] == "paused"
        client.put(f"{ADMIN}/sources/off", json={"enabled": True})
        assert job("content-import:off")["status"] != "paused"
        client.put(f"{ADMIN}/sources/off", json={"enabled": False})
        assert job("content-import:off")["status"] == "paused"
        client.put(f"{ADMIN}/sources/off", json={"enabled": True})
        client.delete(f"{ADMIN}/sources/off")
        assert "content-import:off" not in {j["id"] for j in client.get("/api/v1/qcli/jobs").json()}  # removed with its source


async def test_ids_are_uppercase_ulids_that_sort_by_creation(env):
    ids = [(await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": f"n{n}"})).json()["id"] for n in range(5)]
    assert all(len(i) == 26 and i == i.upper() for i in ids) and ids == sorted(ids)


# -- a plugin cannot open paths that are not its own --------------------------------------------------------------------


class _Plugin:
    def __init__(self, prefix: str, public: list[str], extra_prefix: str | None = None) -> None:
        from fastapi import APIRouter

        self.prefix = prefix
        self.router = APIRouter()
        self.extra_routers = [(extra_prefix or prefix + "/pub", APIRouter())]
        self.public_cli_routes = public


@pytest.mark.parametrize("extra,public", [
    ("/api/v1/qcli/fs", ["/api/v1/qcli/fs/*"]),
    ("/api/qcli/mcp", ["/api/qcli/mcp"]),
    ("/api/qcli/fs/evil", ["/api/qcli/fs/evil/*"]),
    ("/api/qcli/data-explorer/x", ["/api/qcli/data-explorer/x/*"]),
    ("/api/v1/qcli", ["/api/v1/qcli/*"]),
    ("/api/qcli", ["/api/qcli/*"]),
    ("/api/qcli/content/public/inner", ["/api/qcli/content/public/inner/*"]),  # inside another plugin's mount
    ("/api/qcli/content", ["/api/qcli/content/*"]),  # above another plugin's mount
    ("/api/v1/qcli/content/sub", ["/api/v1/qcli/content/sub/*"]),  # under the content admin API
    ("/api/qcli/other/public", ["/api/qcli/other/other-area/*"]),  # outside its own routes
    ("/api/qcli/other/public", ["/api/v1/qcli/execute"]),
    ("/api/qcli/other/public", ["/api/qcli/other/public/../../mcp"]),
    ("/other", ["/other/*"]),  # not under /api
])
def test_a_plugin_cannot_open_paths_under_the_cli_api_or_another_plugins_mount(extra, public):
    from qodalis_cli import create_cli_server

    result = create_cli_server()
    result.mount_plugin(build_plugin("memory"))
    with pytest.raises(ValueError):
        result.mount_plugin(_Plugin("/api/v1/qcli/other", public, extra))


def test_a_plugin_may_open_its_own_extra_router_paths():
    from qodalis_cli import create_cli_server

    result = create_cli_server()
    result.mount_plugin(build_plugin("memory"))
    result.mount_plugin(_Plugin("/api/v1/qcli/other", ["/api/qcli/other/public/*", "/api/qcli/other/public/health"], "/api/qcli/other/public"))
    assert "/api/qcli/other/public/*" in result.public_cli_routes
