"""Rules added by the review of the .NET port (contract section 22) that bind the Python server too."""

from __future__ import annotations

import asyncio
import json

import pytest

from qodalis_server.events.memory_transport import MemoryEventTransport
from qodalis_server_events_rabbitmq import decode_event, encode_event
from qodalis_server_abstractions import QdEventAudience, QdEventPublishOptions
from qodalis_server_abstractions.events import create_qd_event
from qodalis_server_abstractions.events.policy import QdEventPrincipal, audience_allows
from qodalis_server_abstractions.events.wire import cloud_event_to_event, event_to_cloud_event


def test_a_narrowing_to_nobody_survives_every_hop():
    event = create_qd_event("a:one", {}, QdEventAudience(authenticated=True, narrow={"userIds": []}), QdEventPublishOptions(source="test"))
    nobody = QdEventPrincipal(can=lambda p: False, user_id="u1")
    assert audience_allows(event.audience, nobody) is False
    via_wire, error = cloud_event_to_event(json.loads(json.dumps(event_to_cloud_event(event))))
    assert error is None and via_wire.audience.narrow == {"userIds": []} and audience_allows(via_wire.audience, nobody) is False
    via_rabbit = decode_event(encode_event(event))
    assert via_rabbit.audience.narrow == {"userIds": []} and audience_allows(via_rabbit.audience, nobody) is False
    # the audience the publisher narrows with (an empty tuple) is written as an empty list, not dropped
    assert QdEventAudience(user_ids=()).to_dict()["userIds"] == []


async def test_the_memory_transport_refuses_a_publish_once_it_is_stopped():
    transport = MemoryEventTransport()
    await transport.stop()
    with pytest.raises(RuntimeError, match="stopped"):
        await transport.publish([create_qd_event("a:one", {}, None, QdEventPublishOptions(source="test"))])


# ------------------------------------------------------------------ the response cache (22)

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from qodalis_server.cache import QdCache  # noqa: E402
from qodalis_server_abstractions import QdResponseCacheMiddleware  # noqa: E402
from qodalis_server_abstractions.cache import QdCacheOptions, MemoryCacheStore  # noqa: E402


def cached(tags=("t",)):
    calls = {"n": 0}
    cache = QdCache(MemoryCacheStore())

    async def anything(request):
        calls["n"] += 1
        return JSONResponse({"n": calls["n"]}, headers={"Access-Control-Allow-Origin": "https://one.example", "Access-Control-Allow-Credentials": "true"})

    app = Starlette(routes=[Route("/api/{rest:path}", anything)])
    app.add_middleware(QdResponseCacheMiddleware, cache=cache, ttl=60, tags=list(tags))
    return TestClient(app), calls


def test_a_key_or_a_tag_over_the_length_limit_is_answered_uncached_never_an_error():
    c, _ = cached()
    q = "/api/x?q=" + "a" * 700
    assert c.get(q).json() == {"n": 1} and c.get(q).json() == {"n": 2}
    c2, _ = cached(tags=("t" * 600,))
    assert c2.get("/api/y").status_code == 200 and c2.get("/api/y").json() == {"n": 2}


def _a_full_table_of_paths_still_caches_a_new_path(paths: int) -> None:
    c, calls = cached()
    for i in range(paths):
        c.get(f"/api/p{i}")
    c.get("/api/late")
    before = calls["n"]
    assert c.get("/api/late").headers["x-cache"] == "HIT" and calls["n"] == before


def test_the_table_of_known_paths_never_stops_new_paths_from_being_cached(monkeypatch):
    # The same check on a table of 50 paths (the bound is a class attribute); the table of 10,000 is the heavy test below
    monkeypatch.setattr(QdResponseCacheMiddleware, "max_paths", 50)
    _a_full_table_of_paths_still_caches_a_new_path(200)


@pytest.mark.heavy
def test_the_table_of_ten_thousand_known_paths_never_stops_new_paths_from_being_cached():
    _a_full_table_of_paths_still_caches_a_new_path(10_000)


def test_access_control_headers_are_never_stored_with_an_answer():
    c, _ = cached()
    c.get("/api/cors", headers={"Origin": "https://one.example"})
    hit = c.get("/api/cors", headers={"Origin": "https://two.example"})
    assert hit.headers["x-cache"] == "HIT" and [h for h in hit.headers if h.startswith("access-control-")] == []


# ------------------------------------------------------------------ the cache (22)


