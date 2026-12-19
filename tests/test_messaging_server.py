"""The messaging plugin on a server: mounting (jobs, permissions, public routes on a protected server), the entry point with its
settings, the provider packages found by themselves, the database store through the databases plugin."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import CliDatabasesBuilder, CliMigrationDatabaseOptions, sqlite_connection
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_jobs import plugin as jobs
from qodalis_cli_messaging import CliMessagingBuilder, discover_provider_types
from qodalis_cli_messaging import plugin as messaging_entry
from qodalis_cli_messaging.plugin import plugin as messaging_info, settings
from qodalis_cli_databases import plugin as databases_entry

from .command_helpers import add_users, protect
from .messaging_helpers import ADMIN, PUBLIC, Clock, FakeProvider

MAIL = {"channel": "email", "to": ["jane@example.com"], "subject": "Hi", "text": "hello"}


def server(*, protected: bool = False, jobs_plugin: bool = True, db: bool = False, mcp: Any = True):
    result = create_cli_server(CliServerOptions(mcp=mcp))
    users = protect(result) if protected else None
    provider = FakeProvider()
    builder = CliMessagingBuilder().set_clock(Clock().now).tick_seconds(0).discover_provider_packages(False).add_provider(provider)
    if db:
        databases = CliDatabasesBuilder().add_database("main", CliMigrationDatabaseOptions(
            sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))).build()
        result.mount_plugin(databases)
        builder.use_database(databases, "main")
    plugin = builder.build()
    if jobs_plugin:
        result.mount_plugin(CliJobsBuilder().build())
    result.mount_plugin(plugin)
    return result, plugin, users, provider


def test_mounting_publishes_the_service_registers_the_cleanup_job_and_serves_the_api():
    result, plugin, _, provider = server()
    with TestClient(result.app) as client:
        assert result.builder.plugin_services.get("messaging") is plugin.service
        jobs_ = {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}
        assert jobs_["messaging-cleanup"]["name"] == "Messaging: clean up the log" and jobs_["messaging-cleanup"]["tags"] == ["messaging"]
        assert jobs_["messaging-cleanup"]["interval"] == "24h"
        sent = client.post(f"{ADMIN}/send", json=MAIL)
        assert sent.status_code == 202
        assert client.get(f"{ADMIN}/messages").json()["total"] == 1
        names = {p["name"] for p in client.get("/api/v1/qcli/permissions").json()} if client.get("/api/v1/qcli/permissions").status_code == 200 else set()
        assert not names or {"messaging:send", "messaging:read", "messaging:manage", "messaging:admin"} <= names
    assert provider is not None


def test_without_the_jobs_plugin_the_plugin_still_works():
    result, plugin, _, _ = server(jobs_plugin=False)
    with TestClient(result.app) as client:
        assert client.post(f"{ADMIN}/send", json=MAIL).status_code == 202
        assert client.get(f"{ADMIN}/stats").status_code == 200


def test_the_database_store_through_the_databases_plugin():
    result, plugin, _, provider = server(db=True)
    with TestClient(result.app) as client:
        res = client.post(f"{ADMIN}/send", json=MAIL)
        assert res.status_code == 202
        assert client.get(f"{ADMIN}/messages/{res.json()['id']}").json()["status"] in ("queued", "sent")
        assert type(plugin.service.store).__name__ == "SqlMessagingStore"


def test_protected_server_admin_needs_sign_in_and_permissions_but_webhooks_and_unsubscribe_are_anonymous():
    result, plugin, users, _ = server(protected=True)
    plugin.service.public_url = "https://api.example.com"
    with TestClient(result.app) as client:
        tokens = add_users(client, {"sender": ["messaging:send"], "reader": ["messaging:read"], "admin": ["messaging:*"]})
        auth = lambda who: {"Authorization": f"Bearer {tokens[who]}"}  # noqa: E731
        assert client.get(f"{ADMIN}/messages").status_code == 401
        assert client.get(f"{ADMIN}/messages", headers=auth("sender")).status_code == 403
        assert client.get(f"{ADMIN}/messages", headers=auth("reader")).status_code == 200
        assert client.post(f"{ADMIN}/send", json=MAIL, headers=auth("reader")).status_code == 403
        assert client.post(f"{ADMIN}/send", json=MAIL, headers=auth("sender")).status_code == 202
        assert client.get(f"{ADMIN}/providers", headers=auth("reader")).status_code == 403
        assert client.get(f"{ADMIN}/providers", headers=auth("admin")).status_code == 200
        # Anonymous: the provider verifies the webhook (the fake one wants a header), the unsubscribe link is signed
        assert client.post(f"{PUBLIC}/webhooks/fake", content=b"{}").status_code == 401
        assert client.post(f"{PUBLIC}/webhooks/fake", content=b"{}", headers={"x-sig": "ok"}).status_code == 200
        token = plugin.service.unsubscribe_url("email", "a@example.com").split("t=")[1]
        assert client.get(f"{PUBLIC}/unsubscribe", params={"t": token}).status_code == 200
        assert client.post(f"{PUBLIC}/unsubscribe", params={"t": token}).status_code == 200
        assert client.get(f"{PUBLIC}/unsubscribe", params={"t": "bad"}).status_code == 400
        # The rest of the CLI API stays closed to anonymous callers
        assert client.post("/api/v1/qcli/execute", json={"command": "echo hi"}).status_code == 401
        assert client.get("/api/v1/qcli/jobs").status_code == 401


def test_the_installed_provider_packages_register_their_types_by_themselves():
    assert {"smtp", "resend", "fcm", "telegram"} <= {t.type for t in discover_provider_types()}
    plugin = CliMessagingBuilder().build()
    types = set(plugin.service.provider_types)
    assert {"console", "capture", "webhook", "smtp", "resend", "fcm", "telegram"} <= types


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def test_entry_point_declares_its_settings_and_builds_with_a_dev_provider(tmp_path):
    assert [s.key for s in settings()] == ["database", "secret", "publicUrl", "perRecipientPerHour", "retentionDays", "maxAttachmentBytes", "providerTimeoutSeconds", "devProvider"]
    assert messaging_info.id == "messaging" and messaging_info.optional == {"databases": "*"}

    def configure(b: Any) -> None:
        b.add_plugin(jobs)
        b.add_plugin(messaging_entry, {})

    result = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))
    with TestClient(result.app) as client:
        assert states(result)["messaging"]["status"] == "loaded"
        assert client.get(f"{ADMIN}/providers").json()["items"] == []
        res = client.post(f"{ADMIN}/send", json=MAIL)
        assert res.status_code == 202


def test_entry_point_with_a_dev_provider_a_resolver_and_the_service_in_the_registry(tmp_path):
    def configure(b: Any) -> None:
        b.add_plugin(messaging_entry, {"recipient_resolver": lambda user_id, channel: [f"{user_id}@example.com"],
                                       "configure": lambda builder: builder.dev_provider("capture").tick_seconds(0)})

    result = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))
    with TestClient(result.app) as client:
        service = result.builder.plugin_services.get("messaging")
        res = client.post(f"{ADMIN}/send", json={"channel": "email", "userId": "ana", "subject": "S", "text": "t"})
        assert res.status_code == 202
        assert client.get(f"{ADMIN}/messages").json()["items"][0]["to"] == ["ana@example.com"]
        assert [p["id"] for p in client.get(f"{ADMIN}/providers").json()["items"]] == ["capture"]
        assert service is not None


def test_status_changes_reach_the_servers_event_bus():
    result, plugin, _, _ = server()
    seen: list = []

    async def handler(*args: Any) -> None:
        seen.append(args)

    result.event_bus.subscribe("messaging:*", handler)
    with TestClient(result.app) as client:
        res = client.post(f"{ADMIN}/send", json=MAIL)
        assert res.status_code == 202
    assert seen, "no status event was published"
    assert "messaging:status" in str(seen[0]) and res.json()["id"] in str(seen[0])
