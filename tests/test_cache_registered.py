"""Registered local caches (contract 35.4): listed under ``stores`` with kind ``registered``, cleared by route and command, gone when their owner stops."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import create_cli_server
from qodalis_cli_server_abstractions.cache import CliLocalCacheRegistration

from .command_helpers import V1, add_users, protect, run_command

C = f"{V1}/cache"
OWNER = "qodalis_cli_demo"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def rig():
    cli = create_cli_server()
    audits: list = []

    class Store:
        async def log(self, entry):
            audits.append(entry)

    cli.builder.set_config_audit_store(Store())
    protect(cli)
    state = {"graphs": ["SECRET-KEY-1", "SECRET-KEY-2"]}

    def clear() -> None:
        state["graphs"] = []

    view = cli.cache.namespace_for("demo", OWNER)
    off = view.register_local(CliLocalCacheRegistration("demo.graphs", "Compiled graphs", lambda: {"entries": len(state["graphs"]), "bytes": 100, "hits": 3, "misses": 1}, clear))
    view.register_local(CliLocalCacheRegistration("demo.readonly", "Only stats", lambda: {"entries": 5}))
    return cli, audits, state, off


def registered(c, token):
    return [s for s in c.get(f"{C}/stats", headers=bearer(token)).json()["stores"] if s["kind"] == "registered"]


def users(c):
    return add_users(c, {"reader": ["cache:read", "commands:execute"], "manager": ["cache:read", "cache:manage", "commands:execute"]})


def test_are_listed_under_stores_with_kind_registered_their_plugin_and_numbers_never_keys_or_values():
    cli, _, _, _ = rig()
    with TestClient(cli.app) as c:
        t = users(c)
        found = registered(c, t["reader"])
        assert found == [
            {"id": "demo.graphs", "kind": "registered", "title": "Compiled graphs", "plugin": "demo", "shared": False, "lists": False, "entries": 2, "bytes": 100, "hits": 3, "misses": 1, "evictions": 0, "canClear": True},
            {"id": "demo.readonly", "kind": "registered", "title": "Only stats", "plugin": "demo", "shared": False, "lists": False, "entries": 5, "bytes": 0, "hits": 0, "misses": 0, "evictions": 0, "canClear": False},
        ]
        assert "SECRET" not in json.dumps(found)
        assert c.get(f"{C}/keys?store=demo.graphs", headers=bearer(t["reader"])).status_code == 400


def test_a_name_is_plugin_dot_what_and_unique():
    cli, _, _, _ = rig()
    view = cli.cache.namespace_for("demo", OWNER)
    with pytest.raises(ValueError, match=r"<plugin>\.<what>"):
        view.register_local(CliLocalCacheRegistration("nodot", "t", lambda: {"entries": 0}))
    with pytest.raises(ValueError, match="already registered"):
        view.register_local(CliLocalCacheRegistration("demo.graphs", "t", lambda: {"entries": 0}))


def test_a_stats_that_raises_does_not_break_the_listing():
    cli, _, _, _ = rig()

    def boom():
        raise RuntimeError("boom")

    cli.cache.namespace_for("demo", OWNER).register_local(CliLocalCacheRegistration("demo.broken", "Broken", boom))
    with TestClient(cli.app) as c:
        t = users(c)
        found = registered(c, t["reader"])
        assert [s["id"] for s in found] == ["demo.broken", "demo.graphs", "demo.readonly"]
        assert found[0]["entries"] == 0 and found[0]["bytes"] == 0 and found[0]["unavailable"] is True
        assert found[1]["entries"] == 2 and "unavailable" not in found[1]


def test_clear_needs_cache_manage_is_audited_this_copy_only_one_without_clear_is_400_an_unknown_name_404():
    cli, audits, state, _ = rig()
    with TestClient(cli.app) as c:
        t = users(c)

        def clear(token, body):
            return c.post(f"{C}/clear", headers=bearer(token), json=body)

        assert clear(t["reader"], {"registered": "demo.graphs"}).status_code == 403
        assert len(state["graphs"]) == 2
        assert clear(t["manager"], {"registered": "demo.readonly"}).json()["code"] == "invalid_request"
        assert clear(t["manager"], {"registered": "demo.nothing"}).status_code == 404
        assert clear(t["manager"], {"registered": "demo.graphs", "all": True}).status_code == 400
        assert clear(t["manager"], {"registered": 5}).status_code == 400
        assert clear(t["manager"], {"registered": "demo.graphs"}).json() == {"cleared": True, "copy": cli.builder.instance_id, "deleted": 2}
        assert state["graphs"] == []
        assert [a.details for a in audits if a.event == "cache.clear"][-1].endswith("registered demo.graphs (this copy only): 2 cleared")


def test_a_clear_that_raises_is_a_500_clear_failed():
    cli, _, _, _ = rig()

    def bad():
        raise RuntimeError("nope")

    cli.cache.namespace_for("demo", OWNER).register_local(CliLocalCacheRegistration("demo.bad", "Bad", lambda: {"entries": 1}, bad))
    with TestClient(cli.app) as c:
        t = users(c)
        r = c.post(f"{C}/clear", headers=bearer(t["manager"]), json={"registered": "demo.bad"})
        assert r.status_code == 500 and r.json()["code"] == "clear_failed"


def test_the_cache_command_lists_them_and_clears_one_with_registered_and_yes():
    cli, _, state, _ = rig()
    with TestClient(cli.app) as c:
        t = users(c)
        stats = run_command(c, cli, "cache stats", t["reader"]).plain
        assert "demo.graphs" in stats and "Compiled graphs" in stats
        assert "--yes" in run_command(c, cli, "cache clear --registered demo.graphs", t["manager"]).plain
        assert run_command(c, cli, "cache clear --registered demo.graphs --yes", t["reader"]).status == 403
        assert state["graphs"]
        assert "Cleared demo.graphs: 2 entries" in run_command(c, cli, "cache clear --registered demo.graphs --yes", t["manager"]).plain
        assert state["graphs"] == []
        assert "no registered cache demo.nothing" in run_command(c, cli, "cache clear --registered demo.nothing --yes", t["manager"]).plain
        assert "give exactly one" in run_command(c, cli, "cache clear --registered demo.graphs --all --yes", t["manager"]).plain


def test_are_unregistered_by_the_returned_function_and_when_their_owner_stops():
    cli, _, _, off = rig()
    with TestClient(cli.app) as c:
        t = users(c)
        off()
        assert [s["id"] for s in registered(c, t["reader"])] == ["demo.readonly"]
        cli.cache.unregister_owner(OWNER)
        assert registered(c, t["reader"]) == []
        cli.cache.namespace_for("demo", OWNER).register_local(CliLocalCacheRegistration("demo.graphs", "again", lambda: {"entries": 1}))
        assert [s["id"] for s in registered(c, t["reader"])] == ["demo.graphs"]


def test_the_plugin_service_and_the_local_view_register_too():
    cli = create_cli_server()
    service = cli.builder.plugin_services.get("cache")
    off = service.register_local(CliLocalCacheRegistration("x.y", "X", lambda: {"entries": 1}))
    with TestClient(cli.app):
        ids = lambda: [s["id"] for s in cli.cache.registered_stats()]  # noqa: E731
        assert "x.y" in ids()
        off()
        assert "x.y" not in ids()
    off2 = cli.cache.local.register_local(CliLocalCacheRegistration("x.z", "Z", lambda: {"entries": 1}))
    assert "x.z" in [s["id"] for s in cli.cache.registered_stats()]
    off2()
