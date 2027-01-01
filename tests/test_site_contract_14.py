"""THE CONTRACT, parts 14 and 15 (Node: site-contract-13.test.ts, describes 'site contract 14', '14d' and 'site contract 15'): the publish
state is written only by publish, activation is serialised with publish, the content type of a build file is its path's, the iframe check
reads whole attribute names, an item page is not duplicated, the public form post takes JSON and urlencoded bodies (64 KB), and the
responses the site serves carry no X-Powered-By.  Both stores."""

from __future__ import annotations

import asyncio
import time

import pytest

from qodalis_server_site.service_publish import stored_content_type, unsafe_html

from .site_helpers import PUBLIC, STORES, Api, fake_build_site, publish, start_site

NOT_VIDEO = "an <iframe> outside the video hosts"


@pytest.fixture(params=STORES)
def started(request):
    h = start_site(request.param)
    try:
        yield Api(h), h
    finally:
        h.dispose()


def call(h, fn, *args, **kwargs):
    return h.client.portal.call(lambda: fn(*args, **kwargs))


def one_field_form(a, site):
    return a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()


def test_14f_the_public_form_post_takes_json_as_well_as_urlencoded_with_the_same_64_kb_limit(started):
    a, h = started
    site = a.site()
    form = one_field_form(a, site)
    accept = {"Accept": "application/json"}
    res = h.client.post(f"{PUBLIC}/forms/{form['id']}", json={"a": "x", "extra": "ignored"}, headers=accept)
    assert res.status_code == 201
    assert a.get(f"/forms/{form['id']}/submissions").json()["items"][0]["data"] == {"a": "x"}
    big = h.client.post(f"{PUBLIC}/forms/{form['id']}", json={"a": "x" * (70 * 1024)}, headers=accept)
    assert [big.status_code, big.json()["code"]] == [413, "too_large"]
    # a declared Content-Length over the limit is refused before the body is read (also for an urlencoded body)
    declared = h.client.post(f"{PUBLIC}/forms/{form['id']}", content=b"a=" + b"x" * (70 * 1024), headers={"Content-Type": "application/x-www-form-urlencoded", **accept})
    assert [declared.status_code, declared.json()["code"]] == [413, "too_large"]
    many = {f"k{i}": "v" for i in range(5000)}
    many["a"] = "y"
    wide = h.client.post(f"{PUBLIC}/forms/{form['id']}", json=many, headers=accept)
    assert [wide.status_code, len(a.get(f"/forms/{form['id']}/submissions").json()["items"])] == [201, 2]


def test_14a_a_save_that_runs_while_a_publish_or_an_activation_commits_never_writes_the_publish_state_back(started):
    a, h = started
    site = a.site()
    page = a.page(site["id"], title="P", slug="p")
    publish(a, site["id"], [site["homePageId"], page["id"]])
    store = h.plugin.service.store
    # a save that read the records before the publish (stale publish state) finishes after it
    stale_site = call(h, store.get_site, site["id"])
    stale_page = call(h, store.get_page, page["id"])
    publish(a, site["id"], [site["homePageId"], page["id"]])
    active_after = call(h, store.get_site, site["id"])["activeVersionId"]
    assert active_after != stale_site["activeVersionId"]
    call(h, store.save_site, {**stale_site, "title": "Renamed", "revision": stale_site["revision"] + 1}, create=False)
    now = call(h, store.get_site, site["id"])
    assert (now["title"], now["activeVersionId"]) == ("Renamed", active_after)
    # a page saved from a draft state while it was published meanwhile
    draft = {**stale_page, "status": "draft", "publishedRevision": None, "publishedAt": None, "title": "Edited"}
    call(h, store.save_page, draft, create=False, keep_revisions=50)
    stored = call(h, store.get_page, page["id"])
    assert [stored["title"], stored["status"], stored["publishedRevision"] is None] == ["Edited", "published", False]
    # an activation that finishes after a save: the save did not take it back
    versions = a.get(f"/sites/{site['id']}/versions").json()["items"]
    old = next(v for v in versions if not v["active"])
    before_activate = call(h, store.get_site, site["id"])
    assert a.post(f"/versions/{old['id']}/activate").status_code == 200
    call(h, store.save_site, {**before_activate, "description": "late", "revision": before_activate["revision"] + 1}, create=False)
    assert call(h, store.get_site, site["id"])["activeVersionId"] == old["id"]


def test_14a_the_pruning_of_a_page_keeps_the_published_revision_as_stored(started):
    a, h = started
    site = a.site()
    page = a.page(site["id"], title="P", slug="p")
    publish(a, site["id"], [site["homePageId"], page["id"]])
    store = h.plugin.service.store
    published = call(h, store.get_page, page["id"])
    first = published["publishedRevision"]
    # a stale record (no published revision) saved over many revisions must not drop the stored published one
    stale = {**published, "status": "draft", "publishedRevision": None, "publishedAt": None}
    for n in range(1, 6):
        rec = {**stale, "revision": published["revision"] + n}
        snap = {"pageId": page["id"], "revision": rec["revision"], "snapshot": {"n": n}, "createdAt": "2026-12-30T10:00:00.000Z", "createdBy": None}
        call(h, store.save_page, rec, create=False, keep_revisions=1, revision=snap)
    assert call(h, store.get_revision, page["id"], first) is not None


