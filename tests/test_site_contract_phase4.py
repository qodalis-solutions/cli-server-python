"""THE CONTRACT, Phase 4 rules (Node: site-contract-phase4.test.ts; "Phase 4 rules" of CHOICES.md): parts, header and footer choices,
palette, fonts, warnings, normalization on write, the per-site lock, names and usage.  Numbered P4-1 .. as in the Node file; both stores.

Not ported (the engine does not run in Python): the rendered output of P4-7 (the text of a part in the built page) and of P4-10 (the
``@font-face`` of the built stylesheet), the warnings the engine itself makes (P4-7, P4-11: a client sends its own), the engine side of P4-14
(``build_site`` warnings vectors; the Python vectors tests run the validators), and ``POST /publish`` (always 409 ``render_on_client``)."""

from __future__ import annotations

import asyncio
import json
import pathlib
import re

import pytest

from qodalis_server_site.model import SiteError
from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_helpers import PNG, STORES, Api, fake_build_site, form_block, publish, publish_on_client, start_site, upload

WOFF2 = b"wOF2" + bytes(60)
LONE_SURROGATE = re.compile("[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]")
VECTORS = pathlib.Path(__file__).parent / "fixtures" / "site"


def block(block_id, type_, settings=None, **extra):
    return {"id": block_id, "type": type_, "settings": settings or {}, **extra}


def text(block_id, body):
    return block(block_id, "richText", {"body": body})


def doc_of(*blocks):
    return {"version": 1, "blocks": list(blocks)}


def codes(res):
    return [e["code"] for e in res.json()["errors"]]


@pytest.fixture(params=STORES)
def env(request):
    h = start_site(request.param)
    a = Api(h)
    site = a.site()

    def part(**body):
        res = a.post(f"/sites/{site['id']}/parts", body)
        assert res.status_code == 201, (res.status_code, res.text)
        return res.json()

    try:
        yield a, h, site, part, request.param
    finally:
        h.dispose()


def test_p4_1_parts_create_list_get_update_duplicate_delete_names_unique_per_site_and_kind(env):
    a, _, site, part, _ = env
    header = part(kind="header", name="Main header", document=doc_of(text("h1", "Welcome")))
    assert sorted(header) == ["createdAt", "createdBy", "document", "id", "kind", "name", "revision", "siteId", "updatedAt", "updatedBy"]
    assert [header["kind"], header["revision"]] == ["header", 1]
    part(kind="footer", name="Footer")
    part(kind="shared", name="Newsletter")
    snippet = part(kind="snippet", name="Callout")
    part(kind="template", name="Landing")
    assert snippet["document"] == {"version": 1, "blocks": []}
    listed = a.get(f"/sites/{site['id']}/parts").json()
    assert [listed["total"], len(listed["items"])] == [5, 5]
    assert [p["name"] for p in listed["items"]] == ["Callout", "Footer", "Landing", "Main header", "Newsletter"]
    assert "document" not in listed["items"][0]
    assert [p["name"] for p in a.get(f"/sites/{site['id']}/parts?kind=header").json()["items"]] == ["Main header"]
    assert [p["name"] for p in a.get(f"/sites/{site['id']}/parts?q=NEWS").json()["items"]] == ["Newsletter"]
    paged = a.get(f"/sites/{site['id']}/parts?page=2&size=2").json()
    assert [paged["total"], len(paged["items"])] == [5, 2]
    bad_kind = a.get(f"/sites/{site['id']}/parts?kind=nope").json()
    assert [bad_kind["code"], bad_kind["field"]] == ["invalid_kind", "kind"]
    assert a.get(f"/parts/{header['id']}").json()["document"]["blocks"][0]["id"] == "h1"
    # update: the revision is required, a stale one is 409, the kind cannot change
    required = a.put(f"/parts/{header['id']}", {"name": "X"}).json()
    assert [required["code"], required["field"]] == ["revision_required", "revision"]
    saved = a.put(f"/parts/{header['id']}", {"revision": 1, "name": "Top", "document": doc_of(text("h1", "Hi"))})
    assert [saved.status_code, saved.json()["revision"], saved.json()["name"]] == [200, 2, "Top"]
    stale = a.put(f"/parts/{header['id']}", {"revision": 1, "name": "Late"})
    assert [stale.status_code, stale.json()["code"], stale.json()["field"]] == [409, "conflict", "revision"]
    immutable = a.put(f"/parts/{header['id']}", {"revision": 2, "kind": "footer"}).json()
    assert [immutable["code"], immutable["field"]] == ["immutable", "kind"]
    # names
    dup = a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": " top "})
    assert [dup.status_code, dup.json()["code"], dup.json()["field"]] == [409, "name_taken", "name"]
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "footer", "name": "top"}).status_code == 201
    assert a.put(f"/parts/{header['id']}", {"revision": 2, "name": "FOOTER"}).status_code == 200
    # duplicate
    copy = a.post(f"/parts/{header['id']}/duplicate")
    assert [copy.status_code, copy.json()["name"], copy.json()["revision"], copy.json()["kind"]] == [201, "FOOTER (copy)", 1, "header"]
    assert a.post(f"/parts/{header['id']}/duplicate").json()["name"] == "FOOTER (copy 2)"
    # bad input
    res = a.post(f"/sites/{site['id']}/parts", {"name": "x"}).json()
    assert [res["code"], res["field"]] == ["invalid_kind", "kind"]
    res = a.post(f"/sites/{site['id']}/parts", {"kind": "header"}).json()
    assert [res["code"], res["field"]] == ["invalid", "name"]
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "n" * 101}).json()["field"] == "name"
    assert a.get("/parts/builtin-header").status_code == 404
    assert a.get("/parts/builtin-header/usage").status_code == 404
    assert a.get("/parts/NOPE").status_code == 404
    # delete
    assert a.delete(f"/parts/{copy.json()['id']}").status_code == 204
    assert a.get(f"/parts/{copy.json()['id']}").status_code == 404


