"""When the vault exists for plugins: after the settings-store plugins (load order 20), scoped to the plugin, never before."""

from __future__ import annotations

import asyncio
import os

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import CliPluginEntryInfo


def entry_of(plugin_id: str, order, seen: dict):
    def create_plugin(context):
        seen[plugin_id] = context.secrets if context.secrets is not None else "none"
        return None

    create_plugin.plugin = CliPluginEntryInfo(id=plugin_id, package=f"acme-{plugin_id}")  # type: ignore[attr-defined]
    if order is not None:
        create_plugin.order = order  # type: ignore[attr-defined]
    return create_plugin


def test_a_plugin_of_load_order_20_or_earlier_gets_no_vault_later_ones_a_view_scoped_to_them_and_the_builder_holds_the_unscoped_service(tmp_path):
    seen: dict = {}

    def configure(b):
        b.add_plugin(entry_of("early", 20, seen))
        b.add_plugin(entry_of("late-a", 50, seen))
        b.add_plugin(entry_of("late-b", None, seen))

    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path), configure=configure))
    assert cli.builder.secrets is None
    with TestClient(cli.app) as c:
        assert seen["early"] == "none"
        a, b = seen["late-a"], seen["late-b"]
        assert callable(a.set)

        async def go():
            await a.set("a:key", "only-for-a-1234")
            return await cli.builder.secrets.describe("a:key")

        assert c.portal.call(go).owner == "late-a"
        assert a.get_sync("a:key") == "only-for-a-1234"
        assert b.get_sync("a:key") is None
        assert cli.builder.plugin_services.get("secrets") is cli.builder.secrets
        flows = cli.builder.plugin_services.get("flows.secrets")
        assert flows.get("a:key") == "only-for-a-1234"
        assert flows.get("missing") is None
        assert os.path.exists(tmp_path / "secrets.json")


def test_a_server_that_never_stores_a_secret_creates_neither_secrets_json_nor_secrets_key(tmp_path):
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(cli.app):
        assert not os.path.exists(tmp_path / "secrets.json")
        assert not os.path.exists(tmp_path / "secrets.key")
        status = cli.builder.secrets.status()
        assert (status.key_source, status.writable) == ("none", True)


def test_qcli_secrets_file_moves_the_records_a_host_that_set_flows_secrets_keeps_it(tmp_path, monkeypatch):
    file = tmp_path / "elsewhere.json"
    monkeypatch.setenv("QCLI_SECRETS_FILE", str(file))

    class Host:
        def get(self, name):
            return "host"

    host = Host()
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path), configure=lambda b: b.plugin_services.set("flows.secrets", host)))
    with TestClient(cli.app) as c:
        c.portal.call(lambda: cli.builder.secrets.set("x", "value-123456"))
        assert file.exists()
        assert not (tmp_path / "secrets.json").exists()
        assert cli.builder.plugin_services.get("flows.secrets") is host


def test_a_write_publishes_secrets_changed_with_the_name_never_the_value_and_another_copys_event_makes_this_one_read_again(tmp_path):
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(cli.app) as c:
        events: list = []
        cli.event_bus.subscribe("secrets:changed", lambda e: events.append(e.data))

        async def go():
            await cli.builder.secrets.set("p:q", "a-long-value-1")
            await cli.builder.secrets.delete("p:q")
            await asyncio.sleep(0.05)

        c.portal.call(go)
        assert [(e["name"], e["change"]) for e in events] == [("p:q", "set"), ("p:q", "deleted")]
        assert events[0]["origin"] == cli.builder.instance_id
        assert "a-long-value-1" not in str(events)

        # an event of another copy makes this one read the store again; its own events do not
        refreshed: list[int] = []
        original = cli.builder.secrets.refresh

        async def counting() -> None:
            refreshed.append(1)
            await original()

        cli.builder.secrets.refresh = counting

        async def events_arrive():
            await cli.event_bus.publish("secrets:changed", {"name": "x", "change": "set", "origin": cli.builder.instance_id})
            await asyncio.sleep(0.05)
            assert refreshed == []
            await cli.event_bus.publish("secrets:changed", {"name": "x", "change": "set", "origin": "another-copy"})
            await asyncio.sleep(0.05)

        c.portal.call(events_arrive)
        assert refreshed == [1]


def test_flows_secrets_reads_a_field_of_a_typed_secret_with_hash_and_the_whole_secret_without(tmp_path):
    from qodalis_cli_server_abstractions import CliSecretPut

    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(cli.app) as c:
        c.portal.call(lambda: cli.builder.secrets.put("prod/db", CliSecretPut(type="login", fields={"username": "ann", "password": "pw-default-1"})))
        flows = cli.builder.plugin_services.get("flows.secrets")
        assert flows.get("prod/db") == "pw-default-1"
        assert flows.get("prod/db#username") == "ann"
        assert flows.get("prod/db#nope") is None
