"""Sites: create, read, update, delete, addresses, paging, info, catalog, stats."""

import json
import re

import pytest

from tests.site_helpers import Api, STORES, start_site


@pytest.fixture(params=STORES)
def env(request):
    h = start_site(request.param)
    try:
        yield h, Api(h)
    finally:
        h.dispose()


def test_creates_a_site_with_a_home_page_the_default_theme_and_its_address(env):
    h, a = env
    site = a.site(name="My site", pathPrefix="/blog", language="fr")
    expected = {"name": "My site", "pathPrefix": "/blog", "hosts": [], "baseUrl": "", "language": "fr", "title": "My site", "indexable": True,
                "revision": 1, "activeVersionId": None, "pageCount": 1, "url": "/blog", "themeId": "base", "themeVersion": None, "themeScheme": None}
    for k, v in expected.items():
        assert site[k] == v, k
    assert re.match(r"^#", site["theme"]["colors"]["primary"])
    home = a.get(f"/pages/{site['homePageId']}").json()
    for k, v in {"slug": "", "path": "/", "state": "draft", "parentId": None, "revision": 1}.items():
        assert home[k] == v, k
    assert home["document"] == {"version": 1, "blocks": []}


def test_answers_the_shape_of_the_spec_on_read_and_the_list_is_paged(env):
    h, a = env
    for n in (1, 2, 3):
        a.site(name=f"S{n}", pathPrefix=f"/s{n}")
    res = a.get("/sites?page=2&size=2")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 3
    assert len(body["items"]) == 1
    assert sorted(body["items"][0].keys()) == sorted(
        ["id", "name", "pathPrefix", "hosts", "baseUrl", "language", "title", "description", "logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId",
         "footerText", "header", "footer", "indexable", "theme", "dataCollections", "maintenance", "mediaFolder", "scripts", "consent", "homePageId", "activeVersionId", "revision", "createdAt", "updatedAt", "themeId", "themeVersion", "themeScheme", "pageCount", "url", "rebuildNeeded", "isolateHost", "sharesConsoleAddress", "scriptsShareConsole"])


@pytest.mark.parametrize("query", ["page=0", "page=x", "size=0", "size=101", "size=abc", "page=-1"])
def test_a_bad_paging_query_is_400_and_never_clamped(env, query):
    h, a = env
    res = a.get(f"/sites?{query}")
    assert res.status_code == 400
    assert res.json()["code"] == "invalid"


def test_two_sites_conflict_when_their_prefixes_are_equal_and_either_has_no_hosts_or_they_share_a_host(env):
    h, a = env
    a.site(pathPrefix="/a", hosts=["a.example.com"])
    no_hosts = a.post("/sites", {"name": "B", "pathPrefix": "/a"})
    assert no_hosts.status_code == 409
    assert no_hosts.json()["code"] == "address_taken"
    shared = a.post("/sites", {"name": "C", "pathPrefix": "/a", "hosts": ["x.example.com", "a.example.com"]})
    assert shared.status_code == 409
    assert shared.json()["code"] == "address_taken"
    assert a.post("/sites", {"name": "D", "pathPrefix": "/a", "hosts": ["d.example.com"]}).status_code == 201
    assert a.post("/sites", {"name": "E", "pathPrefix": "/e", "hosts": ["a.example.com"]}).status_code == 201
    a.site(name="F", pathPrefix="/f")
    assert a.post("/sites", {"name": "G", "pathPrefix": "/f", "hosts": ["g.example.com"]}).status_code == 409


