"""Pages: slugs, paths, depth, reserved names, saving with revisions, restore, states, move, duplicate, delete rules, filters."""

import pytest

from tests.site_helpers import Api, STORES, doc, publish, start_site


@pytest.fixture(params=STORES)
def env(request):
    h = start_site(request.param)
    a = Api(h)
    try:
        yield h, a, a.site()
    finally:
        h.dispose()


def test_makes_a_slug_from_the_title_and_numbers_a_collision_within_the_parent(env):
    h, a, site = env
    first = a.page(site["id"], title="Café société!")
    for k, v in {"slug": "cafe-societe", "path": "/cafe-societe", "state": "draft", "revision": 1, "layout": "default", "parentId": None}.items():
        assert first[k] == v
    assert a.page(site["id"], title="Café société!")["slug"] == "cafe-societe-2"
    assert a.page(site["id"], title="Café société!")["slug"] == "cafe-societe-3"
    child = a.page(site["id"], title="Child", parentId=first["id"])
    assert child["path"] == "/cafe-societe/child"
    assert a.page(site["id"], title="Child", parentId=first["id"])["slug"] == "child-2"


def test_a_given_slug_is_kept_and_a_taken_one_is_409(env):
    h, a, site = env
    a.page(site["id"], title="A", slug="about")
    res = a.post(f"/sites/{site['id']}/pages", {"title": "B", "slug": "about"})
    assert res.status_code == 409
    assert res.json()["code"] == "slug_taken" and res.json()["field"] == "slug"


@pytest.mark.parametrize("slug", ["Upper", "has space", "under_score", "a/b", "x" * 101])
def test_refuses_the_slug(env, slug):
    h, a, site = env
    res = a.post(f"/sites/{site['id']}/pages", {"title": "X", "slug": slug})
    assert res.status_code == 400
    assert res.json()["field"] == "slug"


@pytest.mark.parametrize("slug", ["api", "ws", "qd", "assets", "404"])
def test_refuses_the_reserved_root_slug_but_allows_it_below_a_page(env, slug):
    h, a, site = env
    res = a.post(f"/sites/{site['id']}/pages", {"title": "X", "slug": slug})
    assert res.status_code == 400
    assert res.json()["code"] == "reserved_slug"
    parent = a.page(site["id"], title="Parent")
    assert a.post(f"/sites/{site['id']}/pages", {"title": "X", "slug": slug, "parentId": parent["id"]}).status_code == 201


def test_pages_are_at_most_four_levels_deep_the_home_page_cannot_be_a_parent(env):
    h, a, site = env
    parent = a.page(site["id"], title="L1")
    for n in (2, 3, 4):
        parent = a.page(site["id"], title=f"L{n}", parentId=parent["id"])
    assert parent["path"] == "/l1/l2/l3/l4"
    deep = a.post(f"/sites/{site['id']}/pages", {"title": "L5", "parentId": parent["id"]})
    assert deep.status_code == 400
    assert deep.json()["code"] == "too_deep"
    under_home = a.post(f"/sites/{site['id']}/pages", {"title": "X", "parentId": site["homePageId"]})
    assert under_home.status_code == 400
    assert under_home.json()["code"] == "home_page"


def test_a_parent_from_another_site_or_a_missing_one_is_400_unknown_page(env):
    h, a, site = env
    other = a.site(name="Other", pathPrefix="/other")
    foreign = a.page(other["id"], title="Foreign")
    for parent_id in (foreign["id"], "nope"):
        res = a.post(f"/sites/{site['id']}/pages", {"title": "X", "parentId": parent_id})
        assert [res.status_code, res.json()["code"]] == [400, "unknown_page"]


