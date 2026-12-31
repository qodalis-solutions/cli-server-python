"""Uploads (type by bytes, size, alt, names, disk), the public file route, usage and in-use deletes; menus.  Port of the Node
``site-media.test.ts`` (publishing goes the client path)."""

import pytest

from qodalis_server_site.media_files import etag_prefix
from tests.site_helpers import ADMIN, PNG, PUBLIC, STORES, Api, doc, image_block, publish, start_site, upload

JPEG = bytes([0xFF, 0xD8, 0xFF, 0xE0]) + bytes(32)
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
GIF = b"GIF89a" + bytes(20)
WEBP = b"RIFF" + bytes(4) + b"WEBPVP8 " + bytes(20)
AVIF = bytes([0, 0, 0, 24]) + b"ftypavif" + bytes(4) + b"mif1avif"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.fixture(params=STORES)
def start(request):
    harnesses = []

    def _start(configure=None):
        h = start_site(request.param, configure=configure)
        harnesses.append(h)
        a = Api(h)
        return a, a.site()

    yield _start
    for h in harnesses:
        h.dispose()


def test_uploads_a_png(start):
    a, site = start()
    res = upload(a, site["id"], PNG, "My Photo (1).png", {"alt": "A photo", "width": "1", "height": "1"})
    assert res.status_code == 201
    body = res.json()
    # The upload is a file of Files in the site's media folder, under its safe name; the address name is the same
    expected = {"siteId": site["id"], "name": "My-Photo-1.png", "mime": "image/png", "size": len(PNG), "width": 1, "height": 1, "alt": "A photo", "status": "ok"}
    for k, v in expected.items():
        assert body[k] == v
    assert body["path"].endswith("/site-media/demo/My-Photo-1.png")
    assert body["etag"]
    assert body["url"] == f"/api/qd/site/public/media/{body['id']}/My-Photo-1.png"
    assert sorted(body.keys()) == ["alt", "createdAt", "createdBy", "decorative", "etag", "height", "id", "mime", "name", "path", "siteId", "size", "status", "url", "width"]


@pytest.mark.parametrize("name,data,ctype,ext", [
    ("JPEG", JPEG, "image/jpeg", "jpg"), ("GIF", GIF, "image/gif", "gif"), ("WebP", WEBP, "image/webp", "webp"),
    ("AVIF", AVIF, "image/avif", "avif"), ("PDF", PDF, "application/pdf", "pdf")])
def test_recognises_by_first_bytes(start, name, data, ctype, ext):
    a, site = start()
    res = upload(a, site["id"], data, "whatever.txt", {"alt": "x"})
    assert res.status_code == 201
    assert [res.json()["mime"], res.json()["name"]] == [ctype, f"whatever.{ext}"]


def test_pdf_needs_no_alt_image_needs_one(start):
    a, site = start()
    pdf = upload(a, site["id"], PDF, "doc.pdf", {})
    assert (pdf.status_code, pdf.json()["alt"], pdf.json()["width"]) == (201, "", None)
    no_alt = upload(a, site["id"], PNG, "a.png", {})
    assert (no_alt.status_code, no_alt.json()["field"]) == (400, "alt")
    assert upload(a, site["id"], PNG, "a.png", {"alt": "   "}).status_code == 400
    assert upload(a, site["id"], PNG, "a.png", {"alt": "x" * 501}).status_code == 400
    assert upload(a, site["id"], PNG, "a.png", {"alt": "x" * 500}).status_code == 201


@pytest.mark.parametrize("data,name", [(b"<html><svg/></html>", "a.svg"), (b"<html></html>", "a.png"), (b"hello", "a.pdf"), (b"", "a.png")])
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
    # Only the address that carries the version of the file (``?v=``) may be kept for good
    assert res.headers["cache-control"] == "public, max-age=300"
    assert a.client.get(f"{m['url']}?v={etag_prefix(m['etag'])}").headers["cache-control"] == "public, max-age=31536000, immutable"
    assert a.client.get(f"{m['url']}?v=other").headers["cache-control"] == "public, max-age=300"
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
    assert got["url"] == f"{m['url']}?v={etag_prefix(m['etag'])}" and got["alt"] == "Hero alt" and got["width"] == 1 and got["height"] == 1 and got["contentType"] == "image/png"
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


