"""The robot trap, ``_t``, ``_page`` and ``_block`` behave the same for a urlencoded and a multipart body (a page's own script sends ``fetch`` + ``FormData``, which is
multipart), with and without ``Accept: application/json``, on a form post and on the press of a button that starts a flow: a filled trap looks like success, nothing is
stored, no flow starts, no event."""

from __future__ import annotations

import pytest

from .site_actions_helpers import HOST
from .site_helpers import PUBLIC
from .test_site_actions import w  # noqa: F401  (fixture)
from .test_site_forms import VALID, start  # noqa: F401  (fixture)

ENCODINGS = ["urlencoded", "multipart"]
ACCEPTS = ["html", "json"]


def send(client, url, fields, encoding, accept, headers=None):
    sent = {**(headers or {}), **({"Accept": "application/json"} if accept == "json" else {})}
    if encoding == "multipart":
        return client.post(url, files={k: (None, v) for k, v in fields.items()}, headers=sent, follow_redirects=False)
    return client.post(url, data=fields, headers=sent, follow_redirects=False)


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("accept", ACCEPTS)
def test_form_post_a_filled_trap_looks_like_success_and_stores_nothing(start, encoding, accept):  # noqa: F811
    c = start()
    url = f"{PUBLIC}/forms/{c.form['id']}"
    spam = send(c.h.client, url, {**VALID, "website": "bot"}, encoding, accept)
    if accept == "json":
        assert (spam.status_code, spam.json()) == (201, {"ok": True})
    else:
        assert (spam.status_code, spam.headers["location"]) == (303, "/demo/contact#contact-form-sent")
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=new").json()["total"] == 0
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=spam").json()["total"] == 1
    assert c.h.notes.notify == []
    # an empty trap is a real submission, and _page and _block were read from the body
    real = send(c.h.client, url, {**VALID, "website": ""}, encoding, accept)
    if accept == "json":
        assert (real.status_code, real.json()) == (201, {"ok": True})
    else:
        assert (real.status_code, real.headers["location"]) == (303, "/demo/contact#contact-form-sent")
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=new").json()["total"] == 1


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("accept", ACCEPTS)
def test_action_press_a_filled_trap_looks_like_success_and_starts_no_flow(w, encoding, accept):  # noqa: F811
    created = w.made()
    aid = created["action"]["id"]
    url = f"{PUBLIC}/sites/{w.sid()}/actions/{aid}"
    origin = {"Origin": f"https://{HOST}"}
    spam = send(w.client, url, {"website": "bot", "_page": "/callback", "_block": "cb", "_t": "2214"}, encoding, accept, origin)
    if accept == "json":
        assert spam.status_code == 200 and spam.json()["ok"] is True
    else:
        assert spam.status_code == 303
    assert w.a.get(f"/sites/{w.sid()}/actions/{aid}").json()["stats"]["total"] == 0
    assert len(w.runs_of(created["flow"]["id"])) == 0
    # an empty trap starts the flow, and a too fast `_t` is refused the same way in both encodings
    fast = send(w.client, url, {"website": "", "_t": "50"}, encoding, "json", origin)
    assert fast.json()["code"] == "refused"
    real = send(w.client, url, {"website": "", "_t": "2214"}, encoding, accept, origin)
    assert real.status_code in (200, 303)
    w.until(lambda: len(w.runs_of(created["flow"]["id"])) >= 1)
    assert len(w.runs_of(created["flow"]["id"])) == 1


def test_a_multipart_body_with_a_file_part_or_garbage_is_a_400_never_an_empty_body(start):  # noqa: F811
    c = start()
    url = f"{PUBLIC}/forms/{c.form['id']}"
    filed = c.h.client.post(url, files={"website": (None, "bot"), "doc": ("a.txt", b"x", "text/plain")}, headers={"Accept": "application/json"})
    assert filed.status_code == 400
    broken = c.h.client.post(url, content=b"--x\r\nnot a part", headers={"Content-Type": "multipart/form-data; boundary=x", "Accept": "application/json"})
    assert broken.status_code == 400
    assert c.a.get(f"/forms/{c.form['id']}/submissions?status=spam").json()["total"] == 0


def test_a_multipart_body_with_too_many_fields_is_too_large(start):  # noqa: F811
    c = start()
    fields = {f"f{i}": "x" for i in range(300)}
    res = c.h.client.post(f"{PUBLIC}/forms/{c.form['id']}", files={k: (None, v) for k, v in fields.items()}, headers={"Accept": "application/json"})
    assert res.status_code == 413