def test_creates_from_a_template_or_a_document_and_refuses_an_unknown_template_or_an_invalid_document(env):
    h, a, site = env
    landing = a.page(site["id"], title="Landing", template="landing")
    assert len(landing["document"]["blocks"]) > 0
    custom = a.page(site["id"], title="Custom", document=doc(("one", "Hello")))
    assert custom["document"]["blocks"][0]["settings"]["body"] == "Hello"
    unknown = a.post(f"/sites/{site['id']}/pages", {"title": "X", "template": "nope"})
    assert [unknown.status_code, unknown.json()["field"]] == [400, "template"]
    invalid = a.post(f"/sites/{site['id']}/pages", {"title": "X", "document": {"version": 1, "blocks": [{"id": "a", "type": "nope", "settings": {}}]}})
    assert [invalid.status_code, invalid.json()["code"]] == [400, "invalid_document"]
    err = invalid.json()["errors"][0]
    assert isinstance(err["code"], str) and isinstance(err["path"], str)


def test_every_save_writes_a_revision_and_bumps_it(env):
    h, a, site = env
    page = a.page(site["id"], title="Doc")
    saved = a.put(f"/pages/{page['id']}", {"revision": 1, "title": "Doc 2", "document": doc(("b1", "Text")), "layout": "narrow", "inSitemap": False,
                                          "seo": {"title": "SEO", "description": "About", "noindex": True}})
    assert saved.status_code == 200
    body = saved.json()
    assert body["title"] == "Doc 2" and body["revision"] == 2 and body["layout"] == "narrow" and body["inSitemap"] is False
    for k, v in {"title": "SEO", "description": "About", "noindex": True, "ogImageMediaId": None, "canonicalUrl": ""}.items():
        assert body["seo"][k] == v
    stale = a.put(f"/pages/{page['id']}", {"revision": 1, "title": "Late"})
    assert [stale.status_code, stale.json()["code"]] == [409, "conflict"]
    missing = a.put(f"/pages/{page['id']}", {"title": "No revision"})
    assert [missing.status_code, missing.json()["field"]] == [400, "revision"]
    # unknown settings keys are dropped by the normalization
    normalized = a.put(f"/pages/{page['id']}", {"revision": 2, "document": {"version": 1, "blocks": [{"id": "b1", "type": "richText", "settings": {"body": "x", "bogus": 1}}]}})
    assert normalized.status_code == 200
    assert normalized.json()["document"]["blocks"][0]["settings"] == {"body": "x"}
    bad = a.put(f"/pages/{page['id']}", {"revision": 3, "document": {"version": 1, "blocks": [{"id": "b1", "type": "richText", "settings": {}}]}})
    assert [bad.status_code, bad.json()["code"]] == [400, "invalid_document"]
    revisions = a.get(f"/pages/{page['id']}/revisions").json()
    assert [r["revision"] for r in revisions["items"]] == [3, 2, 1]
    assert revisions["total"] == 3


def test_a_slug_change_moves_the_page_and_its_descendants(env):
    h, a, site = env
    parent = a.page(site["id"], title="Parent")
    child = a.page(site["id"], title="Child", parentId=parent["id"])
    res = a.put(f"/pages/{parent['id']}", {"revision": 1, "slug": "renamed"})
    assert res.json()["path"] == "/renamed"
    assert a.get(f"/pages/{child['id']}").json()["path"] == "/renamed/child"
    home = a.put(f"/pages/{site['homePageId']}", {"revision": 1, "slug": "x"})
    assert [home.status_code, home.json()["code"]] == [400, "home_page"]


def test_reads_a_revision_and_restores_it_as_a_new_update(env):
    h, a, site = env
    page = a.page(site["id"], title="First", document=doc(("b1", "one")))
    a.put(f"/pages/{page['id']}", {"revision": 1, "title": "Second", "document": doc(("b1", "two"))})
    old = a.get(f"/pages/{page['id']}/revisions/1")
    assert old.status_code == 200
    assert old.json()["snapshot"]["title"] == "First"
    restored = a.post(f"/pages/{page['id']}/revisions/1/restore")
    assert restored.status_code == 200
    assert restored.json()["title"] == "First" and restored.json()["revision"] == 3
    assert restored.json()["document"]["blocks"][0]["settings"]["body"] == "one"
    assert a.get(f"/pages/{page['id']}/revisions/99").status_code == 404
    assert a.post(f"/pages/{page['id']}/revisions/99/restore").status_code == 404
    events = [e["event"] for e in h.audit]
    for ev in ("site.page.create", "site.page.update", "site.page.restore"):
        assert ev in events


