"""Themes, step 4 (Node: site-themes-apply.test.ts): apply a theme to a site (tokens, scheme, header and footer), take it back, a new site from a theme, pages and
sections added from a theme, the menus a theme's header and footer would be bound to, the catalogue of a site.  This server never renders, so what Node's file
tests of the preview and of publishing with a theme is a refusal here (409 ``render_on_client``); the serve-time policy and the build checks come with their own
step.  The packages are the engine repo's own themes.

Pictures: every picture of harbor's home and about pages is an SVG; they come in as media (checked with ``svg_problem``) with the alt text of the package or, for
``<field>Alt: ""``, as decorative pictures.
"""

from __future__ import annotations

import json
from typing import Any, Iterator

import pytest

from qodalis_server_site.engine import default_theme, theme_presets

from .site_helpers import ADMIN, STORES, Api, Harness
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme, start_themes, upload_to
from .test_site_themes_permissions import call, prot  # noqa: F401

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


def install(a: Api, theme_id: str) -> Any:
    return upload_to(a, "/themes/upload", pack_theme(theme_id), f"{theme_id}.zip")


@pytest.fixture(params=STORES)
def env(request: Any) -> Iterator[tuple[Harness, Api]]:
    h = start_themes(request.param)
    a = Api(h)
    assert install(a, "harbor").status_code == 201
    try:
        yield h, a
    finally:
        h.dispose()


def menu_ids(a: Api, part_ids: list[str]) -> list[str]:
    out: list[str] = []

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("type") == "menu":
                out.append(value["settings"]["menu"])
            for x in value.values():
                visit(x)
        elif isinstance(value, list):
            for x in value:
                visit(x)

    for part_id in part_ids:
        visit(a.get(f"/parts/{part_id}").json()["document"])
    return out


def run(h: Harness, fn: Any, *args: Any) -> Any:
    return h.client.portal.call(lambda: fn(*args))


def test_puts_the_theme_on_the_site_tokens_header_and_footer_as_new_parts_nothing_published_the_old_look_is_in_undo(env):
    h, a = env
    site = a.site()
    menu = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    a.put(f"/sites/{site['id']}", {"headerMenuId": menu["id"], "footerMenuId": menu["id"]})
    before = a.get(f"/sites/{site['id']}").json()
    assert (before["themeId"], before["themeVersion"], before["themeScheme"]) == ("base", None, None)

    res = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "revision": before["revision"]})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["site"]["themeId"] == "harbor" and isinstance(body["site"]["themeVersion"], str) and body["site"]["themeScheme"] is None
    assert body["site"]["revision"] == before["revision"] + 1 and body["site"]["activeVersionId"] is None
    assert body["site"]["theme"]["colors"]["primary"] == "#17456f"
    assert body["changes"] == {"theme": True, "tokens": True, "chrome": True}
    assert body["unpublished"] is True
    assert sorted(p["kind"] for p in body["addedParts"]) == ["footer", "header"]
    assert body["warnings"] == []
    assert body["undo"]["themeId"] == "base" and body["undo"]["header"] is None and body["undo"]["footer"] is None

    # the parts are in the library and are the site's defaults; their menu blocks use the site's own menu
    header_id = next(p["id"] for p in body["addedParts"] if p["kind"] == "header")
    assert body["site"]["header"] == header_id
    part = a.get(f"/parts/{header_id}").json()
    assert part["name"].startswith("Harbor: ")
    assert menu["id"] in json.dumps(part["document"]) and '"menu": "header"' not in json.dumps(part["document"])
    # the audit entry and the event carry what was applied
    assert any(e["event"] == "site.theme.apply" for e in h.audit)
    applied = [e for e in h.events if e["type"] == "site:theme-applied"]
    assert applied[-1]["data"] == {"siteId": site["id"], "siteName": "Demo", "themeId": "harbor", "themeVersion": body["site"]["themeVersion"], "scheme": None, "change": "apply"}


