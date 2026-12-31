"""Serving published sites at the server's root (port of the Node ``site-serve.test.ts``): choosing the site (prefix, host), 301/304/404,
headers, caching, fall-through.  The files are the ones of the fake of the engine in ``tests.site_helpers``."""

import re
import time

import pytest

from tests.site_helpers import Api, STORES, doc, fake_build_site, start_site

CSP = ("default-src 'none'; img-src 'self' data: https:; font-src 'self'; style-src 'self'; frame-src https://www.youtube-nocookie.com https://player.vimeo.com; "
       "form-action 'self'; base-uri 'none'; frame-ancestors 'self'")
HOSTS = ["a.example.com", "b.example.com", "c.example.com"]


def publish_named(a, site_id, pages=None, unpublish=None):
    """The client path with a 404 page that names the site (so a test can tell whose 404 it got)."""
    pages, unpublish = pages or [], unpublish or []
    res = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": unpublish})
    assert res.status_code == 200, res.text
    made = res.json()
    built = fake_build_site(made["bundle"])
    name = made["bundle"]["site"]["name"]
    files = [{**f, "content": f"<!doctype html><title>Page not found · {name}</title>"} if f["path"] == "/404" else f for f in built["files"]]
    res = a.post(f"/sites/{site_id}/versions", {"stamp": made["stamp"], "publish": pages, "unpublish": unpublish, "files": files, "routes": built["routes"]})
    assert res.status_code == 201, res.text
    return res.json()


def title_of(text):
    m = re.search(r"<title>([^<]*)</title>", text)
    return m.group(1) if m else None


@pytest.fixture(params=STORES)
def env(request):
    holder = {}

    def start(site_body=None, *, server=None, configure=None, publish_site=True):
        h = start_site(request.param, server=server if server is not None else {"allowed_hosts": HOSTS}, configure=configure, base_url="http://127.0.0.1")
        holder["h"] = h
        a = Api(h)
        site = a.site(**(site_body or {}))
        about = a.page(site["id"], title="About", document=doc(("b1", "About us")))
        if publish_site:
            publish_named(a, site["id"], [site["homePageId"], about["id"]])
        return h, a, site, about

    yield start
    if "h" in holder:
        holder["h"].dispose()


def test_serves_home_and_a_page_below_the_prefix_with_the_spec_headers(env):
    h, a, site, about = env()
    home = h.client.get("/demo")
    assert home.status_code == 200
    assert home.headers["content-type"] == "text/html; charset=utf-8"
    assert home.headers["content-security-policy"] == CSP
    assert home.headers["x-content-type-options"] == "nosniff"
    assert home.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert home.headers["cache-control"] == "public, max-age=60"
    assert re.fullmatch(r'"?[0-9a-f]+"?', home.headers["etag"])
    assert "<!doctype html>" in home.text
    page = h.client.get("/demo/about")
    assert page.status_code == 200
    assert "About us" in page.text


def test_serves_the_stylesheet_under_assets_as_immutable_and_text_css(env):
    h, a, site, about = env()
    html = h.client.get("/demo").text
    href = re.search(r'href="(/demo/assets/[^"]+\.css)"', html).group(1)
    css = h.client.get(href)
    assert css.status_code == 200
    assert re.match(r"^text/css", css.headers["content-type"])
    assert css.headers["cache-control"] == "public, max-age=31536000, immutable"
    # a file that is not a page is sandboxed with nothing loadable (the page that links it is not affected by the policy of the stylesheet's own response)
    assert css.headers["content-security-policy"] == "sandbox; default-src 'none'"


def test_serves_robots_txt_and_answers_head_without_a_body(env):
    h, a, site, about = env()
    robots = h.client.get("/demo/robots.txt")
    assert robots.status_code == 200
    assert re.match(r"^text/plain", robots.headers["content-type"])
    head = h.client.head("/demo/about")
    assert head.status_code == 200
    assert head.content == b""
    assert "text/html" in head.headers["content-type"]


