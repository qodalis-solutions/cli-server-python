"""Site texts: named values that a block field shows through a binding.  Port of the Node ``site-texts.test.ts`` (this server does not render: a change to a live
site answers ``render_on_client``; the step ``site.setting.set`` comes with the flows port)."""

import json

import pytest

from tests.site_commands_helpers import Env, env  # noqa: F401
from tests.site_helpers import STORES, Api, doc, publish, start_site
from tests.site_helpers_auth import ROLES, seed, start_protected


@pytest.fixture(params=STORES)
def start(request):
    harnesses = []

    def _start():
        h = start_site(request.param)
        harnesses.append(h)
        return h, Api(h)

    yield _start
    for h in harnesses:
        h.dispose()


def bound(block_id, name):
    return {"id": block_id, "type": "richText", "settings": {"body": {"bind": {"text": name}}}}


def test_a_text_is_set_listed_and_deleted_a_live_site_is_told_to_render_on_the_client(start):
    h, a = start()
    site = a.site()
    sid = site["id"]
    first = a.put(f"/sites/{sid}/texts/announcement", {"value": "Open today"}).json()
    # nothing is live yet: nothing to build again
    assert first == {"name": "announcement", "value": "Open today", "changed": True, "rebuilt": False}
    page = a.page(sid, title="Bar", slug="bar", document={"version": 1, "blocks": [bound("note", "announcement")]})
    publish(a, sid, [site["homePageId"], page["id"]])
    versions = a.get(f"/sites/{sid}/versions").json()["total"]
    changed = a.put(f"/sites/{sid}/texts/announcement", {"value": "Closed on Monday"}).json()
    assert changed == {"name": "announcement", "value": "Closed on Monday", "changed": True, "rebuilt": False, "live": False, "reason": "render_on_client"}
    # this server builds nothing: the list of versions is what it was, and the client reads the text from the bundle
    assert a.get(f"/sites/{sid}/versions").json()["total"] == versions
    bundle = a.post(f"/sites/{sid}/bundle", {"publish": [site["homePageId"], page["id"]], "unpublish": []}).json()["bundle"]
    assert bundle["site"]["texts"] == {"announcement": "Closed on Monday"}
    # the same value again: nothing changed
    assert a.put(f"/sites/{sid}/texts/announcement", {"value": "Closed on Monday"}).json() == {
        "name": "announcement", "value": "Closed on Monday", "changed": False, "rebuilt": False}
    assert a.put(f"/sites/{sid}/texts/hours", {"value": "9 to 5"}).json()["changed"] is True
    listed = a.get(f"/sites/{sid}/texts?size=1&page=1").json()
    assert listed["total"] == 2 and [t["name"] for t in listed["items"]] == ["announcement"] and listed["items"][0]["value"] == "Closed on Monday"
    assert a.get(f"/sites/{sid}").json().get("texts") is None
    assert a.delete(f"/sites/{sid}/texts/hours").status_code == 204
    assert a.delete(f"/sites/{sid}/texts/hours").status_code == 404
    assert {"site.text.set", "site.text.delete"} <= {e["event"] for e in h.audit}
    # a site that was never published has nothing live
    other = a.site(name="Other", pathPrefix="/o")
    assert a.put(f"/sites/{other['id']}/texts/x", {"value": "v"}).json() == {"name": "x", "value": "v", "changed": True, "rebuilt": False}


def test_names_and_values_are_checked_with_the_engines_code_and_a_site_has_at_most_100_texts(start):
    _, a = start()
    sid = a.site()["id"]
    assert [a.put(f"/sites/{sid}/texts/Bad-Name", {"value": "x"}).status_code, a.put(f"/sites/{sid}/texts/ok", {"value": 5}).status_code] == [400, 400]
    assert a.put(f"/sites/{sid}/texts/ok", None).status_code == 400
    bad = a.put(f"/sites/{sid}/texts/long", {"value": "x" * 2001})
    assert bad.status_code == 400 and bad.json()["code"] == "invalid_text_value"
    assert a.put(f"/sites/{sid}/texts/ctl", {"value": "a\x07b"}).json()["code"] == "invalid_text_value"
    assert a.put(f"/sites/{sid}/texts/multi", {"value": "line one\nline two"}).status_code == 200
    assert a.delete(f"/sites/{sid}/texts/multi").status_code == 204
    for i in range(100):
        assert a.put(f"/sites/{sid}/texts/t{i}", {"value": "v"}).status_code == 200
    over = a.put(f"/sites/{sid}/texts/one_more", {"value": "v"})
    assert (over.status_code, over.json()["code"]) == (400, "too_many_texts")


