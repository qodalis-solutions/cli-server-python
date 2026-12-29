"""Re-review finding 5: the fields that say how a connection is trusted (ssl, tls, encrypt, trustServerCertificate, a CA, skipping the check) count as the
address: changing one on a saved connection asks for the credentials again.  A name with ``@`` is never resolved by a reference (the fixture's list).
Ported from cli-server-node ``src/__tests__/secrets-rereview-trust.test.ts``."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest
from qodalis_cli.config import CliConfigRegistry
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_settings import create_config_secret_resolver
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import cli_config_context
from qodalis_cli_server_abstractions.config import CliConfigCaller

from .command_helpers import V1
from .secrets_helpers import rig
from .test_connections_core import Log, keys_of

FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8"))
REF = FIXTURE["secretReferences"]
PASSWORD = "a-database-password-1"

CASES: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
    ("postgres", {"host": "db.example.com", "database": "app", "username": "app", "password": PASSWORD}, {"ssl": "require"}),
    ("mysql", {"host": "db.example.com", "database": "app", "username": "app", "password": PASSWORD}, {"ssl": "require"}),
    ("mssql", {"host": "sql.example.com", "database": "app", "username": "app", "password": PASSWORD}, {"trustServerCertificate": True}),
    ("mssql", {"host": "sql.example.com", "database": "app", "username": "app", "password": PASSWORD}, {"encrypt": False}),
    ("redis", {"host": "cache.example.com", "password": PASSWORD}, {"tls": True}),
    ("rabbitmq", {"host": "mq.example.com", "username": "app", "password": PASSWORD}, {"tls": True}),
]


@pytest.mark.parametrize("case", CASES, ids=[f"{c[0]}-{next(iter(c[2]))}" for c in CASES])
def test_changing_how_a_connection_is_trusted_asks_for_the_credentials_again(tmp_path, case):
    type_, settings, change = case
    with rig(str(tmp_path), {"cw": ["connections:read", "connections:write", "secrets:read", "commands:execute"]}) as (cli, client, tokens, _audit):
        def con(method: str, url: str, body: Any = None):
            return client.request(method.upper(), f"{V1}/connections{url}", headers={"Authorization": f"Bearer {tokens['cw']}"}, **({} if body is None else {"json": body}))

        assert con("post", "", {"name": "main", "type": type_, "settings": settings}).status_code == 201
        version = con("get", "/main").json()["version"]
        res = con("put", "/main", {"settings": change, "expectedVersion": version})
        assert res.status_code == 400, res.text
        assert res.json()["fields"]["password"] == REF["addressChanged"]
        # the same change with the credentials sent again is accepted
        again = con("put", "/main", {"settings": {**change, "password": "a-database-password-2"}, "expectedVersion": version})
        assert again.status_code == 200, again.text


async def test_a_name_with_at_is_never_resolved_by_a_reference_it_is_refused_like_a_missing_secret_and_an_administrator_hears_why(tmp_path):
    vault = CliSecrets(store=JsonFileSecretStore(os.path.join(str(tmp_path), "s.json")), keys=keys_of(1, str(tmp_path)), logger=Log())
    await vault.start()
    try:
        await vault.set("db", "a-base-value-12345")
        await vault.set("db@prod", "a-prod-value-12345")
        resolver = create_config_secret_resolver(vault)

        def person(admin: bool):
            return cli_config_context(CliConfigCaller(user_name="ann", groups=(), permissions=("secrets:admin",) if admin else ()), "api")

        for name in REF["atIsUnresolved"]:
            assert resolver.check(name, person(False)) == REF["refusal"], name
            assert resolver.check(name, person(True)) == f"there is no secret {name}", name
    finally:
        vault.stop()
