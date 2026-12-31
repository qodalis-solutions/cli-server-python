"""On an isolated host the gate serves only the isolated site."""

from __future__ import annotations

from typing import Any

from .test_site_isolate_host import BLOG, PUBLIC, SHOP, is_site_404, world  # noqa: F401




def test_an_isolated_host_never_serves_the_pages_of_a_site_without_hosts_or_of_another_host(world):
    w = world()
    w.a.delete(f"/sites/{w.other['id']}")
    w.a.put(f"/sites/{w.site['id']}", {"pathPrefix": "/shop"})
    free = w.a.site(name="Free", pathPrefix="", hosts=[])
    from .site_helpers import publish as plain_publish
    plain_publish(w.a, free["id"], [free["homePageId"]])
    w.isolate(w.site)
    assert "Free" in w.get("unlisted.test", "/").text
    res = w.get(SHOP, "/")
    assert is_site_404(res) and "Free" not in res.text




def test_a_forwarded_host_that_isolates_never_lets_the_site_of_the_real_host_answer(world):
    w = world()
    w.isolate(w.site)
    assert "Blog" in w.get(BLOG, "/").text
    res = w.get(BLOG, "/", headers={"X-Forwarded-Host": SHOP})
    assert is_site_404(res) and "Blog" not in res.text