@pytest.mark.parametrize("label,body,field", [
    ("a prefix with a capital", {"pathPrefix": "/Blog"}, "pathPrefix"),
    ("a prefix without a slash", {"pathPrefix": "blog"}, "pathPrefix"),
    ("a prefix with a trailing slash", {"pathPrefix": "/blog/"}, "pathPrefix"),
    ("a prefix four segments deep", {"pathPrefix": "/a/b/c/d"}, "pathPrefix"),
    ("the reserved /api", {"pathPrefix": "/api"}, "pathPrefix"),
    ("the reserved /qd", {"pathPrefix": "/qd/x"}, "pathPrefix"),
    ("the reserved /ws", {"pathPrefix": "/ws"}, "pathPrefix"),
    ("a host with a port", {"hosts": ["a.example.com:8080"]}, "hosts"),
    ("a host that is not a name", {"hosts": ["not a host"]}, "hosts"),
    ("hosts that are not a list", {"hosts": "a.example.com"}, "hosts"),
    ("twenty-one hosts", {"hosts": [f"h{i}.example.com" for i in range(21)]}, "hosts"),
    ("a baseUrl that is not http", {"baseUrl": "ftp://x.example.com"}, "baseUrl"),
    ("a baseUrl with a trailing slash", {"baseUrl": "https://x.example.com/"}, "baseUrl"),
    ("an empty name", {"name": ""}, "name"),
    ("a language that is not a tag", {"language": "en_US"}, "language"),
])
def test_refuses_invalid_site_input(env, label, body, field):
    h, a = env
    res = a.post("/sites", {"name": "X", "pathPrefix": "/x", **body})
    assert res.status_code == 400
    assert res.json()["field"] == field


def test_a_site_with_no_prefix_and_no_host_is_the_whole_server(env):
    h, a = env
    site = a.site(pathPrefix="")
    assert site["pathPrefix"] == ""
    assert site["url"] == "/"
    again = a.post("/sites", {"name": "Second", "pathPrefix": ""})
    assert again.status_code == 409


def test_base_url_when_set_is_the_url(env):
    h, a = env
    site = a.site(baseUrl="https://example.com/demo")
    assert site["url"] == "https://example.com/demo"


def test_updates_a_site_with_the_revision_it_read(env):
    h, a = env
    site = a.site()
    saved = a.put(f"/sites/{site['id']}", {"revision": 1, "title": "Hello", "footerText": "Bye",
                                          "theme": {**site["theme"], "colors": {**site["theme"]["colors"], "primary": "#112233"}}})
    assert saved.status_code == 200
    body = saved.json()
    assert body["title"] == "Hello" and body["footerText"] == "Bye" and body["revision"] == 2
    assert body["theme"]["colors"]["primary"] == "#112233"
    stale = a.put(f"/sites/{site['id']}", {"revision": 1, "title": "Late"})
    assert stale.status_code == 409
    assert stale.json()["code"] == "conflict"
    bad = a.put(f"/sites/{site['id']}", {"revision": 2, "theme": {"colors": {"primary": "red"}}})
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_theme"
    assert len(bad.json()["errors"]) > 0


def test_changing_the_address_to_one_another_site_has_is_a_conflict(env):
    h, a = env
    one = a.site(pathPrefix="/one")
    a.site(name="Two", pathPrefix="/two")
    assert a.put(f"/sites/{one['id']}", {"pathPrefix": "/two"}).json()["code"] == "address_taken"
    assert a.put(f"/sites/{one['id']}", {"pathPrefix": "/one", "title": "Same address"}).status_code == 200


def test_deletes_a_site_with_everything_in_it_and_a_missing_site_is_404(env):
    h, a = env
    site = a.site()
    page = a.page(site["id"], title="About")
    assert a.delete(f"/sites/{site['id']}").status_code == 204
    assert a.get(f"/sites/{site['id']}").status_code == 404
    assert a.get(f"/pages/{page['id']}").status_code == 404
    assert a.get("/sites").json()["total"] == 0
    gone = a.get(f"/sites/{site['id']}")
    assert gone.json()["code"] == "not_found"


def test_info_catalog_and_stats(env):
    h, a = env
    info = a.get("/info")
    assert info.status_code == 200
    body = info.json()
    # Node answers render 'server'; this server never renders, the client does
    assert body["engine"] == 1 and body["render"] == "client" and body["maxUploadBytes"] == 10 * 1024 * 1024
    assert isinstance(body["engineVersion"], str)
    assert "image/png" in body["mediaTypes"] and "application/pdf" in body["mediaTypes"]
    catalog = a.get("/catalog")
    assert catalog.status_code == 200
    assert '"hero"' in json.dumps(catalog.json())
    a.site()
    assert a.get("/stats").json() == {"sites": 1, "pages": 1, "newSubmissions": 0}


def test_audits_create_update_and_delete_as_site_site(env):
    h, a = env
    site = a.site()
    a.put(f"/sites/{site['id']}", {"title": "T"})
    a.delete(f"/sites/{site['id']}")
    events = [e["event"] for e in h.audit]
    for ev in ("site.site.create", "site.site.update", "site.site.delete"):
        assert ev in events
