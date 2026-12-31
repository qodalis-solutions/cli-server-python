"""THE CONTRACT: what every server (Node, Python, .NET) must answer the same way; the port of the Node ``site-contract.test.ts``.
Each test is one rule, written as the request and the exact status, code, field, shape or header.  Differences of this server:
it never renders (``/publish`` is 409 ``render_on_client``; the client path is bundle -> build -> versions, with the small
fake of the engine of ``site_helpers``), and the stamp is opaque."""

import re

import pytest

from qodalis_server_site.media_files import etag_prefix
from qodalis_server_site.model import LIMITS, PAGE_LAYOUTS, RESERVED_ROOT_SLUGS, SUBMISSION_STATUSES
from tests.site_helpers import ADMIN, PNG, PUBLIC, STORES, Api, doc, fake_build_site, form_block, publish, publish_on_client, start_site, upload

CSP = "default-src 'none'; img-src 'self' data: https:; font-src 'self'; style-src 'self'; frame-src https://www.youtube-nocookie.com https://player.vimeo.com; form-action 'self'; base-uri 'none'; frame-ancestors 'self'"
ULID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$")
DEMO = {"host": "demo.example.com"}
MISSING = "01ARZ3NDEKTSV4RRFFQ69G5FAV"


@pytest.fixture(params=STORES)
def started(request):
    """(Api, Harness) of a server that allows the host demo.example.com, on each store."""
    h = start_site(request.param, server={"allowed_hosts": ["demo.example.com"]})
    try:
        yield Api(h), h
    finally:
        h.dispose()


@pytest.fixture
def a(started):
    return started[0]


# ------------------------------------------------------------------ 1. errors


def test_1_every_error_is_error_code_field(a):
    site = a.site()
    sid, home = site["id"], site["homePageId"]

    def taken_slug():
        a.post(f"/sites/{sid}/pages", {"title": "x", "slug": "dup"})
        return a.post(f"/sites/{sid}/pages", {"title": "x", "slug": "dup"})

    cases = [
        ("a missing site", lambda: a.get(f"/sites/{MISSING}"), 404, "not_found", None),
        ("an id that is not an id", lambda: a.get("/sites/x"), 404, "not_found", None),
        ("a body that is not an object", lambda: a.post("/sites", [1]), 400, "invalid", None),
        ("a missing name", lambda: a.post("/sites", {"pathPrefix": "/x"}), 400, "invalid", "name"),
        ("an invalid prefix", lambda: a.post("/sites", {"name": "X", "pathPrefix": "/Bad"}), 400, "invalid", "pathPrefix"),
        ("an address taken", lambda: a.post("/sites", {"name": "X", "pathPrefix": "/demo"}), 409, "address_taken", "pathPrefix"),
        ("a stale site revision", lambda: a.put(f"/sites/{sid}", {"revision": 99, "title": "x"}), 409, "conflict", "revision"),
        ("a missing page revision", lambda: a.put(f"/pages/{home}", {"title": "x"}), 400, "invalid", "revision"),
        ("a stale page revision", lambda: a.put(f"/pages/{home}", {"revision": 9, "title": "x"}), 409, "conflict", "revision"),
        ("a reserved slug", lambda: a.post(f"/sites/{sid}/pages", {"title": "x", "slug": "api"}), 400, "reserved_slug", "slug"),
        ("a taken slug", taken_slug, 409, "slug_taken", "slug"),
        ("the home page deleted", lambda: a.delete(f"/pages/{home}"), 409, "home_page", None),
        ("the home page moved", lambda: a.post(f"/pages/{home}/move", {"parentId": None}), 400, "home_page", None),
        ("a bad document", lambda: a.post(f"/sites/{sid}/pages", {"title": "x", "document": {"version": 2, "blocks": []}}), 400, "invalid_document", "document"),
        ("an unknown template", lambda: a.post(f"/sites/{sid}/pages", {"title": "x", "template": "nope"}), 400, "invalid", "template"),
        ("the home page not published", lambda: a.post(f"/sites/{sid}/bundle", {"publish": []}), 409, "home_not_published", None),
        ("a missing version", lambda: a.get(f"/versions/{MISSING}"), 404, "not_found", None),
        ("a bad redirect", lambda: a.post(f"/sites/{sid}/redirects", {"fromPath": "/", "toPath": "/x"}), 400, "invalid", "fromPath"),
        ("a missing submission", lambda: a.patch(f"/submissions/{MISSING}", {"status": "read"}), 404, "not_found", None),
    ]
    for label, run, status, code, field in cases:
        res = run()
        body = res.json()
        assert [label, res.status_code, body.get("code"), body.get("field")] == [label, status, code, field]
        assert isinstance(body["error"], str)
        assert "application/json" in res.headers["content-type"]


# ------------------------------------------------------------------ 2. paging