def test_p4_2_a_site_has_at_most_100_parts(env):
    a, _, site, _, _ = env
    for i in range(100):
        assert a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": f"S{i}"}).status_code == 201
    over = a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": "one more"})
    assert [over.status_code, over.json()["code"]] == [409, "too_many_parts"]


def test_p4_3_documents_of_parts_are_validated_by_kind(env):
    a, _, site, part, _ = env
    shared = part(kind="shared", name="S")

    counter = iter(range(1, 1000))

    def bad(kind_name, *blocks):
        # a counter, not id(blocks): a freed tuple's id is reused and the name would repeat (409)
        return a.post(f"/sites/{site['id']}/parts", {"kind": kind_name, "name": f"n{next(counter)}{kind_name}", "document": doc_of(*blocks)})

    for k in ("header", "footer", "shared"):
        r = bad(k, block("b1", "shared", {"part": shared["id"]}))
        assert [k, r.status_code, r.json()["code"], codes(r)] == [k, 400, "invalid_document", ["shared_in_part"]]
    assert bad("snippet", block("b1", "shared", {"part": shared["id"]})).status_code == 201
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    assert bad("header", block("m1", "menu", {"menu": menu["id"]})).status_code == 201
    assert codes(bad("header", block("m1", "menu", {"menu": "NOPE"}))) == ["unknown_menu"]
    assert codes(bad("snippet", block("b1", "shared", {"part": "NOPE"}))) == ["unknown_part"]
    header = part(kind="header", name="Hh")
    assert codes(bad("snippet", block("b1", "shared", {"part": header["id"]}))) == ["wrong_part_kind"]
    assert codes(bad("header", text("t1", "x"), block("d1", "divider", {}, style={"base": {"background": "palette:nope"}}))) == ["invalid_style"]
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "x1", "document": "no"}).json()["code"] == "invalid_document"


def test_p4_4_header_and_footer_of_a_site_and_of_a_page(env):
    a, _, site, part, _ = env
    header, footer, shared = part(kind="header", name="H"), part(kind="footer", name="F"), part(kind="shared", name="S")

    def put(body):
        return a.put(f"/sites/{site['id']}", body)

    assert put({"header": header["id"], "footer": footer["id"]}).status_code == 200
    read = a.get(f"/sites/{site['id']}").json()
    assert [read["header"], read["footer"]] == [header["id"], footer["id"]]
    for field, id_, code in (("header", footer["id"], "wrong_part_kind"), ("footer", shared["id"], "wrong_part_kind"), ("header", "NOPE", "unknown_part"),
                             ("header", "default", "unknown_part"), ("header", "none", "unknown_part")):
        r = put({field: id_})
        assert [field, id_, r.status_code, r.json()["code"], r.json()["field"]] == [field, id_, 400, code, field]
    r = put({"header": 5}).json()
    assert [r["code"], r["field"]] == ["invalid_type", "header"]
    assert put({"header": None, "footer": ""}).status_code == 200
    assert a.get(f"/sites/{site['id']}").json()["header"] is None
    # pages
    page = a.page(site["id"], title="P", header=header["id"], footer="none")
    assert [page["header"], page["footer"]] == [header["id"], "none"]
    assert a.page(site["id"], title="Q")["header"] == "default"
    wrong = a.post(f"/sites/{site['id']}/pages", {"title": "W", "header": footer["id"]})
    assert [wrong.status_code, wrong.json()["code"], wrong.json()["field"]] == [400, "wrong_part_kind", "header"]
    r = a.post(f"/sites/{site['id']}/pages", {"title": "W", "footer": "NOPE"}).json()
    assert [r["code"], r["field"]] == ["unknown_part", "footer"]
    upd = a.put(f"/pages/{page['id']}", {"revision": 1, "header": None}).json()
    assert [upd["header"], upd["footer"], upd["revision"]] == ["default", "none", 2]
    # the revision keeps them and a restore brings them back
    rev = a.get(f"/pages/{page['id']}/revisions/1").json()
    assert [rev["snapshot"]["header"], rev["snapshot"]["footer"]] == [header["id"], "none"]
    restored = a.post(f"/pages/{page['id']}/revisions/1/restore")
    assert [restored.status_code, restored.json()["header"], restored.json()["revision"]] == [200, header["id"], 3]


