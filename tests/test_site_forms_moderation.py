"""Moderation of a form's public list, the submission statuses, fields set by a flow, the bulk status route and their events and audits.  Port of
the form parts of the Node ``site-flows-submissions.test.ts`` and ``site-forms.test.ts`` (the flow steps come with the flows port)."""

import pytest

from tests.site_commands_helpers import Env, env  # noqa: F401

from qodalis_server_site.data import coerce_row
from tests.site_helpers import ADMIN, PUBLIC, STORES, Api, start_site

FIELDS = [
    {"name": "who", "label": "Name", "type": "text", "required": True},
    {"name": "message", "label": "Message", "type": "textarea"},
    {"name": "estimate", "label": "Estimate", "type": "number", "setByFlow": True},
]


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


def submit(h, form_id, data):
    return h.client.post(f"{PUBLIC}/forms/{form_id}", data=data, follow_redirects=False)


def subs(a, form_id, query=""):
    return a.get(f"/forms/{form_id}/submissions?size=10{query}").json()["items"]


def patch(a, sub_id, status):
    return a.client.patch(f"{ADMIN}/submissions/{sub_id}", json={"status": status})


def test_moderation_on_a_public_list_shows_approved_only_off_everything_but_spam_and_rejected(start):
    h, a = start()
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Guestbook", "fields": FIELDS, "publicFields": ["who", "message"]}).json()
    assert form["moderation"] is True
    collection = f"forms/{form['id'].lower()}"
    assert a.put(f"/sites/{site['id']}", {"dataCollections": [collection]}).status_code == 200
    for who, message in (("Ada", "one"), ("Bob", "two"), ("Eve", "three")):
        submit(h, form["id"], {"who": who, "message": message})
    by_who = {s["data"]["who"]: s for s in subs(a, form["id"])}
    assert patch(a, by_who["Ada"]["id"], "approved").status_code == 200
    assert patch(a, by_who["Bob"]["id"], "rejected").status_code == 200

    def rows():
        return sorted(r["who"] for r in _rows(h, site, collection))

    assert rows() == ["Ada"]
    assert a.put(f"/forms/{form['id']}", {"moderation": False}).json()["moderation"] is False
    assert rows() == ["Ada", "Eve"]
    assert patch(a, by_who["Eve"]["id"], "spam").status_code == 200
    assert rows() == ["Ada"]
    assert patch(a, by_who["Eve"]["id"], "bogus").status_code == 400


def _rows(h, site, collection):
    async def run():
        record = await h.plugin.service.store.get_site(site["id"])
        return (await h.plugin.service.data.rows(record, collection))["rows"]

    return h.client.portal.call(run)


