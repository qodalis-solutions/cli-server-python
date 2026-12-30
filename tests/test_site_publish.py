"""Publishing (port of the Node ``site-publish.test.ts``): the client path (bundle, build, upload), the stamp, the build checks, the
transaction, automatic redirects, rollback, version pruning, deleting, export.  This server never renders: ``POST /publish`` is 409
``render_on_client``, and the build is done by the small fake of the engine in ``tests.site_helpers``."""

import io
import zipfile

import pytest

from qodalis_server_site.engine import ENGINE, engine_version
from tests.site_helpers import Api, STORES, doc, fake_build_site, publish, publish_on_client, start_site


@pytest.fixture(params=STORES)
def env(request):
    holder = {}

    def start(configure=None):
        h = start_site(request.param, configure=configure)
        holder["h"] = h
        a = Api(h)
        site = a.site()
        about = a.page(site["id"], title="About", document=doc(("b1", "About us")))
        return h, a, site, about

    yield start
    if "h" in holder:
        holder["h"].dispose()


def bundle_of(a, site_id, **body):
    res = a.post(f"/sites/{site_id}/bundle", body)
    assert res.status_code == 200, res.text
    return res.json()


def test_publish_endpoint_is_render_on_client(env):
    h, a, site, about = env()
    res = a.post(f"/sites/{site['id']}/publish", {"publish": [site["homePageId"], about["id"]], "note": "First"})
    assert (res.status_code, res.json()["code"]) == (409, "render_on_client")


def test_client_path_builds_the_whole_site_and_makes_the_version_active(env):
    h, a, site, about = env()
    res = publish_on_client(a, site["id"], [site["homePageId"], about["id"]], note="First")
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["number"] == 1 and body["active"] is True and body["note"] == "First" and body["siteId"] == site["id"]
    assert body["engineVersion"] == engine_version()
    assert body["routes"] == [{"pageId": site["homePageId"], "path": "/"}, {"pageId": about["id"], "path": "/about"}]
    assert body["fileCount"] >= 4  # /, /about, /404, the stylesheet and robots
    assert a.get(f"/sites/{site['id']}").json()["activeVersionId"] == body["id"]
    page = a.get(f"/pages/{about['id']}").json()
    assert page["state"] == "published" and page["publishedRevision"] == 1


def test_client_path_publishing_again_without_pages_gives_the_same_routes(env):
    h, a, site, about = env()
    first = publish(a, site["id"], [site["homePageId"], about["id"]])
    again = publish_on_client(a, site["id"], [], [])
    assert again.status_code == 201
    body = again.json()
    assert body["number"] == 2 and body["active"] is True
    assert body["fileCount"] == first["fileCount"]
    assert body["routes"] == first["routes"]


def test_bundle_returns_pages_menus_forms_media_and_a_stable_stamp(env):
    h, a, site, about = env()
    pages = [site["homePageId"], about["id"]]
    first = bundle_of(a, site["id"], publish=pages)
    assert [p["path"] for p in first["bundle"]["pages"]] == ["/", "/about"]
    b = first["bundle"]
    assert b["engine"] == ENGINE and b["site"]["basePath"] == "/demo" and b["menus"] == [] and b["forms"] == [] and b["media"] == {}
    assert isinstance(first["stamp"], str) and len(first["stamp"]) == 64 and set(first["stamp"]) <= set("0123456789abcdef")
    assert bundle_of(a, site["id"], publish=pages)["stamp"] == first["stamp"]
    # a different set of pages is a different stamp
    assert bundle_of(a, site["id"], publish=[site["homePageId"]])["stamp"] != first["stamp"]


def test_bundle_draft_holds_every_page_at_its_current_revision_and_no_stamp(env):
    h, a, site, about = env()
    a.page(site["id"], title="Draft only")
    body = bundle_of(a, site["id"], draft=True)
    assert "stamp" not in body
    assert sorted(p["path"] for p in body["bundle"]["pages"]) == ["/", "/about", "/draft-only"]
    assert about["slug"] == "about"


def test_a_changed_site_makes_the_stamp_stale(env):
    h, a, site, about = env()
    pages = [site["homePageId"], about["id"]]
    made = bundle_of(a, site["id"], publish=pages)
    built = fake_build_site(made["bundle"])
    a.put(f"/pages/{about['id']}", {"revision": 1, "title": "Changed"})
    # `about` is published at its current revision (2), the bundle held 1
    still = a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": pages, "files": built["files"], "routes": built["routes"]})
    assert (still.status_code, still.json()["code"]) == (409, "stale")
    fresh = bundle_of(a, site["id"], publish=pages)
    a.put(f"/sites/{site['id']}", {"title": "New title"})
    stale = a.post(f"/sites/{site['id']}/versions", {"stamp": fresh["stamp"], "publish": pages, "files": built["files"], "routes": built["routes"]})
    body = stale.json()
    assert (stale.status_code, body["code"], body["field"]) == (409, "stale", "stamp")