def test_p4_5_a_part_in_use_cannot_be_deleted_usage_counts_draft_and_published_revisions(env):
    a, _, site, part, _ = env
    shared, header = part(kind="shared", name="S"), part(kind="header", name="H")
    assert a.get(f"/parts/{shared['id']}/usage").json() == {"pages": [], "parts": [], "siteFields": []}
    page = a.page(site["id"], title="Uses", slug="uses", document=doc_of(block("s1", "shared", {"part": shared["id"]})), header=header["id"])
    snippet = part(kind="snippet", name="Sn", document=doc_of(block("s1", "shared", {"part": shared["id"]})))
    a.put(f"/sites/{site['id']}", {"header": header["id"]})
    usage = a.get(f"/parts/{shared['id']}/usage").json()
    assert usage == {"pages": [{"id": page["id"], "title": "Uses", "path": "/uses", "uses": ["block"]}],
                     "parts": [{"id": snippet["id"], "name": "Sn", "kind": "snippet"}], "siteFields": []}
    d = a.delete(f"/parts/{shared['id']}")
    assert [d.status_code, d.json()["code"], d.json()["usage"]] == [409, "in_use", usage]
    assert a.get(f"/parts/{header['id']}/usage").json() == {
        "pages": [{"id": page["id"], "title": "Uses", "path": "/uses", "uses": ["header"]}], "parts": [], "siteFields": ["header"]}
    assert a.delete(f"/parts/{header['id']}").json()["code"] == "in_use"
    # the page published, then changed so the draft no longer uses the parts: the published revision still does
    publish(a, site["id"], [site["homePageId"], page["id"]])
    a.put(f"/pages/{page['id']}", {"revision": 1, "document": doc_of(text("t1", "No part")), "header": None})
    assert a.get(f"/parts/{shared['id']}/usage").json()["pages"] == [{"id": page["id"], "title": "Uses", "path": "/uses", "uses": ["block"]}]
    assert a.get(f"/parts/{header['id']}/usage").json()["pages"] == [{"id": page["id"], "title": "Uses", "path": "/uses", "uses": ["header"]}]
    # publishing the change and removing the other uses frees them
    publish(a, site["id"], [page["id"]])
    a.put(f"/sites/{site['id']}", {"header": None})
    assert a.delete(f"/parts/{header['id']}").status_code == 204
    assert a.delete(f"/parts/{snippet['id']}").status_code == 204
    assert a.delete(f"/parts/{shared['id']}").status_code == 204


def test_p4_6_a_menu_used_by_a_menu_block_and_a_form_used_by_a_part_cannot_be_deleted(env):
    a, _, site, part, _ = env
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    header = part(kind="header", name="H", document=doc_of(block("m1", "menu", {"menu": menu["id"]})))
    shared = part(kind="shared", name="S", document=doc_of(form_block("f1", form["id"])))
    m = a.delete(f"/menus/{menu['id']}")
    assert [m.status_code, m.json()["code"], m.json()["usage"]["parts"]] == [409, "in_use", [{"id": header["id"], "name": "H", "kind": "header"}]]
    f = a.delete(f"/forms/{form['id']}")
    assert [f.status_code, f.json()["code"], f.json()["usage"]["parts"]] == [409, "in_use", [{"id": shared["id"], "name": "S", "kind": "shared"}]]


def test_p4_7_the_bundle_has_the_parts_it_reaches_the_menu_names_and_the_choices(env):
    a, _, site, part, _ = env
    header = part(kind="header", name="Top", document=doc_of(text("h1", "PART-HEADER-TEXT")))
    part(kind="header", name="Unused", document=doc_of(text("u1", "UNUSED")))
    footer = part(kind="footer", name="Bottom", document=doc_of(text("f1", "PART-FOOTER-TEXT")))
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    shared = part(kind="shared", name="Signup", document=doc_of(form_block("sf", form["id"])))
    a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []})
    a.put(f"/sites/{site['id']}", {"header": header["id"], "footer": footer["id"]})
    page = a.page(site["id"], title="Twice", slug="twice", footer="none",
                  document=doc_of(block("s1", "shared", {"part": shared["id"]}), block("s2", "shared", {"part": shared["id"]})))
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]}).json()["bundle"]
    expected = sorted([(header["id"], "header", "Top"), (footer["id"], "footer", "Bottom"), (shared["id"], "shared", "Signup")])
    assert [(p["id"], p["kind"], p["name"]) for p in bundle["parts"]] == expected
    assert sorted(bundle["parts"][0]) == ["document", "id", "kind", "name"]
    assert bundle["menus"][0]["name"] == "Main"
    assert [bundle["site"]["header"], bundle["site"]["footer"]] == [header["id"], footer["id"]]
    assert [[p["header"], p["footer"]] for p in bundle["pages"]] == [["default", "default"], ["default", "none"]]
    draft = a.post(f"/sites/{site['id']}/bundle", {"draft": True}).json()["bundle"]
    assert len(draft["parts"]) == 3
    # a build is accepted with the parts in the bundle and the stamp is made over them
    assert publish_on_client(a, site["id"], [site["homePageId"], page["id"]]).status_code == 201


