"""HEAD on the site's own media on an isolated host answers like GET, without a body."""

from __future__ import annotations

from typing import Any

from .test_site_isolate_host import BLOG, PUBLIC, SHOP, is_site_404, world  # noqa: F401


def test_head_on_the_sites_own_media_on_an_isolated_host_is_not_the_404(world):
    from .site_helpers import PNG, upload

    w = world()
    up = upload(w.a, w.site["id"], PNG, "a.png", {"alt": "x"})
    assert up.status_code == 201, up.text
    media = up.json()
    url = f"{PUBLIC}/media/{media['id']}/{media['name']}"
    w.isolate(w.site)
    got = w.get(SHOP, url)
    assert got.status_code == 200
    head = w.client.head(url, headers={"Host": SHOP})
    assert head.status_code == 200 and head.content == b"" and head.headers["content-type"] == got.headers["content-type"]
    # another site's media is still the 404
    other = upload(w.a, w.other["id"], PNG, "b.png", {"alt": "x"}).json()
    assert is_site_404(w.client.head(f"{PUBLIC}/media/{other['id']}/{other['name']}", headers={"Host": SHOP}))
