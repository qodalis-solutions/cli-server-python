"""The Azure Key Vault backend (spec 1b.8) against a fake Entra sign-in and a fake vault: client credentials with a cached and renewed token, pages,
versions, writes and every way the services fail.  Ported from cli-server-node ``src/__tests__/secrets-azure.test.ts``."""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, unquote

import pytest
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_secrets_azure import AZURE_BACKEND_ID, azure_key_vault_backend, azure_setting_definitions
from qodalis_cli_server_abstractions import CliSecretBackendContext

from .fake_http import FakeHttp

TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
CLIENT_SECRET = "client~secret.value-0123456789"


def iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Fake:
    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.tokens: dict[str, float] = {}
        self.now = 5_000_000.0
        self.state = {"logins": 0, "expires_in": 3600, "page_size": 25, "non_json": False, "status": None, "leak": False, "deny_login": False}
        self.http = FakeHttp(self.handle)

    @property
    def url(self) -> str:
        return self.http.url

    def close(self) -> None:
        self.http.close()

    def add(self, name: str, value: str, versions: int = 1, **extra) -> None:
        lst = []
        for i in range(1, versions + 1):
            lst.append({"id": f"ver{i}", "value": value if i == versions else f"old-{i}", "created": 1_800_000_000 + i, **(extra if i == versions else {})})
        self.items[name] = {"versions": lst}

    def bundle(self, name: str, v: dict) -> dict:
        attrs = {"enabled": v.get("enabled", True) is not False, "created": v["created"], "updated": v["created"], **({"exp": v["exp"]} if v.get("exp") else {})}
        return {"id": f"{self.url}/secrets/{name}/{v['id']}", "value": v["value"], **({"contentType": v["contentType"]} if v.get("contentType") else {}), "attributes": attrs}

    def handle(self, method, path, query, headers, raw):
        st = self.state
        if st["non_json"]:
            return 200, "<html>proxy</html>", "text/html"
        if path == f"/{TENANT}/oauth2/v2.0/token":
            form = {k: v[0] for k, v in parse_qs(raw).items()}
            if st["deny_login"] or form.get("client_secret") != CLIENT_SECRET or form.get("client_id") != CLIENT or form.get("grant_type") != "client_credentials":
                return 401, {"error": "invalid_client", "error_description": f"AADSTS7000215: Invalid client secret provided {form.get('client_secret')}.\r\nTrace ID: x"}, None
            st["logins"] += 1
            token = f"eyJ.token-{st['logins']}.signature-part"
            self.tokens[token] = self.now + st["expires_in"] * 1000
            return 200, {"access_token": token, "expires_in": st["expires_in"], "token_type": "Bearer"}, None
        bearer = re.sub(r"^Bearer ", "", {k.lower(): v for k, v in headers.items()}.get("authorization", ""))
        expires = self.tokens.get(bearer)
        if expires is None or expires <= self.now:
            return 401, {"error": {"code": "Unauthorized", "message": "Bearer token invalid or expired"}}, None
        if st["status"]:
            return st["status"], ({"error": {"code": "InternalError", "message": f"boom {bearer}"}} if st["leak"] else {}), None
        if query.get("api-version") != "7.4":
            return 400, {"error": {"code": "BadParameter", "message": "api-version"}}, None
        last = lambda i: i["versions"][-1]  # noqa: E731
        if path == "/secrets" and method == "GET":
            names = sorted(n for n, i in self.items.items() if not i.get("deleted"))
            start = int(query.get("$skiptoken", 0))
            page = names[start:start + st["page_size"]]
            return 200, {"value": [{"id": f"{self.url}/secrets/{n}", "attributes": {"enabled": last(self.items[n]).get("enabled", True) is not False}} for n in page],
                         **({"nextLink": f"{self.url}/secrets?api-version=7.4&$skiptoken={start + st['page_size']}"} if start + st["page_size"] < len(names) else {})}, None
        m = re.match(r"^/secrets/([^/]+)(?:/([^/]+))?$", path)
        if m:
            name = unquote(m.group(1))
            item = self.items.get(name)
            live = item if item and not item.get("deleted") else None
            if m.group(2) == "versions":
                if not live:
                    return 404, {"error": {"code": "SecretNotFound", "message": "x"}}, None
                return 200, {"value": [{"id": f"{self.url}/secrets/{name}/{v['id']}", "attributes": {"created": v["created"]}} for v in live["versions"]]}, None
            if method == "PUT":
                body = json.loads(raw)
                entry = self.items.setdefault(name, {"versions": []})
                entry["deleted"] = False
                entry["versions"].append({"id": f"ver{len(entry['versions']) + 1}", "value": body["value"], "contentType": body.get("contentType"), "created": 1_800_000_000 + len(entry["versions"])})
                return 200, self.bundle(name, last(entry)), None
            if method == "DELETE":
                if not live:
                    return 404, {"error": {"code": "SecretNotFound", "message": "x"}}, None
                live["deleted"] = True
                return 200, {}, None
            if not live:
                return 404, {"error": {"code": "SecretNotFound", "message": "A secret with (name/id) was not found in this key vault."}}, None
            v = next((x for x in live["versions"] if x["id"] == m.group(2)), None) if m.group(2) else last(live)
            return (200, self.bundle(name, v), None) if v else (404, {"error": {"code": "SecretNotFound", "message": "version"}}, None)
        return 404, {"error": {"code": "NotFound", "message": "x"}}, None