def test_2_paging(a):
    site = a.site()
    sid = site["id"]
    lists = ["/sites", f"/sites/{sid}/pages", f"/sites/{sid}/versions", f"/sites/{sid}/menus", f"/sites/{sid}/forms", f"/sites/{sid}/media", f"/sites/{sid}/redirects"]
    for path in lists:
        ok = a.get(path)
        assert [path, ok.status_code, sorted(ok.json().keys())] == [path, 200, ["items", "total"]]
        for query in ["page=0", "page=-1", "page=1.5", "page=a", "size=0", "size=101", "size=-5", "size=x"]:
            bad = a.get(f"{path}?{query}")
            assert [path, query, bad.status_code, bad.json().get("code")] == [path, query, 400, "invalid"]
        assert a.get(f"{path}?page=1&size=100").status_code == 200
        assert a.get(f"{path}?page=999").json()["items"] == []
    for i in range(25):
        a.page(sid, title=f"P{i}")
    assert len(a.get(f"/sites/{sid}/pages").json()["items"]) == 20
    assert len(a.get(f"/sites/{sid}/pages?page=2").json()["items"]) == 6
    assert a.get(f"/sites/{sid}/pages").json()["total"] == 26


# ------------------------------------------------------------------ 3. shapes


def test_3_json_shapes(started):
    a, h = started
    site = a.site()
    page = a.page(site["id"], title="About")
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "M", "items": []}).json()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    media = upload(a, site["id"], PNG).json()
    redirect = a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": "/new"}).json()
    version = publish(a, site["id"], [site["homePageId"], page["id"]])
    h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x"}, follow_redirects=False)
    submission = a.get(f"/forms/{form['id']}/submissions").json()["items"][0]
    summary = a.get(f"/sites/{site['id']}/pages").json()["items"][0]

    def keys(o):
        return sorted(o.keys())

    assert keys(a.get(f"/sites/{site['id']}").json()) == sorted([
        "activeVersionId", "baseUrl", "createdAt", "dataCollections", "description", "faviconMediaId", "footer", "footerMenuId", "footerText", "header", "headerMenuId", "hosts",
        "homePageId", "id", "indexable", "language", "logoMediaId", "maintenance", "mediaFolder", "mediaFolderResolved", "name", "packWarnings", "pageCount", "pathPrefix", "rebuildNeeded", "isolateHost", "sharesConsoleAddress", "scriptsShareConsole", "revision", "scripts", "consent", "theme", "themeId", "themeScheme", "themeScripts", "themeVersion", "title", "updatedAt", "url"])
    assert keys(summary) == sorted(["childCount", "id", "itemCollection", "kind", "layout", "parentId", "path", "position", "publishedAt", "siteId", "slug", "state", "title", "updatedAt", "updatedBy"])
    full = a.get(f"/pages/{page['id']}").json()
    assert keys(full) == sorted([
        "childCount", "createdAt", "createdBy", "document", "footer", "header", "id", "inSitemap", "itemCollection", "kind", "layout", "parentId", "path", "position", "publishedAt", "publishedRevision",
        "revision", "seo", "siteId", "slug", "state", "title", "updatedAt", "updatedBy"])
    assert keys(full["seo"]) == sorted(["canonicalUrl", "description", "noindex", "ogImageMediaId", "title"])
    assert keys(version) == sorted(["active", "createdAt", "createdBy", "engineVersion", "fileCount", "id", "note", "number", "routes", "siteId", "siteRevision", "warnings"])
    assert keys(menu) == sorted(["id", "items", "name", "siteId", "updatedAt"])
    assert keys(form) == sorted(["consentLabel", "errorMessage", "fields", "id", "moderation", "name", "newCount", "notify", "publicFields", "retentionDays", "siteId", "submissionCount", "submitLabel", "successMessage", "updatedAt"])
    assert keys(submission) == sorted(["createdAt", "data", "formId", "id", "pagePath", "status"])
    assert keys(media) == sorted(["alt", "createdAt", "createdBy", "decorative", "etag", "height", "id", "mime", "name", "path", "siteId", "size", "status", "url", "width"])
    assert keys(redirect) == sorted(["auto", "createdAt", "fromPath", "id", "siteId", "toPath"])
    for i in [site["id"], site["homePageId"], page["id"], menu["id"], form["id"], media["id"], redirect["id"], version["id"], submission["id"]]:
        assert ULID.match(i), i
    for t in [site["createdAt"], page["updatedAt"], version["createdAt"], media["createdAt"], redirect["createdAt"], submission["createdAt"]]:
        assert ISO.match(t), t
    # nulls are kept, not dropped
    assert site["logoMediaId"] is None
    assert summary["parentId"] is None
    assert ISO.match(summary["publishedAt"])
    draft = a.page(site["id"], title="Draft")
    assert [draft["publishedAt"], draft["publishedRevision"], draft["state"]] == [None, None, "draft"]
    assert media["url"] == f"/api/qd/site/public/media/{media['id']}/pic.png"
    assert version["routes"] == [{"pageId": site["homePageId"], "path": "/"}, {"pageId": page["id"], "path": "/about"}]
    assert a.get("/stats").json() == {"sites": 1, "pages": 3, "newSubmissions": 1}


