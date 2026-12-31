"""Plugin dependencies in the server marketplace (admin plugin): the plan of install, update and remove, installing a
plugin with what it requires (dependencies first, each wheel's integrity checked), ``dependencies: false``, conflicts
(409 ``dependency-conflict``), uninstall and update protection (``has-dependents``, ``breaks-dependents``, ``force``),
the installed list's fields, the dependency graph and ``admin plugins deps``."""

from __future__ import annotations

import json
from typing import Any, Optional

import pytest

from qodalis_server.models.qd_installed_plugin import QdInstalledPlugin
from qodalis_server_abstractions import QdPluginEntryInfo

from .command_helpers import V1
from .server_plugin_helpers import FakeServerNet, deps_package, forget_fixture_modules, read_installed
from .test_server_plugin_marketplace import BASE, Host


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_fixture_modules()
    yield
    forget_fixture_modules()


@pytest.fixture
def start(tmp_path: Any):
    hosts: list[Host] = []

    def make(data: str = "data", **kwargs: Any) -> Host:
        host = Host(str(tmp_path / data), **kwargs)
        hosts.append(host)
        return host

    yield make
    for h in hosts:
        h.close()


def shop() -> FakeServerNet:
    net = FakeServerNet()
    net.publish_deps("contacts", [{"version": "1.1.0"}, {"version": "1.3.0"}])
    net.publish_deps("media", [{"version": "1.0.0"}])
    net.publish_deps("smtp", [{"version": "1.0.0", "provides": ["messaging.email"]}])
    net.publish_deps("store", [
        {"version": "1.0.0", "requires": {"contacts": ">=1.2", "media": "*"}, "optional": {"search": "*"}},
        {"version": "2.0.0", "requires": {"contacts": ">=1.2"}},
    ])
    net.publish_deps("site", [{"version": "1.0.0", "requires": {"store": "^1.0"}}])
    net.publish_deps("mailer", [{"version": "1.0.0", "requiresCapability": ["messaging.email"]}])
    net.publish_deps("orphan", [{"version": "1.0.0", "requires": {"nowhere": "*"}}])
    net.publish_deps("secure", [{"version": "1.0.0", "requires": {"vault": "*"}}])
    net.publish_deps("vault", [{"version": "1.0.0", "autoInstall": False}])
    net.publish_deps("gallery", [{"version": "1.0.0", "requires": {"media": "*", "broken": "*"}}])
    net.publish_deps("broken", [{"version": "1.0.0", "tampered": True}])
    return net


def plan(host: Host, **query: str) -> Any:
    return host.client.get(f"{BASE}/plan", params=query, headers=host.auth())


def installed_json(host: Host) -> list[dict[str, Any]]:
    return read_installed(host.dir)


def pending_descriptions(host: Host) -> list[str]:
    return [p["description"] for p in host.result.restart.status()["pending"]]


# --------------------------------------------------------------------------- the plan


def test_plan_install_what_is_installed_with_it_optional_and_capability_needs_conflicts(start):
    h = start(net=shop())
    assert plan(h, action="install", name="store").json() == {
        "action": "install",
        "ok": True,
        "plugin": {"name": "store", "version": "2.0.0"},
        "install": [{"name": "contacts", "package": deps_package("contacts"), "version": "1.3.0", "range": ">=1.2", "requiredBy": ["store"]}],
        "update": [],
        "satisfied": [],
        "optional": [],
        "capabilities": [],
        "conflicts": [],
        "dependents": [],
    }
    v1 = plan(h, action="install", name="store", version="1.0.0").json()
    assert [i["name"] for i in v1["install"]] == ["contacts", "media"]
    assert v1["optional"] == [{"name": "search", "range": "*", "installed": False}]

    mailer = plan(h, action="install", name="mailer").json()
    assert mailer["ok"] is False
    assert mailer["conflicts"] == [{
        "id": "messaging.email", "kind": "capability", "reason": "capability",
        "message": "mailer needs a plugin that provides messaging.email: none is installed (the plugin store has: smtp)",
        "requiredBy": ["mailer"],
    }]
    orphan = plan(h, action="install", name="orphan").json()
    assert orphan["conflicts"] == [{
        "id": "nowhere", "kind": "requires", "reason": "missing", "range": "*",
        "message": "orphan needs nowhere *: the plugin store has no such plugin", "requiredBy": ["orphan"],
    }]
    secure = plan(h, action="install", name="secure").json()
    assert [(c["id"], c["reason"]) for c in secure["conflicts"]] == [("vault", "needs-setup")]

    assert plan(h, action="nope", name="store").status_code == 400
    assert plan(h, action="remove", name="store").status_code == 404


