"""Contract test of the site plugin's stores: MemorySiteStore and SqlSiteStore (SQLite through the databases plugin)
must behave the same."""

from __future__ import annotations

import sqlite3

import pytest

from qodalis_server_databases import sqlite_connection
from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.migrations import SITE_TABLES, table_names
from qodalis_server_site.model import RevisionConflictError, StoreConflictError
from qodalis_server_site.sql_store import SqlSiteStore

from .site_helpers import STORES, drop_real_tables, real_lazy_connection, real_prefix


@pytest.fixture(params=STORES)
async def store(request):
    prefix = None
    if request.param == "memory":
        s = MemorySiteStore()
    elif request.param == "sqlite":
        s = SqlSiteStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
    else:
        prefix = real_prefix()
        s = SqlSiteStore(real_lazy_connection(request.param), table_prefix=prefix)
    await s.ready()
    yield s
    if prefix is not None:
        await s.connection.close()
        await drop_real_tables(request.param, prefix)


def t(n: int) -> str:
    return f"2026-12-14T10:00:{n:02d}.000Z"


def site(id_="S1", **kw):
    base = {
        "id": id_, "name": "Site " + id_, "pathPrefix": "/" + id_.lower(), "hosts": ["a.example.com"], "baseUrl": "https://a.example.com",
        "language": "en", "title": "T", "description": "D", "logoMediaId": None, "faviconMediaId": None, "headerMenuId": None,
        "footerMenuId": None, "footerText": "", "indexable": True, "theme": {"colors": {"primary": "#fff"}}, "homePageId": "", "dataCollections": [],
        "header": None, "footer": None, "mediaFolder": "", "themeId": None, "themeVersion": None, "themeScheme": None, "maintenance": None, "isolateHost": False, "texts": {},
        "scripts": [], "consent": {}, "actions": [], "activeVersionId": None, "revision": 1, "sourceRevision": 0, "createdAt": t(1), "updatedAt": t(1),
    }
    base.update(kw)
    return base


def page(id_="P1", site_id="S1", slug=None, parent="", position=0, **kw):
    base = {
        "id": id_, "siteId": site_id, "parentId": parent, "slug": id_.lower() if slug is None else slug, "title": "Ünïcode " + id_,
        "position": position, "layout": "default", "document": {"version": 1, "blocks": [{"type": "text", "text": "héllo"}]},
        "seoTitle": "", "seoDescription": "", "seoOgImageMediaId": None, "seoCanonicalUrl": "", "seoNoindex": False, "inSitemap": True,
        "header": "default", "footer": "default", "kind": "page", "itemCollection": "", "status": "draft", "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": t(1), "updatedAt": t(1),
        "createdBy": "u1", "updatedBy": None,
    }
    base.update(kw)
    return base


def rev(page_id, n, by="u1"):
    return {"pageId": page_id, "revision": n, "snapshot": {"title": f"r{n}"}, "createdAt": t(n % 60), "createdBy": by}


def version(id_, site_id, number, **kw):
    base = {"id": id_, "siteId": site_id, "number": number, "createdAt": t(number), "createdBy": "u1", "engineVersion": "1.0.0",
            "routes": [{"pageId": "P1", "path": "/"}], "fileCount": 1, "note": "", "warnings": []}
    base.update(kw)
    return base


def vfile(path, content="<p>x</p>"):
    return {"path": path, "contentType": "text/html", "status": 200, "content": content, "etag": '"e"'}


def commit(site_id, ver, files=None, publish=(), unpublish=(), redirects=(), delete_redirects=(), keep=10):
    return {"siteId": site_id, "version": ver, "files": files if files is not None else [vfile("/")], "publish": list(publish),
            "unpublish": list(unpublish), "redirectsToSave": list(redirects), "redirectIdsToDelete": list(delete_redirects), "keepVersions": keep}


def redirect(id_, site_id="S1", from_path="/old", to="/new"):
    return {"id": id_, "siteId": site_id, "fromPath": from_path, "toPath": to, "auto": True, "createdAt": t(1)}


def form(id_="F1", site_id="S1", name="Contact"):
    return {"id": id_, "siteId": site_id, "name": name, "fields": [{"name": "email", "type": "email"}], "submitLabel": "Send",
            "successMessage": "ok", "errorMessage": "err", "consentLabel": None, "notify": True, "retentionDays": 30, "publicFields": [], "moderation": True, "updatedAt": t(1)}


def submission(id_, form_id="F1", created=1, status="new", ip="ip1", site_id="S1"):
    return {"id": id_, "formId": form_id, "siteId": site_id, "createdAt": t(created), "data": {"email": "a@b.c", "consent": True},
            "pagePath": "/contact", "ipHash": ip, "status": status}


def media(id_, site_id="S1", file_name="photo.png", alt="", created=1, path=None):
    return {"id": id_, "siteId": site_id, "path": path or f"/files/{id_}/{file_name}", "fileName": file_name, "contentType": "image/png", "etag": "e1",
            "size": 10, "width": 4, "height": None, "alt": alt, "decorative": False, "createdAt": t(created), "createdBy": None}


# -- sites -------------------------------------------------------------------------------------------------------------

async def test_site_roundtrip_and_order(store):
    assert await store.get_site("nope") is None
    await store.save_site(site("S2", createdAt=t(5)), create=True)
    await store.save_site(site("S1", createdAt=t(2)), create=True)
    await store.save_site(site("S3", createdAt=t(2)), create=True)
    assert await store.get_site("S1") == site("S1", createdAt=t(2))
    assert [s["id"] for s in await store.list_sites()] == ["S1", "S3", "S2"]
    assert await store.count_sites() == 3


async def test_site_create_twice_conflicts(store):
    await store.save_site(site(), create=True)
    with pytest.raises(StoreConflictError):
        await store.save_site(site(), create=True)


async def test_site_update_and_optimistic_revision(store):
    await store.save_site(site(), create=True)
    await store.save_site(site(name="New", revision=2), create=False, expected_revision=1)
    assert (await store.get_site("S1"))["name"] == "New"
    with pytest.raises(RevisionConflictError):
        await store.save_site(site(name="Stale", revision=2), create=False, expected_revision=1)
    await store.save_site(site(name="Free", revision=9), create=False)
    assert (await store.get_site("S1"))["revision"] == 9
    with pytest.raises(RevisionConflictError):
        await store.save_site(site("ghost"), create=False, expected_revision=1)


