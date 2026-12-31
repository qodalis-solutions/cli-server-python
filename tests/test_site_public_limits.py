"""The anonymous public posts: one total body limit read from the stream (urlencoded, JSON, multipart; chunked, no Content-Length), the form limits (IPv6 /56 per
visitor, /48 bucket, a total per form and hour), the case of the route, and the headers of an uploaded file."""

from __future__ import annotations

import pytest

from qodalis_server import QdShellOptions
from qodalis_server_site import service_media

from .site_helpers import ADMIN, PNG, PUBLIC, Api, start_site, upload
from .test_site_forms import VALID, start  # noqa: F401  (fixture)
from .test_site_media import start as media_start  # noqa: F401  (fixture, named start there)

LIMIT = 64 * 1024
CHUNK = 8 * 1024
KINDS = {
    "urlencoded": "application/x-www-form-urlencoded",
    "json": "application/json",
    "multipart": "multipart/form-data; boundary=xyz",
}


async def _asgi(app, method, path, headers, chunks=None, forbid_body=False):
    """One request straight at the ASGI app: ``chunks`` is an iterator the app pulls from (no Content-Length unless given in ``headers``)."""
    sent: list = []
    pulled = {"bytes": 0}
    done = {"v": False}

    async def receive():
        if forbid_body:
            raise AssertionError("the body was read")
        if done["v"]:
            return {"type": "http.disconnect"}
        try:
            piece = next(chunks)
        except StopIteration:
            done["v"] = True
            return {"type": "http.request", "body": b"", "more_body": False}
        pulled["bytes"] += len(piece)
        return {"type": "http.request", "body": piece, "more_body": True}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "scheme": "http", "server": ("testserver", 80), "client": ("127.0.0.1", 1234), "state": {},
             "headers": [(b"host", b"testserver"), *((k.encode(), v.encode()) for k, v in headers.items())]}
    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, pulled["bytes"]


def _endless():
    """A body with no end: the test fails by running out of memory, not by waiting, if the server never stops reading."""
    n = 0
    while n < 4096:  # 32 MB at most
        n += 1
        yield b"a=" + b"x" * (CHUNK - 3) + b"&"


def _call(h, *args, **kwargs):
    return h.client.portal.call(lambda: _asgi(h.cli.app, *args, **kwargs))


@pytest.mark.parametrize("kind", list(KINDS))
@pytest.mark.parametrize("route", ["form", "press"])
def test_a_chunked_body_without_content_length_is_refused_while_reading(start, kind, route):  # noqa: F811
    c = start()
    path = f"{PUBLIC}/forms/{c.form['id']}" if route == "form" else f"{PUBLIC}/sites/{c.site['id']}/actions/01ARZ3NDEKTSV4RRFFQ69G5FAV"
    status, pulled = _call(c.h, "POST", path, {"content-type": KINDS[kind], "transfer-encoding": "chunked"}, _endless())
    assert status == 413
    assert pulled <= LIMIT + 2 * CHUNK  # the server stopped pulling right after the limit
    assert c.a.get(f"/forms/{c.form['id']}/submissions").json()["total"] == 0


@pytest.mark.parametrize("kind", list(KINDS))
def test_a_declared_length_over_the_limit_is_refused_before_any_read(start, kind):  # noqa: F811
    c = start()
    status, _ = _call(c.h, "POST", f"{PUBLIC}/forms/{c.form['id']}", {"content-type": KINDS[kind], "content-length": str(LIMIT + 1)}, forbid_body=True)
    assert status == 413


@pytest.mark.parametrize("path", ["/API/qd/site/public/forms/x", "/api/qd/SITE/public/forms/x", "/api/qd/site/PUBLIC/forms/x"])
def test_a_case_variant_of_a_public_route_is_a_plain_404_and_the_body_is_never_read(start, path):  # noqa: F811
    # not present: the router is case-sensitive, so a case variant never reaches the public routes (nor a bigger limit or a skipped check)
    c = start()
    status, _ = _call(c.h, "POST", path, {"content-type": KINDS["json"], "content-length": str(10 * LIMIT)}, forbid_body=True)
    assert status == 404


def _post(c, ip, extra=None, body=None):
    return c.h.client.post(f"{PUBLIC}/forms/{c.form['id']}", data=body or VALID, headers={"Accept": "application/json", "X-Forwarded-For": ip, **(extra or {})})


def _trusting(per_hour):
    def configure(b):
        b.submissions_per_hour(per_hour)
    return configure


@pytest.fixture
def proxied(monkeypatch):
    """A site behind a trusted proxy (the visitor is the forwarded address)."""
    harnesses = []

    def _start(per_hour=2):
        from tests.site_helpers import form_block, publish
        h = start_site("memory", server={"shell": QdShellOptions(trust_proxy=True)}, configure=_trusting(per_hour))
        harnesses.append(h)
        a = Api(h)
        site = a.site()
        fields = [{"name": "name", "label": "Name", "type": "text", "required": True}, {"name": "email", "label": "Email", "type": "email", "required": True}]
        form = a.post(f"/sites/{site['id']}/forms", {"name": "Contact", "fields": fields, "notify": True}).json()
        from .test_site_forms import Ctx
        return Ctx(h, a, site, form, None)

    yield _start
    for h in harnesses:
        h.dispose()


def _stored(c):
    return c.a.get(f"/forms/{c.form['id']}/submissions").json()["total"]