@pytest.fixture
def fake():
    made: list[Fake] = []

    def make() -> Fake:
        f = Fake()
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def context(**over) -> CliSecretBackendContext:
    return CliSecretBackendContext(**{"mount": "az", "read_only": False, "timeout_ms": 2000, **over})


def connect(f: Fake, settings: dict | None = None, ctx: dict | None = None):
    s = {"vaultUrl": f.url, "authorityHost": f.url, "tenantId": TENANT, "clientId": CLIENT, "clientSecret": CLIENT_SECRET, **(settings or {})}
    return azure_key_vault_backend(now=lambda: f.now).connect(s, context(**(ctx or {})))


class TestTheAzureKeyVaultBackend:
    def test_describes_itself_an_id_a_form_with_hints_what_it_can_do(self):
        backend = azure_key_vault_backend()
        assert backend.id == AZURE_BACKEND_ID == "azure-key-vault"
        assert backend.capabilities.to_dict() == {"write": True, "versions": True, "list": True}
        by = {s.key: s for s in backend.settings}
        assert list(by) == ["vaultUrl", "tenantId", "clientId", "clientSecret", "separator", "authorityHost", "scope"]
        assert by["clientSecret"].type == "secret" and by["vaultUrl"].validation.required is True
        assert "vault.azure.net" in by["vaultUrl"].placeholder and by["authorityHost"].advanced is True
        assert [s.key for s in azure_setting_definitions()] == list(by)

    def test_refuses_settings_it_cannot_use_with_no_secret_in_the_message(self):
        backend = azure_key_vault_backend()
        ok = {"vaultUrl": "https://v.vault.azure.net", "tenantId": TENANT, "clientId": CLIENT, "clientSecret": CLIENT_SECRET}
        for change, pattern in [({"vaultUrl": ""}, "vaultUrl"), ({"vaultUrl": "not a url"}, "vaultUrl"), ({"vaultUrl": "ftp://x"}, "https"), ({"tenantId": ""}, "tenantId"),
                                ({"clientId": ""}, "clientId"), ({"clientSecret": ""}, "clientSecret"), ({"separator": "/"}, "separator")]:
            with pytest.raises(Exception, match=pattern):
                backend.connect({**ok, **change}, context())
        for bad in ({**ok, "vaultUrl": "ftp://x"}, {**ok, "tenantId": "bad tenant"}):
            with pytest.raises(Exception) as e:
                backend.connect(bad, context())
            assert CLIENT_SECRET not in str(e.value)

    async def test_health_signs_in_and_lists_one_secret_a_wrong_client_secret_is_told_apart_and_never_echoed(self, fake):
        f = fake()
        health = await connect(f).health()
        assert health.ok is True and health.message is None
        wrong = await connect(f, {"clientSecret": "wrong-client-secret-12345"}).health()
        assert wrong.ok is False and "sign-in" in wrong.message and "AADSTS7000215" in wrong.message
        assert "wrong-client-secret-12345" not in wrong.message and "Trace ID" not in wrong.message

    async def test_lists_in_pages_names_with_the_separator_become_folders_disabled_secrets_are_left_out_json_content_becomes_keyvalue_expiry_comes_along(self, fake):
        f = fake()
        f.state["page_size"] = 2
        f.add("prod--db", '{"user":"svc","password":"az-pass-1"}', contentType="application/json")
        f.add("prod--token", "plain-token-value", exp=1_900_000_000)
        f.add("prod--deep--key", "deep-value-123")
        f.add("top", "top-value-1234")
        f.add("off", "disabled-value", enabled=False)
        items = await connect(f).list("")
        assert sorted(i.name for i in items) == ["prod/db", "prod/deep/key", "prod/token", "top"]
        by = {i.name: i for i in items}
        assert (by["prod/db"].type, by["prod/db"].fields) == ("keyvalue", {"user": "svc", "password": "az-pass-1"})
        assert (by["prod/token"].type, by["prod/token"].value, by["prod/token"].expires_at) == ("text", "plain-token-value", iso(1_900_000_000))
        assert sorted(i.name for i in await connect(f).list("prod")) == ["prod/db", "prod/deep/key", "prod/token"]
        assert sorted(i.name for i in await connect(f, {"separator": ""}).list("")) == ["prod--db", "prod--deep--key", "prod--token", "top"]

    async def test_gets_one_secret_none_for_a_missing_one_versions_are_numbered_by_age_and_an_old_one_can_be_read(self, fake):
        f = fake()
        f.add("app--pass", "newest-value-3", versions=3)
        client = connect(f)
        got = await client.get("app/pass")
        assert (got.type, got.value) == ("text", "newest-value-3")
        assert await client.get("app/none") is None
        assert [(v.version, v.current or False) for v in await client.versions("app/pass")] == [(1, False), (2, False), (3, True)]
        assert (await client.get_version("app/pass", 1)).value == "old-1"
        assert await client.get_version("app/pass", 9) is None
        assert await client.versions("app/none") == []

    async def test_writes_and_deletes_a_map_as_json_with_its_content_type_a_name_key_vault_cannot_hold_is_refused_a_read_only_mount_has_no_put_or_delete(self, fake):
        f = fake()
        client = connect(f)
        await client.put("new/one", {"type": "text", "value": "created-value-1"})
        await client.put("new/two", {"type": "keyvalue", "fields": {"user": "u"}})
        assert f.items["new--one"]["versions"][0]["value"] == "created-value-1"
        two = f.items["new--two"]["versions"][0]
        assert (two["value"], two["contentType"]) == ('{"user":"u"}', "application/json")
        with pytest.raises(Exception, match="cannot be a Key Vault name"):
            await client.put("bad name_here", {"type": "text", "value": "x-value-1234"})
        assert await client.delete("new/one") is True
        assert await client.delete("new/one") is False
        read_only = connect(f, None, {"read_only": True})
        assert getattr(read_only, "put", None) is None and getattr(read_only, "delete", None) is None

    async def test_caches_the_token_renews_it_before_it_expires_and_signs_in_again_after_a_401(self, fake):
        f = fake()
        f.add("a", "abcdef123456")
        f.state["expires_in"] = 100
        client = connect(f)
        await client.list("")
        await client.list("")
        assert f.state["logins"] == 1
        f.now += 90_000
        await client.list("")
        assert f.state["logins"] == 2
        f.tokens.clear()
        assert len(await client.list("")) == 1
        assert f.state["logins"] == 3

    async def test_403_a_busy_vault_a_5xx_with_a_token_in_its_body_a_response_that_is_not_json_and_a_closed_port_are_errors_with_no_credential(self, fake):
        f = fake()
        f.add("a", "abcdef123456")
        f.state["status"] = 403
        with pytest.raises(Exception, match="refused"):
            await connect(f).list("")
        f.state["status"] = 429
        with pytest.raises(Exception, match="busy"):
            await connect(f).list("")
        f.state["status"], f.state["leak"] = 500, True
        with pytest.raises(Exception, match="500") as e:
            await connect(f).list("")
        assert "eyJ" not in str(e.value)
        f.state["status"], f.state["non_json"] = None, True
        with pytest.raises(Exception, match="not JSON"):
            await connect(f).list("")
        url = f.url
        f.close()
        with pytest.raises(Exception, match="cannot be reached") as e:
            await azure_key_vault_backend().connect({"vaultUrl": url, "authorityHost": url, "tenantId": TENANT, "clientId": CLIENT, "clientSecret": CLIENT_SECRET}, context()).list("")
        assert CLIENT_SECRET not in str(e.value)

    async def test_a_slow_server_hits_the_timeout(self, fake):
        f = fake()
        f.http.delay = 0.4
        started = time.time()
        with pytest.raises(Exception, match="timed out"):
            await connect(f, None, {"timeout_ms": 100}).list("")
        assert time.time() - started < 0.38


class TestThePluginEntry:
    async def test_registers_the_backend_on_the_server(self, tmp_path):
        from fastapi.testclient import TestClient
        from qodalis_cli_secrets_azure import plugin as entry

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        cli.builder.add_plugin(entry)
        with TestClient(cli.app):
            assert cli.builder.secret_backends["azure-key-vault"].title
