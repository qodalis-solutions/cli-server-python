"""Uploads (type by bytes, size, alt, names, disk), the public file route, usage and in-use deletes; menus.  Port of the Node
``site-media.test.ts`` (publishing goes the client path)."""

import os
import shutil
import tempfile

import pytest

from tests.site_helpers import ADMIN, PNG, PUBLIC, STORES, Api, doc, image_block, publish, start_site, upload

JPEG = bytes([0xFF, 0xD8, 0xFF, 0xE0]) + bytes(32)
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
GIF = b"GIF89a" + bytes(20)
WEBP = b"RIFF" + bytes(4) + b"WEBPVP8 " + bytes(20)
AVIF = bytes([0, 0, 0, 24]) + b"ftypavif" + bytes(4) + b"mif1avif"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.fixture(params=STORES)
def start(request):
    harnesses, dirs = [], []

    def _start(configure=None, media_dir=False):
        if media_dir:
            d = tempfile.mkdtemp(prefix="qd-site-media-")
            dirs.append(d)
            configure = lambda b: b.media_dir(d)  # noqa: E731
        h = start_site(request.param, configure=configure)
        harnesses.append(h)
        a = Api(h)
        return (a, a.site(), d) if media_dir else (a, a.site())

    yield _start
    for h in harnesses:
        h.dispose()
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


def test_uploads_a_png(start):
    a, site = start()
    res = upload(a, site["id"], PNG, "My Photo (1).png", {"alt": "A photo", "width": "1", "height": "1"})
    assert res.status_code == 201
    body = res.json()
    expected = {"siteId": site["id"], "fileName": "My-Photo-1.png", "contentType": "image/png", "size": len(PNG), "width": 1, "height": 1, "alt": "A photo"}
    for k, v in expected.items():
        assert body[k] == v
    assert body["url"] == f"/api/qd/site/public/media/{body['id']}/My-Photo-1.png"
    assert sorted(body.keys()) == ["alt", "contentType", "createdAt", "createdBy", "fileName", "height", "id", "siteId", "size", "url", "width"]


@pytest.mark.parametrize("name,data,ctype,ext", [
    ("JPEG", JPEG, "image/jpeg", "jpg"), ("GIF", GIF, "image/gif", "gif"), ("WebP", WEBP, "image/webp", "webp"),
    ("AVIF", AVIF, "image/avif", "avif"), ("PDF", PDF, "application/pdf", "pdf")])
def test_recognises_by_first_bytes(start, name, data, ctype, ext):
    a, site = start()
    res = upload(a, site["id"], data, "whatever.txt", {"alt": "x"})
    assert res.status_code == 201
    assert [res.json()["contentType"], res.json()["fileName"]] == [ctype, f"whatever.{ext}"]


def test_pdf_needs_no_alt_image_needs_one(start):
    a, site = start()
    pdf = upload(a, site["id"], PDF, "doc.pdf", {})
    assert (pdf.status_code, pdf.json()["alt"], pdf.json()["width"]) == (201, "", None)
    no_alt = upload(a, site["id"], PNG, "a.png", {})
    assert (no_alt.status_code, no_alt.json()["field"]) == (400, "alt")
    assert upload(a, site["id"], PNG, "a.png", {"alt": "   "}).status_code == 400
    assert upload(a, site["id"], PNG, "a.png", {"alt": "x" * 501}).status_code == 400
    assert upload(a, site["id"], PNG, "a.png", {"alt": "x" * 500}).status_code == 201


@pytest.mark.parametrize("data,name", [(SVG, "a.svg"), (b"<html></html>", "a.png"), (b"hello", "a.pdf"), (b"", "a.png")])
def test_refuses_unsupported_types(start, data, name):
    a, site = start()
    res = a.client.post(f"{ADMIN}/sites/{site['id']}/media", data={"alt": "x"}, files={"file": (name, data, "image/png")})
    assert (res.status_code, res.json()["code"]) == (415, "unsupported_type")


