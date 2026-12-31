"""Themes, step 6 (Node: site-themes-export.test.ts): a site as a theme package.  The result is installed with source ``export``, downloads like any theme and is
accepted again by the upload of step 2.  The packages are the engine repo's own themes."""

from __future__ import annotations

import json
from typing import Any, Iterator

import pytest

from qodalis_server_site.theme_export import cover_png, unique_ids
from qodalis_server_site.theme_zip import read_zip

from .site_helpers import ADMIN, PNG, STORES, Api, Harness, upload
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme, start_themes, upload_to

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


@pytest.fixture(params=STORES)
def env(request: Any) -> Iterator[tuple[Harness, Api]]:
    h = start_themes(request.param)
    a = Api(h)
    assert upload_to(a, "/themes/upload", pack_theme("harbor"), "h.zip").status_code == 201
    try:
        yield h, a
    finally:
        h.dispose()


def package(a: Api, theme_id: str) -> dict[str, bytes]:
    res = a.get(f"/themes/{theme_id}/download")
    assert res.status_code == 200
    return {f["path"]: bytes(f["content"]) for f in read_zip(res.content)["files"]}


def test_exports_tokens_header_and_footer_the_chosen_pages_and_their_pictures_the_package_is_accepted_again_and_keeps_the_theme_the_site_was_on(env):
    h, a = env
    site = a.site(pathPrefix="/demo")
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    a.put(f"/sites/{site['id']}", {"headerMenuId": menu["id"]})
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "scheme": "pine"}).status_code == 200
    pic = upload(a, site["id"], PNG, "logo.png", {"alt": "The logo"}).json()
    about = a.page(site["id"], title="About us", document={"version": 1, "blocks": [
        {"id": "i1", "type": "image", "settings": {"image": pic["id"]}}, {"id": "r1", "type": "richText", "settings": {"body": "Hello"}}]})

    res = a.post(f"/sites/{site['id']}/theme/export", {"id": "my-look", "name": "My look", "version": "1.0.0", "author": "Me", "description": "Mine",
                                                       "pages": [site["homePageId"], about["id"]]})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["id"] == "my-look" and body["source"] == "export" and body["version"] == "1.0.0" and body["hasScripts"] is True and body["builtin"] is False

    files = package(a, "my-look")
    for name in ["theme.json", "package.json", "screenshots/cover.png", "parts/header.json", "parts/footer.json", "pages/home.json", "pages/about-us.json",
                 "assets/logo.png", "js/harbor.js", "css/harbor.css", "blocks/hours.html"]:
        assert name in files, name
    manifest = json.loads(files["theme.json"])
    assert manifest["id"] == "my-look" and manifest["engine"].startswith("^") and manifest["engine"].endswith(".0")
    assert manifest["defaults"] == {"header": "header", "footer": "footer", "home": "home"} and manifest["pages"] == ["home", "about-us"]
    assert manifest["tokens"]["colors"]["primary"] == "#17456f" or manifest["tokens"]["colors"]["primary"] == "#1f5a47"
    # the own blocks of the theme the site was on keep working, under the id of the copy
    assert "my-look:hours" in [b["type"] for b in manifest["blocks"]]
    # the picture is a package file with its alt text next to the field; the menu is the package's
    page = json.loads(files["pages/about-us.json"])
    assert page["document"]["blocks"][0]["settings"] == {"image": "assets/logo.png", "imageAlt": "The logo"}
    assert '"menu": "header"' in files["parts/header.json"].decode("utf-8")
    assert files["assets/logo.png"] == PNG

    # an export is a package like any other: the same bytes go through the upload (replace: it is installed already)
    again = upload_to(a, "/themes/upload?replace=1", a.get("/themes/my-look/download").content, "my-look.zip")
    assert (again.status_code, again.json()["id"]) == (200, "my-look")
    # and can start a site
    fresh = a.post("/sites", {"name": "Copy", "pathPrefix": "/copy", "themeId": "my-look", "pages": ["home", "about-us"]})
    assert fresh.status_code == 201, fresh.text
    assert any(e["event"] == "site.theme.export" for e in h.audit) and any(e["event"] == "site.theme.install" for e in h.audit)
    assert [e["data"]["source"] for e in h.events if e["type"] == "site:theme-installed"][-1] == "export"
    # the picture of the page came into the new site's media (a PNG: SVG pictures are a later step of the media)
    copied = a.get(f"/sites/{fresh.json()['id']}/media?size=100").json()["items"]
    assert any(m["alt"] == "The logo" and "/theme/my-look/" in m["path"] for m in copied)


