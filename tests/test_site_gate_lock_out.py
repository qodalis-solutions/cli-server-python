"""``would_lock_out`` counts the same hosts as the gate."""

from __future__ import annotations

from typing import Any

from .test_site_isolate_host import BLOG, PUBLIC, SHOP, is_site_404, world  # noqa: F401


def test_would_lock_out_counts_every_forwarded_host_value(world):
    w = world()
    res = w.a.put(f"/sites/{w.site['id']}", {"isolateHost": True}, headers={"Host": "app.internal", "X-Forwarded-Host": f"other.test, {SHOP}"})
    assert res.status_code == 409 and res.json()["code"] == "would_lock_out", res.text
    res = w.a.put(f"/sites/{w.site['id']}", {"isolateHost": True}, headers={"Host": "app.internal", "X-Forwarded-Host": "other.test"})
    assert res.status_code == 200, res.text
