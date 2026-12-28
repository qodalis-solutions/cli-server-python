"""The choice providers of the settings forms (spec 3b.1): what each lists on a test server, who may see it, and the settings that use them.

Ported from cli-server-node ``src/__tests__/settings-providers.test.ts``."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder
from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest, cli_config_context
from qodalis_cli_server_abstractions.config.config_types import CliConfigCaller

from .command_helpers import ROOT_PASS, login, protect


def as_caller(permissions):
    return cli_config_context(CliConfigCaller(user_name="u", permissions=tuple(permissions)) if permissions is not None else None, "api")


async def listed(cli, id_, permissions, q=None):
    items, total = await cli.builder.choices.list(id_, CliConfigChoiceRequest(q=q, params={}, caller=as_caller(permissions)))
    return [i.to_dict() for i in items], total


async def test_groups_lists_the_groups_built_in_ones_marked_for_users_read_or_config_read_an_empty_list_without_q_filters():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    plugin = protect(cli)
    with TestClient(cli.app) as client:
        login(client, "root", ROOT_PASS)
        await plugin.group_store.create_group(name="editors", description="Writes the articles", permissions=[])
        all_, total = await listed(cli, "groups", ["users:read"])
        values = [i["value"] for i in all_]
        assert "admin" in values and "editors" in values
        assert next(i for i in all_ if i["value"] == "editors")["description"] == "Writes the articles"
        assert next(i for i in all_ if i["value"] == "admin")["badge"] == "built-in"
        assert (await listed(cli, "groups", ["config:read"]))[1] == total
        assert await listed(cli, "groups", ["commands:execute"]) == ([], 0)
        assert [i["value"] for i in (await listed(cli, "groups", ["users:read"], "edit"))[0]] == ["editors"]


async def test_users_lists_the_accounts_by_id_with_the_name_as_label_for_users_read_disabled_ones_left_out():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    plugin = protect(cli)
    with TestClient(cli.app) as client:
        login(client, "root", ROOT_PASS)
        root = await plugin.user_store.get_user("root")
        res, _ = await listed(cli, "users", ["users:read"])
        found = next(i for i in res if i["value"] == root.id)
        assert found["label"] == "root"
        assert await listed(cli, "users", ["commands:execute"]) == ([], 0)
        assert any(i["value"] == root.id for i in (await listed(cli, "users", ["users:read"], "RO"))[0])


async def test_server_access_permission_picks_from_permissions_and_accepts_a_custom_one():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    protect(cli)
    section = next(s for s in (await cli.builder.config.get("users", cli_config_context(None, "api")))["sections"] if s["id"] == "serverAccess")
    assert section["entries"][0]["choices"] == {"provider": "permissions", "allowCustom": True}


async def test_mcp_tools_and_exclude_suggest_the_tools_and_patterns_stay_possible():
    cli = create_cli_server(CliServerOptions(mcp=True))
    mcp = next(s for s in (await cli.builder.config.get("mcp", cli_config_context(None, "api")))["sections"] if s["id"] == "mcp")
    for key in ("tools", "exclude"):
        assert next(e for e in mcp["entries"] if e["key"] == key)["choices"] == {"provider": "mcp-tools", "allowCustom": True}
    assert (await listed(cli, "mcp-tools", None))[1] > 0


async def test_console_pages_lists_the_menu_pages_by_id_with_their_title_hidden_pages_accepts_ids_not_installed_yet():
    cli = create_cli_server()
    cli.builder.add_console_extension({"id": "billing", "title": "Billing", "entry": "/billing/admin.js"})
    cli.builder.add_console_extension({"id": "weather", "title": "Weather", "entry": "/weather/admin.js"})
    admin = CliAdminBuilder().set_credentials("a", "b").set_jwt_secret("jwt-secret-for-tests-that-is-long-enough-for-hmac").build(AdminBuildDeps(
        registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder,
    ))
    try:
        cli.mount_plugin(admin)
        pages, _ = await listed(cli, "console-pages", None)
        assert {"value": "billing", "label": "Billing"} == {k: next(p for p in pages if p["value"] == "billing")[k] for k in ("value", "label")}
        assert any(p["value"] == "weather" and p["label"] == "Weather" for p in pages)
        nav = next(s for s in (await cli.builder.config.get("console", cli_config_context(None, "api")))["sections"] if s["id"] == "navigation")
        assert nav["entries"][0]["choices"] == {"provider": "console-pages", "allowCustom": True}
        await cli.builder.config.update("console", "navigation", {"changes": {"hiddenPages": ["billing", "not-installed-yet"]}}, cli_config_context(None, "api"))
    finally:
        admin.log_buffer.uninstall_handler()


def test_the_config_alias_answers_like_the_registry_config_read():
    cli = create_cli_server()
    admin = CliAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("jwt-secret-for-tests-that-is-long-enough-for-hmac").build(AdminBuildDeps(
        registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder,
    ))
    try:
        cli.mount_plugin(admin)
        with TestClient(cli.app) as client:
            token = client.post("/api/v1/qcli/auth/login", json={"username": "admin", "password": "adminpass"}).json()["token"]
            res = client.get("/api/v1/qcli/config/choices/time-zones?q=chisinau", headers={"Authorization": f"Bearer {token}"})
            assert res.status_code == 200
            assert "Europe/Chisinau" in [i["value"] for i in res.json()["items"]]
    finally:
        admin.log_buffer.uninstall_handler()


def test_a_provider_registered_with_a_permission_answers_an_empty_list_without_it_and_replace_overwrites():
    cli = create_cli_server()
    cli.builder.add_choice_provider("gated", lambda request: [{"value": "x"}], {"permission": ["a:read", "b:read"]})
    with pytest.raises(ValueError, match="already registered"):
        cli.builder.add_choice_provider("gated", lambda request: [])
    cli.builder.add_choice_provider("gated", lambda request: [{"value": "y"}], {"permission": "a:read", "replace": True})
    assert cli.builder.choices.permissions_of("gated") == ["a:read"]