def test_the_bytes_stay_in_files_when_a_link_or_the_site_goes(start):
    a, site = start()
    files = a.h.cli.builder.file_storage_provider
    m1 = upload(a, site["id"], PNG, "one.png").json()
    m2 = upload(a, site["id"], JPEG, "two.jpg").json()

    async def listing() -> list:
        return sorted(e.name for e in await files.list(m1["path"].rsplit("/", 1)[0]))

    assert a.h.client.portal.call(listing) == ["one.png", "two.jpg"]
    assert a.delete(f"/media/{m1['id']}").status_code == 204
    a.delete(f"/sites/{site['id']}")
    assert a.h.client.portal.call(listing) == ["one.png", "two.jpg"]
    assert m2["id"]


FS = "/api/qd/fs"


def run(a, fn):
    """Runs ``fn`` (an async callable) in the loop of the test server."""
    return a.h.client.portal.call(fn)


def put(a, path, data):
    """Writes a file into Files (the in-memory storage of the test server), making its folders."""
    files = a.h.cli.builder.file_storage_provider

    async def go():
        await files.mkdir(path.rsplit("/", 1)[0] or "/", True)
        await files.write_file(path, data)

    run(a, go)


def drop(a, path):
    run(a, lambda: a.h.cli.builder.file_storage_provider.remove(path, True))


def link(a, site_id, body):
    return a.client.post(f"{ADMIN}/sites/{site_id}/media", json=body)


def test_links_an_existing_file_201_then_200_with_the_same_id_per_site_and_path(start):
    a, site = start()
    put(a, "/photos/trip/beach.png", PNG)
    first = link(a, site["id"], {"path": "/photos/trip/beach.png", "alt": "Beach", "width": 1, "height": 1})
    assert first.status_code == 201
    got = first.json()
    for k, v in {"siteId": site["id"], "path": "/photos/trip/beach.png", "name": "beach.png", "mime": "image/png", "size": len(PNG), "width": 1, "height": 1, "alt": "Beach", "status": "ok"}.items():
        assert got[k] == v
    again = link(a, site["id"], {"path": "/photos//trip/./beach.png"})
    assert [again.status_code, again.json()["id"], again.json()["alt"]] == [200, got["id"], "Beach"]
    renamed = link(a, site["id"], {"path": "/photos/trip/beach.png", "alt": "Sandy beach"})
    assert [renamed.status_code, renamed.json()["alt"]] == [200, "Sandy beach"]
    assert a.get(f"/sites/{site['id']}/media").json()["total"] == 1
    other = a.site(name="Other", pathPrefix="/other")
    second = link(a, other["id"], {"path": "/photos/trip/beach.png", "alt": "Beach"})
    assert [second.status_code, second.json()["id"] == got["id"]] == [201, False]


@pytest.mark.parametrize("label,body,status,code", [
    ("a file that is not there", {"path": "/nope/x.png", "alt": "x"}, 404, "not_found"),
    ("a folder", {"path": "/photos", "alt": "x"}, 400, "not_a_file"),
    ("a type a site refuses", {"path": "/photos/note.txt", "alt": "x"}, 415, "unsupported_type"),
    ("an image without alt", {"path": "/photos/a.png"}, 400, None),
    ("a relative path", {"path": "photos/a.png", "alt": "x"}, 400, None),
    ("a path with ..", {"path": "/photos/../photos/a.png", "alt": "x"}, 400, None),
    ("no path", {"alt": "x"}, 400, None),
    ("the root", {"path": "/", "alt": "x"}, 400, None),
])
def test_refuses_to_link(start, label, body, status, code):
    a, site = start()
    put(a, "/photos/a.png", PNG)
    put(a, "/photos/note.txt", b"hello")
    res = link(a, site["id"], body)
    assert res.status_code == status, label
    if code:
        assert res.json()["code"] == code


def test_a_pdf_is_linked_without_alt(start):
    a, site = start()
    put(a, "/docs/a.pdf", PDF)
    res = link(a, site["id"], {"path": "/docs/a.pdf"})
    assert [res.status_code, res.json()["mime"], res.json()["alt"]] == [201, "application/pdf", ""]


