"""What moved onto the cache service (contract 35.5): the attention list and the docker compose-version check on ``cache.local``, ``GET /flows/stats`` per
range on the shared cache (10 s, tag ``flows:stats``); each shows on ``GET /cache/stats`` under its namespace.  (The update check has its own file:
``test_updates_cache``.)  Ported from cli-server-node ``cache-moves.test.ts``."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.cache import CliCache
from qodalis_cli_flows.errors import FlowsError
from qodalis_cli_flows.memory_store import MemoryFlowsStore
from qodalis_cli_flows.service import FlowsService
from qodalis_cli_flows.steps.registry import FlowStepRegistry, register_built_in_steps
from qodalis_cli_server_abstractions import CliAttentionItem, CliAttentionService, ICliAttentionProvider
from qodalis_cli_server_abstractions.cache import MemoryCacheStore

from .command_helpers import V1
from .docker_helpers import DOCKER, start_docker
from .flows_helpers import RecordingBus, user

LOCAL = "http://localhost"


class Probe(ICliAttentionProvider):
    source = "probe"

    def __init__(self, name: str = "probe", items: list | None = None) -> None:
        self.source, self.calls = name, 0
        self.items = [CliAttentionItem(id="p", level="warning", title="x")] if items is None else items

    def get(self):
        self.calls += 1
        return list(self.items)


async def test_the_attention_list_is_computed_once_for_the_cache_time_forced_when_asked_dropped_by_a_registration_and_shown_on_the_local_cache():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    probe = Probe()
    cli.attention.register(probe)
    first = await cli.attention.get()
    await cli.attention.get()
    assert probe.calls == 1
    assert any(i["id"] == "p" for i in first["items"])
    await cli.attention.get(refresh=True)
    assert probe.calls == 2
    cli.attention.register(Probe("other", []))
    await asyncio.sleep(0.02)
    await cli.attention.get()
    assert probe.calls == 3
    client = TestClient(cli.app, base_url=LOCAL)
    stats = client.get(f"{V1}/cache/stats?store=local").json()
    assert "attention" in [n["name"] for n in stats["namespaces"]]
    # this machine's: not in the shared store
    main = client.get(f"{V1}/cache/stats").json()
    assert "attention" not in [n["name"] for n in main["namespaces"]]


async def test_without_a_cache_the_attention_service_keeps_its_own_result_for_the_same_time():
    service = CliAttentionService()
    probe = Probe(items=[])
    service.register(probe)
    await service.get()
    await service.get()
    assert probe.calls == 1


class Permissions:
    def has(self, name: str) -> bool:
        return True


def make_flows():
    store = MemoryFlowsStore()
    registry = FlowStepRegistry()
    register_built_in_steps(registry)
    clock = [datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)]
    service = FlowsService(store, registry, RecordingBus(), Permissions(), clock=lambda: clock[0])
    cache = CliCache(MemoryCacheStore())
    service.cache = cache.namespace("flows")
    return service, cache, clock


reader = user("flows:read")
nobody = user()


async def test_flows_stats_one_computation_per_range_for_10_seconds_tagged_flows_stats_shown_under_the_namespace_flows_the_answer_is_the_cached_computations():
    service, cache, clock = make_flows()
    a = await service.stats(reader, {"range": "1h"})
    # hours later by the service's clock: the kept answer is still the one computed at 10:00
    clock[0] = datetime(2026, 12, 26, 12, 30, tzinfo=timezone.utc)
    b = await service.stats(reader, {"range": "1h"})
    assert b == a
    other = await service.stats(reader, {"range": "24h"})
    assert other["to"] != a["to"]
    entry = await cache.entry("flows:stats:1h")
    assert entry["tags"] == ["flows:stats"]
    left = datetime.fromisoformat(entry["expiresAt"].replace("Z", "+00:00")).timestamp() - datetime.now(timezone.utc).timestamp()
    assert 8 < left <= 10.5
    assert next(n for n in (await cache.statistics()).namespaces if n.name == "flows").entries == 2
    # dropped by its tag
    await cache.delete_by_tag("flows:stats")
    assert (await service.stats(reader, {"range": "1h"}))["to"] != a["to"]


async def test_flows_stats_the_permission_and_the_range_are_checked_before_the_cache():
    service, cache, _clock = make_flows()
    with pytest.raises(FlowsError) as denied:
        await service.stats(nobody, {"range": "1h"})
    assert denied.value.status == 403
    with pytest.raises(FlowsError) as bad:
        await service.stats(reader, {"range": "bad"})
    assert bad.value.status == 400
    assert next((n.entries for n in (await cache.statistics()).namespaces if n.name == "flows"), 0) == 0


def test_the_docker_compose_version_check_asks_the_cli_once_for_a_minute_and_shows_under_the_namespace_docker_on_the_local_cache():
    h = start_docker()
    try:
        assert h.client.get(f"{DOCKER}/compose").status_code == 200
        assert h.client.get(f"{DOCKER}/compose").status_code == 200
        assert len([c for c in h.compose_calls() if "version" in c.args]) == 1
        stats = h.client.get(f"{V1}/cache/stats?store=local").json()
        assert "docker" in [n["name"] for n in stats["namespaces"]]
    finally:
        h.close()
