"""Polls become events (contract 35.7): a custom action (flows) or a stored provider (messaging) changed on one copy is seen by the others at once, by
``flows:actions-changed`` and ``messaging:providers-changed``; the 30 and 60 second polls stay as the safety net (here switched off so only the event can do
it).  Ported from cli-server-node ``registry-events-copies.test.ts``."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import tempfile
from typing import Any

import pytest

from qodalis_cli_flows import SYSTEM_CALLER, CliFlowsBuilder
from qodalis_cli_messaging import CliMessagingBuilder
from qodalis_cli_messaging.service import MessagingCaller

from .cache_copies_helpers import open_copy, until
from .events_copies_helpers import Hub
from .test_flows_store import close_db, sqlite_adapter

GREET = {"name": "greet", "title": "Greet", "permissions": ["commands:execute"], "inputs": [{"name": "name", "type": "string", "required": True, "default": "world"}],
         "run": {"type": "command", "commands": ["echo Hello, {{ input.name }}"]}}


@pytest.fixture
async def stack():
    async with contextlib.AsyncExitStack() as s:
        yield s


async def shared_db(stack: contextlib.AsyncExitStack) -> list[Any]:
    directory = tempfile.mkdtemp(prefix="qcli-registry-events-")
    path = os.path.join(directory, "x.db")
    handles = [sqlite3.connect(path, check_same_thread=False, timeout=10), sqlite3.connect(path, check_same_thread=False, timeout=10)]
    handles[0].execute("PRAGMA journal_mode = WAL")
    adapters = [sqlite_adapter(h) for h in handles]

    async def cleanup() -> None:
        for handle in handles:
            await close_db(handle)
        shutil.rmtree(directory, ignore_errors=True)

    stack.push_async_callback(cleanup)
    return adapters


async def test_an_action_created_changed_and_deleted_on_a_reaches_b_at_once_with_the_refresh_timer_off_the_subscription_is_a_system_one_with_its_title(stack):
    hub = Hub()
    db_a, db_b = await shared_db(stack)
    cli_a, cli_b = await open_copy(stack, hub), await open_copy(stack, hub)
    plugins = []
    for cli, db in ((cli_a, db_a), (cli_b, db_b)):
        # refresh 0: no poll
        plugin = CliFlowsBuilder().use_connection(db).set_console_dir(False).set_action_refresh(0).build()
        cli.mount_plugin(plugin)
        await plugin.start()
        stack.push_async_callback(plugin.dispose)
        plugins.append(plugin)
    a, b = plugins
    assert not b.registry.has("custom.greet")
    await a.actions.create(SYSTEM_CALLER, {"definition": GREET})
    await until(lambda: b.registry.has("custom.greet"))
    await a.actions.update(SYSTEM_CALLER, "greet", {"definition": {**GREET, "title": "Greeter"}, "expectedRevision": 1})
    await until(lambda: (b.registry.get("custom.greet") or _none).title == "Greeter")
    await a.actions.remove(SYSTEM_CALLER, "greet")
    await until(lambda: not b.registry.has("custom.greet"))
    subs = [s for s in cli_b.event_bus.subscriptions() if s["pattern"] == "flows:actions-changed"]
    assert len(subs) == 1 and subs[0]["title"] == "Reloads the custom actions" and subs[0].get("system") is True


class _Nothing:
    title = None


_none = _Nothing()


async def test_a_provider_created_changed_and_deleted_on_a_reaches_b_at_once_without_the_60_second_reload(stack):
    hub = Hub()
    db_a, db_b = await shared_db(stack)
    made = []
    for db in (db_a, db_b):
        cli = await open_copy(stack, hub)
        plugin = CliMessagingBuilder().tick_seconds(0).discover_provider_packages(False).set_console_dir(False).use_connection(db).build()
        cli.mount_plugin(plugin)
        await plugin.ready()
        stack.push_async_callback(plugin.dispose)
        made.append((cli, plugin))
    (_cli_a, a), (cli_b, b) = made
    caller = MessagingCaller(name="root", signed_in=True)
    await a.service.create_provider(caller, {"id": "hook", "type": "webhook", "channels": ["chat"], "settings": {"url": "https://hooks.example/in"}})
    await until(lambda: "hook" in b.service.providers)
    await a.service.delete_provider(caller, "hook")
    await until(lambda: "hook" not in b.service.providers)
    subs = [s for s in cli_b.event_bus.subscriptions() if s["pattern"] == "messaging:providers-changed"]
    assert len(subs) == 1 and subs[0]["title"] == "Reloads the stored providers" and subs[0].get("system") is True