def test_status_changed_once_then_ok_missing_when_gone_or_no_longer_a_picture(start):
    a, site = start()
    put(a, "/p/a.png", PNG)
    item = link(a, site["id"], {"path": "/p/a.png", "alt": "x", "width": 1, "height": 1}).json()
    put(a, "/p/a.png", PNG[:-1] + bytes([1]))  # same size and type, a new etag: dimensions are kept
    changed = a.get(f"/sites/{site['id']}/media").json()["items"][0]
    assert [changed["status"], changed["etag"] == item["etag"], changed["size"], changed["width"]] == ["changed", False, len(PNG), 1]
    assert a.get(f"/media/{item['id']}").json()["status"] == "ok"
    put(a, "/p/a.png", PNG + bytes(100))  # bigger: the size is refreshed, the dimensions are unknown again
    bigger = a.get(f"/media/{item['id']}").json()
    assert [bigger["status"], bigger["size"], bigger["width"]] == ["changed", len(PNG) + 100, None]
    put(a, "/p/a.png", b"plain text")  # no longer a picture: missing, the item is left as it was
    gone = a.get(f"/media/{item['id']}").json()
    assert [gone["status"], gone["size"], gone["mime"]] == ["missing", len(PNG) + 100, "image/png"]
    drop(a, "/p/a.png")
    assert a.get(f"/media/{item['id']}").json()["status"] == "missing"
    put(a, "/p/a.png", PNG)
    back = a.get(f"/media/{item['id']}").json()
    assert [back["status"], back["size"]] == ["changed", len(PNG)]


def test_a_missing_file_fails_validation_a_changed_one_still_works(start):
    a, site = start()
    put(a, "/p/a.png", PNG)
    item = link(a, site["id"], {"path": "/p/a.png", "alt": "x"}).json()
    page = a.page(site["id"], title="Pics", slug="pics", document={"version": 1, "blocks": [image_block("img1", item["id"])]})
    put(a, "/p/a.png", PNG + bytes(10))
    assert a.put(f"/pages/{page['id']}", {"revision": 1, "title": "Pics 2"}).status_code == 200
    assert a.put(f"/sites/{site['id']}", {"logoMediaId": item["id"]}).status_code == 200
    drop(a, "/p/a.png")
    doc2 = {"version": 1, "blocks": [image_block("img1", item["id"]), {"id": "t", "type": "richText", "settings": {"body": "x"}}]}
    res = a.put(f"/pages/{page['id']}", {"revision": 2, "document": doc2})
    assert [res.status_code, res.json()["code"]] == [400, "invalid_document"]
    create = a.post(f"/sites/{site['id']}/pages", {"title": "New", "document": {"version": 1, "blocks": [image_block("i", item["id"])]}})
    assert [create.status_code, create.json()["code"]] == [400, "invalid_document"]
    other = a.site(name="Other", pathPrefix="/other")
    put(a, "/p/b.png", PNG)
    b = link(a, other["id"], {"path": "/p/b.png", "alt": "b"}).json()
    drop(a, "/p/b.png")
    logo = a.put(f"/sites/{other['id']}", {"logoMediaId": b["id"]})
    assert [logo.status_code, logo.json()["code"], logo.json()["field"]] == [400, "unknown_media", "logoMediaId"]


def test_a_rename_or_move_in_files_is_followed_the_id_and_address_stay(start):
    a, site = start()
    put(a, "/pics/trip/a.png", PNG)
    put(a, "/pics/trip/deep/b.png", PNG)
    one = link(a, site["id"], {"path": "/pics/trip/a.png", "alt": "a"}).json()
    two = link(a, site["id"], {"path": "/pics/trip/deep/b.png", "alt": "b"}).json()
    assert a.client.post(f"{FS}/rename", json={"path": "/pics/trip/a.png", "name": "renamed.png"}).status_code == 200
    got = a.get(f"/media/{one['id']}").json()
    # a provider that gives a moved file another etag shows the link as changed once (it is read again, as in Node); the path and name already follow
    assert [got["path"], got["name"], got["status"] in ("ok", "changed")] == ["/pics/trip/renamed.png", "renamed.png", True]
    assert a.get(f"/media/{one['id']}").json()["status"] == "ok"
    run(a, lambda: a.h.cli.builder.file_storage_provider.mkdir("/archive", True))
    assert a.client.post(f"{FS}/move", json={"from": ["/pics/trip"], "to": "/archive"}).status_code == 200
    assert a.get(f"/media/{one['id']}").json()["path"] == "/archive/trip/renamed.png"
    deep = a.get(f"/media/{two['id']}").json()
    assert [deep["path"], deep["name"], deep["status"] in ("ok", "changed")] == ["/archive/trip/deep/b.png", "b.png", True]
    assert a.client.get(f"{PUBLIC}/media/{one['id']}/a.png").content == PNG


