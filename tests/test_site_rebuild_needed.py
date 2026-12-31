"""``rebuildNeeded`` (port of the Node ``site-rebuild-needed.test.ts``): the site answers whether something that feeds the live pages changed after they were built.  The
store raises the site's ``sourceRevision`` in the same transaction as every such change, a version records the counter read before its bundle was made, and the stamp of
``POST /bundle`` covers the counter, so a change between the bundle and the upload is refused as stale and a client can never hand in a value."""

from __future__ import annotations

import hashlib

import pytest

from qodalis_server_site.bundle import server_stamp_of, stamp_of
from qodalis_server_site.model import SITE_FEED_FIELDS, site_feeds_differ

from .command_helpers import run_command
from .site_helpers import PNG, Api, fake_build_site, publish, start_site, upload
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme, start_themes, upload_to, with_version
from .test_site_block_packs import shop

STORES = ["memory", "sqlite"]
needs_engine = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)
DOC = {"version": 1, "blocks": [{"id": "n1", "type": "richText", "settings": {"body": "Note"}}]}


def bound(block_id: str, name: str) -> dict:
    return {"id": block_id, "type": "richText", "settings": {"body": {"bind": {"text": name}}}}


class Ctx:
    def __init__(self, h, a, site, page):
        self.h, self.a, self.site, self.page = h, a, site, page
        self.store = h.plugin.service.store

    def needed(self) -> bool:
        return self.a.get(f"/sites/{self.site['id']}").json()["rebuildNeeded"]

    def listed(self) -> bool:
        return next(i for i in self.a.get("/sites").json()["items"] if i["id"] == self.site["id"])["rebuildNeeded"]

    def call(self, fn, *args):
        return self.h.client.portal.call(fn, *args)

    def counter(self) -> int:
        async def read():
            return (await self.store.get_site(self.site["id"]))["sourceRevision"]
        return self.call(read)

    def live(self, extra=()):
        return publish(self.a, self.site["id"], [self.site["homePageId"], *extra])


@pytest.fixture(params=STORES)
def ctx(request):
    h = start_site(request.param)
    a = Api(h)
    site = a.site(pathPrefix="/p")
    page = a.page(site["id"], title="Bar", slug="bar")
    yield Ctx(h, a, site, page)
    h.dispose()


# ---------------------------------------------------------------------------------------------------------------- the rule


def test_a_site_without_a_live_version_is_never_out_of_date_the_first_publish_is_current_a_list_item_says_the_same(ctx):
    ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Changed"})
    assert (ctx.needed(), ctx.listed()) == (False, False)
    ctx.live([ctx.page["id"]])
    assert (ctx.needed(), ctx.listed()) == (False, False)
    ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Again"})
    assert (ctx.needed(), ctx.listed()) == (True, True)


SCRIPT = {"id": "hello", "name": "Hello", "enabled": True, "kind": "code", "code": "window.__hello = 1;", "placement": "bodyEnd", "pages": "all", "consent": "none"}


@pytest.mark.parametrize("change", [{"name": "Renamed"}, {"title": "Title"}, {"description": "Words"}, {"language": "de"}, {"indexable": False}, {"footerText": "Footer"},
                                    {"baseUrl": "https://example.com"}, {"pathPrefix": "/moved"}, {"consent": {"text": "We use cookies"}}, {"scripts": [SCRIPT]}],
                         ids=lambda c: next(iter(c)))
def test_every_site_setting_that_reaches_the_pages_raises_it_and_a_publish_clears_it(ctx, change):
    ctx.live([ctx.page["id"]])
    assert ctx.needed() is False
    assert ctx.a.put(f"/sites/{ctx.site['id']}", change).status_code == 200
    assert ctx.needed() is True
    ctx.live()
    assert ctx.needed() is False


def test_a_save_that_changes_nothing_and_the_settings_that_do_not_reach_pages_do_not_raise_it(ctx):
    ctx.live([ctx.page["id"]])
    before = ctx.counter()
    ctx.a.put(f"/sites/{ctx.site['id']}", {"name": "Demo"})
    assert ctx.a.put(f"/sites/{ctx.site['id']}", {"hosts": ["site.example.com"]}).status_code == 200
    assert ctx.a.post(f"/sites/{ctx.site['id']}/maintenance", {"on": True, "message": "Soon"}).status_code == 200
    assert ctx.a.post(f"/sites/{ctx.site['id']}/maintenance", {"on": False}).status_code == 200
    assert ctx.needed() is False
    assert ctx.counter() == before