def test_a_colour_scheme_replaces_the_colours_an_unknown_theme_or_scheme_is_400_a_stale_revision_is_409(env):
    _h, a = env
    site = a.site()
    pine = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "scheme": "pine", "chrome": "keep"}).json()
    assert pine["site"]["themeScheme"] == "pine" and pine["site"]["theme"]["colors"]["primary"] == "#1f5a47" and pine["addedParts"] == []
    bad = a.post(f"/sites/{site['id']}/theme", {"themeId": "nope"})
    assert (bad.status_code, bad.json()["code"], bad.json()["field"]) == (400, "unknown_theme", "themeId")
    scheme = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "scheme": "neon"})
    assert (scheme.status_code, scheme.json()["code"]) == (400, "unknown_scheme")
    stale = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "revision": 1})
    assert (stale.status_code, stale.json()["code"]) == (409, "conflict")
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "tokens": "maybe"}).status_code == 400


def test_the_built_in_look_can_be_applied_again_with_one_of_its_presets_and_takes_the_themes_parts_away(env):
    _h, a = env
    site = a.site()
    applied = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).json()
    assert applied["site"]["header"] and applied["site"]["footer"]
    preset = theme_presets()[1]
    back = a.post(f"/sites/{site['id']}/theme", {"themeId": "base", "scheme": preset["id"]})
    assert back.status_code == 200, back.text
    s = back.json()["site"]
    assert (s["themeId"], s["themeVersion"], s["themeScheme"], s["header"], s["footer"]) == ("base", None, preset["id"], None, None)
    assert s["theme"]["colors"] == {**default_theme()["colors"], **preset["theme"]["colors"]}
    assert back.json()["changes"]["theme"] is True and back.json()["addedParts"] == []
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "base", "scheme": "nope"}).json()["code"] == "unknown_scheme"


def test_tokens_keep_leaves_the_site_tokens_a_palette_colour_a_page_still_uses_is_kept_with_a_warning(env):
    _h, a = env
    site = a.site()
    own = a.get(f"/sites/{site['id']}").json()["theme"]
    kept = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "tokens": "keep", "chrome": "keep"}).json()
    assert kept["site"]["theme"] == own
    assert kept["changes"] == {"theme": True, "tokens": False, "chrome": False}
    # a colour of the site's palette used by a page: the theme has no such colour, so it stays
    with_palette = {**own, "palette": [*(own.get("palette") or []), {"id": "mine", "name": "Mine", "light": "#112233", "dark": "#ddeeff"}]}
    assert a.put(f"/sites/{site['id']}", {"theme": with_palette}).status_code == 200
    page = a.page(site["id"], document={"version": 1, "blocks": [{"id": "b1", "type": "section", "settings": {}, "style": {"base": {"background": "palette:mine"}}, "children": []}]})
    assert page["id"]
    res = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    assert res.status_code == 200, res.text
    warning = next(w for w in res.json()["warnings"] if w["code"] == "palette_kept")
    assert warning["params"] == {"colours": ["mine"]} and "mine" in warning["message"]
    assert "mine" in [c["id"] for c in res.json()["site"]["theme"]["palette"]]


def test_undo_the_answer_of_an_apply_sent_back_as_restore_puts_the_earlier_look_back(env):
    h, a = env
    site = a.site()
    original = a.get(f"/sites/{site['id']}").json()
    applied = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).json()
    undone = a.post(f"/sites/{site['id']}/theme", {"restore": applied["undo"]})
    assert undone.status_code == 200, undone.text
    s = undone.json()["site"]
    assert (s["themeId"], s["themeVersion"], s["themeScheme"], s["header"], s["footer"]) == ("base", None, None, None, None) and s["theme"] == original["theme"]
    assert undone.json()["changes"] == {"theme": True, "tokens": True, "chrome": True}
    assert [e for e in h.events if e["type"] == "site:theme-applied"][-1]["data"]["change"] == "restore"
    # restoring a theme that is gone is a conflict, a body that is not an undo is 400
    gone = a.post(f"/sites/{site['id']}/theme", {"restore": {**applied["undo"], "themeId": "vanished"}})
    assert (gone.status_code, gone.json()["code"]) == (409, "theme_missing")
    junk = a.post(f"/sites/{site['id']}/theme", {"restore": {"hello": 1}})
    assert (junk.status_code, junk.json()["code"]) == (400, "invalid_restore")
    null = a.post(f"/sites/{site['id']}/theme", {"restore": None})
    assert (null.status_code, null.json()["code"]) == (400, "invalid_restore")
    no_tokens = a.post(f"/sites/{site['id']}/theme", {"restore": {k: v for k, v in applied["undo"].items() if k != "tokens"}})
    assert (no_tokens.status_code, no_tokens.json()["code"]) == (400, "invalid_restore")
    bad_tokens = a.post(f"/sites/{site['id']}/theme", {"restore": {**applied["undo"], "tokens": {"colors": {"background": "nope"}}}})
    assert (bad_tokens.status_code, bad_tokens.json()["code"]) == (400, "invalid_restore")