def test_a_page_link_goes_to_the_exported_page_a_link_to_a_page_that_is_not_exported_becomes_a_hash(env):
    _h, a = env
    site = a.site(pathPrefix="/demo")
    about = a.page(site["id"], title="About us", document={"version": 1, "blocks": []})
    other = a.page(site["id"], title="Other", document={"version": 1, "blocks": []})
    home = {"version": 1, "blocks": [
        {"id": "b1", "type": "banner", "settings": {"text": "About", "link": {"type": "page", "pageId": about["id"]}}},
        {"id": "b2", "type": "banner", "settings": {"text": "Other", "link": {"type": "page", "pageId": other["id"]}}}]}
    assert a.put(f"/pages/{site['homePageId']}", {"document": home, "revision": 1}).status_code == 200
    res = a.post(f"/sites/{site['id']}/theme/export", {"id": "linked", "name": "Linked", "version": "1.0.0", "author": "Me", "pages": [site["homePageId"], about["id"]]})
    assert res.status_code == 201, res.text
    page = json.loads(package(a, "linked")["pages/home.json"])
    links = [b["settings"]["link"] for b in page["document"]["blocks"]]
    assert links == [{"type": "page", "pageId": "about-us"}, {"type": "url", "url": "#"}]


def test_the_fonts_the_site_uploaded_travel_with_the_theme_a_shared_block_is_replaced_by_a_copy_of_its_part(env):
    _h, a = env
    site = a.site(pathPrefix="/demo")
    woff2 = b"wOF2" + bytes(60)
    font = upload(a, site["id"], woff2, "brand.woff2", {"alt": ""})
    assert font.status_code == 201, font.text
    theme = {**site["theme"], "fontBody": "custom:brand", "fonts": {"custom": [{"id": "brand", "family": "Brand Sans", "media": font.json()["id"], "weight": 400}]}}
    assert a.put(f"/sites/{site['id']}", {"theme": theme}).status_code == 200
    shared = a.post(f"/sites/{site['id']}/parts", {"kind": "shared", "name": "Promo", "document": {"version": 1, "blocks": [{"id": "p1", "type": "richText", "settings": {"body": "Promo text"}}]}}).json()
    page = a.page(site["id"], title="Landing", document={"version": 1, "blocks": [{"id": "s1", "type": "shared", "settings": {"part": shared["id"]}},
                                                                                   {"id": "s2", "type": "shared", "settings": {"part": shared["id"]}}]})
    res = a.post(f"/sites/{site['id']}/theme/export", {"id": "with-font", "name": "With font", "version": "1.0.0", "author": "Me", "pages": [page["id"]],
                                                       "licence": "OFL 1.1 - the font may be redistributed."})
    assert res.status_code == 201, res.text
    warnings = res.json()["warnings"]
    codes = [w["code"] for w in warnings]
    assert "font_included" in codes and "shared_inlined" in codes
    assert "This theme includes the font Brand Sans. Make sure its licence allows redistribution" in next(w for w in warnings if w["code"] == "font_included")["message"]
    assert all(sorted(w) == ["code", "message", "params"] for w in warnings)
    files = package(a, "with-font")
    for name in ["fonts/site-brand.woff2", "css/site-fonts.css", "licenses/site-brand.txt"]:
        assert name in files, name
    assert '--qs-font-body: "Brand Sans"' in files["css/site-fonts.css"].decode("utf-8")
    manifest = json.loads(files["theme.json"])
    assert {"family": "Brand Sans", "file": "fonts/site-brand.woff2", "weight": "400", "style": "normal"} in manifest["fonts"]
    assert "css/site-fonts.css" in manifest["css"] and "fonts" not in manifest["tokens"] and manifest["tokens"]["fontBody"] == "humanist"
    doc = json.loads(files["pages/landing.json"])["document"]
    assert [b["type"] for b in doc["blocks"]] == ["richText", "richText"] and len({b["id"] for b in doc["blocks"]}) == 2
    # and without a licence text the export still works
    again = a.post(f"/sites/{site['id']}/theme/export", {"id": "with-font-2", "name": "With font 2", "version": "1.0.0", "author": "Me", "pages": [page["id"]]})
    assert again.status_code == 201