def test_a_menu_create_change_delete_raises_it(ctx):
    ctx.live([ctx.page["id"]])
    menu = ctx.a.post(f"/sites/{ctx.site['id']}/menus", {"name": "Main", "items": []}).json()
    assert ctx.needed() is True
    ctx.live()
    assert ctx.a.put(f"/menus/{menu['id']}", {"name": "Main 2"}).status_code == 200
    assert ctx.needed() is True
    ctx.live()
    assert ctx.a.delete(f"/menus/{menu['id']}").status_code == 204
    assert ctx.needed() is True


def test_a_part_the_engine_renders_raises_it_a_snippet_or_a_template_does_not(ctx):
    ctx.live([ctx.page["id"]])
    sid = ctx.site["id"]
    for kind in ("snippet", "template"):
        part = ctx.a.post(f"/sites/{sid}/parts", {"kind": kind, "name": f"Lib {kind}", "document": DOC}).json()
        assert (kind, ctx.needed()) == (kind, False)
        assert ctx.a.put(f"/parts/{part['id']}", {"revision": part["revision"], "name": f"Lib {kind} 2"}).status_code == 200
        assert ctx.a.delete(f"/parts/{part['id']}").status_code == 204
        assert (kind, ctx.needed()) == (kind, False)
    for kind in ("shared", "header", "footer"):
        part = ctx.a.post(f"/sites/{sid}/parts", {"kind": kind, "name": f"Box {kind}", "document": DOC}).json()
        assert (kind, ctx.needed()) == (kind, True)
        ctx.live()
        assert ctx.a.put(f"/parts/{part['id']}", {"revision": part["revision"], "name": f"Box {kind} 2"}).status_code == 200
        assert (kind, ctx.needed()) == (kind, True)
        ctx.live()
        assert ctx.a.delete(f"/parts/{part['id']}").status_code == 204
        assert (kind, ctx.needed()) == (kind, True)
        ctx.live()


def test_a_media_file_replaced_or_moved_raises_it_a_new_alt_text_does_not(ctx):
    media = upload(ctx.a, ctx.site["id"], PNG).json()
    ctx.live([ctx.page["id"]])
    assert ctx.a.put(f"/media/{media['id']}", {"alt": "Two"}).status_code == 200
    assert ctx.needed() is False

    async def patch(change):
        await ctx.store.patch_media(media["id"], change)

    # the file changed in Files: the link is refreshed (what a listing or a build does) with the new etag and size
    ctx.call(patch, {"etag": '"changed"', "size": 99})
    assert ctx.needed() is True
    # a build reads the real file again and refreshes the link (which raises it once more): a draft bundle does that without a stamp, then the publish is current
    ctx.a.post(f"/sites/{ctx.site['id']}/bundle", {"draft": True})
    ctx.live()
    assert ctx.needed() is False
    ctx.call(patch, {"path": "moved/pic.png"})
    assert ctx.needed() is True
    ctx.a.post(f"/sites/{ctx.site['id']}/bundle", {"draft": True})
    ctx.live()
    ctx.call(patch, {"fileName": "other.png", "width": 5})
    assert ctx.needed() is False


def test_a_block_pack_switched_off_or_on_raises_it_for_the_sites_that_show_its_blocks_and_only_those(ctx):
    ctx.h.plugin.service.blocks.register(shop())
    other = ctx.a.site(name="Other", pathPrefix="/other")
    publish(ctx.a, other["id"], [other["homePageId"]])
    current = ctx.a.get(f"/pages/{ctx.page['id']}").json()
    doc = {"version": 1, "blocks": [{"id": "g1", "type": "shop:grid", "settings": {"title": "Grid"}}]}
    assert ctx.a.put(f"/pages/{ctx.page['id']}", {"revision": current["revision"], "document": doc}).status_code == 200
    ctx.live([ctx.page["id"]])
    assert ctx.needed() is False
    assert ctx.a.post("/block-packs/shop/disable").status_code == 200
    assert ctx.needed() is True
    assert ctx.a.get(f"/sites/{other['id']}").json()["rebuildNeeded"] is False
    ctx.live()
    assert ctx.a.post("/block-packs/shop/enable").status_code == 200
    assert ctx.needed() is True
    # the same state again changes nothing
    ctx.live()
    assert ctx.a.post("/block-packs/shop/enable").status_code == 200
    assert ctx.needed() is False