def test_a_trailing_slash_is_a_301_to_the_path_without_it_with_the_query_kept(env):
    h, a, site, about = env()
    res = h.client.get("/demo/about/?x=1", follow_redirects=False)
    assert res.status_code == 301
    assert res.headers["location"] == "/demo/about?x=1"
    prefix = h.client.get("/demo/", follow_redirects=False)
    assert (prefix.status_code, prefix.headers["location"]) == (301, "/demo")


def test_if_none_match_with_the_etag_is_a_304_without_a_body(env):
    h, a, site, about = env()
    first = h.client.get("/demo/about")
    second = h.client.get("/demo/about", headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 304
    assert second.content == b""
    assert h.client.get("/demo/about", headers={"If-None-Match": '"other"'}).status_code == 200


def test_an_unknown_path_inside_the_site_is_the_version_404_page_with_the_headers(env):
    h, a, site, about = env()
    res = h.client.get("/demo/missing")
    assert res.status_code == 404
    assert "text/html" in res.headers["content-type"]
    assert res.headers["content-security-policy"] == CSP
    assert "<!doctype html>" in res.text
    assert h.client.get("/demo/assets/missing.css").status_code == 404


def test_a_redirect_is_a_301_with_the_prefix_an_external_target_is_kept_and_a_page_wins(env):
    h, a, site, about = env()
    a.put(f"/pages/{about['id']}", {"revision": 1, "slug": "team"})
    publish_named(a, site["id"], [about["id"]])
    old = h.client.get("/demo/about", follow_redirects=False)
    assert (old.status_code, old.headers["location"]) == (301, "/demo/team")
    a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/ext", "toPath": "https://example.com/x"})
    ext = h.client.get("/demo/ext", follow_redirects=False)
    assert (ext.status_code, ext.headers["location"]) == (301, "https://example.com/x")
    assert h.client.get("/demo/team").status_code == 200


def test_never_answers_paths_of_the_server(env):
    h, a, site, about = env({"pathPrefix": ""})
    for path in ["/api/qd/unknown", "/qd/unknown", "/ws/unknown"]:
        res = h.client.get(path)
        assert (path, res.headers.get("content-security-policy") == CSP) == (path, False)
    assert h.client.get("/").status_code == 200


def test_only_get_and_head_other_methods_go_on(env):
    h, a, site, about = env()
    res = h.client.post("/demo/about", json={})
    assert res.headers.get("content-security-policy") != CSP


def test_a_site_with_no_prefix_and_no_hosts_hands_unknown_paths_on_and_answers_its_own_404_when_no_route_serves_them(env):
    h, a, site, about = env({"pathPrefix": ""})

    @h.cli.app.get("/host-route")
    async def host_route():
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("host")

    assert h.client.get("/host-route").text == "host"
    assert h.client.get("/").status_code == 200
    assert h.client.get("/about").status_code == 200
    unknown = h.client.get("/nothing-here")
    assert [unknown.status_code, unknown.headers["content-security-policy"]] == [404, CSP]


def test_a_site_that_was_never_published_is_not_served(env):
    h, a, site, about = env(publish_site=False, server={})
    res = h.client.get("/demo")
    assert res.headers.get("content-security-policy") != CSP


def test_chooses_by_host_then_the_longest_prefix(env):
    h, a, _site, _about = env(publish_site=False)

    def mk(name, **body):
        site = a.site(name=name, **body)
        publish_named(a, site["id"], [site["homePageId"]])
        return site

    mk("Everywhere", pathPrefix="/shop")
    mk("Deep", pathPrefix="/shop/deep")
    mk("Root of A", pathPrefix="", hosts=["a.example.com"])
    mk("Root of B", pathPrefix="", hosts=["b.example.com"])

    def get(path, host):
        return h.client.get(path, headers={"host": host})

    # no site lists host C: the longest matching prefix wins
    assert title_of(get("/shop", "c.example.com").text) == "Everywhere"
    assert title_of(get("/shop/deep", "c.example.com").text) == "Deep"
    # the sites listing A and B win for their host whatever the prefix: /shop is no file of theirs, so it is their 404 page
    on_a = get("/shop", "a.example.com")
    assert (on_a.status_code, title_of(on_a.text)) == (404, "Page not found · Root of A")
    assert title_of(get("/", "a.example.com").text) == "Root of A"
    assert title_of(get("/", "b.example.com").text) == "Root of B"
    # a host that is not allowed is refused by a server without sign-in, before any site
    assert get("/shop", "unknown.example.org").status_code == 403


def test_a_host_only_site_answers_its_own_404_page_for_unknown_paths(env):
    h, a, _s, _p = env(publish_site=False, server={"allowed_hosts": ["a.example.com"]})
    site = a.site(name="Host site", pathPrefix="", hosts=["a.example.com"])
    publish_named(a, site["id"], [site["homePageId"]])
    res = h.client.get("/nothing", headers={"host": "a.example.com"})
    assert res.status_code == 404
    assert res.headers["content-security-policy"] == CSP


def test_cache_seconds_sets_cache_control_of_the_pages(env):
    h, a, site, about = env(publish_site=False, server={}, configure=lambda b: b.cache_seconds(5))
    publish_named(a, site["id"], [site["homePageId"]])
    assert h.client.get("/demo").headers["cache-control"] == "public, max-age=5"


class Counter:
    """Counts the calls of the store's routing table."""

    def __init__(self, store):
        self.calls = 0
        self.original = store.routing_table

        async def counted():
            self.calls += 1
            return await self.original()

        store.routing_table = counted


def test_the_routing_table_is_cached_for_5_seconds_and_dropped_on_every_write(env, monkeypatch):
    h, a, site, about = env()
    assert h.client.get("/demo/about").status_code == 200
    spy = Counter(h.plugin.service.store)
    h.client.get("/demo/about")
    h.client.get("/demo")
    assert spy.calls == 0
    # a write through the API drops the cache (the routing table is read again)
    a.put(f"/sites/{site['id']}", {"title": "Changed"})
    h.client.get("/demo/about")
    assert spy.calls == 1
    # and the cache expires by itself
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now + 6)
    h.client.get("/demo/about")
    assert spy.calls == 2
    assert about["slug"] == "about"


