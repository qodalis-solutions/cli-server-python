"""Plugin dependencies in the loader: dependencies load first, a plugin whose hard dependency is missing, incompatible
or did not load is ``needs-dependencies`` (registers nothing, listed, kept in installed.json, notified, resolved once
it loads), the effective order moves a dependency before a config store's threshold, host packages count as loaded,
``context.provide`` and ``context.plugin``."""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Callable, Optional

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.models.cli_installed_plugin import CliInstalledPlugin
from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .server_plugin_helpers import forget_fixture_modules, read_installed, write_installed

MODULE_PREFIX = "qcli_deps_"


def _forget() -> None:
    for name in [m for m in sys.modules if m.startswith(MODULE_PREFIX)]:
        del sys.modules[name]
    forget_fixture_modules()


@pytest.fixture(autouse=True)
def _clean_modules():
    _forget()
    yield
    _forget()


def start(tmp_path: Any, configure: Any = None, data_dir: Optional[str] = None) -> Any:
    """A server whose plugins are loaded (the app's startup ran)."""
    result = create_cli_server(CliServerOptions(
        data_dir=data_dir or str(tmp_path / "data"), configure=configure, allow_anonymous_admin=True,
    ))
    with TestClient(result.app):
        pass
    return result


def entry(log: list[str], plugin_id: str, *, order: Optional[int] = None, run: Optional[Callable[[Any], Any]] = None,
          version: str = "1.0.0", **declared: Any) -> Any:
    """A code plugin that records when it loads (``log``) and does ``run`` with its context."""

    def create_plugin(context: Any) -> Any:
        log.append(plugin_id)
        return run(context) if run else None

    create_plugin.plugin = CliPluginEntryInfo(
        id=plugin_id, package=f"acme-cli-server-plugin-{plugin_id}", version=version, **declared,
    )
    if order is not None:
        create_plugin.order = order
    return create_plugin


def state_of(result: Any, name: str) -> Optional[dict[str, Any]]:
    return next((s.to_dict() for s in result.server_plugins.states() if s.name == name), None)


def installed_of(result: Any, package: str) -> Optional[dict[str, Any]]:
    return next((p.to_dict() for p in result.builder.installed_plugins if p.id == package), None)


def test_loads_a_dependency_first_and_lists_the_declarations_the_statuses_and_the_dependents(tmp_path):
    log: list[str] = []
    result = start(tmp_path, lambda b: (
        b.add_plugin(entry(log, "store", requires={"contacts": ">=1.2"}, optional={"search": "*"})),
        b.add_plugin(entry(log, "contacts", version="1.3.0", provides=["contacts.directory"])),
    ))
    assert log == ["contacts", "store"]
    store = state_of(result, "store")
    assert store["status"] == "loaded"
    assert store["requires"] == {"contacts": ">=1.2"}
    assert store["optional"] == {"search": "*"}
    assert store["dependencies"] == [
        {"kind": "requires", "id": "contacts", "range": ">=1.2", "status": "ok", "version": "1.3.0"},
        {"kind": "optional", "id": "search", "range": "*", "status": "missing", "message": "needs search: not installed"},
    ]
    contacts = state_of(result, "contacts")
    assert (contacts["status"], contacts["provides"], contacts["dependents"]) == ("loaded", ["contacts.directory"], ["store"])
    listed = installed_of(result, "acme-cli-server-plugin-contacts")
    assert (listed["pluginId"], listed["provides"], listed["dependents"]) == ("contacts", ["contacts.directory"], ["store"])
    assert "status" not in listed