def test_a_draft_page_a_form_and_its_submissions_redirects_and_the_media_alt_are_not_feeds(ctx):
    media = upload(ctx.a, ctx.site["id"], PNG).json()
    ctx.live([ctx.page["id"]])
    before = ctx.counter()
    draft = ctx.a.page(ctx.site["id"], title="Draft", slug="draft")
    assert ctx.a.put(f"/pages/{draft['id']}", {"revision": draft["revision"], "title": "Draft 2"}).status_code == 200
    form = ctx.a.post(f"/sites/{ctx.site['id']}/forms", {"name": "Guestbook", "fields": [{"name": "who", "label": "Who", "type": "text", "required": True}]})
    assert form.status_code == 201
    assert ctx.a.post(f"/sites/{ctx.site['id']}/redirects", {"fromPath": "/old", "toPath": "/bar"}).status_code == 201
    assert ctx.a.put(f"/media/{media['id']}", {"alt": "Another"}).status_code == 200
    assert ctx.needed() is False
    assert ctx.counter() == before


def test_the_flag_is_in_every_answer_of_a_save(ctx):
    ctx.live([ctx.page["id"]])
    assert ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Out of date"}).json()["rebuildNeeded"] is True
    assert ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Out of date"}).json()["rebuildNeeded"] is True


# ---------------------------------------------------------------------------------------------------------------- the value of a version


def test_a_change_made_while_the_upload_builds_its_bundle_still_counts(ctx):
    ctx.live([ctx.page["id"]])
    body = _bundle(ctx)
    store = ctx.store
    original = store.list_parts
    state = {"armed": True}

    async def late(site_id):
        if state["armed"]:
            state["armed"] = False
            # the bundle is being made again: a shared part nothing reaches is created now (the bundle bytes stay equal, so the stamp still matches what the server read first)
            await store.save_part({"id": "late-part", "siteId": site_id, "kind": "shared", "name": "Late", "document": DOC, "revision": 1, "createdAt": "2026-01-01T00:00:00.000Z",
                                   "updatedAt": "2026-01-01T00:00:00.000Z", "createdBy": None, "updatedBy": None}, create=True)
        return await original(site_id)

    store.list_parts = late
    try:
        assert _upload(ctx, body).status_code == 201
    finally:
        store.list_parts = original
    # the version recorded the value read before its bundle was made, so the part made meanwhile counts
    assert ctx.needed() is True
    ctx.live()
    assert ctx.needed() is False


def test_activating_an_older_version_compares_with_that_versions_own_value(ctx):
    first = ctx.live([ctx.page["id"]])
    ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Second"})
    second = ctx.live()
    assert ctx.needed() is False
    assert ctx.a.post(f"/versions/{first['id']}/activate").status_code == 200
    assert ctx.needed() is True
    assert ctx.a.post(f"/versions/{second['id']}/activate").status_code == 200
    assert ctx.needed() is False


def test_a_version_of_before_the_field_counts_as_built_from_0(ctx):
    ctx.live([ctx.page["id"]])
    store = ctx.store
    real = store.get_version

    async def without(version_id):
        v = await real(version_id)
        if v is not None:
            v.pop("sourceRevision", None)
        return v

    store.get_version = without
    try:
        assert ctx.needed() is False
        ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "After the upgrade"})
        assert ctx.needed() is True
    finally:
        store.get_version = real


def test_an_address_change_of_a_live_site_needs_a_rebuild_this_server_does_not_build_it_with_the_save(ctx):
    ctx.live([ctx.page["id"]])
    put = ctx.a.put(f"/sites/{ctx.site['id']}", {"pathPrefix": "/moved"}).json()
    assert put["rebuildNeeded"] is True and put["rebuilt"] is False
    assert ctx.needed() is True
    ctx.live()
    assert ctx.needed() is False