def test_a_plugin_the_host_has_satisfies_a_requirement_out_of_range_it_is_a_conflict(start):
    net = shop()
    net.publish_deps("portal", [{"version": "1.0.0", "requires": {"users": ">=1.0"}}])
    net.publish_deps("newer", [{"version": "1.0.0", "requires": {"users": ">=2"}}])
    h = start(net=net, configure=lambda b: b.add_installed_plugin(
        QdInstalledPlugin(id="qodalis-server-plugin-users", name="Users", version="1.0.0b35"),
    ))
    portal = plan(h, action="install", name="portal").json()
    assert portal["ok"] is True
    assert portal["satisfied"] == [{"name": "users", "version": "1.0.0b35", "range": ">=1.0", "source": "host"}]
    newer = plan(h, action="install", name="newer").json()
    assert newer["conflicts"] == [{
        "id": "users", "kind": "requires", "reason": "incompatible", "range": ">=2", "found": "1.0.0b35",
        "message": "newer needs users >=2: the host has 1.0.0b35 (update it in code)", "requiredBy": ["newer"],
    }]


# --------------------------------------------------------------------------- installing with dependencies


def test_installs_what_it_requires_first_each_wheel_checked_loaded_in_that_order_at_the_next_start(start):
    net = shop()
    h = start(net=net)
    res = h.install({"name": "store", "version": "1.0.0"})
    assert res.status_code == 202
    body = res.json()
    assert (body["name"], body["version"], body["requires"], body["optional"]) == (
        "store", "1.0.0", {"contacts": ">=1.2", "media": "*"}, {"search": "*"},
    )
    assert body["installed"] == [
        {"name": "contacts", "version": "1.3.0"}, {"name": "media", "version": "1.0.0"}, {"name": "store", "version": "1.0.0"},
    ]
    assert [(r["name"], r["version"], r.get("auto", False)) for r in installed_json(h)] == [
        ("contacts", "1.3.0", True), ("media", "1.0.0", True), ("store", "1.0.0", False),
    ]
    assert installed_json(h)[2]["requires"] == {"contacts": ">=1.2", "media": "*"}
    assert installed_json(h)[2]["optional"] == {"search": "*"}
    assert pending_descriptions(h) == [
        "Install contacts 1.3.0 (required by store)", "Install media 1.0.0 (required by store)", "Install store 1.0.0",
    ]
    assert [a.details for a in h.audit] == [
        f"{deps_package('contacts')}==1.3.0", f"{deps_package('media')}==1.0.0", f"{deps_package('store')}==1.0.0",
    ]

    forget_fixture_modules()
    nxt = start(net=net, lifespan=True)
    assert [(s.name, s.status) for s in nxt.result.server_plugins.states()] == [
        ("contacts", "loaded"), ("media", "loaded"), ("store", "loaded"),
    ]
    installed = nxt.get("/installed").json()
    contacts = next(p for p in installed if p["name"] == "contacts")
    assert (contacts["auto"], contacts["dependents"]) == (True, ["store"])
    store = next(p for p in installed if p["name"] == "store")
    assert [(d["kind"], d["id"], d["status"], d.get("version")) for d in store["dependencies"]] == [
        ("requires", "contacts", "ok", "1.3.0"), ("requires", "media", "ok", "1.0.0"), ("optional", "search", "missing", None),
    ]


