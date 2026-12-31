"""The maintenance of one site: the site JSON, the route (``site:admin``), the 503 page of every address of that site with the message escaped, the other sites
untouched.  Port of the Node ``site-maintenance-json.test.ts`` and the maintenance test of ``site-flows-content.test.ts`` (the step comes with the flows port)."""

import pytest

from tests.site_helpers import STORES, Api, publish, start_site
from tests.site_helpers_auth import ROLES, seed, start_protected


@pytest.fixture(params=STORES)
def start(request):
    harnesses = []

    def _start():
        h = start_site(request.param)
        harnesses.append(h)
        return h, Api(h)

    yield _start
    for h in harnesses:
        h.dispose()


def test_the_site_json_carries_maintenance_null_or_the_message_while_it_is_on(start):
    _, a = start()
    site = a.site(pathPrefix="/p")
    assert site["maintenance"] is None
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] is None
    done = a.post(f"/sites/{site['id']}/maintenance", {"on": True, "message": "Back at noon"})
    assert done.status_code == 200 and done.json() == {"siteId": site["id"], "maintenance": True, "message": "Back at noon", "retryAfter": 300}
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] == {"message": "Back at noon"}
    assert a.get("/sites").json()["items"][0]["maintenance"] == {"message": "Back at noon"}
    off = a.post(f"/sites/{site['id']}/maintenance", {"on": False, "message": "ignored"})
    assert off.json() == {"siteId": site["id"], "maintenance": False, "message": "", "retryAfter": None}
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] is None


def test_one_site_answers_503_with_the_message_escaped_and_comes_back_the_others_are_not_touched(start):
    h, a = start()
    site = a.site(pathPrefix="/p")
    other = a.site(name="Other", pathPrefix="/o")
    publish(a, site["id"], [site["homePageId"]])
    publish(a, other["id"], [other["homePageId"]])
    assert a.client.get("/p").status_code == 200
    assert a.post(f"/sites/{site['id']}/maintenance", {"on": True, "message": "Back at noon <b>"}).status_code == 200
    down = a.client.get("/p")
    assert (down.status_code, down.headers["retry-after"]) == (503, "300")
    assert "Back at noon &lt;b&gt;" in down.text and "<b>" not in down.text
    assert down.headers["content-type"].startswith("text/html") and down.headers["cache-control"] == "no-store"
    # every address of the site, files and misses too; HEAD has no body
    assert a.client.get("/p/anything").status_code == 503 and a.client.get("/p/robots.txt").status_code == 503
    head = a.client.head("/p")
    assert head.status_code == 503 and head.content == b""
    assert a.client.get("/o").status_code == 200
    # the admin API and the public routes are not the site's address
    assert a.get(f"/sites/{site['id']}").status_code == 200
    assert "site.site.maintenance" in [e["event"] for e in h.audit]
    assert a.post(f"/sites/{site['id']}/maintenance", {"on": False}).status_code == 200
    assert a.client.get("/p").status_code == 200


def test_without_a_message_the_default_text_shows_and_the_server_wide_maintenance_wins(start):
    h, a = start()
    site = a.site(pathPrefix="/p")
    publish(a, site["id"], [site["homePageId"]])
    a.post(f"/sites/{site['id']}/maintenance", {"on": True})
    assert "This site is being updated" in a.client.get("/p").text
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] == {"message": ""}
    # the routing table of the store carries the message
    table = h.client.portal.call(h.plugin.service.store.routing_table)
    assert [t["maintenance"] for t in table if t["siteId"] == site["id"]] == [""]
    a.post(f"/sites/{site['id']}/maintenance", {"on": False})
    table = h.client.portal.call(h.plugin.service.store.routing_table)
    assert all("maintenance" not in t for t in table)
    pages = h.cli.builder.plugin_services.get("server.errorPages")
    a.post(f"/sites/{site['id']}/maintenance", {"on": True, "message": "mine"})
    pages.maintenance = lambda: True
    server_wide = a.client.get("/p")
    assert server_wide.status_code == 503 and "mine" not in server_wide.text
    pages.maintenance = lambda: False