def test_a_flow_field_is_not_on_the_bundle_form_not_taken_from_a_visitor_and_written_by_the_values_route_only(start):
    h, a = start()
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Quote", "fields": [{**f, "required": True} if f["name"] == "estimate" else f for f in FIELDS],
                                                 "publicFields": ["who", "estimate"]}).json()
    estimate = next(f for f in form["fields"] if f["name"] == "estimate")
    assert estimate["setByFlow"] is True and estimate["required"] is False
    bundle = a.post(f"/sites/{site['id']}/bundle", {"draft": True}).json()["bundle"]
    assert [f["name"] for f in next(f for f in bundle["forms"] if f["id"] == form["id"])["fields"]] == ["who", "message"]
    assert submit(h, form["id"], {"who": "Ada", "estimate": "999"}).status_code == 303
    sub = subs(a, form["id"])[0]
    assert sub["data"] == {"who": "Ada"}
    ok = a.put(f"/submissions/{sub['id']}/values", {"values": {"estimate": 290}})
    assert ok.status_code == 200 and ok.json()["data"] == {"who": "Ada", "estimate": "290"}
    assert subs(a, form["id"])[0]["data"] == {"who": "Ada", "estimate": "290"}
    # a flow writes text: the public list reads it as the number it is
    number = [{"name": "estimate", "label": "E", "type": "number"}]
    assert coerce_row({"who": "Ada", "estimate": "290"}, number, True) == {"estimate": 290}
    assert coerce_row({"estimate": "-1.5"}, number, True) == {"estimate": -1.5}
    for bad in ["", " 1", "1e3", "0x10", "1,5", "lots", "1.", ".5"]:
        assert coerce_row({"estimate": bad}, number, True) == {"estimate": None}
    assert coerce_row({"estimate": "290"}, number) == {"estimate": None}
    refused = a.put(f"/submissions/{sub['id']}/values", {"values": {"who": "Mallory"}})
    assert refused.status_code == 400 and refused.json()["code"] == "not_flow_field"
    assert subs(a, form["id"])[0]["data"]["who"] == "Ada"
    assert a.put(f"/submissions/{sub['id']}/values", {"values": {"estimate": "lots"}}).status_code == 400
    assert a.put(f"/submissions/{sub['id']}/values", {"values": {"estimate": None}}).status_code == 400
    assert a.put(f"/submissions/{sub['id']}/values", {}).status_code == 400
    # an empty text takes the field away
    assert a.put(f"/submissions/{sub['id']}/values", {"values": {"estimate": ""}}).json()["data"] == {"who": "Ada"}


def test_statuses_raise_the_event_and_the_audits_and_the_csv_and_counts_follow(start):
    h, a = start()
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Guestbook", "fields": FIELDS, "publicFields": ["who"]}).json()
    submit(h, form["id"], {"who": "Ada"})
    sub = subs(a, form["id"])[0]
    assert patch(a, sub["id"], "approved").json()["status"] == "approved"
    seen = [e["data"] for e in h.events if e["type"] == "site:submission-status-changed"]
    assert seen == [{"siteId": site["id"], "siteName": "Demo", "formId": form["id"], "formName": "Guestbook", "submissionId": sub["id"],
                     "status": "approved", "previousStatus": "new"}]
    names = [e["event"] for e in h.audit]
    assert "site.submission.status" in names and "site.submission.approve" in names
    # the same status again: nothing is raised
    assert patch(a, sub["id"], "approved").status_code == 200
    assert len([e for e in h.events if e["type"] == "site:submission-status-changed"]) == 1
    assert patch(a, sub["id"], "done").status_code == 200
    assert "site.submission.unapprove" in [e["event"] for e in h.audit]
    assert a.get(f"/forms/{form['id']}/submissions?status=done").json()["total"] == 1
    assert a.get(f"/forms/{form['id']}").json()["newCount"] == 0
    assert a.get(f"/forms/{form['id']}/submissions/export").text.splitlines()[1].split(",")[2] == "done"
    assert a.get(f"/forms/{form['id']}/submissions?status=rejected").json()["total"] == 0
    assert a.get(f"/forms/{form['id']}/submissions?status=bogus").status_code == 400


def test_a_bulk_status_change_lists_what_could_not_be_changed(start):
    h, a = start()
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "Guestbook", "fields": FIELDS}).json()
    other = a.post(f"/sites/{site['id']}/forms", {"name": "Other", "fields": FIELDS}).json()
    for who in ("Ada", "Bob", "Cy"):
        submit(h, form["id"], {"who": who})
    submit(h, other["id"], {"who": "Zed"})
    ids = [s["id"] for s in subs(a, form["id"])]
    foreign = subs(a, other["id"])[0]["id"]
    path = f"/sites/{site['id']}/forms/{form['id']}/submissions/status"
    res = a.post(path, {"ids": [*ids, foreign, "nope"], "status": "approved"})
    assert res.status_code == 200
    body = res.json()
    assert body["changed"] == 3
    assert body["failed"] == [{"id": foreign, "code": "not_found"}, {"id": "nope", "code": "not_found"}]
    assert all(s["status"] == "approved" for s in subs(a, form["id"]))
    # the same status again changes nothing; bad bodies are 400
    assert a.post(path, {"ids": ids, "status": "approved"}).json()["changed"] == 0
    assert a.post(path, {"ids": [], "status": "approved"}).status_code == 400
    assert a.post(path, {"ids": ["x"] * 201, "status": "approved"}).status_code == 400
    assert a.post(path, {"ids": ids, "status": "bogus"}).status_code == 400
    assert a.post(path, {"ids": ids}).status_code == 400
    other_site = a.site(name="Other", pathPrefix="/o")
    assert a.post(f"/sites/{other_site['id']}/forms/{form['id']}/submissions/status", {"ids": ids, "status": "new"}).status_code == 404