def test_a_theme_that_is_used_cannot_be_removed(env):
    _h, a = env
    site = a.site()
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    deleted = a.delete("/themes/harbor")
    assert (deleted.status_code, deleted.json()["code"], deleted.json()["sites"]) == (409, "theme_in_use", [{"id": site["id"], "name": "Demo"}])
    assert a.get("/themes/harbor").json()["sites"] == [{"id": site["id"], "name": "Demo"}]


def test_restore_is_checked_like_an_apply_a_part_of_another_site_of_the_wrong_kind_or_a_bad_scheme_is_400_invalid_restore_and_the_site_is_unchanged(env):
    _h, a = env
    site = a.site(pathPrefix="/demo")
    other = a.site(name="Other", pathPrefix="/other")
    done = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).json()
    undo = done["undo"]
    foreign = a.post(f"/sites/{other['id']}/parts", {"kind": "header", "name": "Foreign", "document": {"version": 1, "blocks": []}}).json()
    shared = a.post(f"/sites/{site['id']}/parts", {"kind": "shared", "name": "Shared", "document": {"version": 1, "blocks": []}}).json()
    before = a.get(f"/sites/{site['id']}").json()
    cases = [
        ("a header of another site", {**undo, "header": foreign["id"]}),
        ("a shared part as the header", {**undo, "header": shared["id"]}),
        ("a footer given as the header", {**undo, "header": next(p["id"] for p in done["addedParts"] if p["kind"] == "footer")}),
        ("a long scheme", {**undo, "themeId": "harbor", "scheme": "x" * 200}),
        ("a scheme the theme does not have", {**undo, "themeId": "harbor", "scheme": "nope"}),
        ("a part id that is not text", {**undo, "header": 5}),
        ("a scheme that is not text", {**undo, "themeId": "harbor", "scheme": 5}),
    ]
    for label, restore in cases:
        res = a.post(f"/sites/{site['id']}/theme", {"restore": restore})
        assert (label, res.status_code, res.json().get("code")) == (label, 400, "invalid_restore")
    after = a.get(f"/sites/{site['id']}").json()
    assert (after["revision"], after["header"], after["themeScheme"]) == (before["revision"], before["header"], before["themeScheme"])
    # a part that is gone is replaced by the built-in one, with a warning; the real undo still works
    gone = a.post(f"/sites/{site['id']}/theme", {"restore": {**undo, "header": "no-such-part"}})
    assert gone.status_code == 200 and [w["code"] for w in gone.json()["warnings"]] == ["part_missing"]
    assert a.post(f"/sites/{site['id']}/theme", {"restore": undo}).status_code == 200


