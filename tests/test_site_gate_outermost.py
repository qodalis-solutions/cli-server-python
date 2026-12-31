"""The host gate stays the outermost middleware when another plugin inserts one at index 0 after the site plugin mounted (the Console's root redirect)."""

from __future__ import annotations

from typing import Any

import pytest
from starlette.middleware import Middleware

from qodalis_server_admin.root_redirect import RootRedirect

from .test_site_isolate_host import SHOP, World


@pytest.fixture(params=["memory"])
def one_world(request: Any):
    w = World(request.param)
    yield w
    w.dispose()


def test_l3_the_gate_stays_outermost_when_the_root_redirect_is_inserted_at_index_0_later(one_world):
    w = one_world
    w.isolate(w.site)
    app = w.h.cli.app
    app.user_middleware.insert(0, Middleware(RootRedirect, enabled=lambda: True, prefix="/qd/admin"))
    app.middleware_stack = None
    assert w.get("testserver", "/").status_code == 302  # the redirect still works on the Console's own host
    root = w.get(SHOP, "/")
    assert root.status_code == 200 and "Shop" in root.text
    # an isolated host whose site has no live version: the site's 404, never a 302 to the Console
    from .site_helpers import Api

    bare = Api(w.h).site(name="Bare", pathPrefix="", hosts=["bare.test"], isolateHost=True)
    assert bare["isolateHost"] is True
    res = w.get("bare.test", "/")
    assert res.status_code == 404 and "location" not in res.headers
    assert [m.cls.__name__ for m in app.user_middleware][0] == "SiteHostGate"
