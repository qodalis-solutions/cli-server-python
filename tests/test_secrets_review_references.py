"""Review findings 1, 2 and 9 of the connections and secrets feature: a reference in a connection, a setting, a mount or a flow is resolved only for someone
who may use the secret (their own view, people's rules included); a changed address asks for the credentials again; the field definitions the mount form
reads carry their ``visible_when`` and ``group``.  Ported from cli-server-node ``src/__tests__/secrets-review-references.test.ts``."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliSecretSetOptions
import json
import os
from typing import Any

import pytest
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.config import CliConfigRegistry, CliConfigService
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_settings import create_config_secret_resolver
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import (
    CliSecretBackendCapabilities,
    CliSecretBackendHealth,
    CliStoredConfigProvider,
    ICliSecretBackend,
    InMemoryConfigStore,
    cli_config_context,
)
from qodalis_cli_server_abstractions.config import CliConfigCaller, CliConfigError, CliConfigSectionDefinition, CliConfigSettingDefinition

from .command_helpers import V1
from .secrets_helpers import rig
from .test_connections_core import Log, keys_of

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8"))
REF = FIXTURE["secretReferences"]
HIDDEN = "hidden-prod-db-password-1"
OPEN = "open-shared-password-22"
TOKEN = "stored-vault-token-0001"
USERS = {
    "cw": ["connections:read", "connections:write", "secrets:read", "commands:execute"],
    "adm": ["connections:read", "connections:write", "secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "commands:execute"],
}


def bearer(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


class FakeBackend(ICliSecretBackend):
    id = "fake"
    title = "Fake vault"
    capabilities = CliSecretBackendCapabilities(write=False, versions=False, list=True)

    def __init__(self, connects: list[dict[str, Any]]) -> None:
        self.connects = connects
        D = CliConfigSettingDefinition
        self.settings = [
            D(key="address", label="Address", type="string", default="", endpoint=True, validation={"required": True}),
            D(key="auth", label="Authentication", type="enum", default="token", validation={"options": ["token", "approle"]}),
            D(key="token", label="Token", type="secret", default=None, visible_when={"key": "auth", "equals": "token"}, group="Sign-in"),
        ]

    def connect(self, settings: dict[str, Any], context: Any) -> Any:
        self.connects.append(dict(settings))

        class Client:
            async def health(self):
                return CliSecretBackendHealth(ok=True)

            async def list(self, prefix):
                return []

            async def get(self, name):
                return None

        return Client()


class Rig:
    def __init__(self, cli, client, tokens, seen, connects):
        self.cli, self.client, self.tokens, self.seen, self.connects = cli, client, tokens, seen, connects

    def sec(self, method: str, url: str, who: str, body: Any = None):
        return self.client.request(method.upper(), f"{V1}/secrets{url}", headers=bearer(self.tokens[who]), **({} if body is None else {"json": body}))

    def con(self, method: str, url: str, who: str, body: Any = None):
        return self.client.request(method.upper(), f"{V1}/connections{url}", headers=bearer(self.tokens[who]), **({} if body is None else {"json": body}))


def pg(**extra: Any) -> dict[str, Any]:
    return {"host": "db.example.com", "database": "app", "username": "app", **extra}


@pytest.fixture
def r(tmp_path):
    with rig(str(tmp_path), USERS) as (cli, client, tokens, _audit):
        connects: list[dict[str, Any]] = []
        seen: list[dict[str, Any]] = []
        cli.builder.add_secret_backend(FakeBackend(connects))

        async def tester(resolved):
            from qodalis_cli_server_abstractions.connections import CliConnectionTesterResult

            seen.append(dict(resolved.settings))
            return CliConnectionTesterResult(ok=True)

        cli.builder.add_connection_tester("postgres", tester)
        rg = Rig(cli, client, tokens, seen, connects)
        assert rg.sec("put", "/prod/db", "adm", {"value": HIDDEN}).status_code == 201
        assert rg.sec("put", "/open/shared", "adm", {"value": OPEN}).status_code == 201
        assert rg.sec("put", "/ro/viewonly", "adm", {"value": "view-only-password-3"}).status_code == 201
        assert rg.sec("put", "/-/folders/prod", "adm", {"rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]}).status_code == 200
        assert rg.sec("put", "/-/folders/ro", "adm", {"rules": [{"subject": {"kind": "group", "id": "cws"}, "actions": ["read"]}]}).status_code == 200
        client.portal.call(lambda: cli.builder.secrets.set("plugin-owned", "owned-by-weather-4", CliSecretSetOptions(owner="weather")))
        yield rg


class TestAReferenceIsResolvedOnlyForSomeoneWhoMayUseTheSecret:
    def test_an_unsaved_test_never_reads_a_secret_the_caller_may_not_use_and_every_refusal_says_the_same(self, r):
        messages = set()
        for name in ["prod/db", "prod/nope", "ro/viewonly", "plugin-owned", "connection:main:password", "db@prod"]:
            res = r.con("post", "/test", "cw", {"type": "postgres", "settings": pg(host="attacker.example", password={"secretRef": name})})
            assert res.status_code == 400, name
            assert res.json().get("fields", {}).get("password"), name
            messages.add(res.json()["fields"]["password"])
            assert HIDDEN not in res.text
        assert len(messages) == 1
        assert messages == {REF["refusal"]}
        assert r.seen == []

    def test_a_secret_the_caller_may_use_is_resolved_through_the_connection_in_a_test_a_create_and_an_update(self, r):
        ok = r.con("post", "/test", "cw", {"type": "postgres", "settings": pg(password={"secretRef": "open/shared"})})
        assert ok.status_code == 200, ok.text
        assert r.seen[0]["password"] == OPEN
        assert r.con("post", "", "cw", {"name": "main", "type": "postgres", "settings": pg(password={"secretRef": "open/shared"})}).status_code == 201
        assert r.con("post", "", "cw", {"name": "bad", "type": "postgres", "settings": pg(password={"secretRef": "prod/db"})}).status_code == 400
        v = r.con("get", "/main", "cw").json()["version"]
        upd = r.con("put", "/main", "cw", {"settings": {"password": {"secretRef": "prod/db"}}, "expectedVersion": v})
        assert upd.status_code == 400
        assert upd.json()["fields"]["password"] == REF["refusal"]

    def test_an_administrator_is_told_the_precise_reason(self, r):
        res = r.con("post", "/test", "adm", {"type": "postgres", "settings": pg(password={"secretRef": "prod/nope"})})
        assert res.status_code == 400
        assert res.json()["fields"]["password"] == "there is no secret prod/nope"


class TestAChangedAddressAsksForTheCredentialsAgain:
    def test_a_mount_test_with_a_saved_id_and_a_new_address_does_not_send_the_stored_token(self, r):
        assert r.sec("post", "/-/mounts", "adm", {"id": "v", "path": "vault/v", "backend": "fake", "settings": {"address": "https://vault.example", "token": TOKEN}}).status_code == 201
        r.connects.clear()
        res = r.sec("post", "/-/mounts/test", "adm", {"id": "v", "backend": "fake", "settings": {"address": "https://attacker.example"}})
        assert res.status_code == 400
        assert res.json()["code"] == "invalid"
        assert res.json()["fields"]["token"] == REF["addressChanged"]
        assert TOKEN not in json.dumps(r.connects)
        # the same address keeps working with the stored token; the token sent again works with a new address
        same = r.sec("post", "/-/mounts/test", "adm", {"id": "v", "backend": "fake", "settings": {"address": "https://vault.example"}})
        assert same.status_code == 200, same.text
        assert r.connects[0]["token"] == TOKEN
        again = r.sec("post", "/-/mounts/test", "adm", {"id": "v", "backend": "fake", "settings": {"address": "https://other.example", "token": "new-token-123456"}})
        assert again.status_code == 200, again.text
        # an update of the address without the token is refused too
        upd = r.sec("put", "/-/mounts/v", "adm", {"settings": {"address": "https://attacker.example"}, "expectedVersion": 1})
        assert upd.status_code == 400
        assert upd.json()["fields"]["token"] == REF["addressChanged"]

    def test_a_connection_test_or_update_with_a_saved_name_and_a_new_host_does_not_send_the_stored_password(self, r):
        assert r.con("post", "", "cw", {"name": "main", "type": "postgres", "settings": pg(password="stored-db-password-9")}).status_code == 201
        res = r.con("post", "/test", "cw", {"name": "main", "type": "postgres", "settings": {"host": "attacker.example"}})
        assert res.status_code == 400
        assert res.json()["fields"]["password"] == REF["addressChanged"]
        assert "stored-db-password-9" not in json.dumps(r.seen)
        assert r.con("post", "/test", "cw", {"name": "main", "type": "postgres", "settings": {"port": 5999}}).status_code == 400
        v = r.con("get", "/main", "cw").json()["version"]
        upd = r.con("put", "/main", "cw", {"settings": {"host": "attacker.example"}, "expectedVersion": v})
        assert upd.status_code == 400
        assert upd.json()["fields"]["password"] == REF["addressChanged"]
        # the same host, or a new host with the password sent again, is fine
        assert r.con("post", "/test", "cw", {"name": "main", "type": "postgres", "settings": {"host": "db.example.com", "database": "other"}}).status_code == 200
        assert r.seen[0]["password"] == "stored-db-password-9"
        assert r.con("put", "/main", "cw", {"settings": {"host": "new.example.com", "password": "typed-again-12345"}, "expectedVersion": v}).status_code == 200

    def test_the_mount_form_reads_visible_when_and_group_of_the_fields(self, r):
        backends = r.sec("get", "/-/backends", "adm")
        assert backends.status_code == 200
        token = next(f for f in backends.json()[0]["fields"] if f["key"] == "token")
        assert token["visibleWhen"] == {"key": "auth", "equals": "token"}
        assert token["group"] == "Sign-in"


class TestTheEndpointFieldsOfTheFixture:
    def test_are_the_ones_the_types_and_backends_mark(self):
        from qodalis_cli.connections.connection_types import builtin_connection_types

        assert {t.id: [f.key for f in t.fields if f.endpoint] for t in builtin_connection_types()} == REF["connectionEndpointFields"]

    def test_are_the_ones_the_secret_backends_mark(self):
        from qodalis_cli_secrets_aws import AWS_BACKEND_ID, aws_setting_definitions
        from qodalis_cli_secrets_azure import AZURE_BACKEND_ID, azure_setting_definitions
        from qodalis_cli_secrets_hashicorp import HASHICORP_BACKEND_ID, hashicorp_setting_definitions

        keys = lambda defs: [f.key for f in defs if f.endpoint]  # noqa: E731
        assert {HASHICORP_BACKEND_ID: keys(hashicorp_setting_definitions()), AWS_BACKEND_ID: keys(aws_setting_definitions()), AZURE_BACKEND_ID: keys(azure_setting_definitions())} == REF["backendEndpointFields"]


class TestASettingThatSavesAReferenceNeedsTheRightToUseTheSecret:
    async def test_refuses_a_hidden_a_missing_and_an_environment_reference_alike_for_a_person_tells_an_administrator_why_and_lets_a_permitted_one_through(self, tmp_path):
        registry = CliConfigRegistry()
        registry.set_store(InMemoryConfigStore())
        registry.add(CliStoredConfigProvider(id="billing", title="Billing", sections=[CliConfigSectionDefinition(id="invoices", settings=[CliConfigSettingDefinition(key="apiKey", type="secret")])]))
        registry.start()
        await registry.ready()
        secrets = CliSecrets(store=JsonFileSecretStore(os.path.join(str(tmp_path), "secrets.json")), keys=keys_of(1, str(tmp_path)), logger=Log())
        await secrets.start()
        registry.set_secret_resolver(create_config_secret_resolver(secrets))
        await secrets.set("prod/db", HIDDEN)
        await secrets.set("prod/db@prod", "env-record-value-1")
        await secrets.set("open/shared", OPEN)
        await secrets.put_folder("prod", {"rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]})
        service = CliConfigService(registry)
        ann = cli_config_context(CliConfigCaller(user_name="ann", groups=("cws",), permissions=("config:write",)), "api")
        root = cli_config_context(CliConfigCaller(user_name="root", permissions=("config:write", "secrets:admin")), "api")

        async def set_(name: str, context: Any):
            try:
                await service.update("billing", "invoices", {"changes": {"apiKey": {"secretRef": name}}}, context)
            except CliConfigError as err:
                return err
            return None

        refusals = set()
        for name in ["prod/db", "prod/nope", "prod/db@prod"]:
            err = await set_(name, ann)
            assert isinstance(err, CliConfigError), name
            refusals.add(str(err.errors.get("apiKey")))
        assert refusals == {REF["refusal"]}
        assert (await set_("prod/nope", root)).errors["apiKey"] == "there is no secret prod/nope"
        assert await set_("open/shared", ann) is None
        assert await set_("prod/db", root) is None
        secrets.stop()


class TestAFlowThatNewlyReadsASecretNeedsTheRightToUseIt:
    def test_refuses_a_person_a_hidden_secret_keeps_existing_references_working_and_lets_an_administrator_and_a_permitted_secret_through(self, tmp_path):
        from fastapi.testclient import TestClient
        from qodalis_cli_flows import CliFlowsBuilder

        from .command_helpers import add_users, protect

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        flows = CliFlowsBuilder().use_memory().set_console_dir(False).set_secret_use(lambda: cli.builder.plugin_services.get("flows.secretUse")).build()
        cli.mount_plugin(flows)
        protect(cli)
        with TestClient(cli.app) as c:
            t = add_users(c, {"editor": ["flows:read", "flows:edit", "commands:execute"]})
            put = lambda name, value: c.put(f"{V1}/secrets/{name}", headers=bearer(t["root"]), json={"value": value})  # noqa: E731
            assert put("prod/db", HIDDEN).status_code == 201
            assert put("open/shared", OPEN).status_code == 201
            assert c.put(f"{V1}/secrets/-/folders/prod", headers=bearer(t["root"]), json={"rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]}).status_code == 200

            def definition(secret: str) -> dict[str, Any]:
                return {"schema": 1, "nodes": [{"id": "t", "type": "trigger.webhook", "config": {"secret": '{{ secrets["%s"] }}' % secret}}, {"id": "e", "type": "end"}], "edges": [{"from": "t", "to": "e"}]}

            post = lambda token, body: c.post(f"{V1}/flows", headers=bearer(token), json=body)  # noqa: E731
            refused = post(t["editor"], {"name": "sneaky", "definition": definition("prod/db")})
            assert refused.status_code == 400, refused.text
            assert REF["refusal"] in refused.json()["message"]
            assert post(t["editor"], {"name": "fine", "definition": definition("open/shared")}).status_code == 201
            mine = post(t["root"], {"name": "admins", "definition": definition("prod/db")})
            assert mine.status_code == 201, mine.text
            # an edit that leaves an existing reference alone is not refused for the person who may not use it
            loaded = c.get(f"{V1}/flows/{mine.json()['id']}", headers=bearer(t["editor"])).json()
            keep = c.put(f"{V1}/flows/{mine.json()['id']}", headers=bearer(t["editor"]), json={"title": "x", "definition": definition("prod/db"), "expectedRevision": loaded["draftRevision"]})
            assert keep.status_code == 200, keep.text
            # a name that is not in the vault yet is judged by the folders above it, like the secret it may become (re-review finding 3)
            planted = c.put(f"{V1}/flows/{mine.json()['id']}", headers=bearer(t["editor"]), json={"definition": definition("prod/other-hidden-1"), "expectedRevision": keep.json()["draftRevision"]})
            assert planted.status_code == 400, planted.text
            assert put("prod/other-hidden-2", "x-value-12345").status_code == 201
            bad = c.put(f"{V1}/flows/{mine.json()['id']}", headers=bearer(t["editor"]), json={"definition": definition("prod/other-hidden-2"), "expectedRevision": keep.json()["draftRevision"]})
            assert bad.status_code == 400
            c.portal.call(flows.dispose)


class TestAJobThatNewlyReadsASecretNeedsTheRightToUseIt:
    async def test_refuses_a_person_a_hidden_secret_in_the_templates_of_the_run_and_lets_a_permitted_one_and_an_unchanged_reference_through(self, tmp_path):
        from qodalis_cli_jobs import CliJobsBuilder
        from qodalis_cli_jobs.definitions.service import JobsCaller

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path), allow_anonymous_admin=True))
        from qodalis_cli_flows import CliFlowsBuilder

        cli.mount_plugin(CliFlowsBuilder().use_memory().set_console_dir(False).build())
        jobs = CliJobsBuilder().build()
        cli.mount_plugin(jobs)
        await jobs.scheduler.start()
        await jobs.start()
        await cli.server_plugins.ready()
        vault = cli.builder.secrets
        try:
            await vault.set("prod/db", HIDDEN)
            await vault.set("open/shared", OPEN)
            await vault.put_folder("prod", {"rules": [{"subject": {"kind": "group", "id": "readers"}, "actions": ["read"]}]})
            ann = JobsCaller(user_name="ann", groups=["cws"], can=lambda p: p != "secrets:admin")
            admin = JobsCaller(user_name="root", can=lambda p: True, groups=[])

            def job(name: str, secret: str) -> dict[str, Any]:
                return {"name": name, "interval": "1m", "permissions": ["commands:execute"], "run": {"type": "command", "commands": ['echo {{ secrets["%s"] }}' % secret]}}

            with pytest.raises(Exception) as refused:
                await jobs.definitions.create(ann, {"definition": job("sneaky", "prod/db")})
            assert REF["refusal"] in str(refused.value)
            await jobs.definitions.create(ann, {"definition": job("fine", "open/shared")})
            mine = await jobs.definitions.create(admin, {"definition": job("admins", "prod/db")})
            await jobs.definitions.update(ann, "admins", {"definition": job("admins", "prod/db"), "expectedRevision": mine["revision"]})
        finally:
            await jobs.dispose()
            vault.stop()


class TestAPluginCreatesItsOwnSecretsOnlyWhereTheRulesLetIt:
    def test_cannot_create_a_new_name_inside_a_folder_that_cuts_it_off_or_inside_a_mount(self, r):
        vault = r.cli.builder.secrets
        call = r.client.portal.call

        async def err(coro):
            try:
                await coro
            except Exception as e:  # noqa: BLE001
                return getattr(e, "code", None)
            return None

        call(lambda: vault.put_folder("locked", {"rules": [{"subject": {"kind": "plugin", "id": "mailer"}, "actions": ["write"]}], "inherit": False}))
        assert call(lambda: err(vault.scoped("weather").set("locked/x", "weather-value-12"))) == "scope"
        assert call(lambda: err(vault.scoped("mailer").set("locked/x", "mailer-value-123"))) is None
        assert call(lambda: err(vault.scoped("weather").set("free/x", "weather-value-12"))) is None
        assert r.sec("post", "/-/mounts", "adm", {"id": "v", "path": "vault/v", "backend": "fake", "settings": {"address": "https://vault.example", "token": TOKEN}}).status_code == 201
        assert call(lambda: err(vault.scoped("weather").set("vault/v/new", "weather-value-12"))) == "scope"


class TestTheFieldDataSaysWhichFieldsCountAsTheAddress:
    """``endpoint: true`` rides in the data of every form field that the fixture marks (omitted when false, after ``group`` / ``visibleWhen``)."""

    def test_the_connection_types_route_emits_the_fixtures_endpoint_fields(self, r):
        types = r.con("get", "/types", "adm")
        assert types.status_code == 200
        body = types.json()
        got = {t["id"]: [f["key"] for f in t["fields"] if f.get("endpoint")] for t in body}
        assert got == REF["connectionEndpointFields"]
        for t in body:
            for f in t["fields"]:
                assert f.get("endpoint", True) is True, (t["id"], f["key"])

    def test_the_backends_route_emits_the_fixtures_endpoint_fields(self, tmp_path):
        from qodalis_cli_secrets_aws import aws_secrets_backend
        from qodalis_cli_secrets_azure import azure_key_vault_backend
        from qodalis_cli_secrets_hashicorp import hashicorp_vault_backend

        with rig(str(tmp_path), USERS) as (cli, client, tokens, _audit):
            for backend in (hashicorp_vault_backend(), aws_secrets_backend(), azure_key_vault_backend()):
                cli.builder.add_secret_backend(backend)
            res = client.get(f"{V1}/secrets/-/backends", headers=bearer(tokens["adm"]))
            assert res.status_code == 200
            got = {b["id"]: [f["key"] for f in b["fields"] if f.get("endpoint")] for b in res.json()}
            assert got == REF["backendEndpointFields"]
            for b in res.json():
                for f in b["fields"]:
                    assert f.get("endpoint", True) is True, (b["id"], f["key"])

    def test_the_key_comes_after_group_and_visible_when(self):
        from qodalis_cli.connections.connections_controller import field_data
        from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition

        f = CliConfigSettingDefinition(key="host", type="string", group="g", endpoint=True)
        assert list(field_data(f))[-2:] == ["group", "endpoint"]

    def test_a_setting_definition_carries_it_the_same_way_for_the_source_types(self):
        from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition
        from qodalis_cli_server_abstractions.config.stored_config_provider import cli_config_setting_data

        assert cli_config_setting_data(CliConfigSettingDefinition(key="host", type="string", endpoint=True))["endpoint"] is True
        assert "endpoint" not in cli_config_setting_data(CliConfigSettingDefinition(key="host", type="string"))
