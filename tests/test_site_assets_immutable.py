"""Files under ``/assets/`` are sent ``immutable`` for a year only where the hash in their name was checked at upload (the built theme and pack files, the site's scripts and
the engine's stylesheet ``site.<sha256[:12]>.css``); any other hashed-looking name is refused, any other asset gets the ordinary cache seconds."""

from __future__ import annotations

import hashlib

import pytest

from tests.site_helpers import Api, STORES, fake_build_site, start_site

NON_HTML_CSP = "sandbox; default-src 'none'"


@pytest.fixture(params=STORES)
def started(request):
    h = start_site(request.param)
    try:
        a = Api(h)
        yield a, h, a.site()
    finally:
        h.dispose()


def upload(a, h, site, extra=None, edit=None, **body):
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
    built = fake_build_site(made["bundle"])
    files = [*built["files"], *(extra or [])]
    if edit:
        files = edit(files)
    return a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": [site["homePageId"]], "unpublish": [], "files": files, "routes": built["routes"], **body})


def test_s1_the_defaced_stylesheet_under_the_live_name_is_refused_and_the_right_one_passes(started):
    a, h, site = started
    css = "body{margin:0}"
    name = f"/assets/site.{hashlib.sha256(css.encode()).hexdigest()[:12]}.css"
    assert upload(a, h, site).status_code == 201
    defaced = lambda files: [({**f, "content": "body::before{content:'pwned'}"} if f["path"] == name else f) for f in files]  # noqa: E731
    res = upload(a, h, site, edit=defaced)
    assert res.status_code == 400 and res.json()["code"] == "invalid_build"
    fine = h.client.get(f"/demo{name}")
    assert fine.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert fine.headers["content-security-policy"] == NON_HTML_CSP


def test_s1_a_name_with_a_hash_the_engine_does_not_make_is_refused_and_an_unhashed_asset_is_not_immutable(started):
    a, h, site = started
    odd = {"path": "/assets/other.0123456789abcdef.css", "contentType": "text/css", "content": "a{}"}
    assert upload(a, h, site, [odd]).status_code == 400
    plain = {"path": "/assets/plain.css", "contentType": "text/css", "content": "a{}"}
    assert upload(a, h, site, [plain]).status_code == 201
    got = h.client.get("/demo/assets/plain.css")
    assert got.status_code == 200
    assert got.headers["cache-control"] == "public, max-age=60"