def test_dependencies_false_installs_the_plugin_alone_it_needs_its_dependencies_at_the_next_start(start):
    net = shop()
    h = start(net=net)
    res = h.install({"name": "store", "dependencies": False})
    assert res.status_code == 202
    assert res.json()["installed"] == [{"name": "store", "version": "2.0.0"}]
    assert [r["name"] for r in installed_json(h)] == ["store"]
    forget_fixture_modules()
    nxt = start(net=net, lifespan=True)
    installed = nxt.get("/installed").json()
    assert [(p["name"], p["status"]) for p in installed] == [("store", "needs-dependencies")]
    assert [(d["id"], d["status"]) for d in installed[0]["dependencies"]] == [("contacts", "missing")]
    saved = installed_json(h)[0]
    assert saved["status"] == "needs-dependencies"
    assert [(d["id"], d["status"]) for d in saved["unmetDependencies"]] == [("contacts", "missing")]
    assert h.install({"name": "x", "dependencies": "no"}).status_code == 400


def test_a_conflict_refuses_the_install_409_dependency_conflict_with_the_plan_nothing_is_installed(start):
    h = start(net=shop())
    res = h.install({"name": "orphan"})
    assert res.status_code == 409
    body = res.json()
    assert body["error"] == "dependency conflict: orphan needs nowhere *: the plugin store has no such plugin"
    assert body["code"] == "dependency-conflict"
    assert body["plan"]["ok"] is False
    assert [(c["id"], c["reason"]) for c in body["plan"]["conflicts"]] == [("nowhere", "missing")]
    assert h.pending() == []


def test_a_dependency_that_fails_its_integrity_check_stops_the_install_saying_what_was_installed_before_it(start):
    h = start(net=shop())
    res = h.install({"name": "gallery"})
    assert res.status_code == 502
    assert res.json() == {
        "error": f"broken (required by gallery): integrity mismatch: {deps_package('broken')}==1.0.0; installed before it: media@1.0.0",
        "code": "dependency-failed",
        "failed": "broken",
        "installed": [{"name": "media", "version": "1.0.0"}],
    }
    assert [r["name"] for r in installed_json(h)] == ["media"]


def test_updates_an_installed_dependency_out_of_range_to_the_newest_version_in_range(start):
    h = start(net=shop())
    assert h.install({"name": "contacts", "version": "1.1.0"}).status_code == 202
    assert plan(h, action="install", name="store").json()["update"] == [{
        "name": "contacts", "package": deps_package("contacts"), "from": "1.1.0", "version": "1.3.0", "range": ">=1.2",
        "requiredBy": ["store"],
    }]
    res = h.install({"name": "store"})
    assert res.json()["installed"] == [{"name": "contacts", "version": "1.3.0"}, {"name": "store", "version": "2.0.0"}]
    # Installed by hand first: not marked as a dependency
    assert [(r["name"], r["version"], r.get("auto", False)) for r in installed_json(h)] == [
        ("contacts", "1.3.0", False), ("store", "2.0.0", False),
    ]


# --------------------------------------------------------------------------- protecting dependents


def test_remove_is_refused_while_a_plugin_requires_it_409_has_dependents_unless_force(start):
    h = start(net=shop())
    assert h.install({"name": "store"}).status_code == 202
    p = plan(h, action="remove", name="contacts").json()
    assert (p["action"], p["ok"], p["plugin"], p["dependents"]) == (
        "remove", False, {"name": "contacts", "version": "1.3.0"}, [{"name": "store", "version": "2.0.0", "range": ">=1.2"}],
    )
    refused = h.remove("contacts")
    assert refused.status_code == 409
    assert refused.json() == {
        "error": "has dependents: store require contacts (force to remove it anyway)",
        "code": "has-dependents",
        "dependents": [{"name": "store", "version": "2.0.0", "range": ">=1.2"}],
    }
    assert h.client.delete(f"{BASE}/installed/contacts?force=nope", headers=h.auth()).status_code == 400
    assert h.client.delete(f"{BASE}/installed/contacts?force=true", headers=h.auth()).status_code == 202
    assert [r["name"] for r in installed_json(h)] == ["store"]
    # Nothing requires store
    assert h.remove("store").status_code == 202


