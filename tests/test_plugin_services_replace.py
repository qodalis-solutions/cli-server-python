"""One rule for ``context.provide`` and ``context.services.set`` (Node: ``plugin-capabilities.test.ts``, "a plugin may not replace a service ..."): a service the host or another
plugin shared is not replaced (the plugin fails to load, the error names both); a plugin may replace its own and one its first provider shared ``replaceable``.  And
what a loaded plugin can reach of the block registry: ``site.blocks`` only, as a frozen facade bound to it."""

from __future__ import annotations

from typing import Any, Callable

import pytest
from fastapi import APIRouter

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_site import plugin as site_entry

from .server_plugin_helpers import forget_fixture_modules
from .test_plugin_capabilities import boot, pack


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_fixture_modules()
    yield
    forget_fixture_modules()


class _Bare:
    def __init__(self, plugin_id: str) -> None:
        self.prefix = f"/api/v1/qd/{plugin_id}"
        self.router = APIRouter()


def provider(plugin_id: str, order: int, run: Callable[[Any], None], capabilities: Any = None) -> Any:
    def create_plugin(context: Any) -> Any:
        run(context)
        return _Bare(plugin_id)

    create_plugin.plugin = QdPluginEntryInfo(id=plugin_id, package=f"acme-server-plugin-{plugin_id}", version="1.0.0", title=plugin_id, capabilities=capabilities)
    create_plugin.order = order
    return create_plugin


def state(result: Any, name: str) -> Any:
    return next(s for s in result.server_plugins.states() if s.name == name)


def test_a_plugin_may_not_replace_a_service_the_host_or_another_plugin_provided_replaceable_and_its_own_are_allowed(tmp_path):
    result = boot(tmp_path, lambda b: (
        b.add_plugin(site_entry),
        b.add_plugin(provider("first", 70, lambda c: (c.provide("shared.fixed", 1), c.provide("shared.open", 1, replaceable=True)))),
        b.add_plugin(provider("second", 71, lambda c: c.provide("shared.open", 2))),
        b.add_plugin(provider("third", 72, lambda c: c.provide("shared.fixed", 3))),
        b.add_plugin(provider("fourth", 73, lambda c: (c.provide("shared.own", 1), c.provide("shared.own", 2), c.services.set("shared.own", 3)))),
        b.add_plugin(provider("fifth", 74, lambda c: c.provide("site.blocks", {}))),
        b.add_plugin(provider("sixth", 75, lambda c: c.services.set("server.hosts", {}))),
        b.add_plugin(provider("seventh", 76, lambda c: c.services.set("shared.fixed", 7))),
        b.add_plugin(provider("eighth", 77, lambda c: c.services.set("shared.open", 8))),
    ))
    services = result.builder.plugin_services
    assert [state(result, n).status for n in ("first", "second", "fourth")] == ["loaded", "loaded", "loaded"]
    assert services.get("shared.own") == 3
    assert services.get("shared.fixed") == 1
    # second replaced the replaceable service; it did not share it as replaceable, so the eighth cannot replace it
    assert services.get("shared.open") == 2
    assert state(result, "eighth").status == "failed"
    assert 'the plugin "third" cannot provide the service "shared.fixed": it is already provided by the plugin "first"' in state(result, "third").error
    assert '"site.blocks": it is already provided by the plugin "site"' in state(result, "fifth").error
    assert 'it is already provided by the host' in state(result, "sixth").error
    assert state(result, "seventh").status == "failed" and 'the plugin "first"' in state(result, "seventh").error
    assert 'the plugin "second"' in state(result, "eighth").error


def _capture(seen: dict, key: str, fn: Callable[[Any], Any]) -> Callable[[Any], None]:
    def run(context: Any) -> None:
        try:
            seen[key] = fn(context)
        except Exception as err:  # noqa: BLE001
            seen[key] = err

    return run