def test_3b_status_codes_of_the_actions(a):
    site = a.site()
    sid = site["id"]
    page = a.page(sid, title="P")

    def status(res):
        return res.status_code

    assert status(a.post("/sites", {"name": "Two", "pathPrefix": "/two"})) == 201
    assert status(a.post(f"/sites/{sid}/pages", {"title": "Q"})) == 201
    assert status(a.post(f"/pages/{page['id']}/duplicate")) == 201
    assert status(a.post(f"/sites/{sid}/menus", {"name": "M", "items": []})) == 201
    assert status(a.post(f"/sites/{sid}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]})) == 201
    assert status(upload(a, sid, PNG)) == 201
    assert status(a.post(f"/sites/{sid}/redirects", {"fromPath": "/a", "toPath": "/b"})) == 201
    # this server publishes on the client: versions 201 (the server render is 409 render_on_client)
    assert status(publish_on_client(a, sid, [site["homePageId"], page["id"]])) == 201
    assert status(a.put(f"/pages/{page['id']}", {"revision": 1, "title": "P2"})) == 200
    assert status(a.post(f"/pages/{page['id']}/move", {"parentId": None, "position": 0})) == 200
    assert status(a.post(f"/pages/{page['id']}/revisions/1/restore")) == 200
    assert status(a.post(f"/sites/{sid}/bundle", {"draft": True})) == 200
    v = a.get(f"/sites/{sid}/versions").json()["items"][0]
    assert status(a.post(f"/versions/{v['id']}/activate")) == 200
    assert status(a.delete(f"/pages/{page['id']}")) == 409  # published
    assert status(a.delete(f"/sites/{sid}")) == 204


# ------------------------------------------------------------------ 4. publishing


def test_4_the_stamp_and_both_paths(a):
    site = a.site()
    sid, home = site["id"], site["homePageId"]
    page = a.page(sid, title="About", document=doc(("t", "Hello")))
    first = a.post(f"/sites/{sid}/bundle", {"publish": [home, page["id"]]}).json()
    bundle, stamp = first["bundle"], first["stamp"]
    # the stamp is opaque here: same state, same stamp
    assert isinstance(stamp, str) and stamp
    assert a.post(f"/sites/{sid}/bundle", {"publish": [home, page["id"]]}).json()["stamp"] == stamp
    assert sorted(bundle.keys()) == ["collections", "engine", "forms", "media", "menus", "pages", "parts", "site"]
    assert sorted(bundle["site"].keys()) == sorted(["baseUrl", "basePath", "description", "faviconMediaId", "flows", "footer", "footerMenuId", "footerText", "header", "headerMenuId", "homePageId", "id", "indexable", "language", "logoMediaId", "name", "theme", "title"])
    assert sorted(bundle["pages"][0].keys()) == ["document", "footer", "header", "id", "inSitemap", "itemCollection", "kind", "layout", "path", "seo", "title", "updatedAt"]
    built = fake_build_site(bundle)
    stale = a.post(f"/sites/{sid}/versions", {"stamp": "f" * 64, "publish": [home, page["id"]], "files": built["files"], "routes": built["routes"]})
    assert [stale.status_code, stale.json()["code"], stale.json()["field"]] == [409, "stale", "stamp"]
    client = a.post(f"/sites/{sid}/versions", {"stamp": stamp, "publish": [home, page["id"]], "files": built["files"], "routes": built["routes"]})
    assert [client.status_code, client.json()["number"]] == [201, 1]
    # a changed state is another stamp
    a.put(f"/pages/{page['id']}", {"revision": 1, "title": "About us"})
    assert a.post(f"/sites/{sid}/bundle", {"publish": [home, page["id"]]}).json()["stamp"] != stamp
    # the server never renders
    server = a.post(f"/sites/{sid}/publish", {"publish": [home]})
    assert [server.status_code, server.json()["code"]] == [409, "render_on_client"]
    assert publish_on_client(a, sid).status_code == 201


def test_4b_the_build_checks(a):
    site = a.site()
    sid, home = site["id"], site["homePageId"]
    res = a.post(f"/sites/{sid}/bundle", {"publish": [home]}).json()
    bundle, stamp = res["bundle"], res["stamp"]
    built = fake_build_site(bundle)

    def up(files, routes=None):
        return a.post(f"/sites/{sid}/versions", {"stamp": stamp, "publish": [home], "files": files, "routes": built["routes"] if routes is None else routes})

    def file(path, content_type="text/plain", **extra):
        return {"path": path, "contentType": content_type, "content": "x", **extra}

    bad = [
        ("2501 files", [*built["files"], *[file(f"/f{i}") for i in range(2501)]]),
        ("a path with ..", [*built["files"], file("/a/../b")]),
        ("a path with //", [*built["files"], file("/a//b")]),
        ("a path without a slash", [*built["files"], file("a")]),
        ("a path with a space", [*built["files"], file("/a b")]),
        ("a content type that is not allowed", [*built["files"], file("/a.js", "application/javascript")]),
        ("a status on /about", [*built["files"], file("/about", "text/html", status=404)]),
        ("a status that is not 404", [({**f, "status": 410} if f["path"] == "/404" else f) for f in built["files"]]),
    ]
    for label, files in bad:
        r = up(files)
        assert [label, r.status_code, r.json().get("code")] == [label, 400, "invalid_build"]
    no_file = up([f for f in built["files"] if f["path"] != "/"])
    assert [no_file.status_code, no_file.json()["code"]] == [400, "invalid_build"]
    assert up(built["files"]).status_code == 201


def test_4c_automatic_redirects_and_active_version(a):
    site = a.site()
    page = a.page(site["id"], title="About")
    v1 = publish(a, site["id"], [site["homePageId"], page["id"]])
    a.put(f"/pages/{page['id']}", {"revision": 1, "slug": "team"})
    v2 = publish(a, site["id"], [page["id"]])
    items = a.get(f"/sites/{site['id']}/redirects").json()["items"]
    assert len(items) == 1
    assert (items[0]["fromPath"], items[0]["toPath"], items[0]["auto"]) == ("/about", "/team", True)
    active = a.delete(f"/versions/{v2['id']}")
    assert [active.status_code, active.json()["code"]] == [409, "active_version"]
    assert a.delete(f"/versions/{v1['id']}").status_code == 204
    # activating changes what visitors see, not the pages
    assert a.get(f"/pages/{page['id']}").json()["path"] == "/team"


@pytest.mark.parametrize("kind", STORES)
def test_4d_render_on_the_client(kind):
    h = start_site(kind, configure=lambda b: b.render("client"))
    try:
        a = Api(h)
        site = a.site()
        res = a.post(f"/sites/{site['id']}/publish", {"publish": [site["homePageId"]]})
        assert [res.status_code, res.json()["code"]] == [409, "render_on_client"]
        assert a.get("/info").json()["render"] == "client"
    finally:
        h.dispose()


def test_4e_uses(a):
    site = a.site()
    sid = site["id"]
    media = upload(a, sid, PNG).json()
    form = a.post(f"/sites/{sid}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    page = a.page(sid, title="Uses", slug="uses", document={"version": 1, "blocks": [{"id": "i", "type": "image", "settings": {"image": media["id"]}}, form_block("f", form["id"])]})
    a.put(f"/sites/{sid}", {"logoMediaId": media["id"]})
    m = a.delete(f"/media/{media['id']}")
    assert [m.status_code, m.json()["code"], m.json()["usage"]] == [409, "in_use", {"pages": [{"id": page["id"], "title": "Uses", "path": "/uses"}], "parts": [], "siteFields": ["logoMediaId"]}]
    f = a.delete(f"/forms/{form['id']}")
    assert [f.status_code, f.json()["code"], f.json()["usage"]["pages"]] == [409, "in_use", [{"id": page["id"], "title": "Uses", "path": "/uses"}]]
    menu = a.post(f"/sites/{sid}/menus", {"name": "M", "items": []}).json()
    a.put(f"/sites/{sid}", {"headerMenuId": menu["id"]})
    body = a.delete(f"/menus/{menu['id']}").json()
    assert body["code"] == "in_use" and body["usage"] == {"pages": [], "parts": [], "siteFields": ["headerMenuId"]}


# ------------------------------------------------------------------ 5. serving


def test_5_serving(started):
    a, h = started
    site = a.site(hosts=["demo.example.com"])
    page = a.page(site["id"], title="About", slug="about")
    publish(a, site["id"], [site["homePageId"], page["id"]])

    def get(path, **headers):
        return h.client.get(path, headers={**DEMO, **headers}, follow_redirects=False)

    home = get("/demo")
    assert home.status_code == 200
    assert home.headers["content-security-policy"] == CSP
    assert home.headers["x-content-type-options"] == "nosniff"
    assert home.headers["referrer-policy"] == "strict-origin-when-cross-origin"
    assert home.headers["cache-control"] == "public, max-age=60"
    assert home.headers["etag"]
    assert get("/demo", **{"if-none-match": home.headers["etag"]}).status_code == 304
    css = re.search(r'href="(/demo/assets/[^"]+)"', home.text).group(1)
    assert get(css).headers["cache-control"] == "public, max-age=31536000, immutable"
    # a trailing slash: 301 to the path without it, the query string kept
    slash = get("/demo/about/?a=1")
    assert [slash.status_code, slash.headers["location"]] == [301, "/demo/about?a=1"]
    # an unknown path: the version's /404 file, status 404, the same headers
    missing = get("/demo/nope")
    assert [missing.status_code, missing.headers["content-security-policy"]] == [404, CSP]
    # never /api, /ws or /qd
    assert get("/api/qd/nothing-here").headers.get("content-security-policy") != CSP
    # GET and HEAD only
    assert h.client.post("/demo/about", json={}, headers=DEMO).headers.get("content-security-policy") != CSP
    # a redirect: 301 to the prefix + target; an external target as it is
    a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": "/about"})
    a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/away", "toPath": "https://example.com/x"})
    old = get("/demo/old")
    assert [old.status_code, old.headers["location"]] == [301, "/demo/about"]
    assert get("/demo/away").headers["location"] == "https://example.com/x"


def test_5b_choosing_the_site(started):
    a, h = started
    one = a.site(name="Plain", pathPrefix="")
    publish(a, one["id"], [one["homePageId"]])
    assert h.client.get("/").status_code == 200
    # a root site hands the request on first (a route of another plugin can serve it) and answers its own 404 page when no route serves it
    unknown = h.client.get("/unknown-path")
    assert [unknown.status_code, unknown.headers["content-security-policy"]] == [404, CSP]
    # the same prefix as another site is a conflict when either has no hosts; another prefix is fine, and the site listing the host wins
    assert a.post("/sites", {"name": "Clash", "pathPrefix": "", "hosts": ["demo.example.com"]}).json()["code"] == "address_taken"
    hosted = a.site(name="Hosted", pathPrefix="/x", hosts=["demo.example.com"])
    publish(a, hosted["id"], [hosted["homePageId"]])
    res = h.client.get("/x/unknown-path", headers=DEMO)
    assert [res.status_code, res.headers["content-security-policy"]] == [404, CSP]
    assert re.search(r"<title>([^<]*)</title>", h.client.get("/x", headers=DEMO).text).group(1) == "Hosted"
    # for other hosts the plain site has no /x: it answers its own 404 (after every route)
    assert h.client.get("/x").status_code == 404


# ------------------------------------------------------------------ 6. public routes


def test_6_uploads(started):
    a, h = started
    site = a.site()
    png = upload(a, site["id"], PNG, "x.bin", {"alt": "ok"})
    assert [png.status_code, png.json()["mime"], png.json()["name"]] == [201, "image/png", "x.png"]
    # SVG is a media type now (decided by its root element); an unsafe one is 400 unsafe_svg (see test_site_media_svg.py)
    svg = upload(a, site["id"], b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect width="1" height="1"/></svg>', "a.svg", {"alt": "x"})
    assert [svg.status_code, svg.json()["mime"]] == [201, "image/svg+xml"]
    html = upload(a, site["id"], b"<html><svg/></html>", "a.svg", {"alt": "x"})
    assert [html.status_code, html.json()["code"]] == [415, "unsupported_type"]
    no_alt = upload(a, site["id"], PNG, "a.png", {})
    assert [no_alt.status_code, no_alt.json()["field"]] == [400, "alt"]
    file = h.client.get(f"{png.json()['url']}?v={etag_prefix(png.json()['etag'])}")
    assert file.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert h.client.get(png.json()["url"]).headers["cache-control"] == "public, max-age=300"
    assert file.headers["x-content-type-options"] == "nosniff"
    assert file.headers["content-security-policy"] == "default-src 'none'; sandbox"


def test_6b_form_posts(started):
    a, h = started
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "email", "label": "Email", "type": "email", "required": True}, {"name": "ok", "label": "Ok", "type": "checkbox"}]}).json()
    page = a.page(site["id"], title="Contact", slug="contact", document={"version": 1, "blocks": [form_block("form-1", form["id"])]})
    publish(a, site["id"], [site["homePageId"], page["id"]])

    def post(body, accept=None):
        return h.client.post(f"{PUBLIC}/forms/{form['id']}", data=body, headers={"accept": accept} if accept else {}, follow_redirects=False)

    sent = post({"email": "a@b.co", "_page": "/contact", "_block": "form-1"})
    assert [sent.status_code, sent.headers["location"]] == [303, "/demo/contact#form-1-sent"]
    failed = post({"email": "nope", "_page": "/contact", "_block": "form-1"})
    assert [failed.status_code, failed.headers["location"]] == [303, "/demo/contact#form-1-error"]
    elsewhere = post({"email": "a@b.co", "_page": "/not-a-page", "_block": "!bad"})
    assert [elsewhere.status_code, elsewhere.headers["location"]] == [303, "/demo"]
    assert post({"email": "a@b.co"}, "application/json").json() == {"ok": True}
    invalid = post({"email": "nope"}, "application/json")
    assert [invalid.status_code, invalid.json()["code"], invalid.json()["field"]] == [400, "invalid", "email"]
    missing = post({}, "application/json")
    assert [missing.status_code, missing.json()["code"], missing.json()["field"]] == [400, "required", "email"]
    spam = post({"email": "x", "website": "http://spam"}, "application/json")
    assert [spam.status_code, spam.json()] == [201, {"ok": True}]
    data = [[s["status"], s["data"]] for s in a.get(f"/forms/{form['id']}/submissions").json()["items"]]
    assert ["new", {"email": "a@b.co", "ok": False}] in data
    assert ["spam", {"email": "x"}] in data
    assert h.client.post(f"{PUBLIC}/forms/{MISSING}", data={}).status_code == 404