def test_p4_8_the_stored_document_is_normalized_on_write(env):
    a, _, site, _, _ = env
    hero = block("h1", "hero", {"title": "T", "layout": "split"}, hideOn=["mobile"])
    page = a.page(site["id"], title="N", slug="n", document=doc_of(hero))
    b = page["document"]["blocks"][0]
    assert "hideOn" not in b
    assert b["style"] == {"mobile": {"hidden": True}}
    assert [b["settings"].get("variant"), b["settings"].get("layout")] == ["image-right", None]
    assert a.get(f"/pages/{page['id']}").json()["document"]["blocks"][0] == b


def test_p4_9_the_palette_styles_use_theme_colours_removing_one_in_use_is_409(env):
    a, _, site, part, _ = env
    theme = a.get(f"/sites/{site['id']}").json()["theme"]
    palette = [{"id": "brand", "name": "Brand", "light": "#aa2200", "dark": "#ff8866"}, {"id": "spare", "name": "Spare", "light": "#00aa22", "dark": "#66ff88"}]
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": palette}}).status_code == 200

    def styled(name):
        return doc_of(block(name, "divider", {}, style={"base": {"background": "palette:brand"}}))

    page = a.page(site["id"], title="S", slug="s", document=styled("d1"))
    assert page["document"]["blocks"][0]["style"]["base"]["background"] == "palette:brand"
    snippet = part(kind="snippet", name="Sn", document=styled("d2"))
    unknown = a.post(f"/sites/{site['id']}/pages", {"title": "U", "document": doc_of(block("x", "divider", {}, style={"base": {"background": "palette:nope"}}))})
    assert codes(unknown) == ["invalid_style"]
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": [palette[0]]}}).status_code == 200
    refused = a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": []}})
    assert [refused.status_code, refused.json()["code"], refused.json()["field"]] == [409, "in_use", "theme"]
    assert refused.json()["usage"] == {"pages": [{"id": page["id"], "title": "S", "path": "/s"}],
                                      "parts": [{"id": snippet["id"], "name": "Sn", "kind": "snippet"}], "siteFields": [], "palette": ["brand"]}
    # the published revision counts when the draft no longer uses it
    a.delete(f"/parts/{snippet['id']}")
    publish(a, site["id"], [site["homePageId"], page["id"]])
    a.put(f"/pages/{page['id']}", {"revision": 1, "document": doc_of(text("t", "plain"))})
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": []}}).json()["code"] == "in_use"
    publish(a, site["id"], [page["id"]])
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": []}}).status_code == 200


def test_p4_10_fonts_woff2_up_to_2_mb_a_theme_font_is_such_an_upload_a_font_in_use_cannot_be_deleted(env):
    a, h, site, _, _ = env
    font = upload(a, site["id"], WOFF2, "brand.woff2", {})
    assert [font.status_code, font.json()["mime"], font.json()["name"]] == [201, "font/woff2", "brand.woff2"]
    assert upload(a, site["id"], b"wOF2" + bytes(2 * 1024 * 1024), "big.woff2", {}).status_code == 413
    assert "font/woff2" in a.get("/info").json()["mediaTypes"]
    image = upload(a, site["id"], PNG, "p.png").json()
    theme = a.get(f"/sites/{site['id']}").json()["theme"]

    def with_font(media):
        return {**theme, "fontHeading": "custom:brand", "fonts": {"custom": [{"id": "brand", "family": "Brand Sans", "media": media}]}}

    png = a.put(f"/sites/{site['id']}", {"theme": with_font(image["id"])})
    assert [png.status_code, png.json()["code"], png.json()["errors"][0]["code"]] == [400, "invalid_theme", "unknown_media"]
    assert a.put(f"/sites/{site['id']}", {"theme": with_font("NOPE")}).status_code == 400
    assert a.put(f"/sites/{site['id']}", {"theme": with_font(font.json()["id"])}).status_code == 200
    assert a.get(f"/media/{font.json()['id']}/usage").json()["siteFields"] == ["theme"]
    assert a.delete(f"/media/{font.json()['id']}").json()["code"] == "in_use"
    # the font is a media of the bundle and the CSP of a served page allows fonts of the site
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()["bundle"]
    assert font.json()["id"] in bundle["media"]
    assert bundle["media"][font.json()["id"]]["contentType"] == "font/woff2"
    publish(a, site["id"], [site["homePageId"]])
    assert "font-src 'self'" in h.client.get("/demo").headers["content-security-policy"]