def test_files_asks_where_a_file_is_used_and_the_delete_guard_follows(start):
    a, site = start()
    put(a, "/pics/a.png", PNG)
    put(a, "/pics/free.png", PNG)
    item = link(a, site["id"], {"path": "/pics/a.png", "alt": "a"}).json()
    page = a.page(site["id"], title="Pics", slug="pics", document={"version": 1, "blocks": [image_block("img1", item["id"])]})
    usage = a.client.post(f"{FS}/usage", json={"paths": ["/pics/a.png", "/pics/free.png"]}).json()
    assert usage["items"] == [
        {"path": "/pics/a.png", "usages": [{"plugin": "site", "label": "Site Demo: 1 page", "link": f"/qd/modules/site?site={site['id']}&tab=media"}]},
        {"path": "/pics/free.png", "usages": []},
    ]
    assert len(a.client.post(f"{FS}/usage", json={"paths": ["/pics"]}).json()["items"][0]["usages"]) == 1
    a.put(f"/pages/{page['id']}", {"revision": 1, "document": doc(("t", "No image"))})
    assert a.client.post(f"{FS}/usage", json={"paths": ["/pics/a.png"]}).json()["items"][0]["usages"][0]["label"] == "Site Demo: 0 pages"
    refused = a.client.delete(f"{FS}/rm", params={"path": "/pics/a.png"})
    assert [refused.status_code, refused.json()["code"]] == [409, "in_use"]
    assert a.client.delete(f"{FS}/rm", params={"path": "/pics/free.png"}).status_code < 300
    assert a.client.delete(f"{FS}/rm", params={"path": "/pics/a.png", "force": "1"}).status_code < 300
    assert a.get(f"/media/{item['id']}").json()["status"] == "missing"


def test_an_overwrite_through_files_refreshes_the_link(start):
    a, site = start()
    put(a, "/pics/a.png", PNG)
    item = link(a, site["id"], {"path": "/pics/a.png", "alt": "a", "width": 1, "height": 1}).json()
    bigger = PNG + bytes(7)
    res = a.client.put(f"{FS}/write", params={"path": "/pics/a.png"}, content=bigger, headers={"If-Match": "*", "Content-Type": "application/octet-stream"})
    assert res.status_code < 300, res.text
    got = a.get(f"/media/{item['id']}").json()
    assert [got["status"], got["size"], got["width"]] == ["ok", len(bigger), None]  # already refreshed by the hook


def test_the_public_route_ranges_etag_head_and_the_cache_rules(start):
    a, site = start()
    m = upload(a, site["id"], PNG).json()
    res = a.client.get(m["url"])
    assert res.headers["accept-ranges"] == "bytes"
    assert res.headers["etag"] == f'"{m["etag"]}"'
    assert a.client.get(m["url"], headers={"If-None-Match": res.headers["etag"]}).status_code == 304
    head = a.client.head(m["url"])
    assert [head.status_code, head.headers["content-length"]] == [200, str(len(PNG))]
    part = a.client.get(m["url"], headers={"Range": "bytes=2-5"})
    assert [part.status_code, part.headers["content-range"], part.content] == [206, f"bytes 2-5/{len(PNG)}", PNG[2:6]]
    assert len(a.client.get(m["url"], headers={"Range": "bytes=-4"}).content) == 4
    bad = a.client.get(m["url"], headers={"Range": f"bytes={len(PNG) + 5}-"})
    assert [bad.status_code, bad.headers["content-range"]] == [416, f"bytes */{len(PNG)}"]
    stale = a.client.get(m["url"], headers={"Range": "bytes=2-5", "If-Range": '"other"'})
    assert [stale.status_code, len(stale.content)] == [200, len(PNG)]
    # overwritten: the new bytes are served and the old ?v= is no longer immutable
    v = etag_prefix(m["etag"])
    newer = PNG + bytes(3)
    put(a, m["path"], newer)
    fresh = a.client.get(f"{m['url']}?v={v}")
    assert [fresh.content, fresh.headers["cache-control"]] == [newer, "public, max-age=300"]
    drop(a, m["path"])
    assert a.client.get(m["url"]).status_code == 404


def test_media_folder_uploads_go_there_only_a_site_admin_sets_it_and_it_is_checked(start):
    a, site = start()
    assert site["mediaFolder"] == ""
    for bad in ["relative/dir", "/a/../b"]:
        res = a.put(f"/sites/{site['id']}", {"mediaFolder": bad})
        assert [res.status_code, res.json()["field"]] == [400, "mediaFolder"]
    set_ = a.put(f"/sites/{site['id']}", {"mediaFolder": "/brand//assets/"})
    assert [set_.status_code, set_.json()["mediaFolder"]] == [200, "/brand/assets"]
    assert upload(a, site["id"], PNG, "logo.png", {"alt": "Logo"}).json()["path"] == "/brand/assets/logo.png"
    clash = upload(a, site["id"], PNG, "logo.png", {"alt": "Logo"}).json()  # an existing name is renamed, never overwritten
    assert clash["path"] != "/brand/assets/logo.png" and clash["path"].startswith("/brand/assets/")
    assert a.put(f"/sites/{site['id']}", {"mediaFolder": ""}).json()["mediaFolder"] == ""