def test_two_ipv6_addresses_of_one_56_share_a_budget(proxied):
    c = proxied(2)
    assert _post(c, "2001:db8:1:2::1").status_code == 201
    assert _post(c, "2001:db8:1:3::99").status_code == 201
    refused = _post(c, "2001:db8:1:2:aaaa::5")
    assert (refused.status_code, refused.json()["code"]) == (429, "too_many_requests")
    assert _stored(c) == 2
    # another /56 of the same /48 has a budget of its own
    assert _post(c, "2001:db8:1:100::1").status_code == 201


def test_the_48_bucket_caps_the_56s_of_one_network_and_others_are_unaffected(proxied):
    c = proxied(2)  # the /48 bucket takes 2 x 10 posts
    for i in range(20):
        assert _post(c, f"2001:db8:1:{i + 1:x}00::1").status_code == 201, i
    assert _post(c, "2001:db8:1:ff00::1").status_code == 429
    assert _stored(c) == 20
    assert _post(c, "2001:db8:2::1").status_code == 201  # another /48
    assert _post(c, "203.0.113.7").status_code == 201  # IPv4 as before
    assert _post(c, "203.0.113.7").status_code == 201
    assert _post(c, "203.0.113.7").status_code == 429


def test_a_form_takes_a_total_per_hour_and_a_refusal_stores_nothing_and_emits_nothing(proxied, monkeypatch):
    monkeypatch.setattr(service_media, "DEFAULT_FORM_PER_HOUR", 3)
    c = proxied(10)
    for i in range(3):
        assert _post(c, f"203.0.113.{i}").status_code == 201
    events = len([e for e in c.h.events if e["type"] == "site:form-submitted"])
    notes = len(c.h.notes.notify)
    refused = _post(c, "203.0.113.50")
    assert (refused.status_code, refused.json()["code"]) == (429, "too_many_requests")
    assert _stored(c) == 3
    assert len([e for e in c.h.events if e["type"] == "site:form-submitted"]) == events and len(c.h.notes.notify) == notes


def test_filled_trap_posts_count_toward_the_same_limits(proxied, monkeypatch):
    monkeypatch.setattr(service_media, "DEFAULT_FORM_PER_HOUR", 2)
    c = proxied(10)
    assert _post(c, "203.0.113.1", body={**VALID, "website": "bot"}).status_code == 201
    assert _post(c, "203.0.113.2", body={**VALID, "website": "bot"}).status_code == 201
    assert _post(c, "203.0.113.3").status_code == 429
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=spam").json()["total"] == 2
    assert _stored(c) == 2  # no third one


UPLOADS = [("svg", b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><rect width="1" height="1"/></svg>', "a.svg", "image/svg+xml", "sandbox; default-src 'none'; style-src 'unsafe-inline'")]


@pytest.mark.parametrize("label,data,name,ctype,csp", UPLOADS)
def test_the_public_media_route_sends_an_uploaded_svg_sandboxed_and_nosniff(media_start, label, data, name, ctype, csp):  # noqa: F811
    a, site = media_start()
    m = upload(a, site["id"], data, name).json()
    res = a.client.get(m["url"])
    assert res.status_code == 200
    assert res.headers["content-type"] == ctype
    assert res.headers["content-security-policy"] == csp
    assert res.headers["x-content-type-options"] == "nosniff"


def test_an_html_upload_is_refused_so_it_is_never_served_and_a_sniffed_one_is_not_html(media_start):  # noqa: F811
    a, site = media_start()
    for name, ctype in [("a.html", "text/html"), ("a.svg", "image/svg+xml"), ("a.png", "image/png")]:
        res = a.client.post(f"{ADMIN}/sites/{site['id']}/media", data={"alt": "x"}, files={"file": (name, b"<!doctype html><script>alert(1)</script>", ctype)})
        assert (res.status_code, res.json()["code"]) == (415, "unsupported_type")
    # whatever is stored goes out with a safe type, the sandbox and nosniff
    m = upload(a, site["id"], PNG, "page.html").json()
    res = a.client.get(m["url"])
    assert res.headers["content-type"] == "image/png"
    assert res.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert res.headers["x-content-type-options"] == "nosniff"


def test_the_per_form_total_is_a_plugin_setting_default_200_and_the_builder_option_changes_it():
    from qodalis_server_site import QdSiteBuilder
    from qodalis_server_site import plugin as site_entry

    assert service_media.DEFAULT_FORM_PER_HOUR == 200
    setting = next(s for s in site_entry.settings() if s.key == "submissionsPerFormPerHour")
    assert (setting.default, setting.type) == (200, "number") and setting.unit == "per hour"
    assert QdSiteBuilder().set_console_dir(False).background(False).build().service.options.submissions_per_form_per_hour is None
    plugin = QdSiteBuilder().set_console_dir(False).background(False).submissions_per_form_per_hour(7).build()
    assert plugin.service.options.submissions_per_form_per_hour == 7


def test_the_per_form_total_setting_reaches_the_service_and_limits_a_form(proxied):
    c = proxied(10)
    c.h.plugin.service.options.submissions_per_form_per_hour = 2
    assert _post(c, "203.0.113.1").status_code == 201
    assert _post(c, "203.0.113.2").status_code == 201
    refused = _post(c, "203.0.113.3")
    assert (refused.status_code, refused.json()["code"]) == (429, "too_many_requests")
    assert _stored(c) == 2
