"""A site and the Console on one address (``isolateHost``): the gate in front of the whole app, the rules of the field (hosts needed, no lock-out), the two JSON fields
``sharesConsoleAddress`` and ``scriptsShareConsole``, the command ``site sites set <site> isolate-host=on|off`` and its audit entry (spec "A site and the Console on one address")."""

from __future__ import annotations

import re
from typing import Any

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from .command_helpers import run_command
from .site_commands_helpers import parse
from .site_helpers import PUBLIC, STORES, Api, Harness, start_site
from .test_site_block_packs import ok_publish, rig_on, shop
from .test_site_scripts import code, publish

SHOP, BLOG = "shop.test", "blog.test"


class World:
    """Two sites on two hosts (both isolated), a plain host-less site at ``/plain``, routes of other plugins and a pack with a public route."""

    def __init__(self, kind: str) -> None:
        self.h: Harness = start_site(kind, server={"allowed_hosts": ["*"]})
        self.a = Api(self.h)
        self.client: TestClient = self.h.client
        a = self.a
        self.site = a.site(name="Shop", pathPrefix="", hosts=[SHOP])
        self.other = a.site(name="Blog", pathPrefix="", hosts=[BLOG])
        self.page = a.page(self.site["id"], title="About", path="/about")
        self.form = a.post(f"/sites/{self.site['id']}/forms", {"name": "Contact", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
        self.other_form = a.post(f"/sites/{self.other['id']}/forms", {"name": "Contact", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
        self.action = a.post(f"/sites/{self.site['id']}/actions", {"name": "Press", "enabled": True}).json()
        self.other_action = a.post(f"/sites/{self.other['id']}/actions", {"name": "Press", "enabled": True}).json()
        publish_site(a, self.site)
        publish_site(a, self.other)
        app = self.h.cli.app
        app.add_api_route("/api/qd/shop/public/ping", lambda: {"pong": True}, methods=["GET"])
        app.add_api_route("/api/qd/elsewhere/ping", lambda: {"elsewhere": True}, methods=["GET"])
        app.add_api_route("/custom-route", lambda: {"elsewhere": True}, methods=["GET"])
        self.blocks = self.h.plugin.service.blocks
        assert self.blocks.register(shop())["ok"] is True

    def isolate(self, site: dict, on: bool = True) -> dict:
        res = self.a.put(f"/sites/{site['id']}", {"isolateHost": on})
        assert res.status_code == 200, res.text
        return res.json()

    def get(self, host: str, path: str, **kw: Any) -> Any:
        return self.client.get(path, headers={"Host": host, **kw.pop("headers", {})}, follow_redirects=False, **kw)

    def dispose(self) -> None:
        self.h.dispose()


def publish_site(a: Api, site: dict) -> None:
    from .site_helpers import publish as plain_publish

    plain_publish(a, site["id"], [site["homePageId"]])


@pytest.fixture(params=STORES)
def world(request: Any):
    made: list[World] = []

    def _make() -> World:
        w = World(request.param)
        made.append(w)
        return w

    yield _make
    for w in made:
        w.dispose()


def is_site_404(res: Any) -> bool:
    """The not-found answer of an isolated host: the site's HTML page for GET and HEAD, a plain JSON for every other method."""
    if res.status_code != 404:
        return False
    if res.request.method in ("GET", "HEAD"):
        return res.headers["content-type"].startswith("text/html") and ("Not found" in res.text or res.request.method == "HEAD")
    return res.headers["content-type"].startswith("application/json") and res.json() == {"error": "not found", "code": "not_found"}


# ---------------------------------------------------------------------------------------------------------------- the gate


def test_an_isolated_host_answers_the_site_its_files_and_its_own_public_routes_only(world):
    w = world()
    w.isolate(w.site)
    home = w.get(SHOP, "/")
    assert home.status_code == 200 and "Shop" in home.text
    assert w.get(SHOP, "/robots.txt").status_code == 200
    css = re.search(r'href="(/assets/[^"]+)"', home.text).group(1)
    assert w.get(SHOP, css).status_code == 200
    assert w.get(SHOP, "/nothing-here").status_code == 404 and is_site_404(w.get(SHOP, "/nothing-here"))
    # the site's own form post and button press reach their routes (JSON answers, never the 404 page)
    posted = w.client.post(f"{PUBLIC}/forms/{w.form['id']}", data={"a": "x"}, headers={"Host": SHOP, "Accept": "application/json"})
    assert posted.status_code == 201
    pressed = w.client.post(f"{PUBLIC}/sites/{w.site['id']}/actions/{w.action['id']}", data={}, headers={"Host": SHOP, "Accept": "application/json"})
    # the route itself answered: the same answer as on a host that is not isolated
    plain = w.client.post(f"{PUBLIC}/sites/{w.site['id']}/actions/{w.action['id']}", data={}, headers={"Host": "testserver", "Accept": "application/json"})
    assert (pressed.status_code, pressed.json()) == (plain.status_code, plain.json())
    # a pack's public route (a prefix, as the weather plugin declares it) is served by its plugin
    assert w.get(SHOP, "/api/qd/shop/public/ping").json() == {"pong": True}


def test_everything_else_on_an_isolated_host_is_the_site_404_never_a_401_a_403_or_json(world):
    w = world()
    w.isolate(w.site)
    for path in ["/qd/admin/", "/qd/admin", "/qd/anything", "/api/v1/qd/site/sites", "/api/v1/qd/commands", "/api/qd/versions", "/docs", "/openapi.json", "/custom-route",
                 "/api/qd/elsewhere/ping", "/ws/qd/events", "/%71d/admin/", "//qd/admin", "/api/qd/site/public/media/nope/x.png", f"/api/qd/site/public/sites/{w.other['id']}/actions/x",
                 "/api/qd/shop/public/../../v1/qd/commands", "/api/qd/site/public/sites/../../../v1/qd/commands"]:
        res = w.get(SHOP, path)
        assert is_site_404(res), (path, res.status_code, res.text[:80])
    # other methods too
    for method in ("post", "put", "delete", "options"):
        res = getattr(w.client, method)("/api/v1/qd/site/sites", headers={"Host": SHOP})
        assert is_site_404(res), method
    head = w.client.head("/qd/admin/", headers={"Host": SHOP})
    assert head.status_code == 404 and head.content == b""
    # the form and the button of the other site are not this site's
    assert is_site_404(w.client.post(f"{PUBLIC}/forms/{w.other_form['id']}", data={"a": "x"}, headers={"Host": SHOP, "Accept": "application/json"}))
    assert is_site_404(w.client.post(f"{PUBLIC}/sites/{w.other['id']}/actions/{w.other_action['id']}", data={}, headers={"Host": SHOP}))
    # the same paths on the Console's own host are untouched
    assert w.client.get("/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    assert w.client.get("/api/qd/versions").status_code == 200


def test_a_disabled_packs_public_route_is_the_site_404_and_comes_back_when_it_is_on(world):
    w = world()
    w.isolate(w.site)
    assert w.get(SHOP, "/api/qd/shop/public/ping").status_code == 200
    w.h.client.portal.call(w.blocks.set_disabled, "shop", True)
    assert is_site_404(w.get(SHOP, "/api/qd/shop/public/ping"))
    w.h.client.portal.call(w.blocks.set_disabled, "shop", False)
    assert w.get(SHOP, "/api/qd/shop/public/ping").status_code == 200


def test_a_site_host_never_serves_the_public_routes_of_the_other_site_both_isolated(world):
    w = world()
    w.isolate(w.site)
    w.isolate(w.other)
    body = {"Accept": "application/json"}
    assert w.client.post(f"{PUBLIC}/forms/{w.form['id']}", data={"a": "1"}, headers={"Host": SHOP, **body}).status_code == 201
    assert w.client.post(f"{PUBLIC}/forms/{w.other_form['id']}", data={"a": "1"}, headers={"Host": BLOG, **body}).status_code == 201
    assert is_site_404(w.client.post(f"{PUBLIC}/forms/{w.form['id']}", data={"a": "1"}, headers={"Host": BLOG, **body}))
    assert is_site_404(w.client.post(f"{PUBLIC}/forms/{w.other_form['id']}", data={"a": "1"}, headers={"Host": SHOP, **body}))
    own = w.client.post(f"{PUBLIC}/sites/{w.other['id']}/actions/{w.other_action['id']}", data={}, headers={"Host": BLOG, **body})
    plain = w.client.post(f"{PUBLIC}/sites/{w.other['id']}/actions/{w.other_action['id']}", data={}, headers={"Host": "testserver", **body})
    assert (own.status_code, own.json()) == (plain.status_code, plain.json())
    assert is_site_404(w.client.post(f"{PUBLIC}/sites/{w.other['id']}/actions/{w.other_action['id']}", data={}, headers={"Host": SHOP, **body}))
    # each host shows its own site
    assert "Shop" in w.get(SHOP, "/").text and "Blog" in w.get(BLOG, "/").text


def test_a_websocket_on_an_isolated_host_is_refused_before_accept_and_works_elsewhere(world):
    w = world()
    w.isolate(w.site)
    for path in ("/ws/qd/events", "/ws/v1/qd/events", "/api/qd/shop/public/ping"):
        with pytest.raises(WebSocketDisconnect):
            with w.client.websocket_connect(path, headers={"host": SHOP}):
                pass
    # the Console's own host and a host nobody lists: the socket works
    for host in ("testserver", "unlisted.test"):
        with w.client.websocket_connect("/ws/qd/events", headers={"host": host}) as ws:
            ws.close()


def test_the_host_is_read_like_the_site_middleware_does_case_port_dot_forwarded_host_and_junk(world):
    w = world()
    w.isolate(w.site)
    for host in ("SHOP.test", "shop.test:8443", "Shop.Test:80", "shop.test.", "shop.test, evil.test", "evil.test@shop.test", "shop.test/x", "shop.test;x"):
        assert is_site_404(w.get(host, "/qd/admin/")), host
    # a host that is not a site's reaches the Console as always (also a lookalike)
    for host in ("evil.test", "notshop.test", "shop.test.evil.test", "testserver", "xshop.test"):
        assert w.get(host, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}, host
    # a header can only add isolation, never remove it: X-Forwarded-Host (any value of it) or the Host is enough, trusted proxy or not
    forwarded = {"X-Forwarded-Host": SHOP}
    for trusted in (False, True):
        w.h.cli.app.state.qd_trust_proxy = trusted
        try:
            assert is_site_404(w.client.get("/api/qd/elsewhere/ping", headers=forwarded))
            assert is_site_404(w.client.get("/api/qd/elsewhere/ping", headers={"X-Forwarded-Host": f"other.test, {SHOP}"}))
            assert is_site_404(w.client.get("/api/qd/elsewhere/ping", headers={"Host": SHOP, "X-Forwarded-Host": "other.test"}))
            assert w.client.get("/api/qd/elsewhere/ping", headers={"X-Forwarded-Host": "other.test"}).json() == {"elsewhere": True}
        finally:
            w.h.cli.app.state.qd_trust_proxy = False


def test_a_site_that_is_not_isolated_or_not_live_or_with_isolation_turned_off_again(world):
    w = world()
    assert w.get(SHOP, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    w.isolate(w.site)
    assert is_site_404(w.get(SHOP, "/api/qd/elsewhere/ping"))
    # the other site's host is not touched by the first site
    assert w.get(BLOG, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    w.isolate(w.site, False)
    assert w.get(SHOP, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    # an isolated site without a live version still keeps the Console off (a plain 404)
    fresh = w.a.site(name="Fresh", pathPrefix="", hosts=["fresh.test"], isolateHost=True)
    res = w.get("fresh.test", "/qd/admin/")
    assert res.status_code == 404 and res.headers["content-type"].startswith("text/html") and fresh["isolateHost"] is True


def test_the_cached_set_of_isolated_hosts_follows_every_change_save_hosts_delete(world):
    w = world()
    service = w.h.plugin.service
    seen = lambda: w.client.portal.call(service.isolated_hosts)  # noqa: E731
    assert seen() == {}
    w.isolate(w.site)
    assert seen() == {SHOP: w.site["id"]}
    # hosts change: the old host is free at once, the new one is isolated at once
    assert w.a.put(f"/sites/{w.site['id']}", {"hosts": ["new.test"]}).status_code == 200
    assert seen() == {"new.test": w.site["id"]}
    assert w.get(SHOP, "/api/qd/elsewhere/ping").json() == {"elsewhere": True} and is_site_404(w.get("new.test", "/api/qd/elsewhere/ping"))
    assert w.a.delete(f"/sites/{w.site['id']}").status_code in (200, 204)
    assert seen() == {}
    assert w.get("new.test", "/api/qd/elsewhere/ping").json() == {"elsewhere": True}


# ---------------------------------------------------------------------------------------------------------------- the field


def test_isolate_host_needs_a_host_and_the_last_host_cannot_go_while_it_is_on(world):
    w = world()
    plain = w.a.site(name="Plain", pathPrefix="/plain")
    refused = w.a.put(f"/sites/{plain['id']}", {"isolateHost": True})
    assert (refused.status_code, refused.json()["field"], refused.json()["code"]) == (400, "isolateHost", "hosts_required")
    made = w.a.post("/sites", {"name": "New", "pathPrefix": "/new", "isolateHost": True})
    assert (made.status_code, made.json()["field"]) == (400, "isolateHost")
    both = w.a.put(f"/sites/{plain['id']}", {"hosts": ["plain.test"], "isolateHost": True})
    assert both.status_code == 200 and both.json()["isolateHost"] is True
    removed = w.a.put(f"/sites/{plain['id']}", {"hosts": []})
    assert (removed.status_code, removed.json()["field"], removed.json()["code"]) == (400, "isolateHost", "hosts_required")
    # turning it off and removing the host in one request is fine
    ok = w.a.put(f"/sites/{plain['id']}", {"hosts": [], "isolateHost": False})
    assert ok.status_code == 200 and ok.json()["hosts"] == [] and ok.json()["isolateHost"] is False


def test_turning_it_on_from_one_of_the_sites_hosts_is_refused_409_would_lock_out_other_ways_are_fine(world):
    w = world()
    url = f"/api/v1/qd/site/sites/{w.site['id']}"
    refused = w.client.put(url, json={"isolateHost": True}, headers={"Host": SHOP})
    assert (refused.status_code, refused.json()["code"], refused.json()["field"]) == (409, "would_lock_out", "isolateHost")
    assert w.a.get(f"/sites/{w.site['id']}").json()["isolateHost"] is False
    # the same host with another case or port is the same host
    assert w.client.put(url, json={"isolateHost": True}, headers={"Host": "SHOP.test:8443"}).status_code == 409
    # from the Console's own address, or from a host the site does not list: fine
    assert w.client.put(url, json={"isolateHost": True}, headers={"Host": "console.test"}).status_code == 200
    # turning it off is never refused, and it cannot be reached from the isolated host anyway (the service is asked directly)
    assert w.client.put(url, json={"isolateHost": False}, headers={"Host": "console.test"}).status_code == 200
    # adding the request's own host to a site that has it on is a lock-out too
    w.isolate(w.site)
    res = w.client.put(url, json={"hosts": [SHOP, "console.test"]}, headers={"Host": "console.test"})
    assert (res.status_code, res.json()["code"]) == (409, "would_lock_out")
    # a creation that names the request's host with isolateHost on is refused as well
    made = w.client.post("/api/v1/qd/site/sites", json={"name": "Twice", "pathPrefix": "/twice", "hosts": ["console.test"], "isolateHost": True}, headers={"Host": "console.test"})
    assert (made.status_code, made.json()["code"]) == (409, "would_lock_out")


def test_the_service_without_a_request_host_can_always_turn_it_on_and_off_and_it_is_audited(world):
    w = world()
    service = w.h.plugin.service
    from qodalis_server_site.service_base import SYSTEM_CALLER

    on = w.client.portal.call(service.update_site, w.site["id"], {"isolateHost": True}, SYSTEM_CALLER)
    assert on["isolateHost"] is True
    off = w.client.portal.call(service.update_site, w.site["id"], {"isolateHost": False}, SYSTEM_CALLER)
    assert off["isolateHost"] is False
    entries = [e for e in w.h.audit if e["event"] == "site.isolate-host"]
    assert len(entries) == 2
    assert entries[0]["properties"]["isolateHost"] is True and entries[0]["properties"]["previousIsolateHost"] is False
    assert entries[1]["properties"]["isolateHost"] is False and entries[1]["properties"]["previousIsolateHost"] is True
    # an unchanged value is no change and no entry
    w.client.portal.call(service.update_site, w.site["id"], {"isolateHost": False}, SYSTEM_CALLER)
    assert len([e for e in w.h.audit if e["event"] == "site.isolate-host"]) == 2


def test_isolate_host_must_be_a_boolean(world):
    w = world()
    res = w.a.put(f"/sites/{w.site['id']}", {"isolateHost": "yes"})
    assert (res.status_code, res.json()["field"]) == (400, "isolateHost")


# ---------------------------------------------------------------------------------------------------------------- the two JSON fields


def shares(site: dict) -> tuple:
    return (site["isolateHost"], site["sharesConsoleAddress"], site["scriptsShareConsole"])


def test_shares_console_address_is_true_without_hosts_or_with_isolation_off_and_the_item_list_says_it_too(world):
    w = world()
    plain = w.a.site(name="Plain", pathPrefix="/plain")
    assert shares(plain) == (False, True, False)
    assert shares(w.a.get(f"/sites/{w.site['id']}").json()) == (False, True, False)
    w.isolate(w.site)
    assert shares(w.a.get(f"/sites/{w.site['id']}").json()) == (True, False, False)
    items = {s["id"]: s for s in w.a.get("/sites").json()["items"]}
    assert shares(items[w.site["id"]]) == (True, False, False)
    assert shares(items[w.other["id"]]) == (False, True, False) and shares(items[plain["id"]]) == (False, True, False)


def test_scripts_share_console_needs_a_live_unsandboxed_script_and_a_shared_address(world):
    w = world()
    sid = w.site["id"]
    # no live version: false even with a script saved
    fresh = w.a.site(name="Fresh", pathPrefix="/fresh", hosts=["fresh.test"])
    assert w.a.put(f"/sites/{fresh['id']}", {"scripts": [code()]}).json()["scriptsShareConsole"] is False
    # a live version without scripts
    assert w.a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is False
    # an owner script in the live version
    assert w.a.put(f"/sites/{sid}", {"scripts": [code()]}).status_code == 200
    assert w.a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is False  # saved, not live yet
    publish(w.a, sid, [w.site["homePageId"]])
    assert shares(w.a.get(f"/sites/{sid}").json()) == (False, True, True)
    assert w.a.get("/sites").json()["items"][0]["scriptsShareConsole"] in (True, False)
    # isolated: the script cannot reach the Console
    w.isolate(w.site)
    assert shares(w.a.get(f"/sites/{sid}").json()) == (True, False, False)
    w.isolate(w.site, False)
    assert w.a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is True
    # switched off and published again: no script in the live pages
    assert w.a.put(f"/sites/{sid}", {"scripts": [code(enabled=False)]}).status_code == 200
    publish(w.a, sid, [w.site["homePageId"]])
    assert w.a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is False


@pytest.mark.parametrize("kind", STORES)
def test_a_block_packs_script_in_the_live_pages_counts_while_the_pack_is_on(kind):
    rig = rig_on(kind)
    try:
        rig.blocks.register(shop())
        a, sid = rig.a, rig.site["id"]
        assert a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is False
        ok_publish(a, sid, [rig.site["homePageId"], rig.page["id"]])
        assert a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is True
        rig.h.client.portal.call(rig.blocks.set_disabled, "shop", True)
        assert a.get(f"/sites/{sid}").json()["scriptsShareConsole"] is False
    finally:
        rig.h.dispose()


def test_site_show_json_and_sites_set_carry_the_fields_and_set_them(world):
    w = world()
    sid = w.site["id"]
    shown = parse(run_command(w.client, w.h.cli, f"site sites show {sid} --json").text)
    assert (shown["isolateHost"], shown["sharesConsoleAddress"], shown["scriptsShareConsole"]) == (False, True, False)
    shown_off = run_command(w.client, w.h.cli, f"site sites show {sid}")
    assert "Keep the Console off the hosts" in shown_off.plain
    assert "changed" in run_command(w.client, w.h.cli, f"site sites set {sid} isolate-host=on").text
    on = parse(run_command(w.client, w.h.cli, f"site sites show {sid} --json").text)
    assert on["isolateHost"] is True and on["sharesConsoleAddress"] is False
    assert w.a.get(f"/sites/{sid}").json()["isolateHost"] is True
    assert is_site_404(w.get(SHOP, "/api/qd/elsewhere/ping"))
    again = parse(run_command(w.client, w.h.cli, f"site sites show {sid} --json").text)
    assert (again["isolateHost"], again["sharesConsoleAddress"]) == (True, False)
    off = run_command(w.client, w.h.cli, f"site sites set {sid} isolate-host=off")
    assert off.exit_code == 0 if hasattr(off, "exit_code") else True
    assert w.get(SHOP, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    events = [e for e in w.h.audit if e["event"] == "site.isolate-host"]
    assert [e["properties"]["isolateHost"] for e in events] == [True, False]
    bad = run_command(w.client, w.h.cli, f"site sites set {sid} isolate-host=maybe")
    assert "isolate" in bad.text.lower()
    # a site with no host: the command says why
    plain = w.a.site(name="Plain", pathPrefix="/plain")
    refused = run_command(w.client, w.h.cli, f"site sites set {plain['id']} isolate-host=on")
    assert "host" in refused.text.lower()
    assert w.a.get(f"/sites/{plain['id']}").json()["isolateHost"] is False


def test_the_sign_in_middleware_never_answers_on_an_isolated_host():
    from .site_helpers_auth import start_protected

    p = start_protected()
    try:
        client = p.client
        token = p.tokens["everything"]
        site = p.call("post", "/sites", token, {"name": "Shop", "pathPrefix": "", "hosts": [SHOP]}).json()
        assert p.call("put", f"/sites/{site['id']}", token, {"isolateHost": True}).status_code == 200
        # without a token the Console's API answers 401 on its own address and the site's 404 page on the isolated one
        assert client.get("/api/v1/qd/site/sites").status_code == 401
        res = client.get("/api/v1/qd/site/sites", headers={"Host": SHOP})
        assert res.status_code == 404 and res.headers["content-type"].startswith("text/html")
        res = client.get("/api/v1/qd/site/sites", headers={"Host": SHOP, "Authorization": f"Bearer {token}"})
        assert res.status_code == 404 and res.headers["content-type"].startswith("text/html")
    finally:
        p.dispose()


def test_a_trailing_dot_host_is_the_same_host_and_only_get_and_head_reach_the_pages(world):
    w = world()
    w.isolate(w.site)
    assert is_site_404(w.get(SHOP + ".", "/qd/admin/")) and is_site_404(w.get(SHOP.upper() + ".:80", "/api/qd/versions"))
    assert w.get(SHOP + ".", "/").status_code == 200
    assert w.client.head("/", headers={"Host": SHOP}).status_code == 200
    # any other method on a page or on a non-public path is the site's 404 (never a 405 or the page)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        for path in ("/about", "/", "/qd/admin/", "/api/v1/qd/site/sites"):
            res = w.client.request(method, path, headers={"Host": SHOP}, follow_redirects=False)
            assert is_site_404(res), (method, path, res.status_code)


def test_an_isolated_site_with_no_live_version_still_keeps_the_console_off_its_host(world):
    w = world()
    draft = w.a.site(name="Draft", pathPrefix="", hosts=["draft.test"])
    assert w.a.get(f"/sites/{draft['id']}").json()["activeVersionId"] is None
    w.isolate(draft)
    for path in ("/qd/admin/", "/api/qd/versions", "/docs", "/", "/about"):
        res = w.get("draft.test", path)
        assert res.status_code == 404 and "Console" not in res.text, (path, res.status_code)
    assert w.client.get("/api/qd/versions", headers={"Host": "localhost"}).status_code == 200