def test_no_file_and_bad_dimensions(start):
    a, site = start()
    none = a.client.post(f"{ADMIN}/sites/{site['id']}/media", files={"alt": (None, "x")})
    assert (none.status_code, none.json()["field"]) == (400, "file")
    for bad in ["0", "-1", "1.5", "abc", "20001"]:
        res = upload(a, site["id"], PNG, "a.png", {"alt": "x", "width": bad})
        assert (bad, res.status_code, res.json()["field"]) == (bad, 400, "width")


def test_too_large(start):
    a, site = start(configure=lambda b: b.max_upload_mb(1))
    res = upload(a, site["id"], PNG + bytes(1024 * 1024), "big.png")
    assert (res.status_code, res.json()["code"]) == (413, "too_large")
    assert upload(a, site["id"], PNG + bytes(1024), "ok.png").status_code == 201


def test_upload_to_a_missing_site(start):
    a, _ = start()
    assert upload(a, "01ARZ3NDEKTSV4RRFFQ69G5FAV", PNG).status_code == 404


def test_list_search_page_read_update(start):
    a, site = start()
    one = upload(a, site["id"], PNG, "logo-dark.png", {"alt": "Dark logo"}).json()
    upload(a, site["id"], JPEG, "team.jpg", {"alt": "Our team"})
    assert a.get(f"/sites/{site['id']}/media").json()["total"] == 2
    assert [m["id"] for m in a.get(f"/sites/{site['id']}/media?q=logo").json()["items"]] == [one["id"]]
    assert a.get(f"/sites/{site['id']}/media?q=our%20team").json()["total"] == 1
    assert len(a.get(f"/sites/{site['id']}/media?size=1&page=2").json()["items"]) == 1
    assert a.get(f"/sites/{site['id']}/media?size=0").status_code == 400
    assert a.get(f"/media/{one['id']}").json()["alt"] == "Dark logo"
    assert a.put(f"/media/{one['id']}", {"alt": "Light logo"}).json()["alt"] == "Light logo"
    assert a.put(f"/media/{one['id']}", {"alt": ""}).status_code == 400
    assert a.get("/media/nope").status_code == 404


def test_public_route(start):
    a, site = start()
    m = upload(a, site["id"], PNG).json()
    res = a.client.get(m["url"])
    assert res.status_code == 200
    assert res.content == PNG
    assert res.headers["content-type"] == "image/png"
    assert res.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert a.client.get(m["url"], headers={"If-None-Match": res.headers["etag"]}).status_code == 304
    assert a.client.head(m["url"]).status_code == 200
    assert a.client.get(f"{PUBLIC}/media/01ARZ3NDEKTSV4RRFFQ69G5FAV/x.png").status_code == 404
    assert a.client.get(f"{PUBLIC}/media/not-an-id/x.png").status_code == 404


def test_page_and_bundle_carry_the_media_url(start):
    a, site = start()
    m = upload(a, site["id"], PNG, "hero.png", {"alt": "Hero alt", "width": "1", "height": "1"}).json()
    page = a.page(site["id"], title="Pics", slug="pics", document={"version": 1, "blocks": [image_block("img1", m["id"])]})
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]}).json()["bundle"]
    got = bundle["media"][m["id"]]
    assert got["url"] == m["url"] and got["alt"] == "Hero alt" and got["width"] == 1 and got["height"] == 1 and got["contentType"] == "image/png"
    publish(a, site["id"], [site["homePageId"], page["id"]])
    html = a.client.get("/demo/pics").text
    assert m["url"] in html


