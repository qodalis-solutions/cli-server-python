"""``GET /api/v1/qcli/choices/{provider}`` and the providers of the core: any signed-in caller asks, a provider with a permission answers an empty list
without it, ``connections`` / ``secrets`` / ``event-types`` / ``time-zones`` / ``permissions``.

Ported from cli-server-node ``src/__tests__/choices-in-flows.test.ts`` (the route and the core providers)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Optional

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest, cli_config_context
from qodalis_cli_server_abstractions.config.config_types import CliConfigCaller
from qodalis_cli_server_abstractions.connections import CliConnectionInput

from .command_helpers import V1, add_users, protect
from .secrets_helpers import rig

EMPTY = {"items": [], "total": 0}


def bearer(token: Optional[str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


@contextmanager
def protected_server():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=False))
    protect(cli)
    with TestClient(cli.app) as client:
        yield cli, client, add_users(client, {"ann": ["commands:execute"], "bob": ["users:read"]})


def as_(permissions: list[str]) -> Any:
    return cli_config_context(CliConfigCaller(user_name="tester", permissions=tuple(permissions)), "api")


def ask(client: TestClient, cli: Any, id_: str, permissions: list[str], params: Optional[dict] = None, q: Optional[str] = None) -> tuple[list[dict], int]:
    async def run() -> Any:
        return await cli.builder.choices.list(id_, CliConfigChoiceRequest(q=q, params=params or {}, caller=as_(permissions)))

    items, total = client.portal.call(run)
    return [i.to_dict() for i in items], total


class TestTheRoute:
    def test_any_signed_in_caller_reads_a_provider_without_a_permission_nobody_signed_in_is_refused(self):
        with protected_server() as (cli, client, tokens):
            res = client.get(f"{V1}/choices/time-zones?q=chisinau", headers=bearer(tokens["ann"]))
            assert res.status_code == 200
            assert "Europe/Chisinau" in [i["value"] for i in res.json()["items"]]
            assert res.headers["cache-control"] == "no-store"
            assert client.get(f"{V1}/choices/time-zones").status_code == 401

    def test_a_provider_with_a_permission_answers_an_empty_list_not_403_to_a_caller_without_it(self):
        with protected_server() as (cli, client, tokens):
            denied = client.get(f"{V1}/choices/groups", headers=bearer(tokens["ann"]))
            assert denied.status_code == 200 and denied.json() == EMPTY
            allowed = client.get(f"{V1}/choices/groups", headers=bearer(tokens["bob"]))
            assert "admin" in [i["value"] for i in allowed.json()["items"]]

    def test_an_unknown_provider_is_404_unknown_choice_provider_at_most_50_items_with_the_real_total(self):
        with protected_server() as (cli, client, tokens):
            missing = client.get(f"{V1}/choices/nope", headers=bearer(tokens["ann"]))
            assert missing.status_code == 404
            assert missing.json()["code"] == "unknown_choice_provider" and isinstance(missing.json()["error"], str)
            zones = client.get(f"{V1}/choices/time-zones", headers=bearer(tokens["ann"])).json()
            assert len(zones["items"]) == 50 and zones["total"] > 50
            assert all(isinstance(i["value"], str) for i in zones["items"])

    def test_an_unprotected_server_answers_every_caller_the_config_alias_still_needs_config_read(self):
        cli = create_cli_server(CliServerOptions())
        with TestClient(cli.app) as client:
            assert len(client.get(f"{V1}/choices/permissions").json()["items"]) > 5
        # the alias (the admin plugin, config:read) is covered by test_config_choices.py and answers through the same registry
        from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder

        cli = create_cli_server(CliServerOptions())
        admin = CliAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("j" * 40).build(AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder))
        cli.mount_plugin(admin)
        try:
            with TestClient(cli.app) as client:
                token = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "adminpass"}).json()["token"]
                assert client.get(f"{V1}/config/choices/time-zones?q=chisinau", headers=bearer(token)).json()["items"][0]["value"] == "Europe/Chisinau"
                assert client.get(f"{V1}/config/choices/time-zones").status_code == 401
        finally:
            admin.log_buffer.uninstall_handler()


class TestCoreProviders:
    def test_event_types_lists_the_catalog_and_the_custom_types_never_the_internal_ones_q_searches(self, tmp_path):
        with rig(str(tmp_path), {}, allow_anonymous_admin=True) as (cli, client, tokens, audit):
            body = {"type": "app:order.placed", "description": "An order", "audience": "authenticated", "schema": {"type": "object", "properties": {"id": {"type": "string"}}}}
            made = client.post(f"{V1}/events/types", headers=bearer(tokens["root"]), json=body)
            assert made.status_code == 201, made.text
            everything, _ = ask(client, cli, "event-types", ["events:read"])
            assert everything
            internal = [e.type for e in cli.event_catalog.all() if e.audience == "internal"]
            assert internal
            assert not set(internal) & {i["value"] for i in everything}
            found, _ = ask(client, cli, "event-types", [], q="order.placed")
            assert [i["value"] for i in found] == ["app:order.placed"]
            assert found[0]["badge"] == "custom"

    def test_connections_read_config_read_or_data_admin_see_them_all_databases_query_only_the_sql_ones_the_rest_nothing(self, tmp_path):
        with rig(str(tmp_path), {}, allow_anonymous_admin=True) as (cli, client, tokens, audit):
            connections = cli.builder.connections
            client.portal.call(connections.create, CliConnectionInput(name="main", type="sqlite", settings={"file": "main.db"}))
            client.portal.call(connections.create, CliConnectionInput(name="cache", type="redis", settings={"host": "localhost"}))

            def names(perms: list[str], params: Optional[dict] = None) -> list[str]:
                return sorted(i["value"] for i in ask(client, cli, "connections", perms, params)[0])

            for p in ("connections:read", "config:read", "data:admin"):
                assert names([p]) == ["cache", "main"]
            assert names(["databases:query"], {"kind": "sql"}) == ["main"]
            assert names(["databases:query"]) == []
            assert names(["commands:execute"], {"kind": "sql"}) == []
            assert names(["connections:read"], {"kind": "sql"}) == ["main"]
            assert names(["connections:read"], {"types": "redis"}) == ["cache"]

    def test_secrets_the_shared_ones_for_secrets_read_only(self, tmp_path):
        with rig(str(tmp_path), {}, CliServerOptions(data_dir=str(tmp_path), allow_anonymous_admin=True, secrets={"key": bytes([7]) * 32})) as (cli, client, tokens, audit):
            client.portal.call(cli.builder.secrets.set, "api-key", "value-1")
            assert [i["value"] for i in ask(client, cli, "secrets", ["secrets:read"])[0]] == ["api-key"]
            assert ask(client, cli, "secrets", ["commands:execute"])[0] == []

    def test_time_zones_always_has_utc_and_europe_chisinau(self):
        cli = create_cli_server(CliServerOptions())
        with TestClient(cli.app) as client:
            assert "UTC" in [i["value"] for i in ask(client, cli, "time-zones", [], q="UTC")[0]]
            assert [i["value"] for i in ask(client, cli, "time-zones", [], q="Chisinau")[0]] == ["Europe/Chisinau"]