def test_p4_11_warnings_of_a_version_are_kept_and_cleaned(env):
    a, _, site, _, _ = env
    first = publish_on_client(a, site["id"], [site["homePageId"]])
    assert [first.status_code, first.json()["warnings"]] == [201, []]
    bundle = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()
    built = fake_build_site(bundle["bundle"])

    def send(warnings):
        return a.post(f"/sites/{site['id']}/versions", {"stamp": bundle["stamp"], "files": built["files"], "routes": built["routes"], "warnings": warnings})

    own = ["the form is repeated: two blocks of one form", "another"]
    sent = send(own)
    assert [sent.status_code, sent.json()["warnings"]] == [201, own]
    assert a.get(f"/versions/{sent.json()['id']}").json()["warnings"] == own
    assert [v["warnings"] for v in a.get(f"/sites/{site['id']}/versions").json()["items"]] == [own, []]
    # control characters (NUL and the C1 ones too) are removed, a text is cut at 500 code points, markup stays plain text
    cleaned = send(["a\u0000b\u0085c\u001f<b>x</b>", "😀" * 501])
    assert [cleaned.status_code, cleaned.json()["warnings"][0], len(cleaned.json()["warnings"][1])] == [201, "abc<b>x</b>", 500]
    # more than 100: the first 99 and one line with the rest
    many = send([f"w{i}" for i in range(103)]).json()["warnings"]
    assert [len(many), many[98], many[99]] == [100, "w98", "… and 4 more"]
    assert len(send([f"w{i}" for i in range(100)]).json()["warnings"]) == 100
    bad = send(["ok", 5])
    assert [bad.status_code, bad.json()["code"], bad.json()["field"]] == [400, "invalid_warnings", "warnings"]
    assert send("x").json()["code"] == "invalid_warnings"
    assert send(None).json()["warnings"] == []


def run_in(h, coroutine_function):
    return h.client.portal.call(coroutine_function)


def test_p4_12_part_writes_take_the_site_lock_five_creates_of_one_name_give_one_201(env):
    a, h, site, _, _ = env
    service = h.plugin.service

    async def make():
        try:
            await service.create_part(site["id"], {"kind": "snippet", "name": "Same"}, SYSTEM_CALLER)
            return 201
        except SiteError as err:
            return [err.status, err.code]

    original = service.store.save_part

    async def slow_save(*args, **kwargs):
        await asyncio.sleep(0.02)
        return await original(*args, **kwargs)

    service.store.save_part = slow_save

    async def five():
        return await asyncio.gather(*[make() for _ in range(5)])

    results = run_in(h, five)
    assert sorted(results, key=str) == sorted([201, [409, "name_taken"], [409, "name_taken"], [409, "name_taken"], [409, "name_taken"]], key=str)


def raced(h, service, method, first, second):
    """Runs ``first`` while one call of the service ``method`` is held back after it did its reading (the window of a race, widened),
    starts ``second`` meanwhile; returns ``(first result, second result)``."""
    original = getattr(service, method)

    async def go():
        reached = asyncio.Event()
        used = False

        async def held(*args, **kwargs):
            nonlocal used
            result = await original(*args, **kwargs)
            if not used:
                used = True
                reached.set()
                await asyncio.sleep(0.12)
            return result

        setattr(service, method, held)
        try:
            one = asyncio.ensure_future(first())
            await reached.wait()
            setattr(service, method, original)
            two = await second()
            return await one, two
        finally:
            setattr(service, method, original)

    return run_in(h, go)


async def status_of(fn):
    try:
        result = await fn()
        return [200, result]
    except SiteError as err:
        return [err.status, {"code": err.code, "field": err.field, **(err.extra or {})}]


def test_p4_15_a_site_that_names_a_part_cannot_lose_it_at_the_same_moment(env):
    a, h, site, part, _ = env
    header = part(kind="header", name="H")
    service = h.plugin.service
    update, delete = raced(h, service, "_parts_map", lambda: status_of(lambda: service.update_site(site["id"], {"header": header["id"]}, SYSTEM_CALLER)),
                           lambda: status_of(lambda: service.delete_part(header["id"], SYSTEM_CALLER)))
    assert [update[0], delete[0], delete[1]["code"]] == [200, 409, "in_use"]
    assert a.get(f"/sites/{site['id']}").json()["header"] == header["id"]
    assert publish_on_client(a, site["id"], [site["homePageId"]]).status_code == 201


def test_p4_16_removing_a_palette_colour_and_saving_a_page_that_uses_it_at_the_same_moment(env):
    a, h, site, _, _ = env
    theme = a.get(f"/sites/{site['id']}").json()["theme"]
    assert a.put(f"/sites/{site['id']}", {"theme": {**theme, "palette": [{"id": "brand", "name": "Brand", "light": "#aa2200", "dark": "#ff8866"}]}}).status_code == 200
    page = a.page(site["id"], title="P", slug="p")
    styled = doc_of(block("d", "divider", {}, style={"base": {"background": "palette:brand"}}))
    service = h.plugin.service
    t, pg = raced(h, service, "_check_palette_removal",
                  lambda: status_of(lambda: service.update_site(site["id"], {"theme": {**theme, "palette": []}}, SYSTEM_CALLER)),
                  lambda: status_of(lambda: service.update_page(page["id"], {"revision": 1, "document": styled}, SYSTEM_CALLER)))
    assert [t[0], pg[0]] == [200, 400]
    assert publish_on_client(a, site["id"], [site["homePageId"], page["id"]]).status_code == 201


