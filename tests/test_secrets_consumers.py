"""A use is counted with its consumer (``setting:<provider>/<section>/<key>``, ``flow:<id>``), the audit part of the activity reads the users plugin's audit
(no ``set_config_audit_store`` needed) with the filter in the store query, and the expiry notification links to the Secrets tab."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_expiry_monitor import SecretExpiryMonitor
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_settings import create_config_secret_resolver
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli.secrets.secret_usage import SecretUsageStore
from qodalis_cli_server_abstractions import CliSecretPut
from qodalis_cli_server_abstractions.config import CliConfigSecretContext

from .command_helpers import V1, add_users, protect


class Log:
    def debug(self, *a) -> None: ...

    info = warning = error = debug


def bearer(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


def make(tmp_path, **more):
    usage = SecretUsageStore(file=False)
    secrets = CliSecrets(
        store=JsonFileSecretStore(str(tmp_path / "secrets.json")),
        keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([1]) * 32).hex()}, str(tmp_path), allow_generated=False),
        logger=Log(), usage=usage, **more,
    )
    return secrets, usage


class TestAUseIsCountedWithItsConsumer:
    def test_a_settings_read_is_counted_as_setting_provider_section_key_a_probe_counts_nothing_the_old_call_keeps_working_as_setting(self, tmp_path):
        async def go():
            secrets, usage = make(tmp_path)
            await secrets.start()
            await secrets.set("shared-key", "shared-value-1")
            resolver = create_config_secret_resolver(secrets)
            assert resolver.resolve("secret://shared-key", CliConfigSecretContext(provider="weather", section="api", key="apiKey")) == "shared-value-1"
            assert [r["consumer"] for r in usage.consumers("shared-key")] == ["setting:weather/api/apiKey"]
            assert resolver.resolve("secret://shared-key", CliConfigSecretContext(provider="weather", section="api", key="apiKey", probe=True)) == "shared-value-1"
            assert usage.consumers("shared-key")[0]["count"] == 1
            assert resolver.resolve("secret://shared-key") == "shared-value-1"
            assert sorted(r["consumer"] for r in usage.consumers("shared-key")) == ["setting", "setting:weather/api/apiKey"]
            secrets.stop()

        asyncio.run(go())

    def test_the_flows_secrets_service_counts_flow_id_for_a_flow_and_plain_flow_for_the_old_call_without_one(self, tmp_path):
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        with TestClient(cli.app) as c:
            c.portal.call(lambda: cli.builder.secrets.set("api-key", "flow-key-value-1"))
            service = cli.builder.plugin_services.get("flows.secrets")
            assert service.get("api-key", {"id": "f-1", "name": "nightly"}) == "flow-key-value-1"
            assert service.get("api-key") == "flow-key-value-1"
            assert sorted(r["consumer"] for r in cli.builder.secrets.usage_of("api-key")) == ["flow", "flow:f-1"]

    def test_a_flow_run_reads_a_secret_with_the_id_and_name_of_its_flow(self):
        from qodalis_cli_flows.secrets import SecretMasker, create_secret_resolver

        seen: list = []

        class Service:
            def get(self, name, flow=None):
                seen.append((name, flow))
                return "v-" + name

        resolve = create_secret_resolver(env={}, service=Service())
        masker = SecretMasker()
        reader = masker.reader(resolve, {"id": "f-9", "name": "nightly"})
        assert reader.get("api") == "v-api"
        assert seen == [("api", {"id": "f-9", "name": "nightly"})]
        assert resolve("plain") == "v-plain"
        assert seen[-1] == ("plain", None)


class TestTheExpiryNotification:
    def test_links_to_the_secrets_tab_of_the_system_page_filtered_by_the_status(self, tmp_path):
        async def go():
            clock = time.mktime((2026, 12, 28, 12, 0, 0, 0, 0, 0)) * 1000
            import calendar

            clock = calendar.timegm((2026, 12, 28, 12, 0, 0)) * 1000
            secrets, _ = make(tmp_path, now=lambda: clock)
            await secrets.start()
            await secrets.put("old", CliSecretPut(value="old-value-111", expires_at="2026-12-01T00:00:00Z"))
            await secrets.put("soon", CliSecretPut(value="soon-value-11", expires_at="2026-12-30T00:00:00Z"))
            notes: list = []

            class Notes:
                def get(self, key):
                    return None

                def notify(self, n):
                    notes.append(n)

                def resolve_missing(self, prefix, keep):
                    return None

            SecretExpiryMonitor(secrets, Notes(), lambda e: None, now=lambda: clock).check()
            assert sorted([n["data"]["name"], n["link"]] for n in notes) == [["old", "/system/secrets?status=expired"], ["soon", "/system/secrets?status=due_soon"]]
            secrets.stop()

        asyncio.run(go())


class TestTheActivityReadsTheUsersPluginAudit:
    def rig(self, tmp_path, with_store: bool):
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        queries: list = []
        if with_store:
            audit: list = []

            class Store:
                async def log(self, e):
                    audit.append(e)

                async def get_entries(self, o=None):
                    queries.append(o)
                    q = (getattr(o, "q", None) or "").lower()
                    return [e for e in reversed(audit) if not q or q in repr(e.to_dict()).lower()]

            cli.builder.set_config_audit_store(Store())
        protect(cli)
        return cli, queries

    def tokens(self, client):
        return add_users(client, {"writer": ["secrets:read", "secrets:write", "commands:execute"]})

    def test_on_a_server_whose_audit_goes_to_the_users_plugin_the_audit_entries_of_a_secret_are_listed(self, tmp_path):
        cli, _ = self.rig(tmp_path, False)
        with TestClient(cli.app) as c:
            t = self.tokens(c)
            assert c.put(f"{V1}/secrets/prod/db", headers=bearer(t["writer"]), json={"value": "db-value-12345"}).status_code == 201
            assert c.put(f"{V1}/secrets/prod/db", headers=bearer(t["writer"]), json={"value": "db-value-67890"}).status_code == 200
            assert c.put(f"{V1}/secrets/prod/other", headers=bearer(t["writer"]), json={"value": "other-value-1"}).status_code == 201
            res = c.get(f"{V1}/secrets/prod/db/-/activity?kind=audit", headers=bearer(t["writer"]))
            assert res.status_code == 200
            body = res.json()
            assert sorted(i["event"] for i in body["items"]) == ["secrets.create", "secrets.set"]
            assert all(i["details"] == "prod/db" for i in body["items"])
            assert "db-value" not in res.text

    def test_the_filter_goes_to_the_store_query_q_in_bounded_pages_never_the_whole_log(self, tmp_path):
        cli, queries = self.rig(tmp_path, True)
        with TestClient(cli.app) as c:
            t = self.tokens(c)
            assert c.put(f"{V1}/secrets/prod/db", headers=bearer(t["writer"]), json={"value": "db-value-12345"}).status_code == 201
            assert c.get(f"{V1}/secrets/prod/db/-/activity?kind=audit", headers=bearer(t["writer"])).status_code == 200
            assert queries
            for q in queries:
                # the secret, and the folders above it (their rule changes are part of its activity)
                assert q.q in ("prod/db", "prod")
                assert isinstance(q.limit, int) and q.limit <= 500
