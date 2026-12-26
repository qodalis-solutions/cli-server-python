"""The Console plugins' settings reach every copy (contract 35.2): the admin plugin reads a section again on ``config:changed`` from another copy.
Ported from cli-server-node ``admin-config-reload-copies.test.ts``."""

from __future__ import annotations

import httpx

from qodalis_cli import CliServerConfigOptions
from qodalis_cli_server_abstractions.config import InMemoryConfigStore

from .cache_copies_helpers import until
from .console_marketplace_helpers import BASE, TICKETS, FakeNet, Host, start  # noqa: F401 - start is a fixture
from .events_copies_helpers import Hub, HubTransport

SETTINGS = {"entries": [{"key": "refreshSeconds", "type": "number", "default": 30, "validation": {"min": 5, "max": 3600}}]}


class Client:
    def __init__(self, host: Host) -> None:
        self.host = host
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=host.result.app), base_url="http://localhost", headers=host.auth())

    async def refresh(self) -> int:
        return (await self.http.get(f"{BASE}/installed/{TICKETS}/config")).json()["values"]["refreshSeconds"]


async def test_a_setting_saved_on_a_is_read_by_b_the_subscription_is_a_system_one_with_its_title(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "config": SETTINGS}], title="Tickets", icon="🎫")
    hub, store = Hub(), InMemoryConfigStore()
    hosts = [start(net=net, config=CliServerConfigOptions(store=store), configure=lambda r: r.event_bus.use_transport(HubTransport(hub))) for _ in range(2)]
    clients = [Client(h) for h in hosts]
    a, b = hosts
    try:
        for h in hosts:
            await h.result.event_bus.start()
        for c in clients:
            assert (await c.http.post(f"{BASE}/installed", json={"name": TICKETS})).status_code == 201
        assert await clients[1].refresh() == 30
        assert (await clients[0].http.put(f"{BASE}/installed/{TICKETS}", json={"config": {"refreshSeconds": 45}})).status_code == 200
        assert await clients[0].refresh() == 45
        await until(lambda: _is(clients[1], 45))
        subs = [s for s in b.result.event_bus.subscriptions() if s.get("title") == "Reloads changed settings"]
        assert sorted((s["pattern"], s.get("system") is True, "admin" in s["source"]) for s in subs) == [("config:changed", True, False), ("config:changed", True, True)]
        assert {s["source"] for s in subs} == {"core", "qodalis-cli-server-plugin-admin"}
    finally:
        for c in clients:
            await c.http.aclose()
        for h in hosts:
            await h.result.event_bus.stop()


async def _is(client: Client, expected: int) -> bool:
    return await client.refresh() == expected
