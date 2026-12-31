"""The host gate: its answers for a request isolated only by a header (a forged ``X-Forwarded-Host``) are never publicly cacheable and vary on the host headers, while the
answers for the site's own host keep the public cache."""

from __future__ import annotations

from typing import Any

import pytest
from .test_site_isolate_host import SHOP, World, is_site_404


@pytest.fixture(params=["memory"])
def one_world(request: Any):
    w = World(request.param)
    yield w
    w.dispose()


def test_m2_a_forged_forwarded_host_gets_a_404_that_a_cache_may_not_keep_and_the_own_host_keeps_its_cache(one_world):
    w = one_world
    w.isolate(w.site)
    for method in ("get", "head"):
        res = getattr(w.client, method)("/qd/admin/", headers={"Host": "console.example.com", "X-Forwarded-Host": SHOP})
        assert res.status_code == 404
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["vary"] == "Host, X-Forwarded-Host"
    posted = w.client.post("/api/qd/elsewhere/ping", headers={"Host": "console.example.com", "X-Forwarded-Host": SHOP})
    assert posted.status_code == 404 and posted.headers["cache-control"] == "no-store" and posted.headers["vary"] == "Host, X-Forwarded-Host"
    # the site's own host: its 404 page keeps the public cache and needs no Vary
    own = w.get(SHOP, "/nothing-here")
    assert is_site_404(own) and own.headers["cache-control"].startswith("public, max-age=")
    assert "vary" not in own.headers
    # a trusted proxy that forwards the site's host makes it the derived host: the site's own request again
    w.h.cli.app.state.qd_trust_proxy = True
    try:
        forwarded = w.client.get("/nothing-here", headers={"Host": "internal", "X-Forwarded-Host": SHOP})
        assert is_site_404(forwarded) and forwarded.headers["cache-control"].startswith("public, max-age=")
    finally:
        w.h.cli.app.state.qd_trust_proxy = False