def test_a_menu_or_theme_change_is_part_of_the_stamp_too(env):
    h, a, site, about = env()
    pages = [site["homePageId"], about["id"]]
    before = bundle_of(a, site["id"], publish=pages)["stamp"]
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": [{"label": "About", "link": {"type": "url", "url": "/about"}}]})
    assert menu.status_code == 201
    a.put(f"/sites/{site['id']}", {"headerMenuId": menu.json()["id"]})
    assert bundle_of(a, site["id"], publish=pages)["stamp"] != before


def test_home_must_be_published_and_bad_page_lists_are_refused(env):
    h, a, site, about = env()
    # /bundle makes the checks the publish has (the server path does not exist here)
    no_home = a.post(f"/sites/{site['id']}/bundle", {"publish": [about["id"]]})
    assert (no_home.status_code, no_home.json()["code"]) == (409, "home_not_published")
    both = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": [site["homePageId"]]})
    assert (both.status_code, both.json()["field"]) == (400, "unpublish")
    unknown = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], "nope"]})
    assert (unknown.status_code, unknown.json()["code"]) == (400, "unknown_page")
    not_list = a.post(f"/sites/{site['id']}/bundle", {"publish": "x"})
    assert (not_list.status_code, not_list.json()["field"]) == (400, "publish")
    # the same through the upload
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": "x", "publish": [about["id"]], "files": [], "routes": []})
    assert (res.status_code, res.json()["code"]) == (409, "home_not_published")


def test_pages_of_a_publish_are_the_named_at_current_revision_and_others_at_published_revision(env):
    h, a, site, about = env()
    publish(a, site["id"], [site["homePageId"], about["id"]])
    a.put(f"/pages/{about['id']}", {"revision": 1, "document": doc(("b1", "Edited, not published"))})
    draft = a.page(site["id"], title="Draft")
    bundle = bundle_of(a, site["id"], publish=[], unpublish=[])["bundle"]
    assert [p["path"] for p in bundle["pages"]] == ["/", "/about"]
    assert bundle["pages"][1]["document"]["blocks"][0]["settings"]["body"] == "About us"  # the published revision
    with_draft = bundle_of(a, site["id"], publish=[draft["id"]])["bundle"]
    assert sorted(p["path"] for p in with_draft["pages"]) == ["/", "/about", "/draft"]
    edited = bundle_of(a, site["id"], publish=[about["id"]])["bundle"]
    assert edited["pages"][1]["document"]["blocks"][0]["settings"]["body"] == "Edited, not published"


def test_publishing_again_without_pages_builds_the_site_again(env):
    h, a, site, about = env()
    publish(a, site["id"], [site["homePageId"], about["id"]])
    again = publish(a, site["id"])
    assert again["number"] == 2
    assert len(again["routes"]) == 2


def test_the_build_checks_of_an_uploaded_build(env):
    h, a, site, about = env()
    pages = [site["homePageId"], about["id"]]
    made = bundle_of(a, site["id"], publish=pages)
    built = fake_build_site(made["bundle"])
    good = built["files"]

    def upload(files, routes=None):
        return a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": pages, "files": files, "routes": built["routes"] if routes is None else routes})

    def extra(f):
        return [*good, f]

    def with_status(index_of, status):
        return [{**x, "status": status} if index_of(x) else x for x in good]

    bad = [
        ("files not a list", "x", None),
        ("a path with ..", extra({"path": "/a/../b", "contentType": "text/plain", "content": "x"}), None),
        ("a path with //", extra({"path": "/a//b", "contentType": "text/plain", "content": "x"}), None),
        ("a path without a leading slash", extra({"path": "a.txt", "contentType": "text/plain", "content": "x"}), None),
        ("a path with a space", extra({"path": "/a b", "contentType": "text/plain", "content": "x"}), None),
        ("a content type that is not allowed", extra({"path": "/x.js", "contentType": "application/javascript", "content": "x"}), None),
        ("a status on a path that is not /404", [{**x, "status": 404} if i == 0 else x for i, x in enumerate(good)], None),
        ("a status other than 404", with_status(lambda x: x["path"] == "/404", 500), None),
        ("a route whose page has no file", good, [{"pageId": about["id"], "path": "/missing"}]),
        ("a route of a page that is not in the bundle", good, [*built["routes"], {"pageId": "nope", "path": "/about"}]),
        ("more than 2500 files", [{"path": f"/f{i}", "contentType": "text/plain", "content": "x"} for i in range(2501)], None),
        ("more than 20 MB", extra({"path": "/big.txt", "contentType": "text/plain", "content": "x" * (20 * 1024 * 1024 + 1)}), None),
    ]
    for label, files, routes in bad:
        res = upload(files, routes)
        assert (label, res.status_code, res.json().get("code")) == (label, 400, "invalid_build")
    # and the good one still goes through, a status 404 on /404 included
    assert any(f["path"] == "/404" and f.get("status") == 404 for f in good)
    assert upload(good).status_code == 201


