"""SVG as site media (Node: ``site-media-svg.test.ts``): any source (upload, link to a file of Files, theme import) when ``svg_problem`` finds nothing; always
served sandboxed; only ever shown in an ``<img>``.  And the ``decorative`` flag of a media item (Node: ``site-media.test.ts``, ``site-themes-apply.test.ts``)."""

from __future__ import annotations

import re

import pytest

from .site_helpers import ADMIN, PNG, PUBLIC, STORES, Api, image_block, publish, start_site, upload
from .test_site_media import link, put

CLEAN = b'<?xml version="1.0"?>\n<!-- a logo -->\n<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10" fill="#c00"/></svg>'
HOSTILE = [
    ("script", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
    ("onload", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><rect width="1" height="1"/></svg>'),
    ("external href", b'<svg xmlns="http://www.w3.org/2000/svg"><image href="https://evil.example/x.png"/></svg>'),
    ("foreignObject", b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div>hi</div></foreignObject></svg>'),
]
SANDBOX = "sandbox; default-src 'none'; style-src 'unsafe-inline'"


@pytest.fixture(params=STORES)
def start(request):
    harnesses = []

    def _start(configure=None):
        h = start_site(request.param, configure=configure)
        harnesses.append(h)
        a = Api(h)
        a.h = h
        return a, a.site()

    yield _start
    for h in harnesses:
        h.dispose()


def test_a_clean_svg_goes_up_whatever_its_name_or_declared_type_and_is_served_as_image_svg_xml_with_the_sandbox_headers(start):
    a, site = start()
    up = upload(a, site["id"], CLEAN, "logo.png", {"alt": "Logo"})
    assert (up.status_code, up.json()["mime"], up.json()["name"]) == (201, "image/svg+xml", "logo.svg")
    res = a.client.get(up.json()["url"])
    assert res.status_code == 200 and res.content == CLEAN
    assert res.headers["content-type"] == "image/svg+xml"
    assert res.headers["content-security-policy"] == SANDBOX
    assert res.headers["x-content-type-options"] == "nosniff"
    assert "content-disposition" not in res.headers
    assert res.headers["access-control-allow-origin"] == "*"
    assert "image/svg+xml" in a.get("/info").json()["mediaTypes"]


def test_a_link_to_a_file_of_files_works_the_same_a_long_comment_before_the_root_element_does_not_hide_it(start):
    a, site = start()
    put(a, "/in/long.svg", b"<!-- " + b"x" * 2000 + b" -->" + re.sub(rb"^[\s\S]*?(<svg)", rb"\1", CLEAN, count=1))
    linked = link(a, site["id"], {"path": "/in/long.svg", "alt": "Long"})
    assert (linked.status_code, linked.json().get("error"), linked.json().get("mime")) == (201, None, "image/svg+xml")


@pytest.mark.parametrize("name,text", HOSTILE)
def test_an_svg_with_a_hostile_part_is_refused_with_400_unsafe_svg_on_upload_and_on_link(start, name, text):
    a, site = start()
    up = upload(a, site["id"], text, "bad.svg", {"alt": "x"})
    assert (up.status_code, up.json()["code"]) == (400, "unsafe_svg")
    assert isinstance(up.json()["error"], str)
    put(a, "/in/bad.svg", text)
    lnk = link(a, site["id"], {"path": "/in/bad.svg", "alt": "x"})
    assert (lnk.status_code, lnk.json()["code"]) == (400, "unsafe_svg")


def test_svg_is_decided_by_content_only(start):
    a, site = start()
    # html with an svg inside, text, an svg declared as a png: only the root element counts
    for data in (b"<html><svg xmlns='http://www.w3.org/2000/svg'/></html>", b"<svgfoo/>", b"hello", b"<svg"):
        res = upload(a, site["id"], data, "x.svg", {"alt": "x"})
        assert (data, res.status_code, res.json()["code"]) == (data, 415, "unsupported_type")
    # a byte order mark, white space, an xml declaration, comments and a doctype before the root element do not hide it
    wrapped = b'\xef\xbb\xbf<?xml version="1.0"?> \n<!-- c -->\n' + CLEAN.split(b"-->\n", 1)[1]
    res = upload(a, site["id"], wrapped, "w.png", {"alt": "x"})
    assert (res.status_code, res.json()["mime"]) == (201, "image/svg+xml")
    # a doctype does not hide the root element from the sniff, but the check refuses it (no entities)
    doctype = upload(a, site["id"], b'<!DOCTYPE svg [<!ENTITY a "b">]><svg xmlns="http://www.w3.org/2000/svg"/>', "d.svg", {"alt": "x"})
    assert (doctype.status_code, doctype.json()["code"]) == (400, "unsafe_svg")


def test_an_svg_replaced_in_files_by_a_hostile_one_reads_changed_and_is_still_served_only_with_the_sandbox_headers(start):
    a, site = start()
    put(a, "/in/logo.svg", CLEAN)
    linked = link(a, site["id"], {"path": "/in/logo.svg", "alt": "Logo"}).json()
    put(a, "/in/logo.svg", HOSTILE[0][1])
    assert a.get(f"/media/{linked['id']}").json()["status"] == "changed"
    res = a.client.get(linked["url"])
    assert [res.status_code, res.headers["content-type"], res.headers["content-security-policy"], res.headers["x-content-type-options"]] == [200, "image/svg+xml", SANDBOX, "nosniff"]
    # replaced by HTML: no longer a picture
    put(a, "/in/logo.svg", b"<html><script>alert(1)</script></html>")
    assert a.get(f"/media/{linked['id']}").json()["status"] == "missing"
    assert a.client.get(linked["url"]).status_code == 404
    assert PUBLIC


def test_a_built_page_shows_an_svg_picture_only_in_an_img_never_inline_in_an_object_or_embed(start):
    a, site = start()
    m = upload(a, site["id"], CLEAN, "logo.svg", {"alt": "Logo"}).json()
    page = a.page(site["id"], title="Pic", slug="pic", document={"version": 1, "blocks": [image_block("i1", m["id"])]})
    publish(a, site["id"], [site["homePageId"], page["id"]])
    html = a.client.get("/demo/pic").text
    assert re.search(r'<img[^>]+src="[^"]*' + re.escape(m["url"].split("/")[5]), html)
    assert not re.search(r"<svg[\s>]", html)
    assert not re.search(r"<(object|embed|iframe)\b", html)


# ---------------------------------------------------------------------------------------------------------------- decorative


def test_a_decorative_picture_needs_no_alt_and_has_none(start):
    a, site = start()
    up = upload(a, site["id"], PNG, "dot.png", {"decorative": "true"})
    assert (up.status_code, up.json()["decorative"], up.json()["alt"]) == (201, True, "")
    assert upload(a, site["id"], PNG, "dot.png", {"decorative": "false", "alt": "A dot"}).json()["decorative"] is False
    assert upload(a, site["id"], PNG, "dot.png", {}).status_code == 400
    assert upload(a, site["id"], PNG, "dot.png", {"decorative": "maybe"}).json()["field"] == "decorative"
    both = upload(a, site["id"], PNG, "dot.png", {"decorative": "true", "alt": "A dot"})
    assert (both.status_code, both.json()["code"], both.json()["field"]) == (400, "decorative_with_alt", "alt")


def test_decorative_by_link_and_by_update_setting_an_alt_text_clears_the_flag(start):
    a, site = start()
    put(a, "/pics/a.png", PNG)
    linked = link(a, site["id"], {"path": "/pics/a.png", "decorative": True})
    assert (linked.status_code, linked.json()["decorative"], linked.json()["alt"]) == (201, True, "")
    assert link(a, site["id"], {"path": "/pics/a.png", "decorative": True, "alt": "x"}).json()["code"] == "decorative_with_alt"
    item = linked.json()
    # an alt text clears the flag; the flag again empties the alt; an image needs one or the other
    assert a.put(f"/media/{item['id']}", {"alt": "A dot"}).json()["decorative"] is False
    again = a.put(f"/media/{item['id']}", {"decorative": True}).json()
    assert (again["decorative"], again["alt"]) == (True, "")
    assert a.put(f"/media/{item['id']}", {"decorative": "yes"}).status_code == 400
    assert a.put(f"/media/{item['id']}", {"decorative": True, "alt": "x"}).json()["code"] == "decorative_with_alt"
    off = a.put(f"/media/{item['id']}", {"decorative": False})
    assert (off.status_code, off.json()["field"]) == (400, "alt")
    # the flag is in the lists and the item
    assert a.get(f"/sites/{site['id']}/media").json()["items"][0]["decorative"] is True
    assert a.get(f"/media/{item['id']}").json()["decorative"] is True


def test_the_bundle_keeps_an_empty_alt_for_a_decorative_picture(start):
    a, site = start()
    m = upload(a, site["id"], PNG, "dot.png", {"decorative": "true"}).json()
    page = a.page(site["id"], title="Pic", slug="pic", document={"version": 1, "blocks": [image_block("i1", m["id"])]})
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]}).json()["bundle"]
    assert bundle["media"][m["id"]]["alt"] == ""
    assert ADMIN