async def test_routing_table_lists_sites_with_an_active_version(store):
    await store.save_site(site("S1"), create=True)
    await store.save_site(site("S2", activeVersionId="V2", hosts=["x.test", "y.test"]), create=True)
    assert await store.routing_table() == [{"siteId": "S2", "pathPrefix": "/s2", "hosts": ["x.test", "y.test"], "activeVersionId": "V2"}]


async def test_set_active_version(store):
    await store.save_site(site(), create=True)
    await store.commit_publish(commit("S1", version("V1", "S1", 1), [vfile("/")], publish=[], unpublish=[]))
    await store.set_active_version("S1", "V1", t(9))
    s = await store.get_site("S1")
    assert (s["activeVersionId"], s["updatedAt"]) == ("V1", t(9))
    await store.set_active_version("S1", None, t(10))
    assert (await store.get_site("S1"))["activeVersionId"] is None


async def test_delete_site_cascades_to_everything_it_owns(store):
    for sid in ("S1", "S2"):
        await store.save_site(site(sid), create=True)
        await store.save_page(page("P" + sid, sid), create=True, keep_revisions=5, revision=rev("P" + sid, 1))
        await store.save_menu({"id": "M" + sid, "siteId": sid, "name": "main", "items": [], "updatedAt": t(1)}, create=True)
        await store.save_form(form("F" + sid, sid), create=True)
        await store.save_submission(submission("U" + sid, "F" + sid, site_id=sid))
        await store.save_media(media("D" + sid, sid), create=True)
        await store.commit_publish(commit(sid, version("V" + sid, sid, 1)))
        await store.save_redirect(redirect("R" + sid, sid))
    await store.delete_site("S1")
    assert await store.get_site("S1") is None
    assert await store.get_page("PS1") is None
    assert await store.list_revisions("PS1", 0, 10) == {"items": [], "total": 0}
    assert await store.get_menu("MS1") is None
    assert await store.get_form("FS1") is None
    assert await store.get_submission("US1") is None
    assert await store.get_media("DS1") is None
    assert await store.get_version("VS1") is None
    assert await store.list_version_files("VS1") == []
    assert await store.get_redirect("RS1") is None
    # the other site is untouched
    assert await store.get_page("PS2") is not None
    assert (await store.list_revisions("PS2", 0, 10))["total"] == 1
    assert await store.get_menu("MS2") and await store.get_form("FS2") and await store.get_submission("US2")
    assert await store.get_media("DS2") and await store.get_version("VS2") and await store.get_redirect("RS2")
    assert len(await store.list_version_files("VS2")) == 1


# -- pages and revisions -----------------------------------------------------------------------------------------------

async def test_page_roundtrip_unicode_and_count(store):
    await store.save_site(site(), create=True)
    await store.save_site(site("S2"), create=True)
    await store.save_page(page("P1"), create=True, keep_revisions=5)
    await store.save_page(page("P2", "S2"), create=True, keep_revisions=5)
    assert await store.get_page("P1") == page("P1")
    assert await store.get_page("zzz") is None
    assert await store.count_pages() == 2
    assert await store.count_pages("S1") == 1


async def test_list_pages_order_by_parent_position_slug(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a", parent="", position=2), create=True, keep_revisions=5)
    await store.save_page(page("B", slug="b", parent="", position=1), create=True, keep_revisions=5)
    await store.save_page(page("C", slug="c", parent="A", position=0), create=True, keep_revisions=5)
    await store.save_page(page("D", slug="d1", parent="", position=1), create=True, keep_revisions=5)
    await store.save_page(page("E", slug="a1", parent="", position=1), create=True, keep_revisions=5)
    assert [p["id"] for p in await store.list_pages("S1")] == ["E", "B", "D", "A", "C"]


async def test_page_slug_conflict_in_the_same_parent_only(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="x"), create=True, keep_revisions=5)
    with pytest.raises(StoreConflictError):
        await store.save_page(page("B", slug="x"), create=True, keep_revisions=5)
    assert await store.get_page("B") is None
    await store.save_page(page("C", slug="x", parent="A"), create=True, keep_revisions=5)
    await store.save_page(page("B", slug="y"), create=True, keep_revisions=5)
    with pytest.raises(StoreConflictError):
        await store.save_page(page("B", slug="x", revision=2), create=False, keep_revisions=5)
    assert (await store.get_page("B"))["slug"] == "y"
    with pytest.raises(StoreConflictError):
        await store.save_page(page("A"), create=True, keep_revisions=5)


async def test_page_optimistic_revision(store):
    await store.save_site(site(), create=True)
    await store.save_page(page(), create=True, keep_revisions=5)
    await store.save_page(page(title="v2", revision=2), create=False, keep_revisions=5, expected_revision=1)
    with pytest.raises(RevisionConflictError):
        await store.save_page(page(title="stale", revision=3), create=False, keep_revisions=5, expected_revision=1)
    assert (await store.get_page("P1"))["title"] == "v2"


async def test_revisions_listing_order_and_paging(store):
    await store.save_site(site(), create=True)
    await store.save_page(page(), create=True, keep_revisions=50, revision=rev("P1", 1))
    for n in range(2, 8):
        await store.save_page(page(revision=n), create=False, keep_revisions=50, revision=rev("P1", n, by=None if n == 7 else "u1"))
    listing = await store.list_revisions("P1", 0, 3)
    assert listing["total"] == 7
    assert [r["revision"] for r in listing["items"]] == [7, 6, 5]
    assert listing["items"][0] == {"revision": 7, "createdAt": t(7), "createdBy": None}
    assert [r["revision"] for r in (await store.list_revisions("P1", 5, 10))["items"]] == [2, 1]
    assert (await store.list_revisions("P1", 10, 5))["items"] == []
    full = await store.get_revision("P1", 3)
    assert full == {"pageId": "P1", "revision": 3, "snapshot": {"title": "r3"}, "createdAt": t(3), "createdBy": "u1"}
    assert await store.get_revision("P1", 99) is None