def test_p4_17_deleting_a_menu_and_saving_a_part_with_a_block_of_it_at_the_same_moment(env):
    a, h, site, part, _ = env
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    service = h.plugin.service
    delete, save = raced(h, service, "_usage_of", lambda: status_of(lambda: service.delete_menu(menu["id"], SYSTEM_CALLER)),
                         lambda: status_of(lambda: service.create_part(
                             site["id"], {"kind": "snippet", "name": "M", "document": doc_of(block("m1", "menu", {"menu": menu["id"]}))}, SYSTEM_CALLER)))
    assert [delete[0], save[0]] == [200, 400]
    menu2 = a.post(f"/sites/{site['id']}/menus", {"name": "Second", "items": []}).json()
    part(kind="snippet", name="M2", document=doc_of(block("m1", "menu", {"menu": menu2["id"]})))
    refused = a.delete(f"/menus/{menu2['id']}")
    assert [refused.status_code, refused.json()["code"]] == [409, "in_use"]


def test_p4_18_deleting_a_font_and_naming_it_in_the_theme_at_the_same_moment(env):
    a, h, site, _, _ = env
    font = upload(a, site["id"], WOFF2, "brand.woff2", {}).json()
    theme = a.get(f"/sites/{site['id']}").json()["theme"]
    with_font = {**theme, "fonts": {**(theme.get("fonts") or {}), "custom": [{"id": "brand", "family": "Brand Sans", "media": font["id"]}]}}
    service = h.plugin.service
    delete, put = raced(h, service, "media_usage", lambda: status_of(lambda: service.delete_media(font["id"], SYSTEM_CALLER)),
                        lambda: status_of(lambda: service.update_site(site["id"], {"theme": with_font}, SYSTEM_CALLER)))
    assert [delete[0], put[0], put[1]["code"]] == [200, 400, "invalid_theme"]


def test_p4_19_deleting_a_form_and_saving_a_part_with_a_block_of_it_at_the_same_moment(env):
    a, h, site, _, _ = env
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    service = h.plugin.service
    delete, save = raced(h, service, "_usage_of", lambda: status_of(lambda: service.delete_form(form["id"], SYSTEM_CALLER)),
                         lambda: status_of(lambda: service.create_part(
                             site["id"], {"kind": "snippet", "name": "F", "document": doc_of(form_block("f1", form["id"]))}, SYSTEM_CALLER)))
    assert [delete[0], save[0]] == [200, 400]
    assert save[1]["errors"][0]["code"] == "unknown_form"


def test_p4_20_a_copy_is_named_name_copy_cut_by_code_points_the_suffix_never_cut(env):
    a, _, site, part, _ = env
    emoji = part(kind="snippet", name="a" * 99 + "😀")
    assert len(emoji["name"]) == 100
    first = a.post(f"/parts/{emoji['id']}/duplicate").json()
    second = a.post(f"/parts/{emoji['id']}/duplicate").json()
    assert first["name"] == "a" * 93 + " (copy)"
    assert second["name"] == "a" * 91 + " (copy 2)"
    for base in ("😀" * 100, "x" * 100):
        p = part(kind="footer", name=base)
        c1 = a.post(f"/parts/{p['id']}/duplicate").json()["name"]
        c2 = a.post(f"/parts/{p['id']}/duplicate").json()["name"]
        for n in (c1, c2):
            assert len(n) == 100
            assert not LONE_SURROGATE.search(n)
        assert c1.endswith(" (copy)") and c2.endswith(" (copy 2)")
    short = part(kind="shared", name="Box")
    assert a.post(f"/parts/{short['id']}/duplicate").json()["name"] == "Box (copy)"
    again = a.post(f"/parts/{short['id']}/duplicate").json()
    assert again["name"] == "Box (copy 2)"
    assert a.post(f"/parts/{again['id']}/duplicate").json()["name"] == "Box (copy 2) (copy)"
    # a page keeps the same rule for its title (200 code points)
    page = a.page(site["id"], title="😀" * 200, slug="emoji")
    copy = a.post(f"/pages/{page['id']}/duplicate").json()
    assert [len(copy["title"]), copy["title"].endswith(" (copy)"), bool(LONE_SURROGATE.search(copy["title"]))] == [200, True, False]