def test_a_missing_or_incompatible_dependency_needs_dependencies_nothing_registered_listed_notified(tmp_path, caplog):
    log: list[str] = []

    class StoreModule:
        name = "store"
        processors: list[Any] = []

    with caplog.at_level(logging.WARNING, logger="qodalis_cli.server_plugins"):
        result = start(tmp_path, lambda b: (
            b.add_plugin(entry(
                log, "store", requires={"contacts": "*", "media": ">=2"}, optional={"search": "*"}, run=lambda c: StoreModule(),
            )),
            b.add_plugin(entry(log, "media", version="1.1.0")),
            b.add_plugin(entry(log, "notes")),
        ))
    assert log == ["media", "notes"]
    store = state_of(result, "store")
    assert store["status"] == "needs-dependencies"
    assert [(d["id"], d["status"], d.get("version"), d["message"]) for d in store["dependencies"]] == [
        ("contacts", "missing", None, "needs contacts: not installed"),
        ("media", "incompatible", "1.1.0", "needs media >=2: 1.1.0 is installed"),
        # kept in the state, never listed as a problem
        ("search", "missing", None, "needs search: not installed"),
    ]
    listed = installed_of(result, "acme-cli-server-plugin-store")
    assert (listed["status"], listed["pluginId"]) == ("needs-dependencies", "store")
    note = result.notifications.get("plugin.needs-dependencies:store")
    assert (note["kind"], note["severity"], note["title"], note["message"], note["link"]) == (
        "plugin", "warning", "Plugin store needs other plugins",
        "needs contacts: not installed\nneeds media >=2: 1.1.0 is installed", "/plugins/acme-cli-server-plugin-store",
    )
    assert [d["id"] for d in note["data"]["dependencies"]] == ["contacts", "media"]
    # the log line lists what blocks it only (search is optional)
    lines = [r.getMessage() for r in caplog.records if "needs dependencies" in r.getMessage()]
    assert lines == ["store needs dependencies: contacts (missing), media >=2 (found 1.1.0)"]


def test_a_dependency_that_fails_or_needs_configuration_makes_its_dependents_not_loaded_optional_ones_load(tmp_path):
    log: list[str] = []

    def boom(context: Any) -> Any:
        raise RuntimeError("no database")

    result = start(tmp_path, lambda b: (
        b.add_plugin(entry(log, "site", requires={"store": "*"})),
        b.add_plugin(entry(log, "store", requires={"contacts": "*"})),
        b.add_plugin(entry(log, "contacts", run=boom)),
        b.add_plugin(entry(log, "notes", optional={"contacts": "*"})),
        b.add_plugin(entry(log, "mail", requires={"smtp": "*"})),
        b.add_plugin(entry(log, "smtp", run=lambda c: c.needs_configuration("settings.host"))),
    ))
    assert log == ["contacts", "notes", "smtp"]
    assert state_of(result, "contacts")["status"] == "failed"
    store = state_of(result, "store")
    assert store["status"] == "needs-dependencies"
    assert [(d["id"], d["status"], d["message"]) for d in store["dependencies"]] == [
        ("contacts", "not-loaded", "needs contacts: it did not load"),
    ]
    assert [(d["id"], d["status"]) for d in state_of(result, "site")["dependencies"]] == [("store", "not-loaded")]
    assert [(d["id"], d["status"]) for d in state_of(result, "mail")["dependencies"]] == [("smtp", "not-loaded")]
    assert state_of(result, "notes")["status"] == "loaded"


def test_the_effective_order_a_dependency_of_an_early_plugin_loads_before_it(tmp_path):
    log: list[str] = []
    result = start(tmp_path, lambda b: (
        b.add_plugin(entry(log, "other", order=30)),
        b.add_plugin(entry(log, "auth", order=10, requires={"crypto": "*"})),
        b.add_plugin(entry(log, "crypto", order=50)),
    ))
    assert log == ["crypto", "auth", "other"]
    # the state keeps the plugin's own order
    assert state_of(result, "crypto")["order"] == 50


def test_a_host_package_satisfies_a_requirement_its_python_version_is_checked(tmp_path):
    log: list[str] = []
    result = start(tmp_path, lambda b: (
        b.add_installed_plugin(CliInstalledPlugin(id="qodalis-cli-server-plugin-contacts", name="Contacts", version="1.0.0b35")),
        b.add_plugin(entry(log, "portal", requires={"contacts": ">=1.0"})),
        b.add_plugin(entry(log, "newer", requires={"contacts": ">=1.0.0-beta.40"})),
    ))
    assert log == ["portal"]
    newer = state_of(result, "newer")
    assert newer["status"] == "needs-dependencies"
    assert [(d["id"], d["status"], d["version"]) for d in newer["dependencies"]] == [("contacts", "incompatible", "1.0.0-beta.35")]


