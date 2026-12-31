"""A failing read of the isolated hosts never takes the server down (the gate runs before every route and socket)."""

from __future__ import annotations

from typing import Any

from .test_site_isolate_host import BLOG, PUBLIC, SHOP, is_site_404, world  # noqa: F401


def break_reads(w: Any) -> Any:
    store = w.h.plugin.service.store
    real = store.list_sites

    async def boom(*a: Any, **k: Any) -> Any:
        boom.calls += 1  # type: ignore[attr-defined]
        raise RuntimeError("database down")

    boom.calls = 0  # type: ignore[attr-defined]
    store.list_sites = boom
    return real, boom


def forget(w: Any) -> None:
    service = w.h.plugin.service
    service.invalidate_routing()
    service._isolated_retry_at = 0.0


def settled(w: Any) -> None:
    import asyncio
    w.h.client.portal.call(w.h.plugin.themes_ready)
    w.h.client.portal.call(lambda: asyncio.sleep(0.05))


def health(w: Any) -> dict:
    return next(x for x in w.h.cli.builder.service_health.state() if x["id"] == "site")




def test_a_failing_isolated_hosts_read_never_takes_the_console_the_api_or_sockets_down(world):
    w = world()
    settled(w)
    w.isolate(w.site)
    assert is_site_404(w.get(SHOP, "/api/qd/elsewhere/ping"))  # the table is loaded
    real, boom = break_reads(w)
    service = w.h.plugin.service
    forget(w)
    # the host known isolated stays isolated; every other request is served as before
    assert is_site_404(w.get(SHOP, "/api/qd/elsewhere/ping"))
    assert w.get(BLOG, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    assert w.client.get("/api/qd/versions").status_code == 200
    with w.client.websocket_connect("/ws/qd/events", headers={"host": "testserver"}) as ws:
        ws.close()
    # not read again on every request
    for _ in range(5):
        w.client.get("/api/qd/elsewhere/ping")
    assert boom.calls == 1
    assert health(w)["state"] == "failing"
    service.store.list_sites = real
    service._isolated_retry_at = 0.0
    service.invalidate_routing()
    assert is_site_404(w.get(SHOP, "/api/qd/elsewhere/ping"))
    assert w.get(BLOG, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    assert health(w)["state"] == "ok"




def test_without_any_table_ever_loaded_a_failing_read_passes_every_request_and_reports_unhealthy(world):
    w = world()
    settled(w)
    service = w.h.plugin.service
    service._isolated_good = None
    real, boom = break_reads(w)
    forget(w)
    assert w.client.get("/api/qd/versions").status_code == 200
    assert w.get(SHOP, "/api/qd/elsewhere/ping").json() == {"elsewhere": True}
    assert health(w)["state"] == "failing"
    service.store.list_sites = real