def test_deleting_a_shown_submission_and_changing_a_flow_field_refresh_the_list(start):
    h, a = start()
    site = a.site()
    form = a.post(f"/sites/{site['id']}/forms", {"name": "G", "fields": FIELDS, "publicFields": ["who", "estimate"], "moderation": False}).json()
    collection = f"forms/{form['id'].lower()}"
    a.put(f"/sites/{site['id']}", {"dataCollections": [collection]})
    submit(h, form["id"], {"who": "Ada"})
    sub = subs(a, form["id"])[0]
    assert [r["estimate"] for r in _rows(h, site, collection)] == [None]
    assert a.put(f"/submissions/{sub['id']}/values", {"values": {"estimate": 5}}).status_code == 200
    assert [r["estimate"] for r in _rows(h, site, collection)] == [5]
    assert a.delete(f"/submissions/{sub['id']}").status_code == 204
    assert _rows(h, site, collection) == []


def test_form_commands_approve_reject_mark_and_the_moderation_key(env):
    from qodalis_server_site.service_base import SYSTEM_CALLER  # noqa: PLC0415

    form = env.call(env.service.create_form, env.site["id"], {"name": "Guestbook", "fields": FIELDS}, SYSTEM_CALLER)
    for who in ("Ada", "Bob"):
        env.call(env.service.submit_form, form["id"], {"who": who}, None)
    items = env.call(env.service.list_submissions, form["id"], {"size": "10"}, SYSTEM_CALLER)["items"]
    bob, ada = (s["id"] for s in items)
    assert "1 submission(s) approved" in env.plain(f"site forms submission approve {ada}")
    assert "1 submission(s) rejected" in env.plain(f"site forms submission reject {bob}")
    got = {s["id"]: s["status"] for s in env.call(env.service.list_submissions, form["id"], {"size": "10"}, SYSTEM_CALLER)["items"]}
    assert got == {ada: "approved", bob: "rejected"}
    assert "marked done" in env.plain(f"site forms submission mark done {ada}")
    assert "status must be one of" in env.plain(f"site forms submission mark bogus {ada}")
    assert "usage: site forms submission approve" in env.plain("site forms submission approve")
    assert "saved" in env.plain(f"site forms set {form['id']} moderation=false")
    assert env.json(f"site forms show {form['id']} --json")["moderation"] is False


def test_the_new_routes_need_site_forms():
    from tests.site_helpers_auth import ROLES, seed, start_protected  # noqa: PLC0415

    p = start_protected()
    try:
        data = seed(p)
        sid, fid, sub = data["site"]["id"], data["form"]["id"], data["submission"]["id"]
        for role, perms in ROLES.items():
            ok = "site:forms" in perms and "site:read" in perms
            bulk = p.call("post", f"/sites/{sid}/forms/{fid}/submissions/status", p.tokens[role], {"ids": [sub], "status": "done"}).status_code
            values = p.call("put", f"/submissions/{sub}/values", p.tokens[role], {"values": {"a": "x"}}).status_code
            assert bulk == (200 if ok else 403), role
            # field a is not a flow field: 400 for a caller who may, 403 for the others
            assert values == (400 if ok else 403), role
    finally:
        p.dispose()