def test_keeps_the_last_50_revisions_and_the_published_one(env):
    h, a, site = env
    page = a.page(site["id"], title="Busy")
    publish(a, site["id"], [site["homePageId"], page["id"]])
    revision = 1
    for i in range(55):
        revision = a.put(f"/pages/{page['id']}", {"revision": revision, "title": f"T{i}"}).json()["revision"]
    numbers = [r["revision"] for r in a.get(f"/pages/{page['id']}/revisions?size=100").json()["items"]]
    assert numbers[0] == 56
    assert 1 in numbers  # the published revision is kept
    assert len(numbers) == 51


def test_the_state_is_draft_published_then_changed(env):
    h, a, site = env
    page = a.page(site["id"], title="P")
    assert a.get(f"/pages/{page['id']}").json()["state"] == "draft"
    publish(a, site["id"], [site["homePageId"], page["id"]])
    published = a.get(f"/pages/{page['id']}").json()
    assert published["state"] == "published" and published["publishedRevision"] == 1
    assert isinstance(published["publishedAt"], str)
    a.put(f"/pages/{page['id']}", {"revision": 1, "title": "P2"})
    changed = a.get(f"/pages/{page['id']}").json()
    assert (changed["state"], changed["revision"], changed["publishedRevision"]) == ("changed", 2, 1)
    publish(a, site["id"], [page["id"]])
    again = a.get(f"/pages/{page['id']}").json()
    assert again["state"] == "published" and again["publishedRevision"] == 2
    publish(a, site["id"], [], [page["id"]])
    assert a.get(f"/pages/{page['id']}").json()["state"] == "draft"


def test_lists_pages_in_tree_order_with_filters_paged(env):
    h, a, site = env
    b = a.page(site["id"], title="B")
    a1 = a.page(site["id"], title="A")
    b1 = a.page(site["id"], title="B child", parentId=b["id"])
    sid = site["id"]
    allp = a.get(f"/sites/{sid}/pages").json()
    assert [p["path"] for p in allp["items"]] == ["/", "/b", "/b/b-child", "/a"]
    assert next(p for p in allp["items"] if p["id"] == b["id"])["childCount"] == 1
    assert [p["path"] for p in a.get(f"/sites/{sid}/pages?parent=root").json()["items"]] == ["/", "/b", "/a"]
    assert [p["id"] for p in a.get(f"/sites/{sid}/pages?parent={b['id']}").json()["items"]] == [b1["id"]]
    assert [p["id"] for p in a.get(f"/sites/{sid}/pages?q=child").json()["items"]] == [b1["id"]]
    assert a.get(f"/sites/{sid}/pages?state=published").json()["total"] == 0
    assert a.get(f"/sites/{sid}/pages?state=draft").json()["total"] == 4
    assert a.get(f"/sites/{sid}/pages?state=bogus").status_code == 400
    paged = a.get(f"/sites/{sid}/pages?page=2&size=3").json()
    assert [paged["total"], len(paged["items"])] == [4, 1]
    assert a1["slug"] == "a"


def test_moves_a_page_and_refuses_the_invalid_moves(env):
    h, a, site = env
    sid = site["id"]
    x = a.page(sid, title="X")
    y = a.page(sid, title="Y")
    xc = a.page(sid, title="XC", parentId=x["id"])
    moved = a.post(f"/pages/{x['id']}/move", {"parentId": y["id"], "position": 0})
    assert moved.status_code == 200
    assert moved.json()["path"] == "/y/x"
    assert a.get(f"/pages/{xc['id']}").json()["path"] == "/y/x/xc"
    self_ = a.post(f"/pages/{y['id']}/move", {"parentId": xc["id"]})
    assert [self_.status_code, self_.json()["code"]] == [400, "invalid_parent"]
    home = a.post(f"/pages/{x['id']}/move", {"parentId": site["homePageId"]})
    assert [home.status_code, home.json()["code"]] == [400, "home_page"]
    assert a.post(f"/pages/{site['homePageId']}/move", {"parentId": None}).json()["code"] == "home_page"
    # back to the root, where a page with the same slug exists
    a.page(sid, title="X again", slug="x")
    clash = a.post(f"/pages/{x['id']}/move", {"parentId": None})
    assert [clash.status_code, clash.json()["code"]] == [409, "slug_taken"]
    # too deep: a subtree of height 2 under a depth-3 parent
    deep = a.page(sid, title="D1")
    for n in (2, 3):
        deep = a.page(sid, title=f"D{n}", parentId=deep["id"])
    too_deep = a.post(f"/pages/{y['id']}/move", {"parentId": deep["id"]})
    assert [too_deep.status_code, too_deep.json()["code"]] == [400, "too_deep"]