def test_show_json_and_the_list_carry_it(ctx):
    ctx.live([ctx.page["id"]])
    ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Out of date"})
    shown = run_command(ctx.h.client, ctx.h.cli, f"site sites show {ctx.site['id']} --json").text
    assert '"rebuildNeeded": true' in shown
    assert "out of date" in run_command(ctx.h.client, ctx.h.cli, f"site sites show {ctx.site['id']}").plain
    # what show prints is what set accepts: the read-only field is ignored
    assert ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "Back", "rebuildNeeded": False}).status_code == 200


# ---------------------------------------------------------------------------------------------------------------- the stamp of a client upload


def test_the_stamp_is_sha256_of_the_engine_stamp_a_colon_and_the_counter_with_the_vector_of_node():
    # the values were computed by the Node plugin (its stampOf of this bundle, then sha256 of the engine stamp + ":" + counter, UTF-8, lowercase hex)
    bundle = {"engine": "e", "site": {"id": "s1", "name": 'Démo "x"', "basePath": "/demo", "flows": False},
              "pages": [{"id": "p", "path": "/", "document": {"version": 1, "blocks": [{"id": "b", "type": "text", "settings": {"body": "héllo"}}]}}],
              "menus": [], "parts": [], "forms": [], "media": {}, "collections": {}}
    assert stamp_of(bundle) == "220ba7dedef3cddd2169444d8b42ade8405ac41f25d90c4ec314618f98db5fad"
    assert server_stamp_of(bundle, 0) == "06d0837b2716bdade1dc5f51dc1be236b784c4d99f5ea3aa7520ca373e3eb22a"
    assert server_stamp_of(bundle, 7) == "7835e44d6a5ba4443d127e400411bda84be9b2761aa0badf188726df867c0153"
    assert server_stamp_of(bundle, 7) == hashlib.sha256(f"{stamp_of(bundle)}:7".encode("utf-8")).hexdigest()


def test_the_draft_bundle_has_no_stamp_and_the_stamp_follows_the_counter(ctx):
    sid = ctx.site["id"]
    assert "stamp" not in ctx.a.post(f"/sites/{sid}/bundle", {"draft": True}).json()
    body = {"publish": [ctx.site["homePageId"]], "unpublish": []}
    first = ctx.a.post(f"/sites/{sid}/bundle", body).json()["stamp"]
    assert ctx.a.post(f"/sites/{sid}/bundle", body).json()["stamp"] == first
    assert ctx.a.post(f"/sites/{sid}/menus", {"name": "Main", "items": []}).status_code == 201
    assert ctx.a.post(f"/sites/{sid}/bundle", body).json()["stamp"] != first


def _bundle(c: Ctx):
    res = c.a.post(f"/sites/{c.site['id']}/bundle", {"publish": [c.site["homePageId"], c.page["id"]], "unpublish": []})
    assert res.status_code == 200
    return res.json()


def _upload(c: Ctx, body: dict, **extra):
    built = fake_build_site(body["bundle"])
    return c.a.post(f"/sites/{c.site['id']}/versions", {"stamp": body["stamp"], "publish": [c.site["homePageId"], c.page["id"]], "unpublish": [], "files": built["files"],
                                                        "routes": built["routes"], **extra})


def _media_link_file_changed(c: Ctx):
    media = upload(c.a, c.site["id"], PNG).json()

    async def patch():
        await c.store.patch_media(media["id"], {"etag": '"between"', "size": 7})
    c.call(patch)


FEEDS_BETWEEN = {
    "a site setting": lambda c: c.a.put(f"/sites/{c.site['id']}", {"title": "Between"}),
    "a menu": lambda c: c.a.post(f"/sites/{c.site['id']}/menus", {"name": "Between", "items": []}),
    "a shared part": lambda c: c.a.post(f"/sites/{c.site['id']}/parts", {"kind": "shared", "name": "Between", "document": DOC}),
    "a media link whose file changed (not in the bundle)": _media_link_file_changed,
}


@pytest.mark.parametrize("what", sorted(FEEDS_BETWEEN))
def test_a_feed_between_the_bundle_and_the_upload_is_never_lost(ctx, what):
    ctx.live([ctx.page["id"]])
    body = _bundle(ctx)
    FEEDS_BETWEEN[what](ctx)
    res = _upload(ctx, body)
    if res.status_code == 201:
        assert ctx.needed() is True
    else:
        assert (res.status_code, res.json()["code"]) == (409, "stale")