def test_p4_21_names_trimmed_nfc_same_after_nfc_and_lower_casing_no_case_folding(env):
    a, _, site, part, _ = env
    nfc = part(kind="header", name="  Café  ")
    assert nfc["name"] == "Caf\u00e9"
    dup = a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "CAFE\u0301"})
    assert [dup.status_code, dup.json()["code"]] == [409, "name_taken"]
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "header", "name": "cafe\u0301"}).status_code == 409
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "footer", "name": "cafe\u0301"}).status_code == 201
    assert part(kind="snippet", name="Straße")["name"] == "Straße"
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": "STRASSE"}).status_code == 201
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": "STRAßE"}).status_code == 409
    found = a.get(f"/sites/{site['id']}/parts", params={"q": "CAFE\u0301"}).json()
    assert sorted(p["kind"] for p in found["items"]) == ["footer", "header"]
    assert [p["name"] for p in a.get(f"/sites/{site['id']}/parts?q=strasse").json()["items"]] == ["STRASSE"]
    # 100 code points are fine (an astral character is one), 101 are not
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "template", "name": "😀" * 100}).status_code == 201
    assert a.post(f"/sites/{site['id']}/parts", {"kind": "template", "name": "😀" * 101}).json()["field"] == "name"


def test_p4_22_the_list_is_ordered_by_the_stored_name_in_code_unit_order_then_by_id(env):
    a, _, site, part, _ = env
    for name in ["b", "a", "Z", "é", "e", "Ab", "_x", "10", "9"]:
        part(kind="snippet", name=name)
    part(kind="shared", name="B")
    same1 = part(kind="footer", name="same")
    same2 = part(kind="header", name="same")
    names = [p["name"] for p in a.get(f"/sites/{site['id']}/parts?size=100").json()["items"]]
    assert names[:11] == ["10", "9", "Ab", "B", "Z", "_x", "a", "b", "e", "same", "same"]
    assert names[11] == "é"
    ids = [p["id"] for p in a.get(f"/sites/{site['id']}/parts?size=100&q=same").json()["items"]]
    assert ids == sorted([same1["id"], same2["id"]])


def test_p4_23_audit_events_of_parts(env):
    a, h, site, part, _ = env
    created = part(kind="shared", name="S")
    a.put(f"/parts/{created['id']}", {"revision": 1, "name": "S2"})
    copy = a.post(f"/parts/{created['id']}/duplicate").json()
    a.delete(f"/parts/{copy['id']}")
    events = [[e["event"], e["properties"]] for e in h.audit if str(e["event"]).startswith("site.part.")]
    assert events == [
        ["site.part.create", {"siteId": site["id"], "partId": created["id"], "kind": "shared"}],
        ["site.part.update", {"siteId": site["id"], "partId": created["id"], "kind": "shared", "revision": 2}],
        ["site.part.create", {"siteId": site["id"], "partId": copy["id"], "from": created["id"], "kind": "shared"}],
        ["site.part.delete", {"siteId": site["id"], "partId": copy["id"], "kind": "shared"}],
    ]


def test_p4_24_a_copy_counts_toward_the_100_parts(env):
    a, _, site, _, _ = env
    for i in range(100):
        assert a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": f"S{i}"}).status_code == 201
    first = a.get(f"/sites/{site['id']}/parts?size=1").json()["items"][0]
    copy = a.post(f"/parts/{first['id']}/duplicate")
    assert [copy.status_code, copy.json()["code"]] == [409, "too_many_parts"]


def test_p4_25_a_background_image_inside_a_part_counts_as_a_media_use(env):
    a, _, site, part, _ = env
    image = upload(a, site["id"], PNG, "bg.png").json()
    sn = part(kind="snippet", name="Bg", document=doc_of(block("d", "divider", {}, style={"base": {"backgroundImage": image["id"]}})))
    assert a.get(f"/media/{image['id']}/usage").json()["parts"] == [{"id": sn["id"], "name": "Bg", "kind": "snippet"}]
    d = a.delete(f"/media/{image['id']}")
    assert [d.status_code, d.json()["code"]] == [409, "in_use"]


def test_p4_26_nulls_in_part_requests(env):
    a, _, site, part, _ = env
    bad = a.post(f"/sites/{site['id']}/parts", {"kind": "snippet", "name": "N", "document": None})
    assert [bad.status_code, bad.json()["code"]] == [400, "invalid_document"]
    made = part(kind="snippet", name="N")
    assert made["document"] == {"version": 1, "blocks": []}
    assert a.put(f"/parts/{made['id']}", {"revision": 1, "document": None}).json()["code"] == "invalid_document"
    assert a.put(f"/parts/{made['id']}", {"revision": 1, "name": None}).json()["field"] == "name"
    assert a.put(f"/parts/{made['id']}", {"revision": 1, "name": "  "}).json()["field"] == "name"
    assert a.put(f"/parts/{made['id']}", {"revision": 1, "kind": None}).json()["code"] == "immutable"
    assert a.put(f"/parts/{made['id']}", []).status_code == 400
    assert a.put(f"/parts/{made['id']}", {"revision": 1}).status_code == 200


