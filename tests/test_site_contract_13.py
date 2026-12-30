"""THE CONTRACT, part 13: the last review rules (Node: site-contract-13.test.ts, 13a-13g).  Store rules run on both stores; the column
widths are checked on the SQL the migration writes.  13c, 13d and 13b also exist at the store level in ``test_site_store.py``; here they are
the Node tests port for port (the site's API and the service's own store)."""

from __future__ import annotations

import re
import time

import pytest

from qodalis_server_site.migrations import site_migrations, table_names
from qodalis_server_site.model import StoreConflictError
from qodalis_server_site.service_base import change_of

from .site_helpers import PUBLIC, STORES, Api, publish, start_site

FORM_URLENCODED = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture(params=STORES)
def started(request):
    h = start_site(request.param)
    try:
        yield Api(h), h
    finally:
        h.dispose()


def call(h, fn, *args):
    return h.client.portal.call(fn, *args)


def one_field_form(a, site):
    return a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()


def test_13a_an_urlencoded_body_with_more_than_200_parameters_is_413_too_large_in_the_sites_error_shape_public_form_post(started):
    a, h = started
    site = a.site()
    form = one_field_form(a, site)
    body = "&".join(f"p{i}=1" for i in range(201))
    res = h.client.post(f"{PUBLIC}/forms/{form['id']}", content=body, headers=FORM_URLENCODED)
    assert [res.status_code, res.json()["code"]] == [413, "too_large"]
    assert isinstance(res.json()["error"], str)
    ok = h.client.post(f"{PUBLIC}/forms/{form['id']}", content="&".join(f"p{i}=1" for i in range(199)) + "&a=x", headers=FORM_URLENCODED, follow_redirects=False)
    assert ok.status_code < 400
    # the 64 KB limit has the same answer
    big = h.client.post(f"{PUBLIC}/forms/{form['id']}", content="a=" + "x" * (70 * 1024), headers=FORM_URLENCODED)
    assert [big.status_code, big.json()["code"]] == [413, "too_large"]
    assert isinstance(big.json()["error"], str)


def test_13b_the_store_refuses_a_move_that_leaves_two_pages_of_one_parent_with_the_same_slug_all_or_nothing_the_api_answers_409_slug_taken(started):
    a, h = started
    site = a.site()
    parent = a.page(site["id"], title="P", slug="p")
    x1 = a.page(site["id"], title="X", slug="x")
    x2 = a.page(site["id"], title="X", slug="x", parentId=parent["id"])
    store = h.plugin.service.store
    now = "2026-12-30T10:00:00.000Z"
    with pytest.raises(StoreConflictError) as err:
        call(h, store.move_pages, [{"id": x2["id"], "parentId": x1.get("parentId") or "", "position": 5, "touch": False}], now, None)
    assert err.value.what == "page slug"
    assert call(h, store.get_page, x2["id"])["parentId"] == parent["id"]
    res = a.post(f"/pages/{x2['id']}/move", {"parentId": None})
    assert [res.status_code, res.json()["code"]] == [409, "slug_taken"]
    # a move that does not collide is applied
    call(h, store.move_pages, [{"id": x2["id"], "parentId": parent["id"], "position": 3, "touch": False}], now, None)
    assert call(h, store.get_page, x2["id"])["position"] == 3


class _FakeSession:
    def __init__(self, dialect):
        self.dialect = dialect
        self.sql: list[str] = []

    async def query(self, *_a, **_k):
        return []

    async def exec(self, sql, *_a, **_k):
        self.sql.append(sql)


async def test_13c_content_type_etag_and_language_are_100_wide_on_postgres_mysql_and_sql_server_no_other_column_is_narrower_than_its_validation_limit():
    for dialect in ("postgres", "mysql", "mssql"):
        db = _FakeSession(dialect)
        for step in await site_migrations(table_names()).load():
            await step.up(db)
        ddl = "\n".join(db.sql)
        width = "nvarchar(100)" if dialect == "mssql" else "varchar(100)"
        for column in ("ContentType", "ETag", "Language"):
            matches = re.findall(r'["`\[]?' + column + r'["`\]]? ([a-z]+\(\d+\))', ddl)
            assert [dialect, column, len(matches) > 0, all(m == width for m in matches)] == [dialect, column, True, True]
        # identifiers: the column of an id is 32 wide and ids (data sets 1-32) fit it
        assert re.search(r'Id["`\]]? (n?varchar)\(32\)', ddl)


