"""A settings store that cannot be reached (contract 40): the ``config`` health entry fails, and a store that can be pinged is pinged every 5 seconds until it answers,
so an idle server recovers by itself."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from qodalis_cli.extensions.cli_builder import CliBuilder
from qodalis_cli.services.cli_command_registry import CliCommandRegistry
from qodalis_cli_server_abstractions.config import (
    CliConfigContext,
    CliConfigError,
    CliConfigSectionDefinition,
    CliConfigSettingDefinition,
    CliConfigStoreUnavailableError,
    CliStoredConfigProvider,
    InMemoryConfigStore,
    cli_config_context,
)
from qodalis_cli_server_abstractions.config.config_store import CliConfigStoredSection

WRITE = cli_config_context(None, "api")


class FlakyStore(InMemoryConfigStore):
    source = "database"

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.pings = 0

    async def ping(self) -> None:
        self.pings += 1
        if self.down:
            raise CliConfigStoreUnavailableError("the settings store cannot be reached")

    async def write(self, provider: str, section: str, changes: Any, expected_version: Any = None) -> CliConfigStoredSection:
        if self.down:
            raise CliConfigStoreUnavailableError("the settings store cannot be reached")
        return await super().write(provider, section, changes, expected_version)


def provider() -> CliStoredConfigProvider:
    return CliStoredConfigProvider(id="app", title="App", sections=[CliConfigSectionDefinition(id="main", settings=[CliConfigSettingDefinition(key="name", type="string", default="demo")])])


def setup(recovery_seconds: float = 0.02):
    builder = CliBuilder(CliCommandRegistry())
    store = FlakyStore()
    builder.config_registry.replace_default_store(store)
    builder.config_registry.add(provider())
    builder.config_registry.start()
    builder.service_health.register("config", "Settings store")
    builder.service_health.report_ok("config")
    builder.config_recovery_seconds = recovery_seconds
    return builder, store


def state(builder: CliBuilder) -> str:
    return next(s for s in builder.service_health.state() if s["id"] == "config")["state"]


async def until(condition, seconds: float = 3.0) -> None:
    end = asyncio.get_running_loop().time() + seconds
    while not condition():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("timed out")
        await asyncio.sleep(0.01)


def test_the_recovery_ping_is_every_5_seconds_by_default():
    assert CliBuilder(CliCommandRegistry()).config_recovery_seconds == 5


async def test_a_save_that_meets_an_unreachable_store_is_a_503_fails_the_config_entry_and_it_is_ok_again_by_itself():
    builder, store = setup()
    await builder.config.ready()
    store.down = True
    with pytest.raises(CliConfigError) as info:
        await builder.config.update("app", "main", {"changes": {"name": "x"}}, WRITE)
    assert info.value.status == 503
    assert state(builder) == "failing"
    await until(lambda: store.pings >= 3)  # keeps pinging while it is down
    assert state(builder) == "failing"
    store.down = False
    await until(lambda: state(builder) == "ok")
    pings = store.pings
    await asyncio.sleep(0.1)
    assert store.pings == pings  # and stops
    builder.stop_config_recovery()


async def test_stop_ends_the_recovery_ping():
    builder, store = setup()
    store.down = True
    builder.config_store_failing("down")
    await until(lambda: store.pings >= 1)
    builder.stop_config_recovery()
    pings = store.pings
    await asyncio.sleep(0.1)
    assert store.pings == pings and state(builder) == "failing"


async def test_a_store_without_a_ping_only_fails_the_entry():
    builder = CliBuilder(CliCommandRegistry())
    builder.config_registry.replace_default_store(InMemoryConfigStore())
    builder.service_health.register("config", "Settings store")
    builder.config_store_failing("down")
    assert state(builder) == "failing" and builder._config_recovery is None