def test_a_capability_only_it_provides_protects_it_too(start):
    h = start(net=shop())
    assert h.install({"name": "smtp"}).status_code == 202
    assert h.install({"name": "mailer"}).status_code == 202
    res = h.remove("smtp")
    assert res.status_code == 409
    assert res.json()["dependents"] == [{"name": "mailer", "version": "1.0.0", "range": "*"}]


def test_update_is_refused_when_it_leaves_a_dependents_range_409_breaks_dependents_unless_force(start):
    h = start(net=shop())
    assert h.install({"name": "site"}).status_code == 202
    assert [(r["name"], r["version"]) for r in installed_json(h)] == [
        ("contacts", "1.3.0"), ("media", "1.0.0"), ("store", "1.0.0"), ("site", "1.0.0"),
    ]
    p = plan(h, action="update", name="store").json()
    assert (p["action"], p["ok"], p["plugin"]) == ("update", False, {"name": "store", "version": "2.0.0"})
    assert p["satisfied"] == [{"name": "contacts", "version": "1.3.0", "range": ">=1.2", "source": "marketplace"}]
    assert p["dependents"] == [{"name": "site", "version": "1.0.0", "range": "^1.0"}]
    assert p["conflicts"] == [{
        "id": "site", "kind": "dependent", "reason": "breaks-dependent", "range": "^1.0", "found": "2.0.0",
        "message": "site needs store ^1.0, not 2.0.0",
    }]
    refused = h.update("store", {})
    assert refused.status_code == 409
    assert (refused.json()["code"], refused.json()["plan"]["ok"]) == ("breaks-dependents", False)
    assert h.update("store", {"force": "yes"}).status_code == 400
    forced = h.update("store", {"force": True})
    assert forced.status_code == 202
    body = forced.json()
    assert (body["version"], body["previousVersion"], body["auto"], body["installed"]) == (
        "2.0.0", "1.0.0", True, [{"name": "store", "version": "2.0.0"}],
    )


# --------------------------------------------------------------------------- the graph and the commands


def code_plugin(plugin_id: str, **declared: Any) -> Any:
    def create_plugin(context: Any) -> None:
        return None

    create_plugin.plugin = QdPluginEntryInfo(
        id=plugin_id, package=f"acme-server-plugin-{plugin_id}", version="1.0.0", **declared,
    )
    return create_plugin


