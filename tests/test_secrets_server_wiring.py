"""The second round's parts as a server wires them: the settings ``secrets.keepVersions`` and ``secrets.dueSoonDays``, the expiry check at start, and use
counted from flows and plugins."""

from __future__ import annotations

import asyncio
import datetime
import json

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import CliSecretPut
from qodalis_cli_server_abstractions.config import CliConfigError, cli_config_context

ALL = cli_config_context(None, "api")
DAY = datetime.timedelta(days=1)


def iso(delta: datetime.timedelta) -> str:
    t = datetime.datetime.now(datetime.timezone.utc) + delta
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"


def entry(view, section, key):
    return next(e for s in view["sections"] if s["id"] == section for e in s["entries"] if e["key"] == key)


def test_the_settings_of_the_vault_have_form_hints_bounds_and_change_the_vault_at_once(tmp_path):
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(cli.app) as c:
        async def go():
            view = await cli.config.get("secrets", ALL)
            keep, soon = entry(view, "secrets", "keepVersions"), entry(view, "secrets", "dueSoonDays")
            assert (keep["type"], keep["value"], keep["unit"], keep["group"], keep["validation"]) == ("number", 10, "versions", "History", {"min": 0, "max": 50})
            assert (soon["type"], soon["value"], soon["unit"], soon["group"]) == ("number", 14, "days", "Expiry")
            for bad in (51, -1):
                with pytest.raises(CliConfigError):
                    await cli.config.update("secrets", "secrets", {"changes": {"keepVersions": bad}}, ALL)
            await cli.config.update("secrets", "secrets", {"changes": {"keepVersions": 2}}, ALL)
            s = cli.builder.secrets
            for v in ("value-one-111", "value-two-222", "value-three-3", "value-four-44"):
                await s.set("h", v)
            assert [v.version for v in (await s.versions("h"))["items"]] == [4, 3, 2]
            await s.put("d", CliSecretPut(value="dated-value-1", expires_at=iso(20 * DAY)))
            assert (await s.describe("d")).status == "ok"
            await cli.config.update("secrets", "secrets", {"changes": {"dueSoonDays": 30}}, ALL)
            assert (await s.describe("d")).status == "due_soon"

        c.portal.call(go)


async def until(check, seconds=3.0):
    end = asyncio.get_running_loop().time() + seconds
    while not check() and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.02)
    assert check()


def test_the_expiry_check_in_a_server_notifies_the_holders_of_secrets_admin_shows_a_health_entry_and_one_event_per_change_a_restart_repeats_nothing(tmp_path):
    first = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(first.app) as c:
        async def seed():
            s = first.builder.secrets
            await s.put("prod/db", CliSecretPut(value="expired-value-1", expires_at=iso(-DAY)))
            await s.put("prod/api", CliSecretPut(value="soon-value-1111", expires_at=iso(2 * DAY)))
            await until(lambda: first.builder.notifications.get("secret.expiry:prod/api") is not None)

        c.portal.call(seed)
        first.builder.notifications.flush() if hasattr(first.builder.notifications, "flush") else None

    second = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    events: list = []
    second.event_bus.subscribe("secrets:expiring", lambda e: events.append(e.data))
    with TestClient(second.app) as c:
        async def check():
            await until(lambda: second.builder.secrets is not None)
            note = second.builder.notifications.get("secret.expiry:prod/db")
            assert (note["kind"], note["severity"], note["requiredPermission"], note["data"]) == ("secret", "error", "secrets:admin", {"name": "prod/db", "status": "expired"})
            assert second.builder.notifications.get("secret.expiry:prod/api")["data"]["status"] == "due_soon"
            health = next(x for x in second.builder.service_health.state() if x["id"] == "secrets-expiry")
            assert (health["state"], health["lastError"]) == ("failing", "1 secret expired, 1 due soon")
            assert "expired-value-1" not in json.dumps([note, second.builder.service_health.state()])
            # The same state after a restart: no event
            await asyncio.sleep(0.15)
            assert events == []
            t = second.builder.secrets
            await t.put("prod/api", CliSecretPut(expires_at=iso(-DAY)))
            await until(lambda: len(events) == 1)
            assert (events[0]["name"], events[0]["status"]) == ("prod/api", "expired") and isinstance(events[0]["at"], str)
            await t.put("prod/db", CliSecretPut(expires_at=None))
            await t.put("prod/api", CliSecretPut(expires_at=None))
            await until(lambda: not any(x["id"] == "secrets-expiry" for x in second.builder.service_health.state()))
            assert second.builder.notifications.get("secret.expiry:prod/db") is None
            assert second.builder.notifications.get("secret.expiry:prod/api") is None

        c.portal.call(check)


def test_use_is_counted_per_consumer_a_flow_read_as_flow_a_plugin_view_as_plugin_id(tmp_path):
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
    with TestClient(cli.app) as c:
        s = cli.builder.secrets
        c.portal.call(lambda: s.set("shared/token", "token-value-123"))
        flow_secrets = cli.builder.plugin_services.get("flows.secrets")
        assert flow_secrets.get("shared/token") == "token-value-123"
        assert flow_secrets.get("nothing") is None
        assert [u["consumer"] for u in s.usage_of("shared/token")] == ["flow"]
        s.scoped("weather").get_sync("shared/token")
        assert sorted(u["consumer"] for u in s.usage_of("shared/token")) == ["flow", "plugin:weather"]