def test_with_nothing_changed_the_upload_is_accepted_and_current_a_change_that_feeds_nothing_does_not_make_it_stale(ctx):
    ctx.live([ctx.page["id"]])
    quiet = _upload(ctx, _bundle(ctx))
    assert quiet.status_code == 201
    assert ctx.needed() is False
    body = _bundle(ctx)
    assert ctx.a.post(f"/sites/{ctx.site['id']}/parts", {"kind": "snippet", "name": "Between", "document": DOC}).status_code == 201
    assert _upload(ctx, body).status_code == 201
    assert ctx.needed() is False


def test_a_client_cannot_pick_the_value_the_version_records(ctx):
    ctx.live([ctx.page["id"]])
    body = _bundle(ctx)
    ctx.a.put(f"/sites/{ctx.site['id']}", {"title": "After the bundle"})
    res = _upload(ctx, body, sourceRevision=0)
    assert (res.status_code, res.json()["code"]) == (409, "stale")
    assert ctx.needed() is True


# ---------------------------------------------------------------------------------------------------------------- which fields feed


def test_exactly_the_fields_of_the_bundle_and_the_theme_choice_raise_it():
    base = {"id": "s", "name": "N", "pathPrefix": "", "hosts": [], "baseUrl": "", "language": "en", "title": "", "description": "", "logoMediaId": None, "faviconMediaId": None,
            "headerMenuId": None, "footerMenuId": None, "footerText": "", "mediaFolder": "", "indexable": True, "theme": {}, "homePageId": "h", "header": None, "footer": None,
            "dataCollections": [], "themeId": None, "themeVersion": None, "themeScheme": None, "texts": {}, "scripts": [], "consent": {}, "actions": [], "activeVersionId": None,
            "revision": 1, "sourceRevision": 0, "updatedAt": "a"}
    changed = {"name": "M", "language": "de", "baseUrl": "https://x.example", "pathPrefix": "/x", "title": "t", "description": "d", "logoMediaId": "m", "faviconMediaId": "m",
               "headerMenuId": "m", "footerMenuId": "m", "footerText": "f", "indexable": False, "theme": {"fonts": {"body": "x"}}, "homePageId": "i", "header": "p", "footer": "p",
               "dataCollections": ["a/b"], "themeId": "t", "themeVersion": "1", "themeScheme": "s", "texts": {"a": "b"}, "scripts": [{"id": "x"}], "consent": {"text": "c"},
               "actions": [{"id": "a"}]}
    assert sorted(changed) == sorted(SITE_FEED_FIELDS)
    for field, value in changed.items():
        assert (field, site_feeds_differ(base, {**base, field: value})) == (field, True)
    for field, value in {"hosts": ["a.example"], "mediaFolder": "x", "maintenance": {"message": "m"}, "activeVersionId": "v", "revision": 9, "updatedAt": "b",
                         "sourceRevision": 5}.items():
        assert (field, site_feeds_differ(base, {**base, field: value})) == (field, False)
    # an absent list or object is the same as an empty one
    assert site_feeds_differ({**base, "texts": {}}, {k: v for k, v in base.items() if k != "texts"}) is False
    assert site_feeds_differ({**base, "scripts": []}, base) is False


# ---------------------------------------------------------------------------------------------------------------- texts


def _with_text(ctx):
    ctx.a.put(f"/sites/{ctx.site['id']}/texts/note", {"value": "v0"})
    ctx.a.put(f"/sites/{ctx.site['id']}/texts/unused", {"value": "u0"})
    bar = ctx.a.page(ctx.site["id"], title="Text", slug="text", document={"version": 1, "blocks": [bound("n", "note")]})
    ctx.live([bar["id"]])


def test_a_text_the_live_pages_show_raises_it_one_they_do_not_show_changes_nothing(ctx):
    _with_text(ctx)
    before = ctx.counter()
    assert ctx.a.put(f"/sites/{ctx.site['id']}/texts/note", {"value": "v1"}).status_code == 200
    assert (ctx.needed(), ctx.counter()) == (True, before + 1)
    ctx.live()
    shown = ctx.counter()
    ctx.a.put(f"/sites/{ctx.site['id']}/texts/unused", {"value": "u1"})
    assert (ctx.needed(), ctx.counter()) == (False, shown)