def test_a_text_says_where_it_is_used_deleting_a_used_text_is_409_unless_force_which_keeps_its_last_value_as_plain_text(start):
    _, a = start()
    sid = a.site()["id"]
    a.put(f"/sites/{sid}/texts/announcement", {"value": "Open today"})
    a.put(f"/sites/{sid}/texts/unused", {"value": "x"})
    page = a.page(sid, title="Bar", slug="bar", document={"version": 1, "blocks": [bound("note", "announcement")]})
    part = a.post(f"/sites/{sid}/parts", {"kind": "shared", "name": "Note", "document": {"version": 1, "blocks": [bound("n2", "announcement")]}}).json()
    items = a.get(f"/sites/{sid}/texts").json()["items"]
    used = next(t for t in items if t["name"] == "announcement")["usedBy"]
    assert {"pageId": page["id"], "pageTitle": "Bar"} in used and {"partId": part["id"], "partName": "Note"} in used and len(used) == 2
    assert next(t for t in items if t["name"] == "unused")["usedBy"] == []
    refused = a.delete(f"/sites/{sid}/texts/announcement")
    assert (refused.status_code, refused.json()["code"], len(refused.json()["usedBy"])) == (409, "text_in_use", 2)
    assert a.delete(f"/sites/{sid}/texts/unused").status_code == 204
    assert a.delete(f"/sites/{sid}/texts/announcement?force=1").status_code == 204
    after = a.get(f"/pages/{page['id']}").json()
    text = json.dumps(after["document"])
    assert "Open today" in text and '"bind"' not in text
    assert after["revision"] == page["revision"] + 1
    assert '"bind"' not in json.dumps(a.get(f"/parts/{part['id']}").json()["document"])
    assert a.get(f"/sites/{sid}/texts").json()["total"] == 0


def test_a_text_change_publishes_nothing_else(start):
    _, a = start()
    site = a.site()
    sid = site["id"]
    a.put(f"/sites/{sid}/texts/announcement", {"value": "v1"})
    page = a.page(sid, title="Bar", slug="bar", document={"version": 1, "blocks": [bound("note", "announcement")]})
    publish(a, sid, [site["homePageId"], page["id"]])
    current = a.get(f"/pages/{page['id']}").json()
    a.put(f"/pages/{page['id']}", {"revision": current["revision"], "document": {"version": 1, "blocks": [bound("note", "announcement"), *doc(("extra", "DRAFT ONLY"))["blocks"]]}})
    hidden = a.page(sid, title="Hidden", slug="hidden")
    a.put(f"/sites/{sid}", {"title": "A pending title", "revision": a.get(f"/sites/{sid}").json()["revision"]})
    active = a.get(f"/sites/{sid}").json()["activeVersionId"]
    changed = a.put(f"/sites/{sid}/texts/announcement", {"value": "v2"}).json()
    assert changed["reason"] == "render_on_client" and changed["live"] is False
    assert a.get(f"/sites/{sid}").json()["activeVersionId"] == active
    assert a.get(f"/pages/{hidden['id']}").json()["state"] == "draft"
    assert a.get(f"/pages/{page['id']}").json()["state"] == "changed"


def test_the_commands_list_set_and_rm(env: Env):
    assert "Text \"announcement\" set." in env.plain('site texts set Demo announcement "Closed on Monday"')
    assert "No change" in env.plain('site texts set Demo announcement "Closed on Monday"')
    assert "Closed on Monday" in env.plain("site texts list Demo")
    assert env.json("site texts list Demo --json")["total"] == 1
    guard = env.run("site texts rm Demo announcement")
    assert guard.exit_code == 1 and "delete the text" in guard.plain
    assert 'Text "announcement" removed' in env.plain("site texts rm Demo announcement --yes")
    assert "No texts" in env.plain("site texts list Demo")
    assert "no text" in env.plain("site texts rm Demo announcement --yes")
    assert "A text name is a-z" in env.plain('site texts set Demo Bad-Name "x"')


def test_permissions_read_lists_edit_changes(start):
    p = start_protected()
    try:
        data = seed(p)
        sid = data["site"]["id"]
        for role, perms in ROLES.items():
            token = p.tokens[role]
            can_read = "site:read" in perms
            assert p.call("get", f"/sites/{sid}/texts", token).status_code == (200 if can_read else 403), role
            put = p.call("put", f"/sites/{sid}/texts/t_{role.lower()}", token, {"value": "v"}).status_code
            if "site:edit" in perms and can_read:
                assert put == 200, role
            else:
                assert put == 403, role
            delete = p.call("delete", f"/sites/{sid}/texts/nope", token).status_code
            assert (delete == 404) if ("site:edit" in perms and can_read) else (delete == 403), role
    finally:
        p.dispose()