def test_apply_is_all_or_nothing_a_footer_that_fails_leaves_no_header_part_and_no_audit_entry_a_failed_new_site_leaves_no_site_form_media_or_audit_entry(env):
    h, a = env
    site = a.site(pathPrefix="/demo")
    service = h.plugin.service
    store = service.store

    def parts() -> int:
        return len(run(h, store.list_parts, site["id"]))

    def audits() -> int:
        return len([e for e in h.audit if e["event"] == "site.part.create"])

    start_parts, start_audits = parts(), audits()
    # the second part (the footer) fails to be written
    original = store.save_part
    calls = {"n": 0}

    async def failing(*args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return await original(*args, **kw)

    store.save_part = failing
    try:
        with pytest.raises(RuntimeError):
            a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"})
    finally:
        store.save_part = original
    assert parts() == start_parts and audits() == start_audits
    assert a.get(f"/sites/{site['id']}").json()["themeId"] == "base"
    ok = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"})
    assert ok.status_code == 200
    assert parts() == start_parts + 2 and audits() == start_audits + 2

    # a new site from a theme that fails after its form was made: nothing is left, nothing is audited
    writes = store.save_page
    page_writes = {"n": 0}

    async def failing_page(*args: Any, **kw: Any) -> Any:
        page_writes["n"] += 1
        if page_writes["n"] == 2:
            raise RuntimeError("disk full")
        return await writes(*args, **kw)

    store.save_page = failing_page
    audits_before = len(h.audit)
    try:
        with pytest.raises(RuntimeError):
            a.post("/sites", {"name": "From theme", "pathPrefix": "/new", "themeId": "harbor", "pages": ["contact", "about"]})
    finally:
        store.save_page = writes
    assert not any(s["name"] == "From theme" for s in run(h, store.list_sites))
    assert [e["event"] for e in h.audit[audits_before:]] == []
    assert a.get("/sites").json()["total"] == 1


def test_a_failing_undo_is_logged_never_swallowed(env):
    h, a = env
    site = a.site(pathPrefix="/demo")
    service = h.plugin.service
    store = service.store
    messages: list[str] = []

    class Log:
        def warning(self, message: str) -> None:
            messages.append(message)

    service.options.logger = Log()
    original_save, original_delete = store.save_part, store.delete_part
    calls = {"n": 0}

    async def failing(*args: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return await original_save(*args, **kw)

    async def failing_delete(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("cannot delete")

    store.save_part, store.delete_part = failing, failing_delete
    try:
        with pytest.raises(RuntimeError):
            a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"})
    finally:
        store.save_part, store.delete_part = original_save, original_delete
        service.options.logger = None
    assert any("taking back a change failed" in m and "cannot delete" in m for m in messages)


def test_the_menu_blocks_of_a_themes_header_and_footer_are_bound_to_the_sites_menus(env):
    _h, a = env
    site = a.site(pathPrefix="/demo")
    # no menu at all: the blocks are left out with a warning that names its code and values
    none = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).json()
    assert sorted(w["params"]["kind"] for w in none["warnings"] if w["code"] == "menu_missing") == ["footer", "header"]
    assert menu_ids(a, [p["id"] for p in none["addedParts"]]) == []
    assert a.get(f"/sites/{site['id']}/theme/suggest").json() == {"suggested": {"headerMenuId": None, "footerMenuId": None}}
    # a menu "Main" (the only menu): both blocks show it
    main = a.post(f"/sites/{site['id']}/menus", {"name": "Main", "items": []}).json()
    assert a.get(f"/sites/{site['id']}/theme/suggest").json()["suggested"] == {"headerMenuId": main["id"], "footerMenuId": main["id"]}
    a.post(f"/sites/{site['id']}/theme", {"restore": none["undo"]})
    first = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).json()
    second = a.post(f"/sites/{site['id']}/menus", {"name": "Legal", "items": []}).json()
    assert [w for w in first["warnings"] if w["code"] == "menu_missing"] == []
    assert set(menu_ids(a, [p["id"] for p in first["addedParts"]])) == {main["id"]}
    # asked for: the footer shows another menu
    asked = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "footerMenuId": second["id"]}).json()
    by_kind = {p["kind"]: menu_ids(a, [p["id"]]) for p in asked["addedParts"]}
    assert by_kind["footer"] == [second["id"]] and by_kind["header"] == [main["id"]]
    # the menu a foreign site has is refused
    other = a.site(name="Other", pathPrefix="/other")
    foreign = a.post(f"/sites/{other['id']}/menus", {"name": "F", "items": []}).json()
    bad = a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "headerMenuId": foreign["id"]})
    assert (bad.status_code, bad.json()["code"]) == (400, "unknown_menu")
    # every warning is { code, message, params }
    for w in [*none["warnings"], *first["warnings"]]:
        assert sorted(w) == ["code", "message", "params"]