def test_a_text_change_when_the_live_version_has_no_stored_source_counts(ctx):
    _with_text(ctx)
    real = ctx.store.get_version_source

    async def none(version_id):
        return None

    ctx.store.get_version_source = none
    try:
        ctx.a.put(f"/sites/{ctx.site['id']}/texts/unused", {"value": "u1"})
    finally:
        ctx.store.get_version_source = real
    assert ctx.needed() is True


# ---------------------------------------------------------------------------------------------------------------- themes


@pytest.fixture(params=STORES)
def themed(request):
    h = start_themes(request.param)
    a = Api(h)
    yield h, a
    h.dispose()


@needs_engine
def test_applying_a_theme_then_updating_its_files_raises_it_for_every_site_that_uses_it_and_not_for_one_that_does_not(themed):
    h, a = themed
    site = a.site(pathPrefix="/p")
    also = a.site(name="Also", pathPrefix="/also")
    other = a.site(name="Other", pathPrefix="/other")
    for s in (site, also, other):
        publish(a, s["id"], [s["homePageId"]])

    def needed(s):
        return a.get(f"/sites/{s['id']}").json()["rebuildNeeded"]

    assert upload_to(a, "/themes/upload", pack_theme("harbor", with_version("1.0.0"))).status_code == 201
    for s in (site, also):
        assert a.post(f"/sites/{s['id']}/theme", {"themeId": "harbor"}).status_code == 200
        assert needed(s) is True
        publish(a, s["id"], [s["homePageId"]])
        assert needed(s) is False
    assert upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("1.1.0"))).status_code < 300
    assert (needed(site), needed(also), needed(other)) == (True, True, False)


@needs_engine
def test_a_change_of_the_trust_of_a_theme_that_has_scripts_raises_it_the_same_decision_again_does_not(themed):
    h, a = themed
    site = a.site(pathPrefix="/p")
    assert upload_to(a, "/themes/upload", pack_theme("harbor")).status_code == 201
    a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"})
    publish(a, site["id"], [site["homePageId"]])
    store = h.plugin.service.store

    def needed():
        return a.get(f"/sites/{site['id']}").json()["rebuildNeeded"]

    def trust(value):
        async def run():
            await store.set_theme_trust("harbor", {"trusted": value, "givenBy": "admin", "at": "2026-01-01T00:00:00.000Z"})
        h.client.portal.call(run)

    async def read():
        return await store.get_theme("harbor")

    assert h.client.portal.call(read)["hasScripts"] is True
    trust(True)
    assert needed() is True
    publish(a, site["id"], [site["homePageId"]])
    trust(True)
    assert needed() is False
    trust(False)
    assert needed() is True


@pytest.mark.parametrize("kind", STORES)
def test_the_store_raises_the_counter_of_the_sites_that_use_a_theme_when_it_is_replaced_and_of_no_other(kind):
    h = start_site(kind)
    try:
        a = Api(h)
        store = h.plugin.service.store
        one, two = a.site(name="One", pathPrefix="/one"), a.site(name="Two", pathPrefix="/two")

        async def run():
            site = await store.get_site(one["id"])
            await store.save_site({**site, "themeId": "t"}, create=False)  # the theme choice is a feed field of the site save: once
            theme = {"id": "t", "version": "1.0.0", "name": "T", "author": "", "description": "", "source": "upload", "package": None, "integrity": "x", "manifest": {},
                     "hasScripts": False, "size": 1, "installedAt": "2026-01-01T00:00:00.000Z", "installedBy": None, "trust": None}
            await store.save_theme(theme, [])
            first = [(await store.get_site(i))["sourceRevision"] for i in (one["id"], two["id"])]
            await store.save_theme({**theme, "version": "1.1.0"}, [], replace=True)
            return first, [(await store.get_site(i))["sourceRevision"] for i in (one["id"], two["id"])]

        assert h.client.portal.call(run) == ([1, 0], [2, 0])
    finally:
        h.dispose()