@pytest.mark.skip(reason="Python never renders: the server path (POST /publish builds with the engine) does not exist; /publish is 409 render_on_client")
def test_a_bundle_the_engine_cannot_build_is_invalid_build_on_the_server_path():
    pass


def paths_of(redirects):
    return sorted([r["fromPath"], r["toPath"], r["auto"]] for r in redirects["items"])


def test_automatic_redirects(env):
    h, a, site, about = env()
    publish(a, site["id"], [site["homePageId"], about["id"]])
    a.put(f"/pages/{about['id']}", {"revision": 1, "slug": "about-us"})
    v2 = publish(a, site["id"], [about["id"]])
    assert [r["path"] for r in v2["routes"]] == ["/", "/about-us"]
    redirects = a.get(f"/sites/{site['id']}/redirects").json()
    assert len(redirects["items"]) == 1
    item = redirects["items"][0]
    assert (item["fromPath"], item["toPath"], item["auto"]) == ("/about", "/about-us", True)
    # a second move retargets: /about -> /team and /about-us -> /team
    a.put(f"/pages/{about['id']}", {"revision": 2, "slug": "team"})
    publish(a, site["id"], [about["id"]])
    redirects = a.get(f"/sites/{site['id']}/redirects").json()
    assert sorted([r["fromPath"], r["toPath"], r["auto"]] for r in redirects["items"]) == [["/about", "/team", True], ["/about-us", "/team", True]]
    # moving it back to a path that has a redirect removes that redirect
    a.put(f"/pages/{about['id']}", {"revision": 3, "slug": "about"})
    publish(a, site["id"], [about["id"]])
    redirects = a.get(f"/sites/{site['id']}/redirects").json()
    assert sorted([r["fromPath"], r["toPath"]] for r in redirects["items"]) == [["/about-us", "/about"], ["/team", "/about"]]


def test_manual_redirects(env):
    h, a, site, about = env()
    r = a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": "/about"})
    assert r.status_code == 201
    created = r.json()
    assert created["fromPath"] == "/old" and created["toPath"] == "/about" and created["auto"] is False and created["siteId"] == site["id"]
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/ext", "toPath": "https://example.com/x"}).status_code == 201
    dup = a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": "/x"})
    assert (dup.status_code, dup.json()["code"]) == (409, "conflict")
    for body in [
        {"fromPath": "/", "toPath": "/x"},
        {"fromPath": "old", "toPath": "/x"},
        {"fromPath": "/a/", "toPath": "/x"},
        {"fromPath": "/a/../b", "toPath": "/x"},
        {"fromPath": "/a", "toPath": "x"},
        {"fromPath": "/a", "toPath": "javascript:alert(1)"},
        {"fromPath": "/a", "toPath": "/a"},
    ]:
        res = a.post(f"/sites/{site['id']}/redirects", body)
        assert (str(body), res.status_code) == (str(body), 400)
    listed = a.get(f"/sites/{site['id']}/redirects?size=1").json()
    assert listed["total"] == 2 and len(listed["items"]) == 1 and isinstance(listed["items"][0]["fromPath"], str)
    assert a.delete(f"/redirects/{created['id']}").status_code == 204
    assert a.delete(f"/redirects/{created['id']}").status_code == 404


def test_manual_redirect_on_a_live_path_is_removed_and_never_overwritten_by_an_automatic_one(env):
    h, a, site, about = env()
    a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/about", "toPath": "/elsewhere"})
    publish(a, site["id"], [site["homePageId"], about["id"]])
    assert a.get(f"/sites/{site['id']}/redirects").json()["total"] == 0
    a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/about-us", "toPath": "/keep"})
    a.put(f"/pages/{about['id']}", {"revision": 1, "slug": "team"})
    # the page moved from /about to /team; the manual /about-us stays
    publish(a, site["id"], [about["id"]])
    items = a.get(f"/sites/{site['id']}/redirects").json()["items"]
    assert sorted([r["fromPath"], r["toPath"], r["auto"]] for r in items) == [["/about", "/team", True], ["/about-us", "/keep", False]]