def test_p4_27_revisions_read_in_todays_shape(env):
    a, h, site, _, kind = env
    page = a.page(site["id"], title="Old", slug="old", document=doc_of(text("t", "x")))
    store = h.plugin.service.store
    old = run_in(h, lambda: store.get_revision(page["id"], 1))
    del old["snapshot"]["header"], old["snapshot"]["footer"]
    old["snapshot"]["document"] = doc_of(block("h1", "hero", {"title": "T", "layout": "split"}, hideOn=["mobile"]))
    if kind == "memory":
        store._revisions[(page["id"], 1)] = old
    else:
        async def rewrite():
            async def fn(c):
                await c.db.query(f"UPDATE {c.t('SiteRevisions')} SET {c.q('Snapshot')} = ? WHERE {c.q('PageId')} = ? AND {c.q('Revision')} = ?",
                                [json.dumps(old["snapshot"]), page["id"], 1])

            await store._session(fn)

        run_in(h, rewrite)
    rev = a.get(f"/pages/{page['id']}/revisions/1").json()
    assert [rev["snapshot"]["header"], rev["snapshot"]["footer"]] == ["default", "default"]
    b = rev["snapshot"]["document"]["blocks"][0]
    assert ["hideOn" in b, b["style"], b["settings"].get("variant"), b["settings"].get("layout")] == [False, {"mobile": {"hidden": True}}, "image-right", None]


def test_p4_29_a_font_of_exactly_2_mib_is_accepted_and_a_chrome_choice_without_a_part_is_refused_at_the_bundle(env):
    a, h, site, part, _ = env
    exact = b"wOF2" + bytes(2 * 1024 * 1024 - 4)
    assert upload(a, site["id"], exact, "exact.woff2", {}).status_code == 201
    assert upload(a, site["id"], exact + b"\x00", "over.woff2", {}).status_code == 413
    header = part(kind="header", name="H")
    page = a.page(site["id"], title="P", slug="p", header=header["id"])
    store = h.plugin.service.store
    run_in(h, lambda: store.delete_part(header["id"]))
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]})
    assert [res.status_code, res.json()["code"]] == [400, "invalid_document"]
    assert [[e["pageId"], e["path"], e["code"]] for e in res.json()["errors"]] == [[page["id"], "header", "unknown_part"]]
    # the site's own choice: the path is site.header
    footer = part(kind="footer", name="F")
    a.put(f"/sites/{site['id']}", {"footer": footer["id"]})
    run_in(h, lambda: store.delete_part(footer["id"]))
    res = a.post(f"/sites/{site['id']}/bundle", {"draft": True})
    assert [e["path"] for e in res.json()["errors"] if "pageId" not in e] == ["site.footer"]


def test_p4_28_the_usage_reads_published_revisions_in_batches(env):
    a, h, site, part, _ = env
    shared = part(kind="shared", name="S")
    ids = [site["homePageId"]]
    for i in range(50):
        ids.append(a.page(site["id"], title=f"P{i}", slug=f"p{i}", document=doc_of(block("s", "shared", {"part": shared["id"]})))["id"])
    assert publish_on_client(a, site["id"], ids).status_code == 201
    for page_id in ids[1:]:
        assert a.put(f"/pages/{page_id}", {"revision": 1, "title": "Edited"}).status_code == 200
    store = h.plugin.service.store
    calls = {"get_revision": 0, "get_revisions": 0, "keys": 0}
    one, many = store.get_revision, store.get_revisions

    async def counted_one(*x):
        calls["get_revision"] += 1
        return await one(*x)

    async def counted_many(keys):
        calls["get_revisions"] += 1
        calls["keys"] += len(keys)
        return await many(keys)

    store.get_revision, store.get_revisions = counted_one, counted_many
    try:
        usage = a.get(f"/parts/{shared['id']}/usage").json()
        assert len(usage["pages"]) == 50
        assert calls == {"get_revision": 0, "get_revisions": 1, "keys": 50}
        assert a.delete(f"/parts/{shared['id']}").status_code == 409
        assert [calls["get_revision"], calls["get_revisions"]] == [0, 2]
    finally:
        store.get_revision, store.get_revisions = one, many


# -- vectors through the API -----------------------------------------------------------------------------------------------


def test_p4_14_the_theme_vectors_also_through_put_sites():
    cases = json.loads((VECTORS / "theme.json").read_text(encoding="utf-8"))
    assert len(cases) >= 46
    h = start_site("memory")
    try:
        a = Api(h)
        site = a.site()
        for c in cases:
            if c.get("mediaIds") or '"media"' in json.dumps(c["theme"]):
                continue  # needs uploads of this site
            res = a.put(f"/sites/{site['id']}", {"theme": c["theme"]})
            if not c["errors"]:
                assert [c["name"], res.status_code] == [c["name"], 200]
            else:
                body = res.json()
                got = [{"path": e["path"], "code": e["code"]} for e in body["errors"]]
                assert [c["name"], res.status_code, body["code"], got] == [c["name"], 400, "invalid_theme", c["errors"]]
    finally:
        h.dispose()