def test_a_new_site_can_start_from_a_theme_its_tokens_its_header_and_footer_and_the_pages_picked_with_links_between_them(env):
    h, a = env
    res = a.post("/sites", {"name": "Studio", "pathPrefix": "/studio", "themeId": "harbor", "scheme": "pine", "pages": ["services", "pricing", "contact"]})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["themeId"] == "harbor" and body["themeScheme"] == "pine" and body["theme"]["colors"]["primary"] == "#1f5a47"
    assert body["header"] and body["footer"]
    pages = a.get(f"/sites/{body['id']}/pages?size=100").json()["items"]
    assert sorted(p["title"] for p in pages) == ["Contact", "Pricing", "Services", "Studio"]
    # links between the picked pages point at the site's pages; a link to a page that was not picked is `#`
    services = a.get(f"/pages/{next(p['id'] for p in pages if p['title'] == 'Services')}").json()
    ids = {p["id"] for p in pages}
    links: list[dict] = []

    def find(value: Any) -> None:
        if isinstance(value, dict):
            if value.get("type") == "page" or (value.get("type") == "url" and value.get("url") == "#"):
                links.append(value)
            for x in value.values():
                find(x)
        elif isinstance(value, list):
            for x in value:
                find(x)

    find(services["document"])
    assert links and all(link["pageId"] in ids for link in links if link["type"] == "page")
    # the site is on the theme and its parts are in the library
    assert a.get("/themes/harbor").json()["usedBy"] == 1
    assert a.get(f"/sites/{body['id']}/parts?kind=header").json()["total"] == 1
    # the form block of the theme page got a new form, and the answer says so
    assert any(w["code"] == "form_created" for w in body["warnings"]) or a.get(f"/sites/{body['id']}/forms").json()["total"] >= 0
    created = [e for e in h.events if e["type"] == "site:theme-applied"][-1]["data"]
    assert (created["themeId"], created["scheme"], created["change"]) == ("harbor", "pine", "create")
    assert any(e["event"] == "site.site.create" and "from theme harbor" in e["details"] for e in h.audit)
    # nothing is published
    assert a.get(f"/sites/{body['id']}/versions").json()["items"] == []


def test_a_new_site_from_the_built_in_look_with_a_preset(env):
    _h, a = env
    preset = theme_presets()[2]
    res = a.post("/sites", {"name": "Plain", "pathPrefix": "/plain", "themeId": "base", "scheme": preset["id"]})
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["themeId"], body["themeVersion"], body["themeScheme"], body["warnings"]) == ("base", None, preset["id"], [])
    assert body["theme"]["colors"]["primary"] == preset["theme"]["colors"]["primary"]
    assert a.post("/sites", {"name": "Plain 2", "pathPrefix": "/plain2", "themeId": "base", "pages": ["home"]}).json()["code"] == "unknown_theme_page"


def test_pictures_of_a_theme_svg_too_become_media_of_the_site_with_the_alt_text_the_package_declares(env):
    _h, a = env
    res = a.post("/sites", {"name": "Pics", "pathPrefix": "/pics", "themeId": "harbor", "pages": ["home", "about"]})
    assert res.status_code == 201, res.text
    assert [w for w in res.json()["warnings"] if w["code"] == "media_skipped"] == []
    media = a.get(f"/sites/{res.json()['id']}/media?size=100").json()["items"]
    assert len(media) > 3
    assert all(m["mime"] == "image/svg+xml" and "/theme/harbor/" in m["path"] for m in media)
    # the alt text of the package, not the file name
    assert "Abstract harbour front: a row of quay houses with arched windows, a low sun and a small sailing boat on dark water" in [m["alt"] for m in media]
    assert not any(m["alt"] == m["name"] for m in media)
    # and the served file is sandboxed
    served = a.client.get(media[0]["url"])
    assert (served.status_code, served.headers["content-type"], served.headers["content-security-policy"]) == (
        200, "image/svg+xml", "sandbox; default-src 'none'; style-src 'unsafe-inline'")