def test_a_capability_is_satisfied_by_any_provider_which_loads_first(tmp_path):
    log: list[str] = []
    result = start(tmp_path, lambda b: (
        b.add_plugin(entry(log, "store", requires_capability=["messaging.email"])),
        b.add_plugin(entry(log, "smtp", provides=["messaging.email"])),
        b.add_plugin(entry(log, "lonely", requires_capability=["payments"])),
    ))
    assert log == ["smtp", "store"]
    assert state_of(result, "store")["dependencies"] == [
        {"kind": "capability", "id": "messaging.email", "status": "ok", "providedBy": ["smtp"]},
    ]
    assert state_of(result, "store")["requiresCapability"] == ["messaging.email"]
    lonely = state_of(result, "lonely")
    assert lonely["status"] == "needs-dependencies"
    assert [(d["id"], d["status"]) for d in lonely["dependencies"]] == [("payments", "missing")]


def test_context_provide_shares_a_service_and_context_plugin_describes_plugins_and_host_packages(tmp_path, caplog):
    log: list[str] = []
    seen: dict[str, Any] = {}

    class Index:
        def query(self) -> int:
            return 42

    def store(c: Any) -> None:
        seen["search"] = c.plugin("search")
        seen["broken"] = c.plugin("broken")
        seen["core"] = c.plugin("qodalis-cli-server")
        seen["unknown"] = c.plugin("nope")
        seen["later"] = c.plugin("late")
        seen["service"] = c.services.get("search.index").query()
        c.provide("search.index", "replaced")
        seen["replaced"] = c.services.get("search.index")

    def boom(c: Any) -> None:
        raise RuntimeError("boom")

    with caplog.at_level(logging.WARNING, logger="qcli.plugin.store"):
        start(tmp_path, lambda b: (
            b.add_plugin(entry(log, "search", provides=["search.index"], run=lambda c: c.provide("search.index", Index()))),
            b.add_plugin(entry(log, "broken", run=boom)),
            b.add_plugin(entry(log, "store", optional={"search": "*", "broken": "*"}, run=store)),
            b.add_plugin(entry(log, "late", order=90)),
        ))
    assert (seen["search"].id, seen["search"].version, seen["search"].status) == ("search", "1.0.0", "loaded")
    assert (seen["broken"].id, seen["broken"].version, seen["broken"].status) == ("broken", "1.0.0", "failed")
    assert (seen["core"].id, seen["core"].status) == ("qodalis-cli-server", "loaded")
    assert seen["unknown"] is None
    assert seen["later"] is None
    assert seen["service"] == 42
    assert seen["replaced"] == "replaced"
    assert any("replaces the service search.index provided by search" in r.getMessage() for r in caplog.records)


def test_without_declarations_nothing_new_is_listed(tmp_path):
    log: list[str] = []
    result = start(tmp_path, lambda b: b.add_plugin(entry(log, "plain")))
    state = state_of(result, "plain")
    for key in ("requires", "optional", "requiresCapability", "provides", "dependencies", "dependents"):
        assert key not in state
    assert installed_of(result, "acme-cli-server-plugin-plain")["pluginId"] == "plain"


# --------------------------------------------------------------------------- installed.json


def plugins_dir(data_dir: str) -> str:
    return os.path.join(data_dir, "server-plugins")


def record(name: str, version: str = "1.0.0", **extra: Any) -> dict[str, Any]:
    return {
        "name": name, "package": f"qcli-deps-{name}", "version": version, "integrity": "sha256-test",
        "installedAt": "2026-12-02T10:00:00.000Z", "installedBy": "admin", **extra,
    }