def test_6c_the_rate_limit(started):
    a, h = started
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()

    def send():
        return h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x"}, headers={"accept": "application/json"})

    for _ in range(10):
        assert send().status_code == 201
    limited = send()
    assert [limited.status_code, limited.json()["code"]] == [429, "too_many_requests"]


# ------------------------------------------------------------------ 6d. review fixes: redirects stay on this server, publish records what it built, build checks


def _raw_get(h, path, host=None):
    """A GET of the path exactly as written (no URL merging), without following redirects."""
    headers = {"host": host} if host else {}
    return h.client.get("http://testserver" + path, headers=headers, follow_redirects=False)


def test_9a_a_request_path_that_could_mean_another_host_is_never_redirected(started):
    a, h = started
    site = a.site(name="Plain", pathPrefix="")
    publish(a, site["id"], [site["homePageId"]])
    hostile = ["//evil.com/", "/\\evil.com/", "///evil.com//", "/%5Cevil.com/", "/%2F%2Fevil.com/", "/%2f%5cevil.com/", "/a%5Cb/", "/%00x/", "//evil.com", "/%ZZ/"]
    for path in hostile:
        res = _raw_get(h, path)
        assert (path, res.status_code in (301, 302, 303), res.headers.get("location")) == (path, False, None)
    hosted = a.site(name="Hosted", pathPrefix="/h", hosts=["demo.example.com"])
    publish(a, hosted["id"], [hosted["homePageId"]])
    for path in ["/h/%5Cevil.com/", "/h/a%5Cb/"]:
        res = _raw_get(h, path, "demo.example.com")
        assert (path, res.status_code, res.headers.get("location"), res.headers.get("content-security-policy")) == (path, 404, None, CSP)
    ok = _raw_get(h, "/h/x/", "demo.example.com")
    assert [ok.status_code, ok.headers["location"]] == [301, "/h/x"]


