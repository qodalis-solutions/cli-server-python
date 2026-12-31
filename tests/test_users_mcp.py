"""The ``users_*`` MCP tools (read-only, ``users:read``): the fields shown, paging, filtering, the permissions of an account and the member counts of the groups.
Ported from Node ``users-mcp.test.ts``."""

from __future__ import annotations

import json
from typing import Any

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server.mcp.core import is_read_only_tool
from qodalis_server_users import QdUsersBuilder


async def make() -> tuple[Any, Any]:
    plugin = QdUsersBuilder().set_default_admin_password("admin123").build()
    await plugin.auth_service.seed("admin123")
    svc = plugin.users_service
    await svc.create_user(None, name="ann", email="ann@x.test", groups=["users"], password="Passw0rd!x1")
    await svc.create_user(None, name="bob", email="bob@x.test", groups=["users", "admin"], password="Passw0rd!x2")
    await svc.create_user(None, name="cy", email="cy@y.test", groups=[], password="Passw0rd!x3", disabled=True)
    return plugin, plugin.mcp_providers[0]


async def call(provider: Any, name: str, args: dict[str, Any] | None = None) -> Any:
    ctx = McpCallContext()
    tool = next(t for t in provider.get_tools(ctx) if t.name == name)
    return await tool.call(args or {}, ctx)


async def test_three_read_only_tools_that_need_users_read() -> None:
    _, p = await make()
    tools = p.get_tools(McpCallContext())
    assert sorted(t.name for t in tools) == ["users_get", "users_groups", "users_list"]
    assert all(is_read_only_tool(t) and t.required_permissions == ["users:read"] for t in tools)


async def test_list_pages_filters_and_shows_an_explicit_field_list() -> None:
    _, p = await make()
    out = (await call(p, "users_list", {})).structured
    assert out["total"] == 4 and [i["name"] for i in out["items"]] == sorted((i["name"] for i in out["items"]), key=str.lower)
    for item in out["items"]:
        assert set(item) <= {"id", "name", "email", "groups", "disabled", "lastSignIn"}
    assert [i["name"] for i in (await call(p, "users_list", {"q": "y.test"})).structured["items"]] == ["cy"]
    assert {i["name"] for i in (await call(p, "users_list", {"q": "admin"})).structured["items"]} >= {"bob"}
    page = (await call(p, "users_list", {"page": 2, "size": 3})).structured
    assert page["total"] == 4 and len(page["items"]) == 1


async def test_get_shows_the_account_with_the_permissions_of_its_groups_and_never_a_secret() -> None:
    _, p = await make()
    got = await call(p, "users_get", {"user": "bob"})
    assert got.structured["name"] == "bob" and got.structured["groups"] == ["users", "admin"] and "*" in got.structured["permissions"]
    again = await call(p, "users_get", {"user": got.structured["id"]})
    assert again.structured["name"] == "bob"
    for words in ("password", "hash", "token", "session", "mustChangePassword", "homeDir", "data"):
        assert words not in json.dumps(got.structured)
    assert (await call(p, "users_get", {"user": "nobody"})).text == "user not found"
    assert (await call(p, "users_get", {"user": "  "})).is_error


async def test_groups_have_a_permission_list_and_a_member_count() -> None:
    _, p = await make()
    out = (await call(p, "users_groups")).structured
    by_name = {g["name"]: g for g in out["items"]}
    assert out["total"] == len(out["items"]) and by_name["users"]["memberCount"] == 3 and by_name["admin"]["memberCount"] == 2
    for g in out["items"]:
        assert set(g) <= {"name", "description", "permissions", "memberCount"}
