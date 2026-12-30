"""Review 2 of the Python site plugin: the request path is matched as sent (as Node's `req.path`), see CHOICES 12g."""

from __future__ import annotations

import pytest

from tests.site_helpers import STORES
from tests.test_site_dynamic_review import Ctx


@pytest.fixture(params=STORES)
def ctx(request):
    c = Ctx(request.param)
    yield c
    if c.h is not None:
        c.h.dispose()


def test_l1_the_trailing_slash_redirect_is_built_from_the_path_as_sent(ctx):
    ctx.start(0)
    ctx.blog_site()
    for sent, location in (("/demo/blog%3Fx/", "/demo/blog%3Fx"), ("/demo/blog%23x/", "/demo/blog%23x"), ("/demo/a%2541/", "/demo/a%2541"), ("/demo/blog/", "/demo/blog")):
        res = ctx.get(sent)
        assert [sent, res.status_code, res.headers.get("location")] == [sent, 301, location]
    res = ctx.get("/demo/blog/?p=2")
    assert [res.status_code, res.headers.get("location")] == [301, "/demo/blog?p=2"]


def test_l2_files_and_item_keys_are_matched_on_the_raw_path(ctx):
    ctx.start(0)
    ctx.blog_site()
    assert ctx.get("/demo/blog").status_code == 200
    assert ctx.get("/demo/blog/alpha").status_code == 200
    before = ctx.f.state.getCalls
    assert ctx.get("/demo/%62log").status_code == 404
    assert ctx.get("/demo/blog/%62ravo").status_code == 404
    assert ctx.get("/demo/blog/%62").status_code == 404
    # unsafe paths are still never looked up
    for sent in ("/demo/%2E%2E/blog", "/demo/blog/%5Bkey%5D", "/demo/blog/[key]", "/demo//blog"):
        assert [sent, ctx.get(sent).status_code in (301, 404)] == [sent, True]
    assert ctx.f.state.getCalls == before