async def test_revision_pruning_keeps_the_newest_and_the_published_one(store):
    await store.save_site(site(), create=True)
    # the published revision is the stored one (14a: an ordinary save never writes it, the page is created published at revision 2)
    await store.save_page(page(publishedRevision=2, status="published"), create=True, keep_revisions=3, revision=rev("P1", 1))
    for n in range(2, 8):
        await store.save_page(page(revision=n), create=False, keep_revisions=3, revision=rev("P1", n))
    kept = [r["revision"] for r in (await store.list_revisions("P1", 0, 50))["items"]]
    assert kept == [7, 6, 5, 2]


async def test_revision_rewrite_replaces_the_same_number(store):
    await store.save_site(site(), create=True)
    await store.save_page(page(), create=True, keep_revisions=5, revision=rev("P1", 1))
    await store.save_page(page(), create=False, keep_revisions=5, revision={**rev("P1", 1), "snapshot": {"title": "again"}})
    assert (await store.list_revisions("P1", 0, 10))["total"] == 1
    assert (await store.get_revision("P1", 1))["snapshot"] == {"title": "again"}


async def test_move_pages_with_and_without_touch(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a", position=0), create=True, keep_revisions=5)
    await store.save_page(page("B", slug="b", position=1), create=True, keep_revisions=5)
    await store.move_pages([
        {"id": "A", "parentId": "B", "position": 0, "touch": True},
        {"id": "B", "parentId": "", "position": 5, "touch": False},
        {"id": "ghost", "parentId": "", "position": 1, "touch": True},
    ], t(30), "mover")
    a, b = await store.get_page("A"), await store.get_page("B")
    assert (a["parentId"], a["position"], a["updatedAt"], a["updatedBy"]) == ("B", 0, t(30), "mover")
    assert (b["parentId"], b["position"], b["updatedAt"], b["updatedBy"]) == ("", 5, t(1), None)


async def test_move_pages_conflict_rolls_everything_back(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="x", position=0), create=True, keep_revisions=5)
    await store.save_page(page("B", slug="y", position=1), create=True, keep_revisions=5)
    await store.save_page(page("C", slug="x", parent="B", position=2), create=True, keep_revisions=5)
    with pytest.raises(StoreConflictError) as err:
        await store.move_pages([{"id": "B", "parentId": "", "position": 9, "touch": False},
                                {"id": "C", "parentId": "", "position": 3, "touch": False}], t(2), None)
    assert err.value.what == "page slug"
    assert (await store.get_page("B"))["position"] == 1  # the first move was rolled back too
    assert (await store.get_page("C"))["parentId"] == "B"


