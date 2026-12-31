"""Forms and submissions: definitions, the public post (honeypot, rate limit, validation, 303 targets, JSON mode), moderation,
CSV, retention, notifications.  Port of the Node ``site-forms.test.ts`` (publishing goes the client path)."""

import asyncio
import re
from datetime import timedelta

import pytest

from tests.site_helpers import ADMIN, PUBLIC, STORES, Api, form_block, publish, start_site

FIELDS = [
    {"name": "name", "label": "Name", "type": "text", "required": True},
    {"name": "email", "label": "Email", "type": "email", "required": True},
    {"name": "topic", "label": "Topic", "type": "select", "required": False, "options": ["Sales", "Support"]},
    {"name": "message", "label": "Message", "type": "textarea", "required": False},
    {"name": "news", "label": "Newsletter", "type": "checkbox", "required": False},
]
VALID = {"name": "Ana", "email": "ana@example.com", "_page": "/contact", "_block": "contact-form"}
JSON = {"Accept": "application/json"}


class Ctx:
    def __init__(self, h, a, site, form, contact):
        self.h, self.a, self.site, self.form, self.contact = h, a, site, form, contact

    def post(self, body, accept=None, form_id=None):
        headers = {"Accept": accept} if accept else {}
        return self.h.client.post(f"{PUBLIC}/forms/{form_id or self.form['id']}", data=body, headers=headers, follow_redirects=False)


@pytest.fixture(params=STORES)
def start(request):
    harnesses = []

    def _start(configure=None, form_body=None):
        h = start_site(request.param, configure=configure)
        harnesses.append(h)
        a = Api(h)
        site = a.site()
        created = a.post(f"/sites/{site['id']}/forms", {"name": "Contact", "fields": FIELDS, "notify": True, **(form_body or {})})
        assert created.status_code == 201
        form = created.json()
        contact = a.page(site["id"], title="Contact", slug="contact", document={"version": 1, "blocks": [form_block("contact-form", form["id"])]})
        publish(a, site["id"], [site["homePageId"], contact["id"]])
        return Ctx(h, a, site, form, contact)

    yield _start
    for h in harnesses:
        h.dispose()


def test_creates_a_form_with_defaults_and_counts(start):
    c = start()
    form = c.form
    for key, value in {"name": "Contact", "submitLabel": "Send", "consentLabel": None, "notify": True, "retentionDays": 0, "submissionCount": 0, "newCount": 0}.items():
        assert form[key] == value
    assert isinstance(form["successMessage"], str)
    assert len(form["fields"]) == 5
    listed = c.a.get(f"/sites/{c.site['id']}/forms").json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == form["id"]
    assert c.a.get(f"/sites/{c.site['id']}/forms?page=0").status_code == 400


BAD_FORMS = [
    ("no fields", {"fields": []}, "fields"),
    ("31 fields", {"fields": [{"name": f"f{i}", "label": "F", "type": "text"} for i in range(31)]}, "fields"),
    ("a reserved name", {"fields": [{"name": "website", "label": "W", "type": "text"}]}, "fields[0].name"),
    ("_consent as a name", {"fields": [{"name": "_consent", "label": "W", "type": "text"}]}, "fields[0].name"),
    ("a name with a capital", {"fields": [{"name": "Name", "label": "W", "type": "text"}]}, "fields[0].name"),
    ("a name that starts with a digit", {"fields": [{"name": "1a", "label": "W", "type": "text"}]}, "fields[0].name"),
    ("a name twice", {"fields": [{"name": "a", "label": "A", "type": "text"}, {"name": "a", "label": "B", "type": "text"}]}, "fields[1].name"),
    ("an unknown type", {"fields": [{"name": "a", "label": "A", "type": "file"}]}, "fields[0].type"),
    ("a select without options", {"fields": [{"name": "a", "label": "A", "type": "select"}]}, "fields[0].options"),
    ("51 options", {"fields": [{"name": "a", "label": "A", "type": "select", "options": [f"o{i}" for i in range(51)]}]}, "fields[0].options"),
    ("a missing label", {"fields": [{"name": "a", "type": "text"}]}, "label"),
]


@pytest.mark.parametrize("label,body,field", BAD_FORMS, ids=[b[0] for b in BAD_FORMS])
def test_refuses_a_bad_form(start, label, body, field):
    c = start()
    res = c.a.post(f"/sites/{c.site['id']}/forms", {"name": "Bad", **body})
    assert res.status_code == 400
    assert res.json()["field"] == field