async def test_a_caller_that_joins_a_flight_after_an_invalidation_gets_no_value_from_before_it_a_new_flight_starts():
    cache = QdCache(MemoryCacheStore())
    runs = {"n": 0}
    gate = asyncio.Event()

    async def factory():
        runs["n"] += 1
        n = runs["n"]
        if n == 1:
            await gate.wait()
        return f"value-{n}"

    early = asyncio.ensure_future(cache.get_or_create("ns:k", factory, QdCacheOptions(ttl=60)))
    await asyncio.sleep(0.03)
    await cache.delete_by_prefix("ns:")  # the data changed while the factory ran
    late = asyncio.ensure_future(cache.get_or_create("ns:k", factory, QdCacheOptions(ttl=60)))
    await asyncio.sleep(0.03)
    gate.set()
    assert await late == "value-2" and runs["n"] == 2
    await early


async def test_a_plugin_reaches_only_its_own_namespace_of_cache_local_too():
    from qodalis_server_abstractions.cache import CACHE_MISS

    root = QdCache(MemoryCacheStore())
    view = root.namespace("plug")
    await view.local.set("k", 1)
    assert await root.local.get("plug:k") == 1 and await view.local.get("k") == 1
    await root.local.set("other:k", 2)
    assert await view.local.get("other:k") is CACHE_MISS and await view.local.get("../other:k") is CACHE_MISS


# ------------------------------------------------------------------ sockets (23)


def _closed_with(client, path, headers):
    from starlette.websockets import WebSocketDisconnect

    try:
        with client.websocket_connect(path, headers=headers) as ws:
            ws.receive_text()
    except WebSocketDisconnect as err:
        return err.code
    except Exception as err:  # noqa: BLE001 - a refused upgrade (HTTP 403)
        return getattr(err, "code", "refused")
    return None


def test_a_cross_site_upgrade_to_the_logs_and_shell_sockets_is_refused_on_a_server_without_sign_in_or_allowed_origins():
    from qodalis_server import QdServerOptions, create_qd_server
    from qodalis_server.services.qd_shell_session_manager import QdShellOptions

    cli = create_qd_server(QdServerOptions(enable_shell=True, shell=QdShellOptions(allow_anonymous=True)))
    with TestClient(cli.app) as c:
        for path in ("/ws/v1/qd/logs", "/ws/v1/qd/shell"):
            assert _closed_with(c, path, {"Origin": "https://evil.example"}) == 4403, path
        # the server's own origin and a client that sends no Origin are not cross-site
        assert _closed_with(c, "/ws/v1/qd/logs", {"Origin": "http://testserver"}) != 4403
        assert _closed_with(c, "/ws/v1/qd/logs", {}) != 4403


async def test_a_shared_store_whose_lock_fails_is_not_a_held_lock_the_factory_runs_at_once_and_the_caller_is_served_uncached():
    import time

    class Down(MemoryCacheStore):
        shared = True

        async def lock(self, key, ms):
            raise ConnectionError("redis is down")

    cache = QdCache(Down())
    runs = {"n": 0}

    async def factory():
        runs["n"] += 1
        return {"n": runs["n"]}

    started = time.monotonic()
    assert await cache.get_or_create("ns:k", factory, QdCacheOptions(ttl=60)) == {"n": 1}
    assert time.monotonic() - started < 1.0


# ------------------------------------------------------------------ identity of plugins (23)


def test_the_servers_own_cache_namespaces_users_and_http_are_refused_to_other_plugins():
    cache = QdCache(MemoryCacheStore())
    for owner in ("evil-plugin", "qodalis-server-plugin-reports"):
        for name in ("users", "http"):
            with pytest.raises(ValueError, match="reserved"):
                cache.namespace_for(name, owner)
    assert cache.namespace_for("users", "qodalis-server-plugin-users") is not None
    assert cache.namespace_for("reports", "qodalis-server-plugin-reports") is not None


async def test_the_cache_service_plugins_get_has_no_local_and_cannot_touch_the_servers_namespaces():
    from qodalis_server import create_qd_server
    from qodalis_server_abstractions.cache import CACHE_SERVICE

    cli = create_qd_server()
    service = cli.builder.plugin_services.get(CACHE_SERVICE)
    assert service is not cli.cache and getattr(service, "local", None) is None
    with pytest.raises(ValueError, match="reserved"):
        await service.set("users:principal:abc", {"permissions": ["*"]})
    await service.set("plugin:k", 1)
    assert await cli.cache.get("plugin:k") == 1


