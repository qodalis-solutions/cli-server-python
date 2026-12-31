"""Administration rules (CHOICES.md): the address check, the search of the list of sites, moving a live site (this server does not
render: ``rebuildNeeded``), and a live root site against the Console redirect of ``/`` in either mounting order."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_site import QdSiteBuilder

from tests.site_helpers import Api, STORES, publish, start_site


@pytest.fixture(params=STORES)
def env(request):
    h = start_site(request.param)
    try:
        yield h, Api(h)
    finally:
        h.dispose()


def test_accepts_a_free_path_and_answers_the_address_on_this_server(env):
    _, a = env
    res = a.post("/sites/address-check", {"pathPrefix": "/blog", "hosts": []})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["errors"] == []
    assert len(body["addresses"]) == 1 and body["addresses"][0]["state"] == "served"
    assert body["addresses"][0]["url"] == "http://testserver/blog"
    assert a.post("/sites/address-check", {"pathPrefix": ""}).json()["addresses"][0]["url"] == "http://testserver/"


def test_reports_the_same_invalid_values_as_the_save_path_with_field_and_code(env):
    _, a = env
    reserved = a.post("/sites/address-check", {"pathPrefix": "/qd"}).json()
    assert reserved["ok"] is False
    assert reserved["errors"][0]["field"] == "pathPrefix" and reserved["errors"][0]["code"] == "reserved_prefix"
    bad = a.post("/sites/address-check", {"pathPrefix": "/Bad Path"}).json()["errors"][0]
    assert (bad["field"], bad["code"]) == ("pathPrefix", "invalid")
    bad_host = a.post("/sites/address-check", {"pathPrefix": "/a", "hosts": ["not a host"]}).json()["errors"][0]
    assert (bad_host["field"], bad_host["code"]) == ("hosts", "invalid")
    both = a.post("/sites/address-check", {"pathPrefix": "/api", "hosts": ["x y"]}).json()
    assert sorted(e["field"] for e in both["errors"]) == ["hosts", "pathPrefix"]
    assert both["addresses"] == []
    assert a.post("/sites", {"name": "X", "pathPrefix": "/qd"}).json()["code"] == "reserved_prefix"


def test_names_the_site_that_has_the_address_and_leaves_the_site_being_edited_out(env):
    _, a = env
    first = a.site(name="First", pathPrefix="/a", hosts=["a.example.com"])
    taken = a.post("/sites/address-check", {"pathPrefix": "/a", "hosts": ["a.example.com", "b.example.com"]}).json()
    assert taken["ok"] is False
    assert (taken["errors"][0]["field"], taken["errors"][0]["code"]) == ("pathPrefix", "address_taken")
    assert "First" in taken["errors"][0]["message"]
    by_host = {x["host"]: x for x in taken["addresses"]}
    assert by_host["a.example.com"]["state"] == "taken" and by_host["a.example.com"]["takenBy"] == {"id": first["id"], "name": "First"}
    assert by_host["b.example.com"]["state"] != "taken"
    assert a.post("/sites/address-check", {"siteId": first["id"], "pathPrefix": "/a", "hosts": ["a.example.com"]}).json()["ok"] is True
    assert a.post("/sites/address-check", {"pathPrefix": "/other", "hosts": ["a.example.com"]}).json()["ok"] is True


def test_says_when_the_server_does_not_accept_a_host_name_yet(env):
    _, a = env
    body = a.post("/sites/address-check", {"pathPrefix": "", "hosts": ["site.example.org", "localhost"]}).json()
    assert body["ok"] is True
    by_host = {x["host"]: x for x in body["addresses"]}
    assert by_host["site.example.org"]["state"] == "host_not_allowed" and by_host["site.example.org"]["url"] == "https://site.example.org/"
    assert by_host["localhost"]["state"] == "served"


def test_address_check_is_404_for_an_unknown_site_and_400_for_a_body_that_is_not_an_object_and_saves_nothing(env):
    _, a = env
    assert a.post("/sites/address-check", {"siteId": "nope", "pathPrefix": "/a"}).status_code == 404
    assert a.post("/sites/address-check", [1]).status_code == 400
    assert a.get("/sites").json()["total"] == 0


def test_the_list_can_be_searched_by_name_path_or_host_and_the_total_is_of_the_matches(env):
    _, a = env
    a.site(name="Docs", pathPrefix="/docs")
    a.site(name="Shop", pathPrefix="/shop", hosts=["store.example.com"])
    a.site(name="Blog", pathPrefix="/news")

    def names(q: str) -> list[str]:
        return sorted(s["name"] for s in a.get("/sites", params={"q": q}).json()["items"])

    assert names("DOC") == ["Docs"]
    assert names("news") == ["Blog"]
    assert names("store.example") == ["Shop"]
    assert names("") == ["Blog", "Docs", "Shop"]
    assert names("zzz") == []
    paged = a.get("/sites?q=o&size=1").json()
    assert paged["total"] == 3 and len(paged["items"]) == 1


def _live_site(a: Api):
    site = a.site(name="Move", pathPrefix="/site")
    publish(a, site["id"], [site["homePageId"]])
    return site


def test_moving_a_live_site_is_saved_and_answers_rebuild_needed_and_keeps_the_old_version(env):
    _, a = env
    site = _live_site(a)
    res = a.put(f"/sites/{site['id']}", {"pathPrefix": "/moved"})
    assert res.status_code == 200
    body = res.json()
    assert body["pathPrefix"] == "/moved" and body["rebuilt"] is False and body["rebuildNeeded"] is True
    assert a.get(f"/sites/{site['id']}/versions").json()["total"] == 1
    assert body["activeVersionId"] == site["activeVersionId"] or site["activeVersionId"] is None
    base = a.put(f"/sites/{site['id']}", {"baseUrl": "https://example.com"}).json()
    assert base["rebuildNeeded"] is True


def test_a_site_never_published_and_a_change_that_does_not_feed_the_pages_need_no_rebuild(env):
    _, a = env
    fresh = a.site(name="Fresh", pathPrefix="/fresh")
    body = a.put(f"/sites/{fresh['id']}", {"pathPrefix": "/other"}).json()
    assert body["rebuilt"] is False and body["rebuildNeeded"] is False
    live = _live_site(a)
    # only the hosts decide who is served; the name is in the bundle, so a rename of a live site needs a rebuild
    hosts = a.put(f"/sites/{live['id']}", {"hosts": ["site.example.com"]}).json()
    assert hosts["rebuilt"] is False and hosts["rebuildNeeded"] is False
    other = a.put(f"/sites/{live['id']}", {"name": "Renamed"}).json()
    assert other["rebuilt"] is False and other["rebuildNeeded"] is True


def _root_setup(order: str, root_site: bool):
    cli = create_qd_server(QdServerOptions())
    admin = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("root-site-test").set_redirect_root(True).build(
        AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder))
    site_plugin = QdSiteBuilder().background(False).set_console_dir(False).use_services(cli.builder.plugin_services).build()
    for plugin in ((admin, site_plugin) if order == "admin-first" else (site_plugin, admin)):
        cli.mount_plugin(plugin)
    client = TestClient(cli.app)
    client.__enter__()
    from tests.site_helpers import ADMIN, Harness  # noqa: F401
    site = client.post(f"{ADMIN}/sites", json={"name": "Root", "pathPrefix": "" if root_site else "/blog"}).json()
    from tests.site_helpers import publish_on_client
    h = type("H", (), {"client": client})()
    a = Api(h)  # type: ignore[arg-type]
    res = publish_on_client(a, site["id"], [site["homePageId"]])
    assert res.status_code == 201, res.text
    return client, a, admin, site_plugin, cli


@pytest.mark.parametrize("order", ["admin-first", "site-first"])
def test_a_live_root_site_wins_over_the_redirect_and_without_one_the_redirect_works(order):
    for root_site in (True, False):
        client, a, admin, site_plugin, cli = _root_setup(order, root_site)
        try:
            res = client.get("/", follow_redirects=False)
            if root_site:
                assert res.status_code == 200 and "<!doctype html>" in res.text.lower()
            else:
                assert res.status_code == 302 and res.headers["location"] == "/qd/admin/"
        finally:
            client.__exit__(None, None, None)
            admin.log_buffer.uninstall_handler()


def test_the_address_check_notes_the_redirect_for_the_root_address_only_and_not_while_it_is_off(env):
    client, a, admin, site_plugin, cli = _root_setup("admin-first", False)
    try:
        assert a.post("/sites/address-check", {"pathPrefix": ""}).json()["notes"] == ["console_root_redirect"]
        assert a.post("/sites/address-check", {"pathPrefix": "/blog2"}).json()["notes"] == []
    finally:
        client.__exit__(None, None, None)
        admin.log_buffer.uninstall_handler()
    _, plain = env
    assert plain.post("/sites/address-check", {"pathPrefix": ""}).json()["notes"] == []