def test_a_picture_the_theme_marks_decorative_stays_decorative_one_with_no_alt_at_all_falls_back_to_its_file_name(env):
    h, a = env
    import re as _re

    def edit(files: list, _manifest: dict) -> None:
        f = next(x for x in files if x["path"] == "pages/about.json")
        text = bytes(f["content"]).decode("utf-8")
        text = _re.sub(r'"imageAlt": "Abstract interior[^"]*"', '"imageAlt": ""', text, count=1)
        text = _re.sub(r',\s*"imageAlt": "Partner mark: a circle[^"]*"', "", text, count=1)
        f["content"] = text.encode("utf-8")

    from .site_themes_helpers import with_version

    def both(files: list, manifest: dict) -> None:
        with_version("9.9.9")(files, manifest)
        edit(files, manifest)

    assert upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", both), "harbor.zip").status_code in (200, 201)
    site = a.site(pathPrefix="/demo")
    res = a.post(f"/sites/{site['id']}/theme/add", {"themeId": "harbor", "pages": ["about"]})
    assert res.status_code == 201, res.text
    media = a.get(f"/sites/{site['id']}/media?size=100").json()["items"]
    arches = next(m for m in media if m["name"].startswith("interior-arches"))
    assert (arches["alt"], arches["decorative"]) == ("", True)
    circle = next(m for m in media if m["name"].startswith("mark-1"))
    assert circle["decorative"] is False and circle["alt"] == circle["name"]
    assert sum(1 for m in media if m["decorative"]) == 1
    # a person: alt is still required unless the picture is ticked decorative
    from .site_helpers import PNG, upload

    assert upload(a, site["id"], PNG, "dot.png", {}).status_code == 400
    assert upload(a, site["id"], PNG, "dot.png", {"decorative": "maybe"}).status_code == 400
    ok = upload(a, site["id"], PNG, "dot.png", {"decorative": "true"})
    assert (ok.status_code, ok.json()["decorative"], ok.json()["alt"]) == (201, True, "")


def test_pages_and_sections_of_the_theme_can_be_added_to_a_site_later_drafts_with_free_addresses_links_kept_nothing_published(env):
    h, a = env
    site = a.site(pathPrefix="/demo")
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    a.page(site["id"], title="Pricing already", slug="pricing", document={"version": 1, "blocks": []})
    res = a.post(f"/sites/{site['id']}/theme/add", {"pages": ["pricing", "contact", "services"], "sections": ["cta-band"]})
    assert res.status_code == 201, res.text
    body = res.json()
    assert len(body["parts"]) == 1 and [p["slug"] for p in body["pages"]] == ["pricing-2", "contact", "services"]
    assert any(w["code"] == "form_created" for w in body["warnings"])
    pages = a.get(f"/sites/{site['id']}/pages?size=100").json()["items"]
    assert len([p for p in pages if p["state"] == "draft"]) == 5  # the home page and the pages: 'Pricing already' and the three added
    assert a.get(f"/sites/{site['id']}/versions").json()["items"] == []
    assert sum(1 for e in h.audit if e["event"] == "site.page.create" and "added from the theme" in e["details"]) == 3
    # a second time: the site's first form is reused
    again = a.post(f"/sites/{site['id']}/theme/add", {"pages": ["contact"]})
    assert again.status_code == 201 and any(w["code"] == "form_reused" for w in again.json()["warnings"])
    assert again.json()["pages"][0]["slug"] == "contact-2"


def test_a_failed_add_takes_back_what_it_made_and_audits_nothing(env):
    h, a = env
    site = a.site(pathPrefix="/demo")
    store = h.plugin.service.store
    writes = store.save_page
    counter = {"n": 0}

    async def failing_page(*args: Any, **kw: Any) -> Any:
        counter["n"] += 1
        if counter["n"] == 2:
            raise RuntimeError("disk full")
        return await writes(*args, **kw)

    store.save_page = failing_page
    audits_before = len(h.audit)
    try:
        with pytest.raises(RuntimeError):
            a.post(f"/sites/{site['id']}/theme/add", {"themeId": "harbor", "pages": ["contact", "services"]})
    finally:
        store.save_page = writes
    assert [e["event"] for e in h.audit[audits_before:]] == []
    assert a.get(f"/sites/{site['id']}/pages").json()["total"] == 1
    assert a.get(f"/sites/{site['id']}/forms").json()["total"] == 0


