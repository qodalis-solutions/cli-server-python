"""Two copies of the server in one process: buses that share a hub transport, each with a copies service on a clock the test moves."""

from __future__ import annotations

import asyncio
import copy as _copy
from typing import Any, Callable, Optional

from qodalis_cli.events import CliEventCatalog
from qodalis_cli.events.copies import CopiesService, CopiesSource
from qodalis_cli.events.core_declarations import CORE_EVENT_DECLARATIONS
from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_admin.events import ADMIN_EVENTS
from qodalis_cli_server_abstractions.events import CliEvent, CliEventGroup, CliEventGroupStats, CliEventTransportHost, CliEventTransportStats


class Clock:
    """Epoch seconds that only the test moves."""

    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Hub:
    def __init__(self) -> None:
        self.transports: list = []
        #: ``group -> pending`` the transport reports for every group of the hub (a backlog nobody consumes).
        self.pending: dict[str, int] = {}


class HubTransport:
    """A broadcast between the copies of a hub (what a shared transport does for an event without a group)."""

    name = "hub"
    durable = False

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.host: Optional[CliEventTransportHost] = None
        self.groups: list[CliEventGroup] = []
        self.refuse = False
        self.stats_fail = False
        hub.transports.append(self)

    async def start(self, host: CliEventTransportHost) -> None:
        self.host = host

    async def stop(self) -> None:
        self.host = None

    async def publish(self, events: list) -> None:
        if self.refuse:
            raise RuntimeError("broker down")
        for other in self.hub.transports:
            if other is not self and other.host is not None:
                for event in events:
                    await other.host.deliver_broadcast(_copy.deepcopy(event))

    async def add_group(self, group: CliEventGroup) -> None:
        self.groups.append(group)

    async def remove_group(self, name: str) -> None:
        self.groups = [g for g in self.groups if g.name != name]

    async def stats(self) -> CliEventTransportStats:
        if self.stats_fail:
            raise RuntimeError("transport does not answer")
        names = sorted({g.name for t in self.hub.transports for g in t.groups} | set(self.hub.pending))
        rows = []
        for name in names:
            known = next((g for t in self.hub.transports for g in t.groups if g.name == name), None)
            rows.append(CliEventGroupStats(group=name, pattern=known.pattern if known else "*", source=known.source if known else "core", pending=self.hub.pending.get(name, 0)))
        return CliEventTransportStats(name=self.name, durable=False, groups=rows, instances=len(self.hub.transports))

    async def dead_letters(self, group: str, page: int, size: int) -> tuple:
        return [], 0

    async def replay(self, group: str, ids: Any = None) -> int:
        return 0

    async def discard(self, group: str, ids: Any = None) -> int:
        return 0


class Gate:
    """A ``sleep`` that waits until the test lets the next beat go."""

    def __init__(self) -> None:
        self.waits = 0
        self._event = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.waits += 1
        await self._event.wait()
        self._event = asyncio.Event()

    def release(self) -> None:
        self._event.set()


def make_bus(hub: Hub, instance_id: str) -> CliEventBus:
    catalog = CliEventCatalog()
    catalog.add("core", CORE_EVENT_DECLARATIONS)
    catalog.add("qodalis-cli-server-plugin-admin", ADMIN_EVENTS)  # log:entry is local, log:remote internal
    return CliEventBus(catalog=lambda: catalog, instance_id=instance_id, transport=HubTransport(hub))


def make_copy(hub: Hub, instance_id: str, clock: Clock, *, plugins: Optional[list] = None, runs: Optional[dict] = None, version: str = "1.0.0", failing: Optional[Callable[[], list]] = None,
              events_failing: Callable[[], bool] = lambda: False, report: Optional[Callable] = None, sleep: Optional[Callable] = None, host: str = "") -> tuple:
    bus = make_bus(hub, instance_id)
    source = CopiesSource(
        version=version, plugins=lambda: list(plugins if plugins is not None else ["jobs@1.0.0"]), runs=lambda: dict(runs if runs is not None else {"jobs": True, "flows": None, "outbox": None}),
        failing=failing or (lambda: []), status=lambda: {"cpu": 2.5, "cores": 4, "memory": 100.0}, events_failing=events_failing, report=report, host=host or f"host-{instance_id}",
    )
    return bus, CopiesService(bus, source, clock=clock, sleep=sleep)


def heartbeat(instance_id: str = "peer", **over: Any) -> dict:
    base = {
        "instanceId": instance_id, "role": "all", "version": "1.0.0", "startedAt": "2026-12-26T10:00:00.000Z", "host": f"host-{instance_id}", "plugins": ["jobs@1.0.0"],
        "runs": {"jobs": True, "flows": None, "outbox": None, "groups": []}, "health": [], "status": {"cpu": 1.5, "cores": 2, "memory": 50.0},
        "events": {"published": 0, "delivered": 0, "failed": 0, "groups": [], "types": []},
    }
    return {**base, **over}