def test_bad_bodies_and_the_unknown_site(start):
    _, a = start()
    site = a.site()
    path = f"/sites/{site['id']}/maintenance"
    assert a.post(path, {}).status_code == 400
    assert a.post(path, {"on": "yes"}).status_code == 400
    assert a.post(path, {"on": True, "message": "x" * 301}).status_code == 400
    assert a.post(path, {"on": True, "message": 5}).status_code == 400
    assert a.post(path, [1]).status_code == 400
    assert a.post("/sites/NOSUCHSITE0000000000000000/maintenance", {"on": True}).status_code == 404
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] is None


def test_only_site_admin_may_change_it():
    p = start_protected()
    try:
        data = seed(p)
        sid = data["site"]["id"]
        for role, perms in ROLES.items():
            res = p.call("post", f"/sites/{sid}/maintenance", p.tokens[role], {"on": False})
            allowed = "site:admin" in perms and "site:read" in perms
            assert res.status_code == (200 if allowed else 403), role
        assert p.call("get", f"/sites/{sid}", p.tokens["admin"]).json()["maintenance"] is None
    finally:
        p.dispose()


def test_a_public_form_post_to_a_site_in_maintenance_is_503_and_stores_nothing(start):
    """Maintenance refuses public form posts too (decision of 2026-12-31): nothing stored, no flow started."""
    h, a = start()
    site = a.site(pathPrefix="/p")
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Contact", "fields": [{"name": "email", "label": "Email", "type": "email", "required": True}]}).json()
    url = f"/api/qd/site/public/forms/{form['id']}"
    ok = h.client.post(url, data={"email": "a@b.c"}, headers={"Accept": "application/json"}, follow_redirects=False)
    assert ok.status_code == 201
    assert a.post(f"/sites/{site['id']}/maintenance", {"on": True}).status_code == 200
    for accept in ("application/json", "text/html"):
        r = h.client.post(url, data={"email": "x@y.z"}, headers={"Accept": accept}, follow_redirects=False)
        assert (r.status_code, r.headers["retry-after"], r.json()["code"]) == (503, "300", "maintenance")
    assert a.get(f"/forms/{form['id']}/submissions").json()["total"] == 1
    assert a.post(f"/sites/{site['id']}/maintenance", {"on": False}).status_code == 200
    assert h.client.post(url, data={"email": "x@y.z"}, headers={"Accept": "application/json"}, follow_redirects=False).status_code == 201


def test_retry_after_is_stored_with_the_message_used_by_the_503_pages_and_the_refused_posts_and_checked(start):
    h, a = start()
    site = a.site(pathPrefix="/p")
    publish(a, site["id"], [site["homePageId"]])
    form = a.post(f"/sites/{site['id']}/forms", {"name": "C", "fields": [{"name": "email", "label": "Email", "type": "email", "required": True}]}).json()
    for bad in (0, 86401, 1.5, "60", True):
        assert a.post(f"/sites/{site['id']}/maintenance", {"on": True, "retryAfter": bad}).status_code == 400
    done = a.post(f"/sites/{site['id']}/maintenance", {"on": True, "message": "Soon", "retryAfter": 3600})
    assert done.json() == {"siteId": site["id"], "maintenance": True, "message": "Soon", "retryAfter": 3600}
    assert a.get(f"/sites/{site['id']}").json()["maintenance"] == {"message": "Soon", "retryAfter": 3600}
    assert a.client.get("/p").headers["retry-after"] == "3600"
    post = h.client.post(f"/api/qd/site/public/forms/{form['id']}", data={"email": "a@b.c"}, headers={"Accept": "application/json"}, follow_redirects=False)
    assert (post.status_code, post.headers["retry-after"]) == (503, "3600")
    # 300 is the default: not stored, still answered
    again = a.post(f"/sites/{site['id']}/maintenance", {"on": True, "retryAfter": 300}).json()
    assert again["retryAfter"] == 300 and a.get(f"/sites/{site['id']}").json()["maintenance"] == {"message": ""}
    assert a.client.get("/p").headers["retry-after"] == "300"