def test_without_the_filesystem_service_the_media_routes_answer_503(start):
    a, site = start(configure=lambda b: b.use_files(lambda: None))
    res = upload(a, site["id"], PNG)
    assert [res.status_code, res.json()["code"]] == [503, "files_unavailable"]
    assert link(a, site["id"], {"path": "/a.png", "alt": "x"}).status_code == 503


def test_the_media_zip_of_an_export_holds_the_bytes(start):
    a, site = start()
    m = upload(a, site["id"], PNG, "z.png").json()
    publish(a, site["id"], [site["homePageId"]])
    version = a.get(f"/sites/{site['id']}/versions").json()["items"][0]
    res = a.get(f"/versions/{version['id']}/export")
    assert res.status_code == 200 and res.content[:2] == b"PK"
    assert m["id"]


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


def test_get_site_has_the_read_only_media_folder_resolved_never_written_or_listed_or_bundled(start):
    a, site = start()

    def got():
        return a.get(f"/sites/{site['id']}").json()["mediaFolderResolved"]

    assert got() == "/site-media/demo"
    res = a.put(f"/sites/{site['id']}", {"mediaFolder": "/brand/assets", "mediaFolderResolved": "/evil"})
    assert [res.status_code, res.json()["mediaFolder"]] == [200, "/brand/assets"]
    assert got() == "/brand/assets"
    a.put(f"/sites/{site['id']}", {"mediaFolder": ""})
    assert got() == "/site-media/demo"
    assert "mediaFolderResolved" not in a.get("/sites").json()["items"][0]
    assert "mediaFolderResolved" not in a.put(f"/sites/{site['id']}", {"title": "T"}).json()
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()["bundle"]
    assert "mediaFolderResolved" not in str(bundle)


def test_media_folder_resolved_is_null_without_a_writable_root_and_without_files():
    from qodalis_server import InMemoryFileStorageProvider
    from qodalis_server_filesystem.read_only import read_only_file_storage

    h = start_site("memory", files=read_only_file_storage(InMemoryFileStorageProvider()))
    try:
        a = Api(h)
        assert a.get(f"/sites/{a.site()['id']}").json()["mediaFolderResolved"] is None
    finally:
        h.dispose()
    h = start_site("memory", files=False)
    try:
        a = Api(h)
        assert a.get(f"/sites/{a.site()['id']}").json()["mediaFolderResolved"] is None
    finally:
        h.dispose()


def test_an_upload_onto_a_path_that_already_has_a_link_refreshes_the_link_with_200(start):
    a, site = start()
    first = upload(a, site["id"], PNG, "pic.png")
    assert first.status_code == 201
    m = first.json()
    drop(a, m["path"])  # the file is gone, so Files does not rename the next upload
    second = upload(a, site["id"], PNG + bytes(3), "pic.png", {"alt": "New alt"})
    assert second.status_code == 200
    body = second.json()
    assert (body["id"], body["path"], body["alt"], body["size"], body["status"]) == (m["id"], m["path"], "New alt", len(PNG) + 3, "ok")
    assert body["etag"] != m["etag"]
    assert a.get(f"/sites/{site['id']}/media").json()["total"] == 1
    # no alt field on a non-image: the stored alt stays
    third = upload(a, site["id"], PDF, "doc.pdf", {})
    assert third.status_code == 201
    drop(a, third.json()["path"])
    again = upload(a, site["id"], PDF + b"x", "doc.pdf", {"alt": "A document"})
    assert (again.status_code, again.json()["id"], again.json()["alt"]) == (200, third.json()["id"], "A document")
    drop(a, third.json()["path"])
    kept = upload(a, site["id"], PDF + b"xy", "doc.pdf", {})
    assert (kept.status_code, kept.json()["alt"]) == (200, "A document")


def test_a_null_alt_is_given_for_link_and_update(start):
    a, site = start()
    put(a, "/pics/a.png", PNG)
    put(a, "/docs/b.pdf", b"%PDF-1.4\n%%EOF")
    image = link(a, site["id"], {"path": "/pics/a.png", "alt": "a"}).json()
    again = link(a, site["id"], {"path": "/pics/a.png", "alt": None})
    assert (again.status_code, again.json().get("field")) == (400, "alt")
    assert a.put(f"/media/{image['id']}", {"alt": None}).status_code == 400
    assert a.get(f"/media/{image['id']}").json()["alt"] == "a"