async def test_delete_page_removes_its_revisions(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a"), create=True, keep_revisions=5, revision=rev("A", 1))
    await store.save_page(page("B", slug="b"), create=True, keep_revisions=5, revision=rev("B", 1))
    await store.delete_page("A")
    assert await store.get_page("A") is None
    assert (await store.list_revisions("A", 0, 10))["total"] == 0
    assert (await store.list_revisions("B", 0, 10))["total"] == 1
    await store.delete_page("A")  # twice is fine


# -- menus -------------------------------------------------------------------------------------------------------------

async def test_menus(store):
    mk = lambda i, name, sid="S1": {"id": i, "siteId": sid, "name": name, "items": [{"label": "Ünï", "href": "/"}], "updatedAt": t(1)}  # noqa: E731
    await store.save_menu(mk("M2", "footer"), create=True)
    await store.save_menu(mk("M1", "header"), create=True)
    await store.save_menu(mk("M3", "footer"), create=True)
    await store.save_menu(mk("M9", "other", "S2"), create=True)
    assert [m["id"] for m in await store.list_menus("S1")] == ["M2", "M3", "M1"]
    assert await store.get_menu("M1") == mk("M1", "header")
    await store.save_menu({**mk("M1", "renamed"), "items": []}, create=False)
    assert (await store.get_menu("M1"))["name"] == "renamed" and (await store.get_menu("M1"))["items"] == []
    with pytest.raises(StoreConflictError):
        await store.save_menu(mk("M1", "dup"), create=True)
    await store.delete_menu("M1")
    assert await store.get_menu("M1") is None
    assert await store.get_menu("nope") is None


# -- forms and submissions ---------------------------------------------------------------------------------------------

async def test_forms_and_delete_form_removes_submissions(store):
    await store.save_form(form("F2", name="Zed"), create=True)
    await store.save_form(form("F1", name="Alpha"), create=True)
    await store.save_form(form("F3", name="Alpha"), create=True)
    await store.save_form(form("F9", "S2"), create=True)
    assert [f["id"] for f in await store.list_forms("S1")] == ["F1", "F3", "F2"]
    assert await store.get_form("F1") == form("F1", name="Alpha")
    await store.save_form({**form("F1"), "name": "Changed", "consentLabel": "I agree", "notify": False}, create=False)
    f = await store.get_form("F1")
    assert (f["name"], f["consentLabel"], f["notify"]) == ("Changed", "I agree", False)
    with pytest.raises(StoreConflictError):
        await store.save_form(form("F1"), create=True)
    await store.save_submission(submission("U1", "F1"))
    await store.save_submission(submission("U2", "F2"))
    await store.delete_form("F1")
    assert await store.get_form("F1") is None
    assert await store.get_submission("U1") is None
    assert await store.get_submission("U2") is not None


async def test_submission_counts_and_status(store):
    await store.save_submission(submission("U1", "F1", 1, "new"))
    await store.save_submission(submission("U2", "F1", 2, "read"))
    await store.save_submission(submission("U3", "F1", 3, "new"))
    await store.save_submission(submission("U4", "F2", 4, "spam"))
    await store.save_submission(submission("U5", "F2", 5, "new"))
    assert await store.submission_counts(["F1", "F2", "F3"]) == {"F1": {"total": 3, "new": 2}, "F2": {"total": 2, "new": 1}, "F3": {"total": 0, "new": 0}}
    assert await store.submission_counts([]) == {}
    assert await store.new_submission_count() == 3
    await store.set_submission_status("U1", "read")
    await store.set_submission_status("ghost", "read")
    assert (await store.get_submission("U1"))["status"] == "read"
    assert await store.new_submission_count() == 2
    assert await store.get_submission("U1") == {**submission("U1", "F1", 1, "read")}
    await store.delete_submission("U1")
    assert await store.get_submission("U1") is None


async def test_submission_counts_many_forms(store):
    ids = [f"F{i}" for i in range(450)]
    await store.save_submission(submission("U1", "F449"))
    counts = await store.submission_counts(ids)
    assert len(counts) == 450 and counts["F449"] == {"total": 1, "new": 1}


async def test_list_submissions_newest_first_filter_and_paging(store):
    for n in range(1, 8):
        await store.save_submission(submission(f"U{n}", "F1", n, "spam" if n % 3 == 0 else "new"))
    await store.save_submission(submission("U8", "F2", 9))
    await store.save_submission(submission("U0", "F1", 7, "new"))  # same time as U7: id breaks the tie
    page1 = await store.list_submissions("F1", None, 0, 3)
    assert page1["total"] == 8 and [s["id"] for s in page1["items"]] == ["U7", "U0", "U6"]
    assert [s["id"] for s in (await store.list_submissions("F1", None, 3, 3))["items"]] == ["U5", "U4", "U3"]
    spam = await store.list_submissions("F1", "spam", 0, 10)
    assert spam["total"] == 2 and [s["id"] for s in spam["items"]] == ["U6", "U3"]
    assert [s["id"] for s in await store.all_submissions("F1")] == ["U1", "U2", "U3", "U4", "U5", "U6", "U0", "U7"]


async def test_count_by_ip_and_purge(store):
    await store.save_submission(submission("U1", "F1", 1, ip="a"))
    await store.save_submission(submission("U2", "F1", 5, ip="a"))
    await store.save_submission(submission("U3", "F1", 6, ip="b"))
    await store.save_submission(submission("U4", "F2", 6, ip="a"))
    assert await store.count_submissions_by_ip("F1", "a", t(2)) == 1
    assert await store.count_submissions_by_ip("F1", "a", t(5)) == 1  # inclusive
    assert await store.count_submissions_by_ip("F1", "a", t(0)) == 2
    assert await store.purge_submissions("F1", t(6)) == 2
    assert await store.purge_submissions("F1", t(6)) == 0
    assert [s["id"] for s in await store.all_submissions("F1")] == ["U3"]
    assert len(await store.all_submissions("F2")) == 1


# -- media -------------------------------------------------------------------------------------------------------------

async def test_media_crud_listing_search_and_paging(store):
    await store.save_media(media("D1", file_name="Hero.PNG", created=1), create=True)
    await store.save_media(media("D2", file_name="logo.svg", alt="Company Logo", created=2), create=True)
    await store.save_media(media("D3", file_name="100%_done.png", created=3), create=True)
    await store.save_media(media("D4", "S2", file_name="hero.png", created=4), create=True)
    assert await store.get_media("D1") == media("D1", file_name="Hero.PNG", created=1)
    page_ = await store.list_media("S1", None, 0, 2)
    assert page_["total"] == 3 and [m["id"] for m in page_["items"]] == ["D3", "D2"]
    assert [m["id"] for m in (await store.list_media("S1", None, 2, 2))["items"]] == ["D1"]
    assert [m["id"] for m in (await store.list_media("S1", "hero", 0, 10))["items"]] == ["D1"]
    assert [m["id"] for m in (await store.list_media("S1", "LOGO", 0, 10))["items"]] == ["D2"]
    assert [m["id"] for m in (await store.list_media("S1", "100%", 0, 10))["items"]] == ["D3"]
    assert (await store.list_media("S1", "%", 0, 10))["total"] == 1  # a wildcard is literal
    assert (await store.list_media("S1", "_", 0, 10))["total"] == 1
    assert {m["id"] for m in await store.all_media("S1")} == {"D1", "D2", "D3"}
    await store.save_media({**media("D1"), "alt": "changed", "width": None}, create=False)
    assert (await store.get_media("D1"))["alt"] == "changed"
    with pytest.raises(StoreConflictError):
        await store.save_media(media("D1"), create=True)
    await store.delete_media("D1")
    assert await store.get_media("D1") is None


async def test_media_links_by_path_folder_and_patch(store):
    await store.save_media(media("D1", path="/Docs/a.png"), create=True)
    await store.save_media(media("D2", "S2", path="/Docs/a.png"), create=True)  # the same file linked by two sites
    await store.save_media(media("D3", path="/Docs/sub/b.png"), create=True)
    await store.save_media(media("D4", path="/docs/c.png"), create=True)
    await store.save_media(media("D5", path="/Docs2/d.png"), create=True)
    assert (await store.get_media_by_path("S1", "/Docs/a.png"))["id"] == "D1"
    assert await store.get_media_by_path("S1", "/docs/a.png") is None  # case sensitive
    assert {m["id"] for m in await store.media_at_paths(["/Docs/a.png", "/docs/c.png"])} == {"D1", "D2", "D4"}
    assert {m["id"] for m in await store.media_under("/Docs")} == {"D1", "D2", "D3"}  # an exact prefix: not /docs, not /Docs2
    assert {m["id"] for m in await store.media_under("/")} == {"D1", "D2", "D3", "D4", "D5"}
    with pytest.raises(StoreConflictError):  # one link per site and path
        await store.save_media(media("D6", path="/Docs/a.png"), create=True)
    await store.patch_media("D1", {"path": "/Docs/z.png", "fileName": "z.png", "etag": "e2", "size": 99, "width": None})
    patched = await store.get_media("D1")
    assert (patched["path"], patched["fileName"], patched["etag"], patched["size"], patched["width"], patched["alt"]) == ("/Docs/z.png", "z.png", "e2", 99, None, "")


# -- versions and publishing -------------------------------------------------------------------------------------------

async def test_commit_publish_writes_version_files_pages_site_and_redirects(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a", revision=3), create=True, keep_revisions=5)
    await store.save_page(page("B", slug="b", status="published", publishedRevision=1, publishedAt=t(1)), create=True, keep_revisions=5)
    await store.save_redirect(redirect("R1", from_path="/gone"))
    await store.save_redirect(redirect("R2", from_path="/stale"))
    files = [vfile("/", "<h1>é</h1>"), vfile("/a"), {**vfile("/404"), "status": 404}]
    v = version("V1", "S1", 1, fileCount=3, createdAt=t(20))
    pruned = await store.commit_publish(commit(
        "S1", v, files, publish=[{"pageId": "A", "revision": 3, "at": t(20)}], unpublish=["B"],
        redirects=[redirect("R3", from_path="/old", to="/a"), redirect("R4", from_path="/gone", to="/b")], delete_redirects=["R2"]))
    assert pruned == []
    assert await store.get_version("V1") == v
    assert [f["path"] for f in await store.list_version_files("V1")] == ["/", "/404", "/a"]
    assert await store.get_version_file("V1", "/") == vfile("/", "<h1>é</h1>")
    assert (await store.get_version_file("V1", "/404"))["status"] == 404
    assert await store.get_version_file("V1", "/none") is None
    a, b = await store.get_page("A"), await store.get_page("B")
    assert (a["status"], a["publishedRevision"], a["publishedAt"]) == ("published", 3, t(20))
    assert (b["status"], b["publishedRevision"], b["publishedAt"]) == ("draft", None, None)
    s = await store.get_site("S1")
    assert (s["activeVersionId"], s["updatedAt"]) == ("V1", t(20))
    assert await store.get_redirect("R2") is None
    assert await store.get_redirect("R1") is None  # replaced by R4: same from path
    assert (await store.get_redirect("R4"))["toPath"] == "/b"
    assert (await store.find_redirect("S1", "/old"))["id"] == "R3"


async def test_commit_publish_prunes_old_versions_and_returns_their_ids(store):
    await store.save_site(site(), create=True)
    for n in range(1, 5):
        assert await store.commit_publish(commit("S1", version(f"V{n}", "S1", n), keep=10)) == []
    pruned = await store.commit_publish(commit("S1", version("V5", "S1", 5), keep=3))
    assert sorted(pruned) == ["V1", "V2"]
    assert await store.get_version("V1") is None and await store.list_version_files("V2") == []
    assert [v["id"] for v in (await store.list_versions("S1", 0, 10))["items"]] == ["V5", "V4", "V3"]
    assert await store.list_version_files("V5") != []


async def test_commit_publish_duplicate_number_conflicts_and_changes_nothing(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a"), create=True, keep_revisions=5)
    await store.commit_publish(commit("S1", version("V1", "S1", 1)))
    with pytest.raises(StoreConflictError):
        await store.commit_publish(commit("S1", version("V1b", "S1", 1), publish=[{"pageId": "A", "revision": 1, "at": t(9)}]))
    assert await store.get_version("V1b") is None
    assert (await store.get_site("S1"))["activeVersionId"] == "V1"
    assert (await store.get_page("A"))["status"] == "draft"
    # the same number on another site is fine
    await store.save_site(site("S2"), create=True)
    await store.commit_publish(commit("S2", version("V9", "S2", 1)))


async def test_versions_listing_last_number_and_delete(store):
    await store.save_site(site(), create=True)
    assert await store.last_version_number("S1") == 0
    for n in (1, 2, 3):
        await store.commit_publish(commit("S1", version(f"V{n}", "S1", n), [vfile("/"), vfile("/x")]))
    assert await store.last_version_number("S1") == 3
    listing = await store.list_versions("S1", 1, 1)
    assert listing["total"] == 3 and [v["id"] for v in listing["items"]] == ["V2"]
    assert listing["items"][0]["routes"] == [{"pageId": "P1", "path": "/"}]
    await store.delete_version("V2")
    assert await store.get_version("V2") is None and await store.list_version_files("V2") == []
    assert len(await store.list_version_files("V3")) == 2
    assert await store.last_version_number("S1") == 3


# -- redirects ---------------------------------------------------------------------------------------------------------

async def test_redirects(store):
    await store.save_redirect(redirect("R2", from_path="/b"))
    await store.save_redirect(redirect("R1", from_path="/a"))
    await store.save_redirect(redirect("R3", from_path="/c"))
    await store.save_redirect(redirect("R9", "S2", from_path="/a"))  # same path, other site
    with pytest.raises(StoreConflictError):
        await store.save_redirect(redirect("R4", from_path="/a"))
    listing = await store.list_redirects("S1", 0, 2)
    assert listing["total"] == 3 and [r["fromPath"] for r in listing["items"]] == ["/a", "/b"]
    assert [r["fromPath"] for r in (await store.list_redirects("S1", 2, 2))["items"]] == ["/c"]
    assert [r["id"] for r in await store.all_redirects("S1")] and len(await store.all_redirects("S1")) == 3
    assert await store.get_redirect("R2") == redirect("R2", from_path="/b")
    assert await store.find_redirect("S2", "/a") == redirect("R9", "S2", from_path="/a")
    assert await store.find_redirect("S1", "/zz") is None
    await store.delete_redirect("R2")
    assert await store.get_redirect("R2") is None


# -- schema ------------------------------------------------------------------------------------------------------------

async def test_sql_schema_tables_and_idempotent_ready():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    s = SqlSiteStore(sqlite_connection(conn), table_prefix="Zz")
    await s.ready()
    await s.ready()
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {f"Zz{b}" for b in SITE_TABLES} <= names
    assert table_names()["SitePages"] == "QdSitePages" and set(table_names()) == set(SITE_TABLES)
    assert s.kind == "database" and MemorySiteStore().kind == "memory"


# -- dynamic data (phase 3) -------------------------------------------------------------------------------------------

def dataset(id_="people", name="People", **kw):
    base = {"id": id_, "name": name, "source": "db", "query": "select id, name from people", "keyField": "id",
            "fields": [{"name": "id", "label": "Id", "type": "number"}, {"name": "name", "label": "Name", "type": "text"}],
            "createdAt": t(1), "updatedAt": t(2)}
    base.update(kw)
    return base


async def test_new_fields_roundtrip_site_page_form(store):
    await store.save_site(site(dataCollections=["db/people", "forms/F1"]), create=True)
    await store.save_page(page("P1", kind="item", itemCollection="db/people"), create=True, keep_revisions=5)
    await store.save_form({**form(), "publicFields": ["email"]}, create=True)
    assert (await store.get_site("S1"))["dataCollections"] == ["db/people", "forms/F1"]
    p = await store.get_page("P1")
    assert (p["kind"], p["itemCollection"]) == ("item", "db/people")
    assert (await store.get_form("F1"))["publicFields"] == ["email"]
    assert (await store.list_pages("S1"))[0]["kind"] == "item"


async def test_datasets_crud_order_paging_and_conflict(store):
    assert await store.get_dataset("nope") is None
    assert await store.all_datasets() == []
    assert await store.list_datasets(0, 10) == {"items": [], "total": 0}
    await store.save_dataset(dataset("b", "Beta"), create=True)
    await store.save_dataset(dataset("a", "Beta"), create=True)
    await store.save_dataset(dataset("c", "Alpha", keyField=None), create=True)
    assert await store.get_dataset("c") == dataset("c", "Alpha", keyField=None)
    assert [d["id"] for d in await store.all_datasets()] == ["c", "a", "b"]
    page_ = await store.list_datasets(1, 1)
    assert ([d["id"] for d in page_["items"]], page_["total"]) == (["a"], 3)
    with pytest.raises(StoreConflictError) as err:
        await store.save_dataset(dataset("a"), create=True)
    assert err.value.what == "dataset"
    await store.save_dataset(dataset("a", "Renamed", updatedAt=t(9)), create=False)
    assert (await store.get_dataset("a"))["name"] == "Renamed"
    await store.delete_dataset("a")
    await store.delete_dataset("a")
    assert await store.get_dataset("a") is None
    assert (await store.list_datasets(0, 10))["total"] == 2


async def test_purge_keeps_approved_submissions(store):
    await store.save_site(site(), create=True)
    await store.save_form(form(), create=True)
    await store.save_submission(submission("U1", created=1, status="new"))
    await store.save_submission(submission("U2", created=2, status="approved"))
    await store.save_submission(submission("U3", created=3, status="spam"))
    await store.save_submission(submission("U4", created=30, status="read"))
    assert await store.purge_submissions("F1", t(10)) == 2
    assert sorted(s["id"] for s in await store.all_submissions("F1")) == ["U2", "U4"]
    assert (await store.get_submission("U2"))["status"] == "approved"


async def test_13b_move_that_makes_a_slug_twice_in_a_parent_is_refused_all_or_nothing(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("P", slug="p"), create=True, keep_revisions=5)
    await store.save_page(page("X1", slug="x"), create=True, keep_revisions=5)
    await store.save_page(page("X2", slug="x", parent="P"), create=True, keep_revisions=5)
    with pytest.raises(StoreConflictError) as err:
        await store.move_pages([{"id": "X2", "parentId": "", "position": 5, "touch": False}], t(3), None)
    assert err.value.what == "page slug"
    x2 = await store.get_page("X2")
    assert (x2["parentId"], x2["position"]) == ("P", 0)
    await store.move_pages([{"id": "X2", "parentId": "P", "position": 3, "touch": False}], t(3), None)
    assert (await store.get_page("X2"))["position"] == 3


async def test_13d_conflicts_name_what_failed(store):
    await store.save_site(site(), create=True)
    await store.save_page(page("A", slug="a"), create=True, keep_revisions=5)
    with pytest.raises(StoreConflictError) as slug_taken:
        await store.save_page(page("B", slug="a"), create=True, keep_revisions=5)
    assert slug_taken.value.what == "page slug"
    with pytest.raises(StoreConflictError) as id_taken:
        await store.save_page(page("A", slug="other"), create=True, keep_revisions=5)
    assert id_taken.value.what == "page"
    await store.commit_publish(commit("S1", version("V1", "S1", 1)))
    with pytest.raises(StoreConflictError) as number:
        await store.commit_publish(commit("S1", version("V2", "S1", 1)))
    assert number.value.what == "version number"
    with pytest.raises(StoreConflictError) as twice:
        await store.commit_publish(commit("S1", version("V3", "S1", 2), files=[vfile("/"), vfile("/b"), vfile("/")]))
    assert twice.value.what == "version file"
    assert await store.get_version("V3") is None and await store.last_version_number("S1") == 1


# -- migration step 2 and widths ---------------------------------------------------------------------------------------

class _FakeSession:
    """Records the DDL of a migration for a dialect (nothing exists)."""

    def __init__(self, dialect):
        self.dialect = dialect
        self.sql = []

    async def query(self, *_a, **_k):
        return []

    async def exec(self, sql, *_a, **_k):
        self.sql.append(sql)


async def test_13c_column_widths_on_every_dialect():
    import re
    from qodalis_server_site.migrations import site_migrations

    for dialect in ("postgres", "mysql", "mssql"):
        db = _FakeSession(dialect)
        for step in await site_migrations(table_names()).load():
            await step.up(db)
        ddl = "\n".join(db.sql)
        width = "nvarchar(100)" if dialect == "mssql" else "varchar(100)"
        for column in ("ContentType", "ETag", "Language"):
            found = re.findall(r'["`\[]?' + column + r'["`\]]? ([a-z]+\(\d+\))', ddl)
            assert found and all(f == width for f in found), (dialect, column, found)
        assert re.search(r'Id["`\]]? (n?varchar)\(32\)', ddl)
        assert "SiteDatasets" in ddl and "DataCollections" in ddl and "ItemCollection" in ddl and "PublicFields" in ddl


async def test_migration_step_2_adds_columns_once_reruns_and_goes_down():
    conn = sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))
    from qodalis_server_site.migrations import site_migrations

    names = table_names()
    steps = {m.id: m for m in await site_migrations(names).load()}
    assert list(steps) == ["1", "2", "3", "4", "5", "6", "7"]

    def columns(raw, base):
        return {r[1] for r in raw.execute(f'PRAGMA table_info("{names[base]}")')}

    raw = conn  # the sqlite_connection wraps a sqlite3 connection; open the same database through its session
    async with raw.session() as db:
        await steps["1"].up(db)
        assert await db.query(f'PRAGMA table_info("{names["SitePages"]}")') != []
        tables = {r["name"] for r in await db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert names["SiteDatasets"] not in tables
        await db.exec(f'INSERT INTO "{names["SiteSites"]}" ("Id","Name","PathPrefix","Hosts","BaseUrl","Language","Title","Description","FooterText","Indexable","Theme","HomePageId","Revision","CreatedAt","UpdatedAt") '
                      "VALUES ('S1','n','/s1','[]','','en','','','',1,'{}','',1,'2026-12-14T10:00:00.000Z','2026-12-14T10:00:00.000Z')")
        await steps["2"].up(db)
        await steps["2"].up(db)  # re-runnable: columns that are there stay
        cols = {r["name"] for r in await db.query(f'PRAGMA table_info("{names["SitePages"]}")')}
        assert {"Kind", "ItemCollection"} <= cols
        tables = {r["name"] for r in await db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert names["SiteDatasets"] in tables
        assert (await db.query(f'SELECT "DataCollections" AS d FROM "{names["SiteSites"]}"'))[0]["d"] is None
        await steps["2"].down(db)
        await steps["2"].down(db)
        cols = {r["name"] for r in await db.query(f'PRAGMA table_info("{names["SitePages"]}")')}
        assert not ({"Kind", "ItemCollection"} & cols)
        tables = {r["name"] for r in await db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert names["SiteDatasets"] not in tables


async def test_a_row_of_the_first_release_reads_as_an_ordinary_page():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_connection(raw)
    from qodalis_server_site.migrations import site_migrations

    names = table_names()
    steps = {m.id: m for m in await site_migrations(names).load()}
    async with conn.session() as db:
        await steps["1"].up(db)
        await db.exec(f'INSERT INTO "{names["SitePages"]}" ("Id","SiteId","ParentId","Slug","Title","Position","Layout","Document","SeoTitle","SeoDescription","SeoCanonicalUrl","SeoNoindex","InSitemap","Status","Revision","CreatedAt","UpdatedAt") '
                      "VALUES ('P1','S1','','p','T',0,'default','{\"version\":1,\"blocks\":[]}','','','',0,1,'draft',1,'2026-12-14T10:00:00.000Z','2026-12-14T10:00:00.000Z')")
    # the store's own start runs both steps over the same database
    s = SqlSiteStore(conn)
    await s.ready()
    p = await s.get_page("P1")
    assert (p["kind"], p["itemCollection"]) == ("page", "")


# -- parts, header and footer, warnings, batched revisions (Phase 4) ---------------------------------------------------

def part(id_="PT1", site_id="S1", kind="header", name="Main", **kw):
    base = {"id": id_, "siteId": site_id, "kind": kind, "name": name, "document": {"version": 1, "blocks": [{"type": "text", "text": "héllo"}]},
            "revision": 1, "createdAt": t(1), "updatedAt": t(1), "createdBy": "u1", "updatedBy": None}
    base.update(kw)
    return base


async def test_parts_order_revision_check_conflicts_and_delete(store):
    await store.save_part(part("PT3", kind="shared", name="B"), create=True)
    await store.save_part(part("PT2", kind="header", name="B"), create=True)
    await store.save_part(part("PT1", kind="header", name="A"), create=True)
    await store.save_part(part("PT9", "S2"), create=True)
    assert [p["id"] for p in await store.list_parts("S1")] == ["PT1", "PT2", "PT3"]
    assert await store.get_part("PT1") == part("PT1", name="A")
    assert await store.get_part("nope") is None
    with pytest.raises(StoreConflictError) as dup:
        await store.save_part(part("PT1"), create=True)
    assert dup.value.what == "part"
    await store.save_part({**part("PT1", name="A2"), "revision": 2, "updatedBy": "u2"}, create=False, expected_revision=1)
    assert (await store.get_part("PT1"))["name"] == "A2" and (await store.get_part("PT1"))["revision"] == 2
    with pytest.raises(RevisionConflictError):
        await store.save_part({**part("PT1", name="A3"), "revision": 3}, create=False, expected_revision=1)
    with pytest.raises(RevisionConflictError):
        await store.save_part(part("ghost"), create=False, expected_revision=1)
    assert (await store.get_part("PT1"))["name"] == "A2"
    await store.save_part({**part("PT1", name="A4"), "revision": 9}, create=False)  # no expected revision: no check
    assert (await store.get_part("PT1"))["revision"] == 9
    await store.delete_part("PT1")
    await store.delete_part("PT1")
    assert await store.get_part("PT1") is None


async def test_deleting_a_site_deletes_its_parts(store):
    await store.save_site(site("S1"), create=True)
    await store.save_site(site("S2"), create=True)
    await store.save_part(part("PT1"), create=True)
    await store.save_part(part("PT2", "S2"), create=True)
    await store.delete_site("S1")
    assert await store.list_parts("S1") == [] and await store.get_part("PT1") is None
    assert [p["id"] for p in await store.list_parts("S2")] == ["PT2"]


async def test_header_and_footer_of_sites_and_pages_and_warnings_of_versions_roundtrip(store):
    await store.save_site(site("S1", header="PT1", footer=None), create=True)
    assert (await store.get_site("S1"))["header"] == "PT1" and (await store.get_site("S1"))["footer"] is None
    await store.save_site(site("S1", header=None, footer="PT2"), create=False)
    got = await store.get_site("S1")
    assert (got["header"], got["footer"]) == (None, "PT2")
    await store.save_page(page("P1", header="none", footer="PT2"), create=True, keep_revisions=5)
    p = await store.get_page("P1")
    assert (p["header"], p["footer"]) == ("none", "PT2")
    await store.save_page(page("P2"), create=True, keep_revisions=5)
    assert ((await store.get_page("P2"))["header"], (await store.get_page("P2"))["footer"]) == ("default", "default")
    await store.commit_publish(commit("S1", version("V1", "S1", 1, warnings=["a \u00fc", "b"])))
    await store.commit_publish(commit("S1", version("V2", "S1", 2)))
    assert (await store.get_version("V1"))["warnings"] == ["a \u00fc", "b"]
    assert (await store.get_version("V2"))["warnings"] == []
    assert [v["warnings"] for v in (await store.list_versions("S1", 0, 10))["items"]] == [[], ["a \u00fc", "b"]]


def test_snapshot_of_keeps_the_page_header_and_footer():
    from qodalis_server_site.model import snapshot_of

    snap = snapshot_of(page("P1", header="none", footer="PT1"))
    assert (snap["header"], snap["footer"]) == ("none", "PT1")


async def test_get_revisions_returns_the_ones_that_exist_in_batches(store):
    for pid in ("A", "B"):
        await store.save_page(page(pid), create=True, keep_revisions=1000, revision=rev(pid, 1))
    for n in range(2, 6):
        await store.save_page(page("A", revision=n), create=False, keep_revisions=1000, revision=rev("A", n))
    assert await store.get_revisions([]) == []
    got = await store.get_revisions([{"pageId": "A", "revision": 3}, {"pageId": "B", "revision": 1}, {"pageId": "B", "revision": 7}, {"pageId": "Z", "revision": 1}])
    assert sorted((r["pageId"], r["revision"]) for r in got) == [("A", 3), ("B", 1)]
    assert got[0]["snapshot"] and got[0]["createdBy"] == "u1"
    # more keys than one chunk (200) on SQL: all the same
    keys = [{"pageId": f"X{i}", "revision": 1} for i in range(530)] + [{"pageId": "A", "revision": n} for n in range(1, 6)]
    assert sorted(r["revision"] for r in await store.get_revisions(keys)) == [1, 2, 3, 4, 5]


async def test_get_revisions_is_one_query_per_chunk_of_at_most_200_keys():
    s = SqlSiteStore(sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))
    await s.ready()
    seen = []
    orig = s.connection.session

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        async def __aenter__(self):
            db = await self.inner.__aenter__()
            original = db.query

            async def query(sql, params=None, *a, **k):
                seen.append(len(params or []))
                return await original(sql, params, *a, **k)

            db.query = query
            return db

        async def __aexit__(self, *a):
            return await self.inner.__aexit__(*a)

    s.connection.session = lambda: Spy(orig())
    await s.get_revisions([{"pageId": f"P{i}", "revision": 1} for i in range(450)])
    assert seen == [400, 400, 100]  # 200 + 200 + 50 keys, two parameters each


# -- migration step 4 ----------------------------------------------------------------------------------------------------

async def test_migration_step_4_adds_parts_and_columns_reruns_and_goes_down_in_order():
    from qodalis_server_site.migrations import site_migrations

    conn = sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False))
    names = table_names()
    steps = {m.id: m for m in await site_migrations(names).load()}
    assert steps["4"].name == "site parts, header and footer choices, warnings of a version"

    async def cols(db, base):
        return [r["name"] for r in await db.query(f'PRAGMA table_info("{names[base]}")')]

    async def tables(db):
        return {r["name"] for r in await db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}

    async with conn.session() as db:
        for i in ("1", "2", "3"):
            await steps[i].up(db)
        assert names["SiteParts"] not in await tables(db)
        assert "Header" not in await cols(db, "SiteSites")
        await steps["4"].up(db)
        await steps["4"].up(db)  # re-runnable
        assert names["SiteParts"] in await tables(db)
        assert await cols(db, "SiteParts") == ["Id", "SiteId", "Kind", "Name", "Document", "Revision", "CreatedAt", "UpdatedAt", "CreatedBy", "UpdatedBy"]
        for base in ("SiteSites", "SitePages"):
            assert {"Header", "Footer"} <= set(await cols(db, base))
        assert "Warnings" in await cols(db, "SiteVersions")
        index = await db.query("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", [names["SiteParts"]])
        assert f"IX_{names['SiteParts']}_SiteId_Kind" in {r["name"] for r in index}
        pk = [r["name"] for r in await db.query(f'PRAGMA table_info("{names["SiteParts"]}")') if r["pk"]]
        assert pk == ["Id"]
        await steps["4"].down(db)
        await steps["4"].down(db)
        assert names["SiteParts"] not in await tables(db)
        for base, cs in (("SiteSites", ("Header", "Footer")), ("SitePages", ("Header", "Footer")), ("SiteVersions", ("Warnings",))):
            assert not (set(cs) & set(await cols(db, base)))
        await steps["4"].up(db)
        assert names["SiteParts"] in await tables(db)


async def test_migration_step_4_ddl_on_every_dialect_and_down_order():
    import re
    from qodalis_server_site.migrations import site_migrations

    names = table_names()
    steps = {m.id: m for m in await site_migrations(names).load()}
    for dialect in ("postgres", "mysql", "mssql"):
        db = _FakeSession(dialect)
        await steps["4"].up(db)
        ddl = "\n".join(db.sql)
        assert [bool(re.search(c, ddl)) for c in ("Header", "Footer", "Warnings", "CREATE TABLE", f"IX_{names['SiteParts']}_SiteId_Kind", f"PK_{names['SiteParts']}")] == [True] * 6
        name_width = {"postgres": "varchar(200)", "mysql": "varchar(200)", "mssql": "nvarchar(400)"}[dialect]
        create = next(s for s in db.sql if s.startswith("CREATE TABLE"))
        assert re.search(r'Name["`\]] ' + re.escape(name_width), create)
        assert "ADD COLUMN" in ddl if dialect != "mssql" else "ADD COLUMN" not in ddl

    class Existing(_FakeSession):
        async def query(self, *_a, **_k):
            return [{"x": 1}]

    db = Existing("postgres")
    await steps["4"].down(db)
    drops = db.sql
    assert "SiteParts" in drops[0] and drops[0].startswith("DROP TABLE")
    dropped = [re.search(r'DROP COLUMN "(\w+)"', s).group(1) for s in drops[1:]]
    assert dropped == ["Warnings", "Footer", "Header", "Footer", "Header"]
    assert [names[b] in s for b, s in zip(("SiteVersions", "SitePages", "SitePages", "SiteSites", "SiteSites"), drops[1:])] == [True] * 5
