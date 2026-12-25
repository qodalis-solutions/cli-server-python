"""Every cache the server holds is listed and managed through the same routes and command (contract 24.1)."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions.cache import CACHE_MISS

from .command_helpers import V1, add_users, protect, run_command

C = f"{V1}/cache"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def rig(c, cli):
    tokens = add_users(c, {"manager": ["cache:read", "cache:manage", "commands:execute"]})

    async def fill():
        await cli.cache.set("demo:a", {"n": 1})
        await cli.cache.local.set("mine:x", {"secret": "no"})
        await cli.cache.local.set("users:principal:abc", {"permissions": ["*"]})
        await cli.cache.set("users:principal:def", {"permissions": ["*"]})
        await cli.cache.set("http:/x|token:7", {"body": "private"})

    c.portal.call(fill)
    return bearer(tokens["manager"]), tokens["manager"]


def test_stats_list_main_and_local_and_no_namespace_carries_the_local_suffix():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as c:
        h, _ = rig(c, cli)
        stats = c.get(f"{C}/stats", headers=h).json()
        assert [s["id"] for s in stats["stores"]] == ["main", "local"]
        assert stats["stores"][0]["kind"] == "memory" and stats["stores"][0]["shared"] is False and stats["stores"][0]["lists"] is True
        assert stats["stores"][1]["id"] == "local" and isinstance(stats["stores"][1]["entries"], int)
        assert not any("(local)" in n["name"] for n in stats["namespaces"])
        local = c.get(f"{C}/stats", params={"store": "local"}, headers=h).json()
        assert [n["name"] for n in local["namespaces"]] == ["mine", "users"] and len(local["stores"]) == 2


def test_keys_entry_delete_and_clear_work_on_local_and_an_unknown_store_is_400():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as c:
        h, _ = rig(c, cli)
        assert [k["key"] for k in c.get(f"{C}/keys", params={"store": "local", "namespace": "mine"}, headers=h).json()["items"]] == ["mine:x"]
        assert c.get(f"{C}/entry", params={"store": "local", "key": "mine:x"}, headers=h).json()["value"] == '{"secret":"no"}'
        assert c.get(f"{C}/entry", params={"key": "mine:x"}, headers=h).status_code == 404
        assert c.get(f"{C}/stats", params={"store": "nope"}, headers=h).json()["code"] == "unknown_store"
        assert c.get(f"{C}/keys", params={"store": "nope"}, headers=h).status_code == 400
        assert c.post(f"{C}/clear", json={"store": "nope", "all": True}, headers=h).json()["code"] == "unknown_store"
        assert c.post(f"{C}/clear", json={"store": "local", "namespace": "mine"}, headers=h).json() == {"deleted": 1}
        assert c.portal.call(cli.cache.local.get, "mine:x") is CACHE_MISS
        assert c.portal.call(cli.cache.get, "demo:a") == {"n": 1}
        assert c.post(f"{C}/clear", json={"store": "local", "all": True}, headers=h).json()["deleted"] >= 1
        assert c.portal.call(cli.cache.get, "demo:a") == {"n": 1}


def test_a_principal_and_a_per_token_answer_are_private_in_every_store_by_route_and_by_command():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as c:
        h, token = rig(c, cli)
        for store, key in (("local", "users:principal:abc"), ("main", "users:principal:def"), ("main", "http:/x|token:7")):
            body = c.get(f"{C}/entry", params={"store": store, "key": key}, headers=h).json()
            assert body["private"] is True and body["value"] == "" and body["size"] > 0
            assert "permissions" not in json.dumps(body)
            out = json.dumps(run_command(c, cli, f'cache get "{key}" --store {store}', token).body)
            assert "permissions" not in out and '"*"' not in out


def test_the_cache_command_takes_store_for_stats_keys_get_and_clear():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as c:
        _, token = rig(c, cli)
        assert "mine:x" in run_command(c, cli, "cache keys --store local --namespace mine", token).plain
        assert "demo:a" not in run_command(c, cli, "cache keys --store local --namespace mine", token).plain
        assert "unknown store" in run_command(c, cli, "cache stats --store nope", token).plain
        assert "Deleted 1" in run_command(c, cli, "cache clear --store local --namespace mine --yes", token).plain
        assert c.portal.call(cli.cache.get, "demo:a") == {"n": 1}


def test_items_of_the_keys_list_carry_private_for_private_entries_only():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as c:
        h, _ = rig(c, cli)
        main = {k["key"]: k for k in c.get(f"{C}/keys", params={"size": 100}, headers=h).json()["items"]}
        assert main["users:principal:def"]["private"] is True and main["http:/x|token:7"]["private"] is True
        assert "private" not in main["demo:a"]
        local = {k["key"]: k for k in c.get(f"{C}/keys", params={"store": "local", "size": 100}, headers=h).json()["items"]}
        assert local["users:principal:abc"]["private"] is True