def test_14b_activations_of_one_site_are_serialised_and_leave_one_consistent_active_version(started):
    a, h = started
    site = a.site()
    for _ in range(3):
        publish(a, site["id"], [site["homePageId"]])
    versions = a.get(f"/sites/{site['id']}/versions").json()["items"]
    x, y = [v for v in versions if not v["active"]][:2]
    service = h.plugin.service
    from qodalis_server_site.service_base import SYSTEM_CALLER

    async def both():
        return await asyncio.gather(service.activate_version(x["id"], SYSTEM_CALLER), service.activate_version(y["id"], SYSTEM_CALLER))

    results = h.client.portal.call(both)
    assert len(results) == 2
    after = a.get(f"/sites/{site['id']}/versions").json()["items"]
    active = [v for v in after if v["active"]]
    assert len(active) == 1 and active[0]["id"] in (x["id"], y["id"])
    # activate takes the per-site publish lock: while it is held the activation waits
    async def held():
        async with service.locked(f"publish:{site['id']}"):
            task = asyncio.ensure_future(service.activate_version(versions[0]["id"], SYSTEM_CALLER))
            await asyncio.sleep(0.05)
            waiting = not task.done()
        await task
        return waiting

    assert h.client.portal.call(held) is True


def test_14c_the_content_type_of_an_uploaded_file_is_decided_by_its_path(started):
    a, h = started
    site = a.site()
    res0 = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
    built = fake_build_site(res0["bundle"])
    files = [{**f, "contentType": "text/html; charset=utf-16le" if f["contentType"].startswith("text/html") else f["contentType"]} for f in built["files"]]
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": res0["stamp"], "publish": [site["homePageId"]], "unpublish": [], "files": files, "routes": built["routes"]})
    assert res.status_code == 201
    stored = call(h, h.plugin.service.store.list_version_files, res.json()["id"])
    assert [f["contentType"] for f in stored if f["path"] == "/"] == ["text/html; charset=utf-8"]
    assert all(f["contentType"].endswith("; charset=utf-8") for f in stored)
    served = h.client.get("/demo")
    assert [served.status_code, served.headers["content-type"]] == [200, "text/html; charset=utf-8"]
    assert stored_content_type("/", "text/html; charset=utf-16le") == "text/html; charset=utf-8"
    assert stored_content_type("/a/b", "TEXT/HTML") == "text/html; charset=utf-8"
    assert stored_content_type("/style.css", "text/css; charset=iso-8859-1") == "text/css; charset=utf-8"
    # a claimed base type that is not the path's is still refused
    wrong = [{**f, "contentType": "text/css"} if f["path"] == "/" else f for f in built["files"]]
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": res0["stamp"], "publish": [site["homePageId"]], "unpublish": [], "files": wrong, "routes": built["routes"]})
    assert [res.status_code, res.json()["code"]] == [400, "invalid_build"]


def test_14e_duplicating_an_item_page_is_refused_409_item_page_exists(started):
    a, h = started
    site = a.site()
    blog = a.page(site["id"], title="Blog", slug="blog")
    store = h.plugin.service.store
    base = call(h, store.get_page, blog["id"])
    item_id = "01ARZ3NDEKTSV4RRFFQ69G5FC1"
    call(h, store.save_page, {**base, "id": item_id, "slug": "post", "parentId": blog["id"], "kind": "item", "itemCollection": "x/y", "position": 0}, create=True, keep_revisions=5)
    res = a.post(f"/pages/{item_id}/duplicate")
    assert [res.status_code, res.json()["code"], res.json().get("field")] == [409, "item_page_exists", "kind"]
    assert a.post(f"/pages/{blog['id']}/duplicate").status_code == 201


def test_14d_data_src_is_not_src_the_first_real_src_counts_a_tag_without_one_is_refused():
    _check_14d_data_src(1_000, 1_000, 10, timed=False)


@pytest.mark.heavy
def test_14d_data_src_is_not_src_and_the_checks_are_linear_on_a_large_page():
    _check_14d_data_src(700_000, 150_000, 100_000, timed=True)


def _check_14d_data_src(quotes: int, repeats: int, tags: int, *, timed: bool) -> None:
    yt = "https://www.youtube-nocookie.com/embed/x"
    evil = "https://evil.example/"
    assert unsafe_html(f'<iframe src="{yt}"></iframe>') is None
    assert unsafe_html(f"<iframe class=a SRC='{yt}' title=t></iframe>") is None
    assert unsafe_html(f"<iframe\nsrc={yt}></iframe>") is None
    assert unsafe_html(f'<iframe data-src="{yt}" src="{evil}"></iframe>') == NOT_VIDEO
    assert unsafe_html(f'<iframe data-src="{yt}"></iframe>') == NOT_VIDEO
    assert unsafe_html(f'<iframe xsrc="{yt}" src="{evil}"></iframe>') == NOT_VIDEO
    assert unsafe_html(f'<iframe src="{evil}" src="{yt}"></iframe>') == NOT_VIDEO
    assert unsafe_html(f'<iframe src="{yt}" src="{evil}"></iframe>') is None
    assert unsafe_html(f'<iframe title="src={yt}" src="{evil}"></iframe>') == NOT_VIDEO
    started = time.monotonic()
    unsafe_html("<iframe " + 'a="' * quotes + ">")
    unsafe_html("<iframe a=b" * repeats)
    unsafe_html(("<iframe " + "x " * 10) * tags)
    if timed:
        assert time.monotonic() - started < 1.5


def test_15a_the_responses_the_site_serves_carry_no_x_powered_by_header(started):
    a, h = started
    site = a.site()
    publish(a, site["id"], [site["homePageId"]])
    form = one_field_form(a, site)
    for path in ["/demo", "/demo/", "/demo/nope", f"{PUBLIC}/media/01ARZ3NDEKTSV4RRFFQ69G5FAV/x.png"]:
        res = h.client.get(path, follow_redirects=False)
        assert (path, res.headers.get("x-powered-by")) == (path, None)
    post = h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x"}, follow_redirects=False)
    assert post.headers.get("x-powered-by") is None
