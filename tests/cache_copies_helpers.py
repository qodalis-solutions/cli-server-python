"""Two (or more) full servers in one process on one loop, sharing a hub transport and a config store (contract 35)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Callable

from qodalis_cli import CliServerConfigOptions, CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.config import CliConfigContext, CliConfigStoredSection, ICliConfigStore, InMemoryConfigStore

from .events_copies_helpers import Hub, HubTransport


async def until(condition: Callable[[], Any], seconds: float = 4.0) -> None:
    """Waits until ``condition()`` is truthy (it may be a coroutine function's result)."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while True:
        found = condition()
        if asyncio.iscoroutine(found):
            found = await found
        if found:
            return
        if loop.time() > end:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.01)


class SharedStore(ICliConfigStore):
    """A copy's view of the settings every copy shares; the view can be broken."""

    source = "database"

    def __init__(self, inner: InMemoryConfigStore) -> None:
        self.inner = inner
        self.broken = False

    async def read(self, provider: str, section: str) -> CliConfigStoredSection:
        if self.broken:
            raise RuntimeError("the store is down")
        return await self.inner.read(provider, section)

    async def versions(self, sections: Any) -> list:
        if self.broken:
            raise RuntimeError("the store is down")
        return await self.inner.versions(sections)

    async def write(self, provider: str, section: str, changes: Any, expected_version: Any = None) -> CliConfigStoredSection:
        return await self.inner.write(provider, section, changes, expected_version)


ANYONE = CliConfigContext()


async def open_copy(stack: contextlib.AsyncExitStack, hub: Hub, *, config_store: Any = None, providers: Any = (), transport: bool = True, catch_up: Any = None, **options: Any) -> Any:
    """A server with the hub as its event transport, its lifespan running until the stack closes."""
    cli = create_cli_server(CliServerOptions(
        allow_anonymous_admin=True, config=CliServerConfigOptions(store=config_store, catch_up=catch_up) if config_store is not None else None, **options,
    ))
    for provider in providers:
        cli.builder.add_config_provider(provider)
    if transport:
        cli.event_bus.use_transport(HubTransport(hub))
    await stack.enter_async_context(cli.app.router.lifespan_context(cli.app))
    await cli.config.ready()
    return cli