def test_a_loaded_plugin_registers_packs_only_as_itself_the_facade_is_frozen_and_the_site_service_is_not_shared(tmp_path):
    seen: dict = {}

    def attempts(context: Any) -> None:
        services = context.services
        seen["site"] = services.get("site")  # the whole service: not shared
        blocks = services.get("site.blocks")
        seen["facade"] = blocks
        seen["own"] = blocks.register(pack("gamma", False), "site")  # argument ignored: owner is gamma
        seen["as_other"] = blocks.register(pack("other", False), "other")  # named for another plugin: refused by the id rule
        seen["theirs"] = blocks.unregister("site")
        for name in ("origin_allowed", "originAllowed", "set_enabled", "setEnabled", "file", "files", "list", "bundle_packs", "bound_to", "_packs", "_owner", "__dict__"):
            seen["attr:" + name] = hasattr(blocks, name)
        for name in ("register", "unregister", "has", "registered", "pack", "get"):
            seen["has:" + name] = hasattr(blocks, name)
        for attempt in ("replace_register", "new_attr", "delete"):
            try:
                if attempt == "replace_register":
                    blocks.register = lambda *a, **k: None
                elif attempt == "new_attr":
                    blocks.evil = 1
                else:
                    del blocks.register
                seen[attempt] = "allowed"
            except AttributeError:
                seen[attempt] = "refused"
        try:
            services.set("site.blocks", {})
            seen["set_blocks"] = "allowed"
        except Exception as err:  # noqa: BLE001
            seen["set_blocks"] = str(err)
        try:
            services.set("site", object())  # a name nobody provided: a plugin may share it, but it is not the site service
            seen["set_site"] = "shared"
        except Exception as err:  # noqa: BLE001
            seen["set_site"] = str(err)
        try:
            services.nope = 1
            seen["set_attr"] = "allowed"
        except AttributeError:
            seen["set_attr"] = "refused"
        seen["raw"] = hasattr(services, "_values")

    result = boot(tmp_path, lambda b: (b.add_plugin(site_entry), b.add_plugin(provider("gamma", 80, attempts, ["site-blocks"]))))
    assert seen["site"] is None
    assert seen["own"]["ok"] is True
    assert result.builder.plugin_services.get("site.blocks").get("gamma")["plugin"] == "gamma"
    assert seen["as_other"]["ok"] is False and seen["as_other"]["errors"][0]["code"] == "invalid_pack_id"
    assert seen["theirs"] is False
    assert [k for k, v in seen.items() if k.startswith("attr:") and v] == []
    assert all(seen["has:" + n] for n in ("register", "unregister", "has", "registered", "pack", "get"))
    assert (seen["replace_register"], seen["new_attr"], seen["delete"]) == ("refused", "refused", "refused")
    assert "cannot provide the service" in seen["set_blocks"] and 'already provided by the plugin "site"' in seen["set_blocks"]
    assert seen["set_attr"] == "refused" and seen["raw"] is False
    # the loader's own state: the plugin failed? it caught its own errors, so it loaded
    assert state(result, "gamma").status == "loaded"
    # the host's view is the registry itself, with the owner as an argument
    host = result.builder.plugin_services.get("site.blocks")
    assert host.register(pack("hostmade", False), "hostmade")["ok"] is True and host.list(1, 50)["total"] == 2


def test_the_bound_services_and_the_block_facade_expose_no_registry_through_an_attribute_or_a_self():
    from qodalis_server.server_plugins.qd_server_plugins import QdBoundServices, QdPluginServices
    from qodalis_server_site.block_packs import BoundBlockPacks, SiteBlockPacks

    services = QdPluginServices()
    shared = SiteBlockPacks(now=lambda: 0, warn=lambda *a: None)
    services.set("site.blocks", shared)
    bound = QdBoundServices(services, "alpha", None)
    for member in ("get", "set", "has", "names"):
        fn = getattr(bound, member)
        assert getattr(fn, "__self__", None) is None, member
    for private in ("_services", "_owner", "_claim", "bound", "bound_to"):
        assert not hasattr(bound, private)
    # nothing reachable through a public attribute can bind as another plugin (tidiness, not a boundary: introspecting closures is out of scope)
    assert not hasattr(QdPluginServices, "bound")
    for member in ("get", "set", "has", "names"):
        assert not [a for a in dir(getattr(bound, member)) if "bound" in a.lower() and not a.startswith("_")]
    assert sorted(a for a in dir(bound) if not a.startswith("_")) == ["get", "has", "names", "set"]
    facade = bound.get("site.blocks")
    assert isinstance(facade, BoundBlockPacks)
    for member in ("register", "unregister", "has", "registered", "pack", "get"):
        assert getattr(getattr(facade, member), "__self__", None) is None, member
    # the behaviour is the same
    assert bound.has("site.blocks") and bound.names("site.") == ["site.blocks"]
    with pytest.raises(RuntimeError):
        bound.set("site.blocks", object())
    with pytest.raises(AttributeError):
        bound.get = None  # type: ignore[misc]
    with pytest.raises(AttributeError):
        facade.has = None  # type: ignore[misc]
    assert facade.has("nothing") is False and facade.registered("nothing") is False