def test_13d_a_conflict_names_the_right_thing_page_slug_page_version_number_version_file(started):
    a, h = started
    site = a.site()
    page = a.page(site["id"], title="A", slug="a")
    store = h.plugin.service.store
    stored = call(h, store.get_page, page["id"])
    slug_taken = {**stored, "id": "01ARZ3NDEKTSV4RRFFQ69G5FAA"}
    with pytest.raises(StoreConflictError) as e1:
        call(h, lambda: store.save_page(slug_taken, create=True, keep_revisions=5))
    assert e1.value.what == "page slug"
    with pytest.raises(StoreConflictError) as e2:
        call(h, lambda: store.save_page({**stored, "slug": "other"}, create=True, keep_revisions=5))
    assert e2.value.what == "page"
    dup = a.post(f"/sites/{site['id']}/pages", {"title": "A", "slug": "a"})
    assert [dup.status_code, dup.json()["code"]] == [409, "slug_taken"]
    assert a.get(f"/sites/{site['id']}/versions").json()["total"] == 0

    def base(number, id_):
        return {
            "siteId": site["id"],
            "version": {"id": id_, "siteId": site["id"], "number": number, "createdAt": "2026-12-30T10:00:00.000Z", "createdBy": None,
                        "engineVersion": "1", "routes": [], "fileCount": 2, "note": ""},
            "files": [{"path": "/index", "contentType": "text/html", "status": 200, "content": "x", "etag": '"a"'},
                      {"path": "/b", "contentType": "text/html", "status": 200, "content": "x", "etag": '"a"'}],
            "publish": [], "unpublish": [], "redirectsToSave": [], "redirectIdsToDelete": [], "keepVersions": 20,
        }

    call(h, store.commit_publish, base(1, "01ARZ3NDEKTSV4RRFFQ69G5FB1"))
    with pytest.raises(StoreConflictError) as e3:
        call(h, store.commit_publish, base(1, "01ARZ3NDEKTSV4RRFFQ69G5FB2"))
    assert e3.value.what == "version number"
    twice = base(2, "01ARZ3NDEKTSV4RRFFQ69G5FB3")
    twice["files"][1]["path"] = "/index"
    with pytest.raises(StoreConflictError) as e4:
        call(h, store.commit_publish, twice)
    assert e4.value.what == "version file"


def test_13f_the_site_changed_event_kind_and_action_come_from_the_audit_name_site_publish_is_kind_site_action_publish(started):
    for event, kind, action in [
        ("site.page.update", "page", "update"), ("site.page.move", "page", "move"), ("site.publish", "site", "publish"),
        ("site.site.create", "site", "create"), ("site.version.activate", "version", "activate"), ("site.submission.delete", "submission", "delete"),
        ("site.dataset.create", "dataset", "create"), ("other", "site", "other"),
    ]:
        assert change_of(event) == {"kind": kind, "action": action}
    a, h = started
    site = a.site()
    page = a.page(site["id"], title="P", slug="p")
    publish(a, site["id"], [site["homePageId"], page["id"]])
    time.sleep(0.05)
    events = [e["data"] for e in h.events if e["type"] == "site:changed"]
    pairs = [[e["kind"], e["action"]] for e in events]
    for expected in (["site", "create"], ["page", "create"], ["site", "publish"]):
        assert expected in pairs
    assert all(isinstance(e["siteId"], str) and e["siteId"] for e in events)


def test_13g_a_form_field_named_id_or_created_at_may_not_be_a_public_field_400_on_public_fields_the_collection_always_has_the_submissions_id_as_key(started):
    a, h = started
    site = a.site()
    fields = [{"name": "id", "label": "Id", "type": "text"}, {"name": "who", "label": "Who", "type": "text"}]
    for public_fields in (["id"], ["createdAt"], ["who", "id"]):
        res = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": fields, "publicFields": public_fields})
        assert [",".join(public_fields), res.status_code, res.json().get("field")] == [",".join(public_fields), 400, "publicFields"]
    form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": fields, "publicFields": ["who"]}).json()
    assert form["publicFields"] == ["who"]
    coll = next(c for c in a.get(f"/sites/{site['id']}/data/collections").json()["items"] if c["source"] == "forms")
    assert coll["keyField"] == "id"
    assert [f["name"] for f in coll["fields"]] == ["who", "id", "createdAt"]
    assert a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": fields, "publicFields": ["createdAt"]}).json()["field"] == "publicFields"
    updated = a.put(f"/forms/{form['id']}", {"publicFields": ["id"]})
    assert [updated.status_code, updated.json().get("field")] == [400, "publicFields"]