def test_the_dependency_graph_nodes_and_edges_with_their_status_the_installed_list_and_admin_plugins_deps(start):
    def configure(b: Any) -> None:
        b.add_installed_plugin(QdInstalledPlugin(id="server-plugin-contacts", name="Contacts", version="1.3.0"))
        b.add_plugin(code_plugin("store", requires={"contacts": ">=1.2"}, optional={"search": "*"}))
        b.add_plugin(code_plugin("mailer", requires_capability=["messaging.email"]))
        b.add_plugin(code_plugin("accounts", provides=["auth"]))
        b.add_plugin(code_plugin("users-postgres", requires={"accounts": "before:*"}))

    h = start(net=shop(), lifespan=True, configure=configure)
    graph = h.client.get(f"{V1}/plugins/dependencies", headers=h.auth()).json()

    def node(pid: str) -> Optional[dict[str, Any]]:
        return next((n for n in graph["nodes"] if n["id"] == pid), None)

    assert node("store") == {
        "id": "store", "package": "acme-server-plugin-store", "version": "1.0.0", "status": "loaded", "source": "code",
        "provides": ["store"],
    }
    assert node("accounts")["provides"] == ["accounts", "auth"]
    assert node("contacts") == {
        "id": "contacts", "package": "server-plugin-contacts", "version": "1.3.0", "status": "loaded",
        "source": "host", "provides": ["contacts"],
    }
    assert node("mailer")["status"] == "needs-dependencies"
    assert node("search") == {"id": "search", "status": "missing", "provides": []}
    assert node("messaging.email") == {"id": "messaging.email", "status": "missing", "provides": []}
    for edge in (
        {"from": "store", "to": "contacts", "kind": "requires", "range": ">=1.2", "status": "ok", "version": "1.3.0"},
        {"from": "store", "to": "search", "kind": "optional", "range": "*", "status": "missing", "message": "needs search: not installed"},
        {
            "from": "mailer", "to": "messaging.email", "kind": "capability", "capability": "messaging.email",
            "status": "missing", "message": "needs a plugin that provides messaging.email: none is installed",
        },
        {"from": "users-postgres", "to": "accounts", "kind": "requires", "range": "*", "order": "before", "status": "ok", "version": "1.0.0"},
    ):
        assert edge in graph["edges"]

    # the installed list carries the new fields
    installed = h.client.get(f"{V1}/plugins/installed", headers=h.auth()).json()

    def item(package: str) -> dict[str, Any]:
        return next(p for p in installed if p["id"] == package)

    users = item("acme-server-plugin-accounts")
    assert (users["pluginId"], users["provides"], users["dependents"]) == ("accounts", ["auth"], ["users-postgres"])
    mailer = item("acme-server-plugin-mailer")
    assert (mailer["status"], mailer["requiresCapability"]) == ("needs-dependencies", ["messaging.email"])
    # every item has its pluginId; a host package its dependents
    contacts = item("server-plugin-contacts")
    assert (contacts["pluginId"], contacts["dependents"]) == ("contacts", ["store"])
    assert item("qodalis-server")["pluginId"] == "qodalis-server"
    assert all(isinstance(p.get("pluginId"), str) for p in installed)

    # admin plugins deps
    def run(line: str) -> str:
        return h.run(line).plain

    assert run("admin plugins deps store") == "\n".join([
        "store 1.0.0", "Status: loaded", "Source: code", "Required by: none",
        "Dependency | Kind | Status | Detail",
        "contacts >=1.2 | requires | ok | 1.3.0",
        "search | optional | missing | needs search: not installed",
    ])
    assert run("admin plugins deps accounts") == "\n".join([
        "accounts 1.0.0", "Status: loaded", "Source: code", "Required by: users-postgres", "Requires nothing.",
    ])
    every = run("admin plugins deps")
    assert "store" in every
    assert "users-postgres" in every
    assert "1 plugin(s) need other plugins: mailer: messaging.email (missing)" in every
    v2 = h.client.post(f"{V1}/execute", headers=h.auth(), json={
        "command": "admin", "chainCommands": ["plugins", "deps"], "outputVersion": 2,
    }).json()["outputs"]
    assert [o["type"] for o in v2] == ["table", "callout"]
    assert "admin plugins deps store" in v2[0]["rowCommands"]
    assert v2[1]["tone"] == "warning" and v2[1]["title"] == "1 plugin(s) need other plugins"
    unknown = h.run("admin plugins deps nope")
    assert unknown.text == "Error: unknown plugin: nope (admin plugins deps lists them)"
    assert unknown.exit_code == 1
    two = h.run("admin plugins deps a b")
    assert (two.text, two.exit_code) == ("Error: name one plugin: admin plugins deps [id]", 1)
    assert h.run("admin plugins deps store").exit_code == 0
    as_json = json.loads(run("admin plugins deps accounts --json"))
    assert (as_json["node"]["id"], as_json["dependents"]) == ("accounts", ["users-postgres"])