def test_orders_siblings_by_position(env):
    h, a, site = env
    sid = site["id"]
    p1 = a.page(sid, title="One")
    p2 = a.page(sid, title="Two")
    p3 = a.page(sid, title="Three")
    a.post(f"/pages/{p3['id']}/move", {"parentId": None, "position": 0})
    order = [p["id"] for p in a.get(f"/sites/{sid}/pages?parent=root").json()["items"] if p["path"] != "/"]
    assert order == [p3["id"], p1["id"], p2["id"]]


def test_duplicates_a_page_as_a_draft_with_a_free_slug(env):
    h, a, site = env
    page = a.page(site["id"], title="Original", document=doc(("b1", "copy me")))
    publish(a, site["id"], [site["homePageId"], page["id"]])
    copy = a.post(f"/pages/{page['id']}/duplicate")
    assert copy.status_code == 201
    body = copy.json()
    assert body["state"] == "draft" and body["revision"] == 1 and body["parentId"] is None
    assert body["slug"] == "original-2"
    assert body["document"] == (page["document"] if page["document"]["blocks"] else doc(("b1", "copy me")))
    assert a.post(f"/pages/{site['homePageId']}/duplicate").json()["code"] == "home_page"


def test_deletes_a_draft_page_and_refuses_home_children_published(env):
    h, a, site = env
    parent = a.page(site["id"], title="Parent")
    child = a.page(site["id"], title="Child", parentId=parent["id"])
    assert a.delete(f"/pages/{site['homePageId']}").json()["code"] == "home_page"
    has_children = a.delete(f"/pages/{parent['id']}")
    assert [has_children.status_code, has_children.json()["code"]] == [409, "has_children"]
    publish(a, site["id"], [site["homePageId"], child["id"]])
    published = a.delete(f"/pages/{child['id']}")
    assert [published.status_code, published.json()["code"]] == [409, "published"]
    publish(a, site["id"], [], [child["id"]])
    assert a.delete(f"/pages/{child['id']}").status_code == 204
    assert a.delete(f"/pages/{parent['id']}").status_code == 204
    assert a.get(f"/pages/{parent['id']}").status_code == 404
    assert a.get(f"/pages/{child['id']}/revisions").status_code == 404


def test_a_page_is_at_most_400_characters_of_path(env):
    h, a, site = env
    sid = site["id"]
    long = a.post(f"/sites/{sid}/pages", {"title": "X", "slug": "a" * 100})
    assert long.status_code == 201
    parent = long.json()
    for _ in range(3):
        res = a.post(f"/sites/{sid}/pages", {"title": "X", "slug": "b" * 100, "parentId": parent["id"]})
        if res.status_code == 201:
            parent = res.json()
        else:
            assert [res.status_code, res.json()["code"]] == [400, "path_too_long"]
            return
    raise AssertionError("the path limit was not reached")


def test_seo_canonical_url_and_og_image(env):
    h, a, site = env
    page = a.page(site["id"], title="S")
    bad = a.put(f"/pages/{page['id']}", {"revision": 1, "seo": {"canonicalUrl": "/relative"}})
    assert [bad.status_code, bad.json()["field"]] == [400, "seo.canonicalUrl"]
    og = a.put(f"/pages/{page['id']}", {"revision": 1, "seo": {"ogImageMediaId": "nope"}})
    assert [og.status_code, og.json()["field"]] == [400, "seo.ogImageMediaId"]
    assert a.put(f"/pages/{page['id']}", {"revision": 1, "seo": {"canonicalUrl": "https://example.com/s"}}).status_code == 200