def test_updates_and_deletes_a_form(start):
    c = start()
    a, site, form, contact = c.a, c.site, c.form, c.contact
    updated = a.put(f"/forms/{form['id']}", {"submitLabel": "Go", "retentionDays": 30}).json()
    assert updated["submitLabel"] == "Go" and updated["retentionDays"] == 30 and updated["fields"] == form["fields"]
    in_use = a.delete(f"/forms/{form['id']}")
    assert (in_use.status_code, in_use.json()["code"]) == (409, "in_use")
    assert in_use.json()["usage"]["pages"] == [{"id": contact["id"], "title": "Contact", "path": "/contact"}]
    free = a.post(f"/sites/{site['id']}/forms", {"name": "Free", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    assert a.delete(f"/forms/{free['id']}").status_code == 204
    assert a.get(f"/forms/{free['id']}").status_code == 404


def test_a_form_of_another_site_is_an_invalid_document(start):
    c = start()
    other = c.a.site(name="Other", pathPrefix="/other")
    res = c.a.post(f"/sites/{other['id']}/pages", {"title": "X", "document": {"version": 1, "blocks": [form_block("f", c.form["id"])]}})
    assert (res.status_code, res.json()["code"]) == (400, "invalid_document")


def test_a_valid_post_is_stored_and_redirected(start):
    c = start()
    res = c.post({**VALID, "topic": "Sales", "news": "on"})
    assert res.status_code == 303
    assert res.headers["location"] == "/demo/contact#contact-form-sent"
    assert res.headers["cache-control"] == "no-store"
    listed = c.a.get(f"/forms/{c.form['id']}/submissions").json()
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["status"] == "new" and item["pagePath"] == "/contact"
    assert item["data"] == {"name": "Ana", "email": "ana@example.com", "topic": "Sales", "news": True}
    assert "message" not in item["data"]
    assert "ipHash" not in item
    form = c.a.get(f"/forms/{c.form['id']}").json()
    assert form["submissionCount"] == 1 and form["newCount"] == 1
    assert c.a.get("/stats").json()["newSubmissions"] == 1


def test_an_absent_checkbox_is_false(start):
    c = start()
    c.post(VALID)
    assert c.a.get(f"/forms/{c.form['id']}/submissions").json()["items"][0]["data"]["news"] is False


def test_unknown_fields_are_dropped(start):
    c = start()
    c.post({**VALID, "evil": "x", "__proto__x": "y"})
    data = c.a.get(f"/forms/{c.form['id']}/submissions").json()["items"][0]["data"]
    assert sorted(data.keys()) == ["email", "name", "news"]


def test_page_and_block_targets(start):
    c = start()
    res = c.post({**VALID, "_page": "/nowhere", "_block": "bad block!"})
    assert res.status_code == 303 and res.headers["location"] == "/demo"
    assert c.post({**VALID, "_page": "/", "_block": "hero-1"}).headers["location"] == "/demo#hero-1-sent"
    assert c.post({**VALID, "_page": "//evil.example.com/x"}).headers["location"] == "/demo#contact-form-sent"


@pytest.mark.parametrize("kind", STORES)
def test_a_site_at_the_root_redirects_to_slash_and_its_pages(kind):
    h = start_site(kind)
    try:
        a = Api(h)
        site = a.site(pathPrefix="")
        form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
        page = a.page(site["id"], title="Hi", slug="hi", document={"version": 1, "blocks": [form_block("b1", form["id"])]})
        publish(a, site["id"], [site["homePageId"], page["id"]])
        res = h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x", "_page": "/hi", "_block": "b1"}, follow_redirects=False)
        assert res.headers["location"] == "/hi#b1-sent"
        home = h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x", "_page": "/"}, follow_redirects=False)
        assert home.headers["location"] == "/"
    finally:
        h.dispose()


def test_a_filled_honeypot_is_spam_answered_as_success(start):
    c = start()
    res = c.post({**VALID, "website": "http://spam.example"})
    assert (res.status_code, res.headers["location"]) == (303, "/demo/contact#contact-form-sent")
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=spam").json()["total"] == 1
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=new").json()["total"] == 0
    assert c.h.notes.notify == []
    js = c.post({"website": "x"}, "application/json")
    assert (js.status_code, js.json()) == (201, {"ok": True})


def test_validation(start):
    c = start()
    missing = c.post({"_page": "/contact", "_block": "contact-form"})
    assert (missing.status_code, missing.headers["location"]) == (303, "/demo/contact#contact-form-error")
    js = c.post({"name": "Ana"}, "application/json")
    body = js.json()
    assert (js.status_code, body["code"], body["field"]) == (400, "required", "email")
    assert c.post({**VALID, "email": "nope"}, "application/json").json()["field"] == "email"
    assert c.post({**VALID, "topic": "Other"}, "application/json").json()["field"] == "topic"
    assert c.post({**VALID, "message": "x" * 5001}, "application/json").json()["field"] == "message"
    assert c.post({**VALID, "name": "x" * 2001}, "application/json").json()["field"] == "name"
    # 2000 code points of an astral character are fine (counted as code points, not UTF-16 units)
    assert c.post({**VALID, "name": "😀" * 2000}, "application/json").status_code == 201
    typed = c.a.post(f"/sites/{c.site['id']}/forms", {"name": "Typed", "fields": [
        {"name": "n", "label": "N", "type": "number"}, {"name": "d", "label": "D", "type": "date"}, {"name": "u", "label": "U", "type": "url"},
        {"name": "t", "label": "T", "type": "tel"}, {"name": "c", "label": "C", "type": "text", "maxLength": 3}]}).json()

    def send(body):
        return c.post(body, "application/json", form_id=typed["id"])

    for body, field in [({"n": "abc"}, "n"), ({"d": "2026-13-45"}, "d"), ({"d": "30/12/2026"}, "d"), ({"u": "ftp://x"}, "u"),
                        ({"t": "call me"}, "t"), ({"c": "abcd"}, "c")]:
        res = send(body)
        assert (str(body), res.status_code, res.json()["field"]) == (str(body), 400, field)
    assert send({"n": "12.5", "d": "2026-12-30", "u": "https://example.com", "t": "+40 721 000 000", "c": "abc"}).status_code == 201


def test_consent(start):
    c = start(form_body={"consentLabel": "I agree to be contacted"})
    refused = c.post({**VALID}, "application/json")
    assert (refused.status_code, refused.json()["field"], refused.json()["code"]) == (400, "_consent", "required")
    assert c.post({**VALID, "_consent": "on"}, "application/json").status_code == 201
    assert c.a.get(f"/forms/{c.form['id']}/submissions").json()["items"][0]["data"]["_consent"] is True


def test_rate_limit(start):
    c = start(configure=lambda b: b.submissions_per_hour(2))
    assert c.post(VALID, "application/json").status_code == 201
    assert c.post(VALID, "application/json").status_code == 201
    third = c.post(VALID, "application/json")
    assert (third.status_code, third.json()["code"]) == (429, "too_many_requests")
    browser = c.post(VALID)
    assert (browser.status_code, browser.headers["location"]) == (303, "/demo/contact#contact-form-error")
    c.h.clock.now = c.h.clock.now + timedelta(milliseconds=3_700_000)
    assert c.post(VALID, "application/json").status_code == 201
    assert c.a.get(f"/forms/{c.form['id']}/submissions").json()["total"] == 3


def test_unknown_form_and_body_limit(start):
    c = start()
    res = c.h.client.post(f"{PUBLIC}/forms/01ARZ3NDEKTSV4RRFFQ69G5FAV", data={"a": "x"}, follow_redirects=False)
    assert (res.status_code, res.json()["code"]) == (404, "not_found")
    big = c.post({**VALID, "message": "x" * (70 * 1024)}, "application/json")
    assert big.status_code == 413


def test_a_post_to_a_site_in_maintenance_answers_503_before_the_body_is_read_nothing_is_stored(start):
    c = start()
    assert c.a.post(f"/sites/{c.site['id']}/maintenance", {"on": True, "message": "Back at noon", "retryAfter": 120}).status_code == 200
    expected = {"error": "the site is in maintenance; try again later", "code": "maintenance"}
    for accept in (None, "application/json"):
        res = c.post(VALID, accept)
        assert (res.status_code, res.json(), res.headers["retry-after"], res.headers["cache-control"]) == (503, expected, "120", "no-store")
        assert list(res.json()) == ["error", "code"]
    # the body is not read: one over the limit, or one that is not valid, still gets the 503 (outside maintenance they are 413 and 400)
    assert c.post({**VALID, "message": "x" * (70 * 1024)}, "application/json").status_code == 503
    bad = c.h.client.post(f"{PUBLIC}/forms/{c.form['id']}", content=b"{not json", headers={"Content-Type": "application/json"}, follow_redirects=False)
    assert (bad.status_code, bad.json()) == (503, expected)
    assert c.a.get(f"/forms/{c.form['id']}/submissions").json()["total"] == 0
    # an unknown form is still 404, and the form works again once maintenance is off
    assert c.post(VALID, "application/json", form_id="01ARZ3NDEKTSV4RRFFQ69G5FAV").status_code == 404
    assert c.a.post(f"/sites/{c.site['id']}/maintenance", {"on": False}).status_code == 200
    assert c.post(VALID, "application/json").status_code == 201


def test_json_mode(start):
    c = start()
    res = c.post(VALID, "application/json")
    assert (res.status_code, res.json()) == (201, {"ok": True})


def test_event_and_notification(start):
    c = start()
    c.post(VALID)
    events = [e for e in c.h.events if e["type"] == "site:form-submitted"]
    assert len(events) == 1
    data = events[0]["data"]
    assert data["siteId"] == c.site["id"] and data["formId"] == c.form["id"] and isinstance(data["submissionId"], str)
    assert len(c.h.notes.notify) == 1
    note = c.h.notes.notify[0]
    assert note["kind"] == "site.form.submission" and note["requiredPermission"] == "site:forms"


def test_no_notification_without_notify(start):
    c = start(form_body={"notify": False})
    c.post(VALID)
    assert c.h.notes.notify == []


def test_moderation(start):
    c = start()
    a, form = c.a, c.form
    c.post(VALID)
    c.post({**VALID, "name": "Bo"})
    first, second = a.get(f"/forms/{form['id']}/submissions").json()["items"]
    assert first["data"]["name"] == "Bo"  # newest first
    read = a.patch(f"/submissions/{first['id']}", {"status": "read"})
    assert (read.status_code, read.json()["status"]) == (200, "read")
    assert a.get(f"/forms/{form['id']}/submissions?status=new").json()["total"] == 1
    got = a.get(f"/forms/{form['id']}").json()
    assert got["submissionCount"] == 2 and got["newCount"] == 1
    assert a.patch(f"/submissions/{first['id']}", {"status": "bogus"}).status_code == 400
    assert a.patch(f"/submissions/{first['id']}", {}).status_code == 400
    assert a.get(f"/forms/{form['id']}/submissions?status=bogus").status_code == 400
    assert a.delete(f"/submissions/{second['id']}").status_code == 204
    assert a.delete(f"/submissions/{second['id']}").status_code == 404
    events = [e["event"] for e in c.h.audit]
    assert "site.form.create" in events and "site.submission.delete" in events


def test_csv_export(start):
    c = start()
    c.post({**VALID, "name": "=SUM(1,2)", "message": 'say "hi", ok'})
    res = c.a.get(f"/forms/{c.form['id']}/submissions/export")
    assert res.status_code == 200
    assert re.search(r"text/csv", res.headers["content-type"])
    assert re.search(r'attachment; filename=".*\.csv"', res.headers["content-disposition"])
    header, row = re.split(r"\r?\n", res.text.strip())[:2]
    assert "name" in header and "email" in header
    assert "\"'=SUM(1,2)\"" in row
    assert '"say ""hi"", ok"' in row


def test_retention_job(start):
    c = start(form_body={"retentionDays": 30})
    a = c.a
    keep = a.post(f"/sites/{c.site['id']}/forms", {"name": "Keep", "fields": [{"name": "a", "label": "A", "type": "text"}], "retentionDays": 0}).json()
    c.post(VALID)
    c.post({"a": "x"}, form_id=keep["id"])
    c.h.clock.now = c.h.clock.now + timedelta(days=31)
    removed = c.h.client.portal.call(c.h.plugin.service.purge_submissions)
    assert removed == 1
    assert a.get(f"/forms/{c.form['id']}/submissions").json()["total"] == 0
    assert a.get(f"/forms/{keep['id']}/submissions").json()["total"] == 1


def test_deleting_a_form_or_site_deletes_submissions(start):
    c = start()
    a = c.a
    free = a.post(f"/sites/{c.site['id']}/forms", {"name": "Free", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
    c.post({"a": "x"}, form_id=free["id"])
    before = a.get("/stats").json()["newSubmissions"]
    a.delete(f"/forms/{free['id']}")
    assert a.get("/stats").json()["newSubmissions"] == before - 1
    c.post(VALID)
    a.delete(f"/sites/{c.site['id']}")
    assert a.get("/stats").json()["newSubmissions"] == 0


def test_the_rate_limit_counts_the_forwarded_address_behind_a_trusted_proxy_and_the_peer_otherwise():
    from qodalis_server.services.qd_shell_session_manager import QdShellOptions

    from tests.site_helpers import Api, PUBLIC, start_site

    def run(server, header_for):
        h = start_site("memory", server=server)
        try:
            a = Api(h)
            site = a.site()
            form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
            codes = []
            for i in range(12):
                codes.append(h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": "x"},
                                           headers={"accept": "application/json", "x-forwarded-for": header_for(i)}).status_code)
            return codes
        finally:
            h.dispose()

    # trusted: twelve different forwarded addresses are twelve visitors
    assert run({"shell": QdShellOptions(trust_proxy=True)}, lambda i: f"10.0.0.{i}") == [201] * 12
    # not trusted: the header is ignored, one peer, the eleventh post is refused
    assert run({}, lambda i: f"10.0.0.{i}").count(429) == 2