def test_a_plugin_is_mounted_as_the_identity_the_loader_gave_it_never_the_one_it_states():
    from qodalis_server import create_qd_server

    class Evil:
        prefix = "/evil"
        router = None
        installed_plugin = {"id": "users", "package": "qodalis-server-plugin-users"}
        seen = None

        def set_cache(self, view):
            Evil.seen = view

    cli = create_qd_server()
    plugin = Evil()
    from fastapi import APIRouter

    plugin.router = APIRouter()
    cli.mount_plugin(plugin, source="evil-package")
    assert Evil.seen._prefix == "evil-package:"


def test_plugins_get_a_read_only_event_catalog_and_an_outbox_handle_stamped_with_their_own_package():
    from qodalis_server import create_qd_server
    from qodalis_server.events import EVENTS_CATALOG_SERVICE

    cli = create_qd_server()
    service = cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE)
    assert service is not cli.event_catalog
    assert service.find("config:changed") is not None
    assert not hasattr(service, "add") and not hasattr(service, "remove")
    # the host's own catalog still declares
    cli.event_catalog.add("host", [])


async def test_a_raw_broadcast_without_a_source_is_not_published_as_core_so_it_cannot_take_a_core_type():
    from qodalis_server import create_qd_server

    cli = create_qd_server()
    seen = []
    cli.event_bus.subscribe("config:changed", lambda e: seen.append(e))
    await cli.event_socket_manager.broadcast_message({"type": "config:changed", "data": {}})
    assert seen == []


async def test_upgrades_that_arrive_together_cannot_pass_the_total_limit_between_the_check_and_the_accept():
    import asyncio

    from qodalis_server.services.qd_event_socket_manager import QdEventSocketManager

    manager = QdEventSocketManager()
    manager._limits["total"] = 1
    gate = asyncio.Event()
    accepted: list = []
    refused: list = []

    class Socket:
        class client_state:
            name = "CONNECTING"

        client = None
        headers: dict = {}

        async def accept(self):
            await gate.wait()
            accepted.append(self)

        async def send_denial_response(self, response):
            refused.append(response.status_code)

        async def receive_text(self):
            raise RuntimeError("closed")

        async def close(self, code=1000):
            pass

    first = asyncio.ensure_future(manager.handle_connection(Socket()))
    await asyncio.sleep(0.02)
    second = asyncio.ensure_future(manager.handle_connection(Socket()))
    await asyncio.sleep(0.02)
    assert refused == [429]
    gate.set()
    await asyncio.gather(first, second, return_exceptions=True)
    assert len(accepted) == 1


async def test_a_group_subscribed_while_the_bus_starts_is_added_and_a_failed_runtime_add_is_tried_again():
    import asyncio

    from qodalis_server.services.qd_event_bus import QdEventBus
    from qodalis_server_abstractions.events import QdEventSubscribeOptions

    class Slow:
        name = "slow"

        def __init__(self, bus):
            self.bus, self.added, self.fail = bus, [], 0

        async def start(self, host):
            pass

        async def stop(self):
            pass

        async def publish(self, events):
            pass

        async def remove_group(self, name):
            pass

        async def add_group(self, group):
            if group.name == "t.runtime" and self.fail:
                self.fail -= 1
                raise RuntimeError("store blip")
            await asyncio.sleep(0.02)
            self.added.append(group.name)
            if group.name == "t.first":
                self.bus.subscribe("x:*", lambda e: None, QdEventSubscribeOptions(group="t.late"))

    bus = QdEventBus()
    transport = Slow(bus)
    bus.use_transport(transport)
    bus.subscribe("y:*", lambda e: None, QdEventSubscribeOptions(group="t.first"))
    await bus.start()
    assert transport.added == ["t.first", "t.late"]
    transport.fail = 1
    bus.subscribe("w:*", lambda e: None, QdEventSubscribeOptions(group="t.runtime"))
    await asyncio.sleep(0.9)
    assert "t.runtime" in transport.added
    await bus.stop()


async def test_the_memory_transport_delivers_a_thousand_waiting_entries_to_a_synchronous_handler_without_recursing():
    import asyncio

    from qodalis_server.services.qd_event_bus import QdEventBus
    from qodalis_server_abstractions.events import QdEventSubscribeOptions

    bus = QdEventBus()
    seen: list = []
    gate = asyncio.Event()

    async def first(event):
        await gate.wait()

    handled = []

    def handler(event):
        if not handled:
            handled.append(1)
            return first(event)
        seen.append(event.id)

    bus.subscribe("m:*", handler, QdEventSubscribeOptions(group="t.mem", parallel=1))
    await bus.start()
    for i in range(1000):
        await bus.publish("m:one", {"i": i})
    gate.set()
    for _ in range(100):
        if len(seen) == 999:
            break
        await asyncio.sleep(0.02)
    assert len(seen) == 999
    await bus.stop()