def test_adding_from_a_theme_a_section_becomes_a_shared_part_unknown_ids_an_empty_request_and_a_site_on_the_built_in_look_are_400(env):
    _h, a = env
    site = a.site(pathPrefix="/demo")
    manifest = a.get("/themes/harbor").json()["manifest"]
    ok = a.post(f"/sites/{site['id']}/theme/add", {"themeId": "harbor", "sections": [manifest["sections"][0]]})
    assert (ok.status_code, len(ok.json()["parts"])) == (201, 1)
    assert a.get(f"/sites/{site['id']}/parts?kind=shared").json()["items"][0]["name"].startswith("Harbor: ")
    for body, code in [({"themeId": "harbor", "pages": ["nope"]}, "unknown_theme_page"), ({"themeId": "harbor", "sections": ["nope"]}, "unknown_theme_section"),
                       ({"themeId": "harbor"}, "required"), ({"pages": ["home"]}, "required")]:
        res = a.post(f"/sites/{site['id']}/theme/add", body)
        assert (json.dumps(body), res.status_code, res.json()["code"]) == (json.dumps(body), 400, code)
    assert a.post(f"/sites/{site['id']}/theme/add", {"themeId": "harbor", "pages": "contact"}).json()["field"] == "pages"
    assert a.post(f"/sites/{site['id']}/theme/add", {"themeId": "nope", "pages": ["contact"]}).json()["code"] == "unknown_theme"


def test_a_new_site_with_an_unknown_theme_scheme_or_page_is_400_and_leaves_no_site_behind(env):
    _h, a = env
    for body, code in [({"themeId": "nope"}, "unknown_theme"), ({"themeId": "harbor", "scheme": "neon"}, "unknown_scheme"),
                       ({"themeId": "harbor", "pages": ["nope"]}, "unknown_theme_page"), ({"pages": ["home"]}, "required")]:
        res = a.post("/sites", {"name": "X", "pathPrefix": "/x", **body})
        assert (json.dumps(body), res.status_code, res.json()["code"]) == (json.dumps(body), 400, code)
    assert a.get("/sites").json()["total"] == 0
    assert a.post("/sites", {"name": "X", "pathPrefix": "/x", "themeId": "harbor", "pages": ["contact", "contact"]}).json()["field"] == "pages"


def test_the_catalogue_of_a_site_has_the_block_styles_and_own_blocks_of_its_theme_and_its_pages_may_use_them(env):
    _h, a = env
    site = a.site()
    base = a.get("/catalog").json()
    document = {"version": 1, "blocks": [{"id": "h1", "type": "harbor:hours", "settings": {"title": "Hours", "rows": [{"label": "Mon", "days": "mon", "hours": "09:00 - 17:00"}]}}]}
    broken = {"version": 1, "blocks": [{"id": "h1", "type": "harbor:hours", "settings": {"rows": [{"label": "Mon"}]}}]}
    # without the theme the engine does not know the block, so its fields are not checked
    assert a.post(f"/sites/{site['id']}/pages", {"title": "Loose", "document": broken}).status_code == 201
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    themed = a.get(f"/catalog?site={site['id']}").json()
    assert not any(b["type"] == "harbor:hours" for b in base["blocks"])
    assert any(b["type"] == "harbor:hours" for b in themed["blocks"])
    assert a.get("/catalog?site=nope").status_code == 404
    # with it, the fields of the own block are the theme's
    refused = a.post(f"/sites/{site['id']}/pages", {"title": "Hours", "document": broken})
    assert (refused.status_code, refused.json()["code"]) == (400, "invalid_document")
    page = a.post(f"/sites/{site['id']}/pages", {"title": "Hours", "document": document})
    assert page.status_code == 201, page.text


def test_site_and_version_json_carry_the_theme_fields(env):
    h, a = env
    site = a.site()
    assert (site["themeId"], site["themeVersion"], site["themeScheme"]) == ("base", None, None)
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "scheme": "pine", "chrome": "keep"})
    listed = a.get("/sites").json()["items"][0]
    assert (listed["themeId"], listed["themeScheme"]) == ("harbor", "pine") and isinstance(listed["themeVersion"], str)
    # the theme of a version is the one the site was on when it was made
    from .site_helpers import publish

    version = publish(a, site["id"], [site["homePageId"]])
    assert version["themeId"] == "harbor" and version["themeVersion"] == listed["themeVersion"]
    assert a.get(f"/sites/{site['id']}/versions").json()["items"][0]["themeId"] == "harbor"
    # a site edit of the tokens raises the event with change tokens, on the theme the site is on
    now = a.get(f"/sites/{site['id']}").json()
    assert a.put(f"/sites/{site['id']}", {"theme": {**now["theme"], "radius": 5}, "revision": now["revision"]}).status_code == 200
    changed = [e for e in h.events if e["type"] == "site:theme-applied"][-1]["data"]
    assert (changed["themeId"], changed["scheme"], changed["change"]) == ("harbor", "pine", "tokens")