def test_a_change_of_the_address_shows_at_once(env):
    h, a, site, about = env()
    a.put(f"/sites/{site['id']}", {"pathPrefix": "/moved"})
    assert h.client.get("/moved/about").status_code == 200
    assert h.client.get("/demo/about").headers.get("content-security-policy") != CSP


def test_the_site_changed_event_of_another_copy_drops_the_routing_table(env):
    h, a, site, about = env()
    h.client.get("/demo")
    spy = Counter(h.plugin.service.store)
    h.client.get("/demo")
    assert spy.calls == 0
    h.client.portal.call(h.cli.event_bus.publish, "site:changed", {"kind": "site", "action": "update", "siteId": "x"})
    h.client.get("/demo")
    assert spy.calls == 1


def test_rolling_back_changes_what_is_served(env):
    h, a, site, about = env()
    v1 = a.get(f"/sites/{site['id']}/versions").json()["items"][0]
    a.put(f"/pages/{about['id']}", {"revision": 1, "document": doc(("b1", "New text"))})
    publish_named(a, site["id"], [about["id"]])
    assert "New text" in h.client.get("/demo/about").text
    a.post(f"/versions/{v1['id']}/activate")
    assert "About us" in h.client.get("/demo/about").text


def test_noindex_a_site_that_is_not_indexable_serves_robots_that_disallows_everything(env):
    h, a, site, about = env()
    a.put(f"/sites/{site['id']}", {"indexable": False})
    publish_named(a, site["id"])
    assert re.search(r"Disallow: /", h.client.get("/demo/robots.txt").text)