def test_rollback_switches_what_visitors_see_and_leaves_the_pages(env):
    h, a, site, about = env()
    v1 = publish(a, site["id"], [site["homePageId"], about["id"]])
    a.put(f"/pages/{about['id']}", {"revision": 1, "title": "Second"})
    v2 = publish(a, site["id"], [about["id"]])
    assert a.get(f"/sites/{site['id']}").json()["activeVersionId"] == v2["id"]
    back = a.post(f"/versions/{v1['id']}/activate")
    assert back.status_code == 200
    assert back.json()["id"] == v1["id"] and back.json()["active"] is True
    assert a.get(f"/sites/{site['id']}").json()["activeVersionId"] == v1["id"]
    assert a.get(f"/versions/{v2['id']}").json()["active"] is False
    page = a.get(f"/pages/{about['id']}").json()
    assert page["state"] == "published" and page["publishedRevision"] == 2 and page["title"] == "Second"
    items = a.get(f"/sites/{site['id']}/versions").json()["items"]
    assert [[v["number"], v["active"]] for v in items] == [[2, False], [1, True]]


def test_deleting_a_version(env):
    h, a, site, about = env()
    v1 = publish(a, site["id"], [site["homePageId"], about["id"]])
    v2 = publish(a, site["id"])
    active = a.delete(f"/versions/{v2['id']}")
    assert (active.status_code, active.json()["code"]) == (409, "active_version")
    assert a.delete(f"/versions/{v1['id']}").status_code == 204
    assert a.get(f"/versions/{v1['id']}").status_code == 404
    assert a.get(f"/sites/{site['id']}/versions").json()["total"] == 1
    assert a.post("/versions/nope/activate").status_code == 404


def test_keeps_the_newest_keep_versions_and_never_deletes_the_active_one(env):
    h, a, site, about = env(configure=lambda b: b.keep_versions(3))
    first = publish(a, site["id"], [site["homePageId"], about["id"]])
    for _ in range(5):
        publish(a, site["id"])

    def numbers():
        return [v["number"] for v in a.get(f"/sites/{site['id']}/versions").json()["items"]]

    assert numbers() == [6, 5, 4]
    assert a.get(f"/versions/{first['id']}").status_code == 404
    # the active one is the newest after a publish, so pruning never meets it; an activated old version stays until the next publish
    four = next(v for v in a.get(f"/sites/{site['id']}/versions").json()["items"] if v["number"] == 4)
    a.post(f"/versions/{four['id']}/activate")
    assert numbers() == [6, 5, 4]
    publish(a, site["id"])
    assert numbers() == [7, 6, 5]


def test_version_numbers_go_on_counting_and_the_list_is_paged(env):
    h, a, site, about = env()
    publish(a, site["id"], [site["homePageId"], about["id"]])
    for _ in range(3):
        publish(a, site["id"])
    page = a.get(f"/sites/{site['id']}/versions?page=2&size=3").json()
    assert [page["total"], [v["number"] for v in page["items"]]] == [4, [1]]
    assert a.get(f"/sites/{site['id']}/versions?size=0").status_code == 400


def test_publishing_is_audited_and_published_as_the_event_site_published(env):
    h, a, site, about = env()
    publish(a, site["id"], [site["homePageId"], about["id"]])
    assert "site.publish" in [e["event"] for e in h.audit]
    published = [e for e in h.events if e["type"] == "site:published"]
    assert published, h.events
    data = published[0]["data"]
    assert data["siteId"] == site["id"] and data["number"] == 1


def test_export_is_a_zip_of_the_version(env):
    h, a, site, about = env()
    v = publish(a, site["id"], [site["homePageId"], about["id"]])
    res = a.get(f"/versions/{v['id']}/export")
    assert res.status_code == 200
    assert "zip" in res.headers["content-type"]
    import re
    assert re.search(r'attachment; filename=".*\.zip"', res.headers["content-disposition"])
    z = zipfile.ZipFile(io.BytesIO(res.content))
    names = z.namelist()
    for expected in ("index.html", "about/index.html", "404.html", "robots.txt"):
        assert expected in names
    assert any(n.startswith("assets/") for n in names)
    assert "About us" in z.read("about/index.html").decode()