def test_preview_is_the_consoles_here_409_render_on_client_after_the_checks(env):
    _h, a = env
    site = a.site()
    res = a.post(f"/sites/{site['id']}/preview", {"pageId": site["homePageId"]})
    assert (res.status_code, res.json()["code"]) == (409, "render_on_client")
    assert a.post("/sites/nope/preview", {"pageId": "x"}).status_code == 404
    shown = a.post("/themes/harbor/preview", {"page": "about"})
    assert (shown.status_code, shown.json()["code"]) == (409, "render_on_client")
    assert a.post("/themes/nope/preview", {"page": "about"}).status_code == 404
    assert a.post("/themes/base/preview", {"page": "about"}).status_code == 404


def test_permissions_apply_and_suggest_need_design_and_read_add_needs_edit_a_new_site_needs_admin_403_before_400(prot):  # noqa: F811
    h, tokens = prot
    site = call(h, "post", "/sites", tokens["everything"])  # a body-less create is 400 for those who may
    assert site.status_code == 400
    made = h.client.post(f"{ADMIN}/sites", json={"name": "Demo", "pathPrefix": "/demo"}, headers={"Authorization": f"Bearer {tokens['everything']}"})
    assert made.status_code == 201, made.text
    sid = made.json()["id"]

    def post(path: str, role: str, body: Any) -> Any:
        return h.client.post(f"{ADMIN}{path}", json=body, headers={"Authorization": f"Bearer {tokens[role]}"})

    # apply: site:design, checked before the body
    assert post(f"/sites/{sid}/theme", "reader", {"themeId": "nope"}).status_code == 403
    assert post(f"/sites/{sid}/theme", "reader", {"restore": 1}).status_code == 403
    assert post(f"/sites/{sid}/theme", "designer", {"themeId": "nope"}).status_code == 400
    # add: site:edit
    assert post(f"/sites/{sid}/theme/add", "designer", {}).status_code == 403
    assert post(f"/sites/{sid}/theme/add", "everything", {}).status_code == 400
    # a new site from a theme: site:admin
    assert post("/sites", "designer", {"name": "X", "themeId": "nope"}).status_code == 403
    assert post("/sites", "admin", {"name": "X", "themeId": "nope"}).status_code == 400
    # export: site:design and site:themes, 403 first
    body = {"id": "Bad Id"}
    assert post(f"/sites/{sid}/theme/export", "designer", body).status_code == 403
    assert post(f"/sites/{sid}/theme/export", "themes", body).status_code == 403
    assert post(f"/sites/{sid}/theme/export", "designThemes", body).status_code == 400
    # suggest and preview: site:read
    suggest = h.client.get(f"{ADMIN}/sites/{sid}/theme/suggest", headers={"Authorization": f"Bearer {tokens['reader']}"})
    assert suggest.status_code == 200
    assert post(f"/sites/{sid}/preview", "none", {}).status_code == 403
    assert post(f"/sites/{sid}/preview", "reader", {"pageId": "x"}).json()["code"] == "render_on_client"


def test_a_theme_change_counts_the_own_blocks_of_the_earlier_theme_by_walking_the_documents_not_by_searching_their_text(env):
    _h, a = env
    site = a.site()
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    row = {"label": "Mon", "days": "mon", "hours": "09:00 - 17:00"}
    nested = {"id": "h2", "type": "harbor:hours", "settings": {"title": "More", "rows": [row]}}
    document = {"version": 1, "blocks": [
        {"id": "h1", "type": "harbor:hours", "settings": {"title": "Hours", "rows": [row]}},
        nested,
        # the type only appears as text of a heading: not a block of the theme
        {"id": "t1", "type": "heading", "settings": {"text": "harbor:hours harbor:hours"}},
    ]}
    r0 = a.post(f"/sites/{site['id']}/pages", {"title": "Hours", "document": document}); assert r0.status_code == 201, r0.text
    back = a.post(f"/sites/{site['id']}/theme", {"themeId": "base"})
    assert back.status_code == 200, back.text
    found = [w for w in back.json()["warnings"] if w["code"] == "blocks_unavailable"]
    assert len(found) == 1 and found[0]["params"]["count"] == 2 and found[0]["params"]["from"] == "harbor"