def test_9b_every_location_of_an_internal_target_stays_on_this_server(started):
    a, h = started
    site = a.site(name="Plain", pathPrefix="")
    publish(a, site["id"], [site["homePageId"]])
    for to_path in ["/\\evil.com", "//evil.com", "/a//b", "/a\\b", "/a\tb", "/a b", "/a\u0001b", "/a\u007fb", "evil.com", "javascript:alert(1)", ""]:
        res = a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/old", "toPath": to_path})
        assert (repr(to_path), res.status_code, res.json().get("field")) == (repr(to_path), 400, "toPath")
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/ok", "toPath": "/new?x=1#top"}).status_code == 201
    assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/ext", "toPath": "https://example.com/x"}).status_code == 201
    # a row written behind the API's back is still not followed
    h.client.portal.call(h.plugin.service.store.save_redirect, {"id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "siteId": site["id"], "fromPath": "/bad", "toPath": "//evil.com", "auto": False, "createdAt": "2026-12-30T10:00:00.000Z"})
    bad = _raw_get(h, "/bad")
    assert (bad.status_code == 301, bad.headers.get("location")) == (False, None)
    assert _raw_get(h, "/ok").headers["location"] == "/new?x=1#top"
    assert _raw_get(h, "/ext").headers["location"] == "https://example.com/x"
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    res = h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x", "_page": "//evil.com", "_block": "b1"}, follow_redirects=False)
    assert [res.status_code, res.headers["location"]] == [303, "/#b1-sent"]


def test_9c_a_publish_records_the_revisions_it_built_from(started):
    from qodalis_server_site import SYSTEM_CALLER

    a, h = started
    site = a.site()
    page = a.page(site["id"], title="About", slug="about", document=doc(("t1", "Old text")))
    store = h.plugin.service.store
    original = store.commit_publish
    state = {"saved": False}

    async def commit(c):
        if not state["saved"]:
            state["saved"] = True
            await h.plugin.service.update_page(page["id"], {"revision": page["revision"], "document": doc(("t1", "New text"))}, SYSTEM_CALLER)
        return await original(c)

    store.commit_publish = commit
    try:
        publish(a, site["id"], [site["homePageId"], page["id"]])
    finally:
        store.commit_publish = original
    after = a.get(f"/pages/{page['id']}").json()
    assert [after["state"], after["publishedRevision"], after["revision"]] == ["changed", page["revision"], page["revision"] + 1]
    live = h.client.get("/demo/about")
    assert "Old text" in live.text and "New text" not in live.text
    publish(a, site["id"], [page["id"]])
    assert "New text" in h.client.get("/demo/about").text
    after = a.get(f"/pages/{page['id']}").json()
    assert (after["state"], after["publishedRevision"]) == ("published", page["revision"] + 1)


def test_9d_an_uploaded_build_is_checked(a):
    site = a.site()
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()
    built = fake_build_site(made["bundle"])

    def upload_build(files):
        return a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": [site["homePageId"]], "files": files, "routes": built["routes"]})

    def with_home(extra):
        return [({**f, "content": f["content"].replace("</body>", extra + "</body>")} if f["path"] == "/" else f) for f in built["files"]]

    def add(file):
        return [*built["files"], file]

    refused = [
        ("a page as text/plain", [({**f, "contentType": "text/plain"} if f["path"] == "/" else f) for f in built["files"]]),
        ("a .css as text/html", add({"path": "/assets/a.css", "contentType": "text/html", "content": "a{}"})),
        ("a .txt as text/css", add({"path": "/x.txt", "contentType": "text/css", "content": "x"})),
        ("an .xml as text/plain", add({"path": "/x.xml", "contentType": "text/plain", "content": "<a/>"})),
        ("a file with another extension", add({"path": "/x.png", "contentType": "text/plain", "content": "x"})),
        ("a file with a dot in a page path", add({"path": "/a.b", "contentType": "text/html", "content": "x"})),
        ("<script", with_home("<script>alert(1)</script>")),
        ("<SCRIPT upper case", with_home("<SCRIPT src=/x.js></SCRIPT>")),
        ("http-equiv", with_home('<meta http-equiv="refresh" content="0;url=https://evil.com">')),
        ("<base", with_home('<base href="https://evil.com/">')),
        ("javascript: address", with_home('<a href="JavaScript:alert(1)">x</a>')),
        ("javascript: unquoted", with_home("<a href=javascript:alert(1)>x</a>")),
        ("an iframe on another host", with_home('<iframe src="https://evil.com/x"></iframe>')),
        ("an iframe without src", with_home("<iframe></iframe>")),
        ("an iframe on a look-alike host", with_home('<iframe src="https://www.youtube-nocookie.com.evil.com/x"></iframe>')),
    ]
    for label, files in refused:
        res = upload_build(files)
        assert (label, res.status_code, res.json().get("code")) == (label, 400, "invalid_build")
    fine = with_home('<iframe src="https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"></iframe><iframe src="https://player.vimeo.com/video/1"></iframe><p>about &lt;script&gt; and javascript: in text</p>')
    assert upload_build(fine).status_code == 201


def test_9e_a_form_export_has_the_consent_column_only_when_the_form_asks_for_it(started):
    from concurrent.futures import ThreadPoolExecutor

    a, h = started
    site = a.site()
    plain = a.post(f"/sites/{site['id']}/forms", {"name": "Plain", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    consent = a.post(f"/sites/{site['id']}/forms", {"name": "Consent", "consentLabel": "I agree", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    h.client.post(f"{PUBLIC}/forms/{plain['id']}", data={"a": "x"})
    h.client.post(f"{PUBLIC}/forms/{consent['id']}", data={"a": "x", "_consent": "on"})

    def header(form_id):
        return a.get(f"/forms/{form_id}/submissions/export").text.split("\r\n")[0]

    assert header(plain["id"]) == "id,createdAt,status,pagePath,a"
    assert header(consent["id"]) == "id,createdAt,status,pagePath,a,_consent"

    def post(_):
        return h.client.post(f"{PUBLIC}/forms/{plain['id']}", data={"a": "y"}, headers={"accept": "application/json"}).status_code

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(post, range(25)))
    assert results.count(201) == 9 and results.count(429) == 16


# ------------------------------------------------------------------ 6e. porter findings


def test_10a_the_audit_entry_of_a_move_records_the_position_the_page_really_has(started):
    a, h = started
    site = a.site()
    p1, p2, p3, p4 = [a.page(site["id"], title=t) for t in "ABCD"]

    def position(body, page_id):
        assert a.post(f"/pages/{page_id}/move", body).status_code == 200
        entry = [e for e in h.audit if e["event"] == "site.page.move"][-1]
        return entry["properties"]["position"]

    assert position({"parentId": None, "position": 0}, p4["id"]) == 0
    assert position({"parentId": None, "position": 2}, p4["id"]) == 2
    assert position({"parentId": None}, p1["id"]) == 4
    assert position({"parentId": None, "position": 100}, p2["id"]) == 4
    assert position({"parentId": p3["id"]}, p1["id"]) == 0
    assert position({"parentId": p3["id"], "position": 0}, p2["id"]) == 0


def test_10b_a_move_or_a_rename_that_gives_a_path_over_400_characters_is_refused(a):
    site = a.site()
    sid = site["id"]

    def slug(c, n=100):
        return c * n

    m = a.page(sid, title="M", slug=slug("m"))
    x = a.page(sid, title="X", slug=slug("x"))
    y = a.page(sid, title="Y", slug=slug("y"), parentId=x["id"])
    a.page(sid, title="Z", slug=slug("z"), parentId=y["id"])
    move = a.post(f"/pages/{x['id']}/move", {"parentId": m["id"]})
    assert [move.status_code, move.json()["code"], move.json()["field"]] == [400, "path_too_long", "parentId"]
    assert a.get(f"/pages/{x['id']}").json()["parentId"] is None
    a1 = a.page(sid, title="A", slug="a")
    b = a.page(sid, title="B", slug=slug("b"), parentId=a1["id"])
    c = a.page(sid, title="C", slug=slug("c"), parentId=b["id"])
    a.page(sid, title="D", slug=slug("d"), parentId=c["id"])
    rename = a.put(f"/pages/{a1['id']}", {"revision": a1["revision"], "slug": slug("a")})
    assert [rename.status_code, rename.json()["code"], rename.json()["field"]] == [400, "path_too_long", "slug"]
    assert a.get(f"/pages/{a1['id']}").json()["slug"] == "a"
    assert a.put(f"/pages/{a1['id']}", {"revision": a1["revision"], "slug": slug("a", 90)}).status_code == 200


def test_10c_restoring_a_revision_whose_media_or_form_was_deleted_is_refused(a):
    from tests.site_helpers import image_block

    site = a.site()
    sid = site["id"]
    media = upload(a, sid, PNG).json()
    form = a.post(f"/sites/{sid}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    page = a.page(sid, title="P", document={"version": 1, "blocks": [image_block("i1", media["id"]), form_block("f1", form["id"])]})
    saved = a.put(f"/pages/{page['id']}", {"revision": page["revision"], "document": doc(("t1", "Plain"))})
    assert saved.status_code == 200
    assert a.delete(f"/media/{media['id']}").status_code == 204
    assert a.delete(f"/forms/{form['id']}").status_code == 204
    restore = a.post(f"/pages/{page['id']}/revisions/{page['revision']}/restore")
    assert [restore.status_code, restore.json()["code"]] == [400, "invalid_document"]
    assert sorted(e["code"] for e in restore.json()["errors"]) == ["unknown_form", "unknown_media"]
    assert a.get(f"/pages/{page['id']}").json()["revision"] == saved.json()["revision"]
    ok_page = a.page(sid, title="Q", document=doc(("t1", "One")))
    a.put(f"/pages/{ok_page['id']}", {"revision": ok_page["revision"], "document": doc(("t1", "Two"))})
    assert a.post(f"/pages/{ok_page['id']}/revisions/1/restore").status_code == 200


def test_10d_publishing_a_site_that_does_not_exist_is_404(a):
    for path, body in [(f"/sites/{MISSING}/publish", {"publish": []}), (f"/sites/{MISSING}/bundle", {"publish": []}),
                       (f"/sites/{MISSING}/versions", {"stamp": "x", "files": [], "routes": []})]:
        res = a.post(path, body)
        assert (path, res.status_code, res.json()["code"]) == (path, 404, "not_found")
    assert a.post("/sites/not-an-id/publish", {"publish": []}).status_code == 404


def test_10e_an_uploaded_build_with_a_route_twice_is_refused(a):
    site = a.site()
    page = a.page(site["id"], title="About", slug="about")
    ids = [site["homePageId"], page["id"]]
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": ids}).json()
    built = fake_build_site(made["bundle"])

    def send(routes):
        return a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": ids, "files": built["files"], "routes": routes})

    for routes in [[*built["routes"], built["routes"][0]], [*built["routes"], {"pageId": page["id"], "path": "/"}]]:
        res = send(routes)
        assert [res.status_code, res.json()["code"], res.json()["field"]] == [400, "invalid_build", "routes"]
    assert send(built["routes"]).status_code == 201


def test_10f_creating_a_record_with_an_id_that_exists_is_a_store_conflict(started):
    from qodalis_server_site.model import StoreConflictError

    a, h = started
    site = a.site()
    store = h.plugin.service.store
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "M", "items": []}).json()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    media = upload(a, site["id"], PNG).json()

    async def run():
        for save, get, rid in [(store.save_site, store.get_site, site["id"]), (store.save_menu, store.get_menu, menu["id"]),
                               (store.save_form, store.get_form, form["id"]), (store.save_media, store.get_media, media["id"])]:
            record = await get(rid)
            with pytest.raises(StoreConflictError):
                await save(record, create=True)

    h.client.portal.call(run)
    # the HTTP layer answers it 409 conflict
    from qodalis_server_site.http import guarded

    @guarded
    async def raises():
        raise StoreConflictError("site")

    res = h.client.portal.call(raises)
    assert [res.status_code, __import__("json").loads(res.body)["code"]] == [409, "conflict"]


def test_10g_a_json_null_for_a_form_field_is_empty(started):
    a, h = started
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "name", "label": "Name", "type": "text", "required": True}, {"name": "note", "label": "Note", "type": "text"}]}).json()

    def post(body):
        return h.client.post(f"{PUBLIC}/forms/{form['id']}", json=body, headers={"accept": "application/json"})

    required = post({"name": None, "note": None})
    assert [required.status_code, required.json()["code"], required.json()["field"]] == [400, "required", "name"]
    assert post({"name": "Ann", "note": None}).status_code == 201
    assert a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["data"] == {"name": "Ann"}
    not_one = post({"name": ["a", "b"]})
    assert [not_one.status_code, not_one.json()["field"]] == [400, "name"]


