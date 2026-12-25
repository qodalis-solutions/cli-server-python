"""Rules added by the review of the .NET port (contract section 22) that bind the Python server too."""

from __future__ import annotations

import asyncio
import json

import pytest

from qodalis_cli.events.memory_transport import MemoryEventTransport
from qodalis_cli_events_rabbitmq import decode_event, encode_event
from qodalis_cli_server_abstractions import CliEventAudience, CliEventPublishOptions
from qodalis_cli_server_abstractions.events import create_cli_event
from qodalis_cli_server_abstractions.events.policy import CliEventPrincipal, audience_allows
from qodalis_cli_server_abstractions.events.wire import cloud_event_to_event, event_to_cloud_event


def test_a_narrowing_to_nobody_survives_every_hop():
    event = create_cli_event("a:one", {}, CliEventAudience(authenticated=True, narrow={"userIds": []}), CliEventPublishOptions(source="test"))
    nobody = CliEventPrincipal(can=lambda p: False, user_id="u1")
    assert audience_allows(event.audience, nobody) is False
    via_wire, error = cloud_event_to_event(json.loads(json.dumps(event_to_cloud_event(event))))
    assert error is None and via_wire.audience.narrow == {"userIds": []} and audience_allows(via_wire.audience, nobody) is False
    via_rabbit = decode_event(encode_event(event))
    assert via_rabbit.audience.narrow == {"userIds": []} and audience_allows(via_rabbit.audience, nobody) is False
    # the audience the publisher narrows with (an empty tuple) is written as an empty list, not dropped
    assert CliEventAudience(user_ids=()).to_dict()["userIds"] == []


async def test_the_memory_transport_refuses_a_publish_once_it_is_stopped():
    transport = MemoryEventTransport()
    await transport.stop()
    with pytest.raises(RuntimeError, match="stopped"):
        await transport.publish([create_cli_event("a:one", {}, None, CliEventPublishOptions(source="test"))])


# ------------------------------------------------------------------ the response cache (22)

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from qodalis_cli.cache import CliCache  # noqa: E402
from qodalis_cli_server_abstractions import CliResponseCacheMiddleware  # noqa: E402
from qodalis_cli_server_abstractions.cache import MemoryCacheStore  # noqa: E402


def cached(tags=("t",)):
    calls = {"n": 0}
    cache = CliCache(MemoryCacheStore())

    async def anything(request):
        calls["n"] += 1
        return JSONResponse({"n": calls["n"]}, headers={"Access-Control-Allow-Origin": "https://one.example", "Access-Control-Allow-Credentials": "true"})

    app = Starlette(routes=[Route("/api/{rest:path}", anything)])
    app.add_middleware(CliResponseCacheMiddleware, cache=cache, ttl=60, tags=list(tags))
    return TestClient(app), calls


def test_a_key_or_a_tag_over_the_length_limit_is_answered_uncached_never_an_error():
    c, _ = cached()
    q = "/api/x?q=" + "a" * 700
    assert c.get(q).json() == {"n": 1} and c.get(q).json() == {"n": 2}
    c2, _ = cached(tags=("t" * 600,))
    assert c2.get("/api/y").status_code == 200 and c2.get("/api/y").json() == {"n": 2}


def test_the_table_of_known_paths_never_stops_new_paths_from_being_cached():
    c, calls = cached()
    for i in range(10_000):
        c.get(f"/api/p{i}")
    c.get("/api/late")
    before = calls["n"]
    assert c.get("/api/late").headers["x-cache"] == "HIT" and calls["n"] == before


def test_access_control_headers_are_never_stored_with_an_answer():
    c, _ = cached()
    c.get("/api/cors", headers={"Origin": "https://one.example"})
    hit = c.get("/api/cors", headers={"Origin": "https://two.example"})
    assert hit.headers["x-cache"] == "HIT" and [h for h in hit.headers if h.startswith("access-control-")] == []