def test_a_site_on_the_built_in_look_exports_with_a_generated_cover_the_id_must_be_free_409_unless_replace_bad_input_is_400(env):
    _h, a = env
    site = a.site()
    ok = a.post(f"/sites/{site['id']}/theme/export", {"id": "plain", "name": "Plain", "version": "0.1.0", "author": "Me"})
    assert ok.status_code == 201, ok.text
    assert ok.json()["hasScripts"] is False
    assert package(a, "plain")["screenshots/cover.png"][:8] == b"\x89PNG\r\n\x1a\n"
    again = a.post(f"/sites/{site['id']}/theme/export", {"id": "plain", "name": "Plain", "version": "0.1.0", "author": "Me"})
    assert (again.status_code, again.json()["code"]) == (409, "theme_exists")
    replaced = a.post(f"/sites/{site['id']}/theme/export", {"id": "plain", "name": "Plain", "version": "0.1.1", "author": "Me", "replace": True})
    assert (replaced.status_code, replaced.json()["version"]) == (200, "0.1.1")
    for body, field in [({"id": "Bad Id"}, "id"), ({"id": "base"}, "id"), ({"id": "ok-id", "version": "1"}, "version"), ({"id": "ok-id", "pages": ["nope"]}, "pages"),
                        ({"id": "ok-id", "sections": ["nope"]}, "sections")]:
        res = a.post(f"/sites/{site['id']}/theme/export", {"name": "X", "version": "1.0.0", "author": "Me", **body})
        assert (json.dumps(body), res.status_code, res.json()["field"]) == (json.dumps(body), 400, field)
    assert a.post("/sites/nope/theme/export", {"id": "x-y", "name": "X", "version": "1.0.0", "author": "Me"}).status_code == 404
    # the export left the site as it was: nothing of the theme is used by it
    assert a.get("/themes/plain").json()["usedBy"] == 0


def test_an_exported_section_is_a_package_section_and_the_description_defaults_to_a_sentence_naming_the_site(env):
    _h, a = env
    site = a.site(name="Studio", pathPrefix="/demo")
    part = a.post(f"/sites/{site['id']}/parts", {"kind": "shared", "name": "Call out", "document": {"version": 1, "blocks": [{"id": "c1", "type": "richText", "settings": {"body": "Call"}}]}}).json()
    res = a.post(f"/sites/{site['id']}/theme/export", {"id": "sectioned", "name": "Sectioned", "version": "1.0.0", "author": "Me", "sections": [part["id"]]})
    assert res.status_code == 201, res.text
    assert res.json()["description"] == 'Sectioned, made from the site "Studio".'
    files = package(a, "sectioned")
    assert json.loads(files["sections/call-out.json"]) == {"name": "Call out", "category": "Shared", "blocks": [{"id": "c1", "type": "richText", "settings": {"body": "Call"}}]}
    assert json.loads(files["theme.json"])["sections"] == ["call-out"]


def test_unique_ids_and_the_generated_cover():
    assert unique_ids(["About us", "About us", "", "Ünïcode Page"], "page") == ["about-us", "about-us-2", "page", "unicode-page"]
    assert unique_ids(["x" * 80], "page", 40) == ["x" * 37]
    png = cover_png({"colors": {"background": "#ffffff", "surface": "#eeeeee", "primary": "#112233"}})
    assert png[:8] == b"\x89PNG\r\n\x1a\n" and png[12:16] == b"IHDR" and int.from_bytes(png[16:20], "big") == 1600 and int.from_bytes(png[20:24], "big") == 1000
    assert cover_png({}) [:8] == b"\x89PNG\r\n\x1a\n"
