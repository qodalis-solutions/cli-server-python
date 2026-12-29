"""A provider that reaches something outside the process is in the health list from the start, ``unknown`` until its first send (contract 37)."""

from __future__ import annotations

from qodalis_server import create_qd_server
from qodalis_server_messaging import SYSTEM_CALLER

from .messaging_helpers import Clock, FakeProvider, build, permanent, temporary

MAIL = {"channel": "email", "to": ["ana@example.com"], "subject": "Hi", "text": "Hello"}


def _entry(cli, provider_id: str):
    return next((s for s in cli.service_health.state() if s["id"] == f"messaging:{provider_id}"), None)


def _mount(*providers, clock=None):
    cli = create_qd_server()
    plugin = build("memory", clock or Clock(), *providers)
    cli.mount_plugin(plugin)
    return cli, plugin


async def test_each_provider_is_listed_at_start_as_unknown_and_ok_after_its_first_accepted_send():
    cli, plugin = _mount(FakeProvider("p1"))
    entry = _entry(cli, "p1")
    assert (entry["id"], entry["name"], entry["description"], entry["state"]) == ("messaging:p1", "Messaging: p1", "fake provider", "unknown")
    await plugin.start()
    await plugin.service.send(MAIL, SYSTEM_CALLER)
    await plugin.service.tick()
    assert _entry(cli, "p1")["state"] == "ok"
    await plugin.dispose()


async def test_a_temporary_failure_fails_the_entry_the_next_accepted_send_restores_it_and_a_permanent_one_leaves_it_alone():
    clock = Clock()
    cli, plugin = _mount(FakeProvider("p1", script=[temporary("timeout"), None, permanent("mailbox does not exist")]), clock=clock)
    await plugin.start()
    await plugin.service.send(MAIL, SYSTEM_CALLER)
    await plugin.service.tick()
    entry = _entry(cli, "p1")
    assert (entry["state"], entry["lastError"]) == ("failing", "timeout")
    assert "service:messaging:p1" in [i["id"] for i in (await cli.attention.get())["items"]]
    clock.advance(seconds=120)
    await plugin.service.tick()
    assert _entry(cli, "p1")["state"] == "ok"
    await plugin.service.send(MAIL, SYSTEM_CALLER)
    await plugin.service.tick()
    assert _entry(cli, "p1")["state"] == "ok"
    await plugin.dispose()


async def test_console_and_capture_providers_are_not_listed_unknown_or_ok_stays_out_of_attention_and_the_entries_leave_when_the_plugin_stops():
    cli, plugin = _mount(FakeProvider("p1"))
    plugin.service.add_builtin_provider("console")
    plugin.service.add_builtin_provider("capture")
    assert [s["id"] for s in cli.service_health.state()] == ["cache", "events", "messaging:p1"]
    assert (await cli.attention.get())["items"] == []
    await plugin.dispose()
    assert _entry(cli, "p1") is None