def write_package(data_dir: str, name: str, version: str, plugin_info: Optional[dict[str, Any]] = None) -> None:
    """A server plugin as ``pip install --target`` leaves it: its module (``create_plugin`` writes its name to
    ``loaded.txt`` of the data directory; ``plugin`` when given) and its ``.dist-info`` with the entry point."""
    directory = plugins_dir(data_dir)
    module = f"{MODULE_PREFIX}{name.replace('-', '_')}"
    os.makedirs(os.path.join(directory, module), exist_ok=True)
    code = [
        "import os",
        "def create_plugin(context):",
        "    with open(os.path.join(context.server_data_dir, 'loaded.txt'), 'a') as f:",
        f"        f.write({name!r} + '\\n')",
    ]
    if plugin_info is not None:
        code.append(f"plugin = {plugin_info!r}")
    with open(os.path.join(directory, module, "__init__.py"), "w") as f:
        f.write("\n".join(code) + "\n")
    dist = f"qcli-deps-{name}"
    info = os.path.join(directory, f"{dist.replace('-', '_')}-{version}.dist-info")
    os.makedirs(info, exist_ok=True)
    with open(os.path.join(info, "METADATA"), "w") as f:
        f.write(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n")
    with open(os.path.join(info, "entry_points.txt"), "w") as f:
        f.write(f"[qodalis_cli.plugins]\n{name} = {module}:create_plugin\n")
    with open(os.path.join(info, "RECORD"), "w") as f:
        f.write(f"{module}/__init__.py,,\n")


def loaded(data_dir: str) -> list[str]:
    path = os.path.join(data_dir, "loaded.txt")
    if not os.path.isfile(path):
        return []
    with open(path) as f:
        return [line for line in f.read().splitlines() if line]


def test_keeps_needs_dependencies_with_the_unmet_dependencies_cleared_once_they_are_installed(tmp_path):
    data_dir = str(tmp_path / "data")
    write_package(data_dir, "store", "1.2.0")
    write_installed(plugins_dir(data_dir), [record("store", "1.2.0", requires={"contacts": ">=1.2"}, optional={"search": "*"})])
    first = start(tmp_path, data_dir=data_dir)
    assert loaded(data_dir) == []
    store = state_of(first, "store")
    assert (store["status"], store["source"], store["requires"]) == ("needs-dependencies", "marketplace", {"contacts": ">=1.2"})
    saved = read_installed(plugins_dir(data_dir))[0]
    assert saved["status"] == "needs-dependencies"
    assert saved["unmetDependencies"] == [
        {"kind": "requires", "id": "contacts", "range": ">=1.2", "status": "missing", "message": "needs contacts >=1.2: not installed"},
    ]
    assert first.notifications.get("plugin.needs-dependencies:store")["message"] == "needs contacts >=1.2: not installed"

    # contacts installed: both load, contacts first; the status and the notification go
    _forget()
    write_package(data_dir, "contacts", "1.3.0")
    write_installed(plugins_dir(data_dir), [saved, record("contacts", "1.3.0")])
    second = start(tmp_path, data_dir=data_dir)
    assert loaded(data_dir) == ["contacts", "store"]
    saved = read_installed(plugins_dir(data_dir))[0]
    assert "status" not in saved
    assert "unmetDependencies" not in saved
    assert saved["requires"] == {"contacts": ">=1.2"}
    assert second.notifications.get("plugin.needs-dependencies:store") is None


def test_a_plugin_requiring_an_installed_package_that_cannot_be_prepared_is_not_loaded(tmp_path):
    data_dir = str(tmp_path / "data")
    write_package(data_dir, "store", "1.0.0")
    write_installed(plugins_dir(data_dir), [record("store", requires={"contacts": "*"}), record("contacts")])
    result = start(tmp_path, data_dir=data_dir)
    assert state_of(result, "contacts")["status"] == "failed"
    store = state_of(result, "store")
    assert store["status"] == "needs-dependencies"
    assert [(d["id"], d["status"]) for d in store["dependencies"]] == [("contacts", "not-loaded")]


def test_a_field_of_the_entry_wins_over_the_record(tmp_path):
    data_dir = str(tmp_path / "data")
    write_package(data_dir, "store", "1.0.0", {"id": "store", "package": "qcli-deps-store", "requires": {}})
    write_installed(plugins_dir(data_dir), [record("store", requires={"contacts": "*"}, provides=["shop"])])
    result = start(tmp_path, data_dir=data_dir)
    store = state_of(result, "store")
    assert (store["status"], store["provides"]) == ("loaded", ["shop"])
    assert "requires" not in store
    assert json.loads(json.dumps(read_installed(plugins_dir(data_dir))[0])).get("status") is None