def test_admin_plugins_install_with_the_plugins_it_requires_no_deps_remove_and_update_refuse_without_force(start):
    h = start(net=shop(), anonymous_admin=True)

    def run(line: str) -> str:
        return h.run(line).plain

    assert run("admin plugins install store@1.0.0 --dry-run") == "\n".join([
        "Plugin | Action | Version | From | Detail",
        "store | install | 1.0.0 |  | ",
        "contacts | install | 1.3.0 |  | required by store (>=1.2)",
        "media | install | 1.0.0 |  | required by store (*)",
        "search | optional |  |  | not installed (*)",
        "The plan can be carried out: Nothing was changed (--dry-run).",
    ])
    assert h.pip.calls == []
    assert run("admin plugins install store@1.0.0") == "\n".join([
        "Plugin | Action | Version | From | Detail",
        "store | install | 1.0.0 |  | ",
        "contacts | install | 1.3.0 |  | required by store (>=1.2)",
        "media | install | 1.0.0 |  | required by store (*)",
        "search | optional |  |  | not installed (*)",
        f"Installed store: {deps_package('store')}==1.0.0.",
        "With the plugins it requires: contacts 1.3.0, media 1.0.0.",
        "Restart required: Restart the server to apply it: admin restart (or the Console).",
        "Restart: admin restart",
    ])
    assert run("admin plugins install site --no-deps --dry-run") == (
        "Installed alone (--no-deps): nothing else is installed with it. Nothing was changed (--dry-run)."
    )
    assert run("admin plugins install site --no-deps") == "\n".join([
        f"Installed site: {deps_package('site')}==1.0.0.",
        "Not installed with it (--no-deps): store.",
        "Restart required: Restart the server to apply it: admin restart (or the Console).",
        "Restart: admin restart",
    ])
    dry = h.run("admin plugins remove contacts --dry-run")
    assert dry.exit_code == 1
    assert dry.plain.split("\n")[-1] == (
        "The plan cannot be carried out as is: Installed plugins require it: store (>=1.2); --force removes it anyway."
    )
    assert run("admin plugins install orphan") == (
        "Error: dependency conflict: orphan needs nowhere *: the plugin store has no such plugin\n"
        "Install it alone with --no-deps (it then waits for its dependencies)."
    )
    assert run("admin plugins remove contacts") == "Error: has dependents: store require contacts (force to remove it anyway)"
    assert run("admin plugins update store") == "Error: breaks dependents: site needs store ^1.0, not 2.0.0 (force to update anyway)"
    assert "Updated store from 1.0.0 to 2.0.0." in run("admin plugins update store --force")
    assert "Removed contacts" in run("admin plugins remove contacts --force")
    assert run("admin plugins remove media") == (
        "This command needs an answer (Remove the server plugin media 1.0.0?). Run it in an interactive terminal, or pass --yes"
    )


# --------------------------------------------------------------------------- capabilities a plugin declares


def test_capabilities_the_plan_the_install_answer_the_installed_list_and_installed_json_carry_the_known_ones_sorted(start):
    net = FakeServerNet()
    net.publish_deps("widgets", [{"version": "1.0.0", "capabilities": ["visitor-scripts", "site-blocks", "launch-missiles"]}])
    net.publish_deps("plain", [{"version": "1.0.0"}])
    h = start(net=net)
    widgets = plan(h, action="install", name="widgets").json()
    assert widgets["plugin"] == {"name": "widgets", "version": "1.0.0", "capabilities": ["site-blocks", "visitor-scripts"]}
    assert plan(h, action="install", name="plain").json()["plugin"] == {"name": "plain", "version": "1.0.0"}
    res = h.install({"name": "widgets"})
    assert res.status_code == 202
    assert res.json()["capabilities"] == ["site-blocks", "visitor-scripts"]
    rows = h.client.get(f"{BASE}/installed", headers=h.auth()).json()
    assert next(p for p in rows if p["name"] == "widgets")["capabilities"] == ["site-blocks", "visitor-scripts"]
    assert next(r for r in installed_json(h) if r["name"] == "widgets")["capabilities"] == ["site-blocks", "visitor-scripts"]