def test_usage_and_deleting(start):
    a, site = start()
    m = upload(a, site["id"], PNG, "u.png").json()
    assert a.get(f"/media/{m['id']}/usage").json() == {"pages": [], "parts": [], "siteFields": []}
    page = a.page(site["id"], title="Pics", slug="pics", document={"version": 1, "blocks": [image_block("img1", m["id"])]})
    assert a.get(f"/media/{m['id']}/usage").json() == {"pages": [{"id": page["id"], "title": "Pics", "path": "/pics"}], "parts": [], "siteFields": []}
    in_page = a.delete(f"/media/{m['id']}")
    assert (in_page.status_code, in_page.json()["code"]) == (409, "in_use")
    assert len(in_page.json()["usage"]["pages"]) == 1
    # publish, then remove it from the draft: the published revision still uses it
    publish(a, site["id"], [site["homePageId"], page["id"]])
    a.put(f"/pages/{page['id']}", {"revision": 1, "document": doc(("t", "No image now"))})
    assert a.delete(f"/media/{m['id']}").status_code == 409
    publish(a, site["id"], [page["id"]])
    assert a.get(f"/media/{m['id']}/usage").json()["pages"] == []
    # as a logo, a favicon and an og image
    fields = a.put(f"/sites/{site['id']}", {"logoMediaId": m["id"], "faviconMediaId": m["id"]})
    assert fields.status_code == 200
    assert sorted(a.get(f"/media/{m['id']}/usage").json()["siteFields"]) == ["faviconMediaId", "logoMediaId"]
    assert sorted(a.delete(f"/media/{m['id']}").json()["usage"]["siteFields"]) == ["faviconMediaId", "logoMediaId"]
    a.put(f"/sites/{site['id']}", {"logoMediaId": None, "faviconMediaId": None})
    a.put(f"/pages/{page['id']}", {"revision": 2, "seo": {"ogImageMediaId": m["id"]}})
    assert a.delete(f"/media/{m['id']}").status_code == 409
    a.put(f"/pages/{page['id']}", {"revision": 3, "seo": {"ogImageMediaId": None}})
    publish(a, site["id"], [page["id"]])
    assert a.delete(f"/media/{m['id']}").status_code == 204
    assert a.client.get(m["url"]).status_code == 404


def test_the_logo_must_be_an_image_of_the_site(start):
    a, site = start()
    pdf = upload(a, site["id"], PDF, "a.pdf", {}).json()
    res = a.put(f"/sites/{site['id']}", {"logoMediaId": pdf["id"]})
    assert (res.status_code, res.json()["code"], res.json()["field"]) == (400, "unknown_media", "logoMediaId")
    other = a.site(name="Other", pathPrefix="/other")
    foreign = upload(a, other["id"], PNG, "f.png").json()
    assert a.put(f"/sites/{site['id']}", {"logoMediaId": foreign["id"]}).status_code == 400


def test_a_document_with_foreign_media_is_invalid(start):
    a, site = start()
    other = a.site(name="Other", pathPrefix="/other")
    foreign = upload(a, other["id"], PNG, "f.png").json()
    res = a.post(f"/sites/{site['id']}/pages", {"title": "X", "document": {"version": 1, "blocks": [image_block("i", foreign["id"])]}})
    assert (res.status_code, res.json()["code"]) == (400, "invalid_document")


def test_bytes_on_disk_under_media_dir(start):
    a, site, d = start(media_dir=True)
    m1 = upload(a, site["id"], PNG, "one.png").json()
    m2 = upload(a, site["id"], JPEG, "two.jpg").json()
    assert sorted(os.listdir(d)) == sorted([m1["id"], m2["id"]])
    a.delete(f"/media/{m1['id']}")
    assert not os.path.exists(os.path.join(d, m1["id"]))
    a.delete(f"/sites/{site['id']}")
    assert os.listdir(d) == []


def test_audits_media(start):
    a, site = start()
    m = upload(a, site["id"], PNG).json()
    a.put(f"/media/{m['id']}", {"alt": "new"})
    a.delete(f"/media/{m['id']}")
    events = [e["event"] for e in a.h.audit]
    for ev in ("site.media.upload", "site.media.update", "site.media.delete"):
        assert ev in events


# ---- menus ----

ITEMS = [
    {"label": "Home", "link": {"type": "url", "url": "/"}},
    {"label": "More", "link": {"type": "url", "url": "https://example.com"}, "children": [{"label": "Mail", "link": {"type": "url", "url": "mailto:a@example.com"}}]},
]