def test_10h_a_date_field_takes_a_real_calendar_date(started):
    a, h = started
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "day", "label": "Day", "type": "date"}]}).json()

    def post(day):
        return h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"day": day}, headers={"accept": "application/json"})

    for day in ["2026-02-31", "2026-13-01", "2026-00-10", "2027-02-29", "2026-04-31", "2026-2-3", "20260203", "2026-02-03T00:00"]:
        res = post(day)
        assert (day, res.status_code, res.json()["field"]) == (day, 400, "day")
    for day in ["2028-02-29", "2026-12-31", "2026-01-01"]:
        assert (day, post(day).status_code) == (day, 201)


# ------------------------------------------------------------------ 7. limits


def test_7_limits_and_constants():
    assert (LIMITS.MAX_PAGES_PER_SITE, LIMITS.MAX_DEPTH, LIMITS.MAX_HOSTS, LIMITS.MAX_MENU_ITEMS, LIMITS.MAX_FORM_FIELDS, LIMITS.MAX_SELECT_OPTIONS,
            LIMITS.MAX_BUILD_FILES, LIMITS.MAX_BUILD_BYTES, LIMITS.MAX_REVISIONS, LIMITS.MAX_FORM_BODY_BYTES) == (
        2000, 4, 20, 50, 30, 50, 2500, 20 * 1024 * 1024, 50, 64 * 1024)
    assert sorted(RESERVED_ROOT_SLUGS) == ["404", "api", "assets", "qd", "ws"]
    assert list(PAGE_LAYOUTS) == ["default", "narrow", "landing"]
    assert list(SUBMISSION_STATUSES) == ["new", "read", "approved", "rejected", "spam", "done"]


# ------------------------------------------------------------------ 8. permissions


def test_8_permissions(started):
    _, h = started
    names = [p.name for p in h.cli.builder.permissions.all() if p.group == "Site"]
    assert names == ["site:read", "site:edit", "site:publish", "site:design", "site:forms", "site:admin", "site:scripts", "site:themes"]
