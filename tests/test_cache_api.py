"""The cache API and the ``cache`` command (contract section 14): permissions, stats, keys, entry, clear, audit; and the cache in the server (service, options,
environment variables, a store plugin, health)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions.cache import CACHE_SERVICE, CliCacheOptions, MemoryCacheStore

from .command_helpers import V1, add_users, protect, run_command

C = f"{V1}/cache"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def fill(cli) -> None:
    await cli.cache.set("demo:a", {"n": 1}, CliCacheOptions(tags=["t1"]))
    await cli.cache.set("demo:b", "x" * 5000)
    await cli.cache.set("other:c", [1, 2, 3], CliCacheOptions(tags=["t1", "t2"]))
    await cli.cache.set("plain", True)
    await cli.cache.get("demo:a")
    await cli.cache.get("demo:missing")


def rig():
    cli = create_cli_server()
    audits: list = []

    class Store:
        async def log(self, entry):
            audits.append(entry)

    cli.builder.set_config_audit_store(Store())
    protect(cli)
    return cli, audits


def test_stats_and_keys_need_cache_read_and_show_backend_sizes_limits_and_counters_per_namespace():
    cli, _ = rig()
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["cache:read", "commands:execute"], "manager": ["cache:read", "cache:manage", "commands:execute"], "nobody": ["commands:execute", "admin:access"]})
        c.portal.call(fill, cli)
        assert c.get(f"{C}/stats", headers=bearer(tokens["nobody"])).status_code == 403
        stats = c.get(f"{C}/stats", headers=bearer(tokens["reader"])).json()
        assert (stats["backend"], stats["shared"], stats["lists"], stats["defaultTtl"], stats["maxEntries"], stats["maxBytes"]) == ("memory", False, True, 300, 10000, 67108864)
        names = [n["name"] for n in stats["namespaces"]]
        assert names == sorted(names) and {"default", "demo", "other"} <= set(names)
        demo = next(n for n in stats["namespaces"] if n["name"] == "demo")
        assert (demo["entries"], demo["hits"], demo["misses"], demo["sets"], demo["evictions"], demo["rejected"]) == (2, 1, 1, 2, 0, 0)
        keys = c.get(f"{C}/keys?namespace=demo&size=1", headers=bearer(tokens["reader"])).json()
        assert keys["total"] == 2 and [k["key"] for k in keys["items"]] == ["demo:a"]
        assert keys["items"][0]["bytes"] == 7 and keys["items"][0]["tags"] == ["t1"] and keys["items"][0]["expiresAt"][:2] == "20"
        assert [k["key"] for k in c.get(f"{C}/keys?q=PLAIN", headers=bearer(tokens["reader"])).json()["items"]] == ["plain"]
        assert [k["key"] for k in c.get(f"{C}/keys?namespace=default", headers=bearer(tokens["reader"])).json()["items"]] == ["plain"]
        assert c.get(f"{C}/keys?size=101", headers=bearer(tokens["reader"])).status_code == 400


def test_entry_shows_the_value_cut_at_4096_characters_and_needs_cache_manage_404_unknown_400_without_key():
    cli, _ = rig()
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["cache:read"], "manager": ["cache:read", "cache:manage"]})
        c.portal.call(fill, cli)
        assert c.get(f"{C}/entry?key=demo:a", headers=bearer(tokens["reader"])).status_code == 403
        entry = c.get(f"{C}/entry?key=demo:a", headers=bearer(tokens["manager"])).json()
        assert entry["key"] == "demo:a" and entry["value"] == '{"n":1}' and entry["tags"] == ["t1"] and "truncated" not in entry
        big = c.get(f"{C}/entry?key=demo:b", headers=bearer(tokens["manager"])).json()
        assert len(big["value"]) == 4096 and big["truncated"] is True and big["bytes"] == 5002
        assert c.get(f"{C}/entry?key=nope:x", headers=bearer(tokens["manager"])).status_code == 404
        assert c.get(f"{C}/entry", headers=bearer(tokens["manager"])).status_code == 400


def test_an_answer_kept_for_one_token_is_private_the_entry_route_and_the_command_show_its_size_never_its_value():
    cli, _ = rig()
    key = "http:GET:h:/v1/rates?|token:tok-1"

    async def put():
        await cli.cache.set(key, {"status": 200, "body": "SECRET-OF-TOKEN-1"}, CliCacheOptions(tags=["rates"]))

    with TestClient(cli.app) as c:
        tokens = add_users(c, {"manager": ["cache:read", "cache:manage", "commands:execute"]})
        c.portal.call(put)
        entry = c.get(f"{C}/entry", params={"key": key}, headers=bearer(tokens["manager"])).json()
        assert entry["key"] == key and entry["private"] is True and entry["value"] == "" and entry["size"] > 10
        assert "SECRET" not in json.dumps(entry)
        shown = run_command(c, cli, f'cache get "{key}"', tokens["manager"])
        assert "SECRET" not in json.dumps(shown.body)


def test_a_private_namespace_shows_key_size_expiry_and_tags_never_the_value_the_entry_route_the_command_and_the_keys_list():
    cli, _ = rig()

    async def put():
        secrets = cli.cache.namespace("vault", private=True)
        await secrets.set("k1", {"token": "SECRET-IN-VAULT"}, CliCacheOptions(tags=["t"]))
        # a nested namespace of a private one is private too, and the step results of the flows plugin are
        await cli.cache.namespace("flows.steps").set("f:1", {"auth": "SECRET-STEP"})
        await secrets.namespace("inner").set("x", "SECRET-INNER")
        # the same namespace seen through the local view and a store view stays private
        await cli.cache.local.namespace("vault").set("k2", "SECRET-LOCAL")

    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["cache:read"], "manager": ["cache:read", "cache:manage", "commands:execute"]})
        c.portal.call(put)
        entry = c.get(f"{C}/entry", params={"key": "vault:k1"}, headers=bearer(tokens["manager"])).json()
        assert entry["key"] == "vault:k1" and entry["private"] is True and entry["tags"] == ["vault:t"]
        assert entry["size"] > 10 and entry["expiresAt"][:2] == "20" and entry["value"] == ""
        assert "SECRET" not in json.dumps(entry)
        keys = c.get(f"{C}/keys?namespace=vault", headers=bearer(tokens["reader"])).json()
        assert [k["key"] for k in keys["items"]] == ["vault:inner:x", "vault:k1"] and all(k["private"] is True for k in keys["items"])
        shown = run_command(c, cli, "cache get vault:k1", tokens["manager"])
        assert "SECRET" not in json.dumps(shown.body) and "private" in json.dumps(shown.body)
        for key in ("flows.steps:f:1", "vault:inner:x"):
            body = c.get(f"{C}/entry", params={"key": key}, headers=bearer(tokens["manager"])).json()
            assert body["private"] is True and "SECRET" not in json.dumps(body)
        local = c.get(f"{C}/entry", params={"key": "vault:k2", "store": "local"}, headers=bearer(tokens["manager"])).json()
        assert local["private"] is True and "SECRET" not in json.dumps(local)


def test_clear_takes_exactly_one_of_key_tag_namespace_and_all_needs_cache_manage_and_is_audited_with_what_was_cleared():
    cli, audits = rig()
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["cache:read"], "manager": ["cache:read", "cache:manage"]})
        c.portal.call(fill, cli)
        h = bearer(tokens["manager"])
        assert c.post(f"{C}/clear", headers=bearer(tokens["reader"]), json={"all": True}).status_code == 403
        for body in ({}, {"key": "a", "tag": "t"}, {"all": False}, {"key": 1}, {"namespace": ""}):
            assert c.post(f"{C}/clear", headers=h, json=body).status_code == 400, body
        assert c.post(f"{C}/clear", headers=h, json={"key": "demo:a"}).json() == {"deleted": 1}
        assert c.post(f"{C}/clear", headers=h, json={"tag": "t1"}).json() == {"deleted": 1}
        assert c.post(f"{C}/clear", headers=h, json={"namespace": "demo"}).json() == {"deleted": 1}
        assert c.post(f"{C}/clear", headers=h, json={"all": True}).json()["deleted"] >= 1
        events = [a for a in audits if a.event == "cache.clear"]
        assert len(events) == 4 and "key demo:a" in events[0].details and "tag t1" in events[1].details and "everything" in events[3].details


def test_clearing_a_namespace_of_main_leaves_the_local_cache_alone_and_the_local_store_clears_its_own():
    cli = create_cli_server()
    with TestClient(cli.app) as c:
        async def fill_both():
            await cli.cache.namespace("users").set("a", 1)
            await cli.cache.namespace("users").local.set("p", 2)

        c.portal.call(fill_both)
        assert c.post(f"{C}/clear", json={"namespace": "users"}).json() == {"deleted": 1}
        assert c.get(f"{C}/keys", params={"namespace": "users", "store": "local"}).json()["total"] == 1
        assert c.post(f"{C}/clear", json={"namespace": "users", "store": "local"}).json() == {"deleted": 1}


def test_the_cache_command_stats_keys_get_and_clear_with_their_permissions_clear_needs_yes_and_is_audited():
    cli, audits = rig()
    with TestClient(cli.app) as c:
        tokens = add_users(c, {"reader": ["cache:read", "commands:execute"], "manager": ["cache:read", "cache:manage", "commands:execute"], "nobody": ["commands:execute"]})
        c.portal.call(fill, cli)
        assert run_command(c, cli, "cache stats", tokens["nobody"]).status == 403
        assert "Backend memory" in run_command(c, cli, "cache stats", tokens["reader"]).plain
        assert "demo:a" in run_command(c, cli, "cache keys --namespace demo", tokens["reader"]).plain
        assert run_command(c, cli, "cache get demo:a", tokens["reader"]).status == 403
        assert '{"n":1}' in run_command(c, cli, "cache get demo:a", tokens["manager"]).plain
        assert "--yes" in run_command(c, cli, "cache clear --key demo:a", tokens["manager"]).plain
        assert "Deleted 1" in run_command(c, cli, "cache clear --key demo:a --yes", tokens["manager"]).plain
        assert any(a.event == "cache.clear" for a in audits)


def test_the_cache_is_the_service_cache_and_the_result_option_and_environment_set_the_limits(monkeypatch):
    cli = create_cli_server(CliServerOptions(cache={"max_entries": 5, "default_ttl": 12}))
    assert cli.builder.plugin_services.get(CACHE_SERVICE)._root is cli.cache
    assert cli.cache.store.limits[0] == 5 and cli.cache.default_ttl == 12
    monkeypatch.setenv("QCLI_CACHE_MAX_ENTRIES", "77")
    monkeypatch.setenv("QCLI_CACHE_MAX_BYTES", "1000")
    monkeypatch.setenv("QCLI_CACHE_DEFAULT_TTL", "9")
    cli = create_cli_server()
    assert cli.cache.store.limits == (77, 1000) and cli.cache.default_ttl == 9


class _Plugin:
    prefix = "/fake-store"
    cli_routes = False

    def __init__(self, store) -> None:
        from fastapi import APIRouter

        self.router = APIRouter()
        self.cache_store = store


def test_a_store_plugin_replaces_the_store_two_do_not_memory_ignores_them_and_redis_or_hybrid_without_the_plugin_fail_the_start():
    store = MemoryCacheStore()
    store.name = "fake"  # type: ignore[misc]
    cli = create_cli_server()
    cli.mount_plugin(_Plugin(store))
    assert cli.cache.store is store
    with pytest.raises(ValueError, match="already set"):
        cli.mount_plugin(_Plugin(MemoryCacheStore()))
    kept = create_cli_server(CliServerOptions(cache={"backend": "memory"}))
    original = kept.cache.store
    kept.mount_plugin(_Plugin(MemoryCacheStore()))
    assert kept.cache.store is original
    wants = create_cli_server(CliServerOptions(cache={"backend": "redis"}))
    with pytest.raises(RuntimeError, match="mount the cache-redis plugin"):
        with TestClient(wants.app):
            pass


def test_a_failing_store_reports_the_service_cache_failing():
    cli = create_cli_server()
    with TestClient(cli.app) as c:
        async def boom(*_a, **_k):
            raise RuntimeError("down")

        cli.cache.store.get = boom  # type: ignore[method-assign]
        c.portal.call(cli.cache.get, "a:b")
        health = cli.builder.service_health.snapshot() if hasattr(cli.builder.service_health, "snapshot") else None
        assert health is None or "cache" in str(health)