def test_menu_crud(start):
    a, site = start()
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": ITEMS})
    assert menu.status_code == 201
    body = menu.json()
    assert body["siteId"] == site["id"] and body["name"] == "Main" and body["items"] == ITEMS
    assert a.get(f"/sites/{site['id']}/menus").json()["total"] == 1
    assert a.get(f"/menus/{body['id']}").json()["name"] == "Main"
    updated = a.put(f"/menus/{body['id']}", {"name": "Primary", "items": [ITEMS[0]]}).json()
    assert updated["name"] == "Primary" and updated["items"] == [ITEMS[0]]
    assert a.delete(f"/menus/{body['id']}").status_code == 204
    assert a.get(f"/menus/{body['id']}").status_code == 404


def _link(url="/"):
    return {"type": "url", "url": url}


BAD_MENUS = [
    ("more than 50 items", {"items": [{"label": f"L{i}", "link": _link()} for i in range(51)]}, "too_many_items"),
    ("two levels of children", {"items": [{"label": "A", "link": _link(), "children": [{"label": "B", "link": _link(), "children": [{"label": "C", "link": _link()}]}]}]}, None),
    ("a javascript: link", {"items": [{"label": "A", "link": _link("javascript:alert(1)")}]}, "invalid_link"),
    ("a page link to a page that does not exist", {"items": [{"label": "A", "link": {"type": "page", "pageId": "nope"}}]}, "unknown_page"),
    ("a link with no type", {"items": [{"label": "A", "link": {}}]}, "invalid_link"),
    ("items that are not a list", {"items": "x"}, None),
]


@pytest.mark.parametrize("label,body,code", BAD_MENUS, ids=[b[0] for b in BAD_MENUS])
def test_refuses_a_bad_menu(start, label, body, code):
    a, site = start()
    res = a.post(f"/sites/{site['id']}/menus", {"name": "Bad", **body})
    assert res.status_code == 400
    if code:
        assert res.json()["code"] == code


def test_fifty_items_are_accepted(start):
    a, site = start()
    items = [{"label": f"L{i}", "link": _link()} for i in range(50)]
    assert a.post(f"/sites/{site['id']}/menus", {"name": "Full", "items": items}).status_code == 201


def test_menu_in_use(start):
    a, site = start()
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": ITEMS}).json()
    a.put(f"/sites/{site['id']}", {"headerMenuId": menu["id"], "footerMenuId": menu["id"]})
    res = a.delete(f"/menus/{menu['id']}")
    assert (res.status_code, res.json()["code"]) == (409, "in_use")
    assert sorted(res.json()["usage"]["siteFields"]) == ["footerMenuId", "headerMenuId"]
    a.put(f"/sites/{site['id']}", {"headerMenuId": None, "footerMenuId": None})
    assert a.delete(f"/menus/{menu['id']}").status_code == 204
    other = a.site(name="Other", pathPrefix="/other")
    foreign = a.post(f"/sites/{other['id']}/menus", {"name": "F", "items": []}).json()
    bad = a.put(f"/sites/{site['id']}", {"headerMenuId": foreign["id"]})
    assert (bad.status_code, bad.json()["field"]) == (400, "headerMenuId")


def test_unpublished_page_link_left_out(start):
    a, site = start()
    live = a.page(site["id"], title="Live", slug="live")
    draft = a.page(site["id"], title="Draft", slug="draft")
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": [
        {"label": "Live link", "link": {"type": "page", "pageId": live["id"]}},
        {"label": "Draft link", "link": {"type": "page", "pageId": draft["id"]}}]}).json()
    a.put(f"/sites/{site['id']}", {"headerMenuId": menu["id"]})
    publish(a, site["id"], [site["homePageId"], live["id"]])
    # the fake engine does not render menus: the rendering assertion on /demo (Live link shown, Draft link hidden) is engine output
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], live["id"]]}).json()["bundle"]
    assert len(bundle["menus"][0]["items"]) == 1
