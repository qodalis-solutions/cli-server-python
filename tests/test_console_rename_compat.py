"""The Qodalis Console rename (spec 2026-12-02-qodalis-console-rename-design, section 3): everything that worked under
the old "dashboard" names keeps working next to the new ones.  Old and new routes with the same protection, the
permission ``dashboard:install`` equivalent to ``console:install`` in every grant source, both events, the config
provider alias and the copy of values saved under the old id, the data folder move, both official package name
families, ``consolePlugins`` / ``dashboardPlugins``, ``consoleApi`` before ``dashboardApi``, ``admin console`` and its
alias ``admin dashboard``, the plugin members under their old names, and every deprecated Python name and module path.
The same cases as the Node server's ``console-rename-compat.test.ts``."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import shutil
import subprocess
import sys
from typing import Any

import pytest
from fastapi import APIRouter
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.create_cli_server import CliServerConfigOptions
from qodalis_cli.extensions.cli_builder import CliBuilder
from qodalis_cli.security import auth_can, set_auth_context
from qodalis_cli.services.cli_command_registry import CliCommandRegistry
from qodalis_cli_admin import (
    AdminBuildDeps,
    CliAdminBuilder,
    ConsoleMarketplace,
    ConsoleMarketplaceDeps,
    ConsoleMarketplaceOptions,
    UpdateChecker,
    UpdateCheckerDeps,
    console_plugin_id,
    resolve_console_plugins_dir,
    same_console_plugin,
)
from qodalis_cli_server_abstractions import (
    CliCommandProcessor,
    InMemoryConfigStore,
    canonical_cli_permission,
    cli_permission_matches,
    equivalent_cli_permissions,
    has_cli_permission,
    with_cli_permission_aliases,
)
from qodalis_cli_server_abstractions.console_modules import (
    console_module_identity,
    console_module_package_names,
    console_module_page,
    find_console_module,
    find_dashboard_module,
    official_console_module_id,
)
from qodalis_cli_users.permissions import has_permission as users_has_permission
from qodalis_cli_users.permissions import permission_matches as users_permission_matches

from .command_helpers import V1
from .console_marketplace_helpers import BASE, JOBS, LEGACY_BASE, MARKET, TICKETS, FakeNet, start  # noqa: F401 (fixture)

#: The new name of the official Jobs module; ``JOBS`` of the helpers is its old name.
NEW_JOBS = "@qodalis/console-module-jobs"
LEGACY_JOBS = JOBS
CONFIG = f"{V1}/config"
SETTINGS = {"entries": [{"key": "refreshSeconds", "type": "number", "default": 30, "validation": {"min": 5, "max": 3600}}]}
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def extension_events(h: Any) -> tuple[list[Any], list[Any]]:
    """Both events a marketplace change publishes."""
    current: list[Any] = []
    legacy: list[Any] = []
    h.result.event_bus.subscribe("console:extensions-changed", current.append)
    h.result.event_bus.subscribe("dashboard:extensions-changed", legacy.append)
    return current, legacy


def item_of(h: Any, name: str) -> dict[str, Any]:
    return next(i for i in h.get(f"{BASE}/plugins").json()["items"] if i["name"] == name)


# =========================================================================== deprecated Python names


@pytest.mark.parametrize("old, new", [
    ("qodalis_cli_server_abstractions.dashboard_modules", "qodalis_cli_server_abstractions.console_modules"),
    ("qodalis_cli.dashboard_modules", "qodalis_cli.console_modules"),
    ("qodalis_cli.models.cli_dashboard_extension", "qodalis_cli.models.cli_console_extension"),
    ("qodalis_cli_admin.services.dashboard_marketplace", "qodalis_cli_admin.services.console_marketplace"),
    ("qodalis_cli_admin.services.dashboard_plugin_config", "qodalis_cli_admin.services.console_plugin_config"),
    ("qodalis_cli_admin.dashboard_resolver", "qodalis_cli_admin.console_resolver"),
    ("qodalis_cli_admin.controllers.dashboard_marketplace_controller", "qodalis_cli_admin.controllers.console_marketplace_controller"),
    ("qodalis_cli_databases.dashboard_page", "qodalis_cli_databases.console_page"),
])
def test_every_old_module_path_imports_and_re_exports_the_new_module(old: str, new: str):
    old_module = importlib.import_module(old)
    new_module = importlib.import_module(new)
    public = [n for n in vars(new_module) if not n.startswith("_") and not isinstance(getattr(new_module, n), type(os))]
    shared = [n for n in public if hasattr(old_module, n)]
    assert shared, old
    for name in shared:
        assert getattr(old_module, name) is getattr(new_module, name), f"{old}.{name}"


def test_the_abstractions_old_names_are_the_new_ones():
    import qodalis_cli_server_abstractions as abstractions
    from qodalis_cli_server_abstractions import console_modules as m
    from qodalis_cli_server_abstractions import dashboard_modules as old

    assert m.DASHBOARD_MODULES_PREFIX == m.CONSOLE_MODULES_PREFIX == "/qcli/modules"
    assert m.DashboardModulePage is m.ConsoleModulePage
    assert m.dashboard_module_identity is m.console_module_identity
    assert m.dashboard_module_page is m.console_module_page
    assert callable(old.find_dashboard_module)
    assert abstractions.CONSOLE_INSTALL_PERMISSION == "console:install"
    assert abstractions.DASHBOARD_INSTALL_PERMISSION == "dashboard:install"
    # The core's extension type under both names, raising the new text
    from qodalis_cli.models import CONSOLE_EXTENSION_GROUPS, DASHBOARD_EXTENSION_GROUPS, CliConsoleExtension, CliDashboardExtension
    from qodalis_cli.models.cli_dashboard_extension import CliDashboardExtension as FromOldModule

    assert CliDashboardExtension is CliConsoleExtension is FromOldModule
    assert DASHBOARD_EXTENSION_GROUPS is CONSOLE_EXTENSION_GROUPS
    with pytest.raises(ValueError, match="invalid Console extension"):
        CliDashboardExtension.of({"id": "Bad", "title": "x", "entry": "/x.js"}).validated()


def test_the_admin_plugins_old_names_are_the_new_ones():
    import qodalis_cli_admin as admin

    pairs = [
        ("DashboardMarketplace", "ConsoleMarketplace"), ("DashboardMarketplaceError", "ConsoleMarketplaceError"),
        ("DashboardMarketplaceActor", "ConsoleMarketplaceActor"), ("DashboardMarketplaceOptions", "ConsoleMarketplaceOptions"),
        ("DashboardMarketplaceDeps", "ConsoleMarketplaceDeps"), ("DashboardMarketplaceAssetRoute", "ConsoleMarketplaceAssetRoute"),
        ("DashboardPluginsConfigProvider", "ConsolePluginsConfigProvider"), ("DashboardPluginConfig", "ConsolePluginConfig"),
        ("DashboardPluginConfigEntry", "ConsolePluginConfigEntry"),
        ("create_dashboard_marketplace_router", "create_console_marketplace_router"),
        ("resolve_dashboard_dir", "resolve_console_dir"), ("DASHBOARD_API_VERSION", "CONSOLE_API_VERSION"),
        ("DASHBOARD_PLUGIN_MAX_FILE_BYTES", "CONSOLE_PLUGIN_MAX_FILE_BYTES"),
        ("DEFAULT_DASHBOARD_PLUGIN_CDNS", "DEFAULT_CONSOLE_PLUGIN_CDNS"),
        ("compare_dashboard_plugin_versions", "compare_console_plugin_versions"),
        ("dashboard_plugin_dir_name", "console_plugin_dir_name"), ("dashboard_plugin_id", "console_plugin_id"),
        ("is_valid_dashboard_plugin_name", "is_valid_console_plugin_name"),
        ("is_valid_dashboard_plugin_version", "is_valid_console_plugin_version"),
        ("parse_dashboard_plugin_config", "parse_console_plugin_config"),
        ("validate_dashboard_plugin_config_values", "validate_console_plugin_config_values"),
        ("DASHBOARD_PLUGIN_CONFIG_KEY", "CONSOLE_PLUGIN_CONFIG_KEY"),
        ("DASHBOARD_PLUGIN_CONFIG_MAX_BYTES", "CONSOLE_PLUGIN_CONFIG_MAX_BYTES"),
        ("DASHBOARD_PLUGIN_CONFIG_MAX_ENTRIES", "CONSOLE_PLUGIN_CONFIG_MAX_ENTRIES"),
        ("DASHBOARD_PLUGIN_CONFIG_TYPES", "CONSOLE_PLUGIN_CONFIG_TYPES"),
    ]
    for old, new in pairs:
        assert getattr(admin, old) is getattr(admin, new), old
    # The old values of the renamed wire names: still in use next to the new ones
    assert admin.CONSOLE_EXTENSIONS_CHANGED_EVENT == "console:extensions-changed"
    assert admin.DASHBOARD_EXTENSIONS_CHANGED_EVENT == "dashboard:extensions-changed"
    assert admin.CONSOLE_PLUGINS_CONFIG_PROVIDER_ID == "console-plugins"
    assert admin.DASHBOARD_PLUGINS_CONFIG_PROVIDER_ID == "dashboard-plugins"
    assert admin.CONSOLE_INSTALL_PERMISSION == "console:install"
    assert admin.DASHBOARD_INSTALL_PERMISSION == "dashboard:install"
    assert admin.DEFAULT_CONSOLE_PLUGINS_DIR == os.path.join("qcli-data", "console-plugins")
    assert admin.DEFAULT_DASHBOARD_PLUGINS_DIR == os.path.join("qcli-data", "dashboard-plugins")
    assert isinstance(admin.DashboardMarketplaceError(400, "x"), admin.ConsoleMarketplaceError)


def test_the_plugins_with_console_pages_keep_their_old_names():
    from qodalis_cli import console_modules, dashboard_modules
    from qodalis_cli_audit.cli_audit_builder import AUDIT_CONSOLE_PAGE, AUDIT_DASHBOARD_PAGE
    from qodalis_cli_databases import console_page, dashboard_page
    from qodalis_cli_jobs.cli_jobs_builder import JOBS_CONSOLE_PAGE, JOBS_DASHBOARD_PAGE
    from qodalis_cli_users.cli_users_builder import (
        ACCOUNT_CONSOLE_PAGE,
        ACCOUNT_DASHBOARD_PAGE,
        TOKENS_CONSOLE_PAGE,
        TOKENS_DASHBOARD_PAGE,
        USERS_CONSOLE_PAGE,
        USERS_DASHBOARD_PAGE,
    )

    assert JOBS_DASHBOARD_PAGE is JOBS_CONSOLE_PAGE
    assert AUDIT_DASHBOARD_PAGE is AUDIT_CONSOLE_PAGE
    assert (USERS_DASHBOARD_PAGE, TOKENS_DASHBOARD_PAGE, ACCOUNT_DASHBOARD_PAGE) == (
        USERS_CONSOLE_PAGE, TOKENS_CONSOLE_PAGE, ACCOUNT_CONSOLE_PAGE,
    )
    assert USERS_DASHBOARD_PAGE is USERS_CONSOLE_PAGE
    assert dashboard_page.DATABASES_DASHBOARD_PAGE is console_page.DATABASES_CONSOLE_PAGE
    assert dashboard_page.DATABASES_DASHBOARD_PREFIX == console_page.DATABASES_CONSOLE_PREFIX == "/qcli/databases"
    assert dashboard_page.databases_page is console_page.databases_page
    assert dashboard_modules.filesystem_page is console_modules.filesystem_page
    assert dashboard_modules.data_explorer_page is console_modules.data_explorer_page


def test_the_builders_old_methods_and_members_do_what_the_new_ones_do(tmp_path):
    from qodalis_cli_audit import CliAuditBuilder
    from qodalis_cli_databases import CliDatabasesBuilder
    from qodalis_cli_jobs import CliJobsBuilder
    from qodalis_cli_users import CliUsersBuilder

    builder = CliBuilder(CliCommandRegistry())
    builder.add_dashboard_extension({"id": "billing", "title": "Billing", "entry": "/billing/extension.js"})
    assert [e.id for e in builder.console_extensions] == ["billing"]
    assert builder.dashboard_extensions == builder.console_extensions
    with pytest.raises(ValueError, match="Console extension already registered: billing"):
        builder.add_dashboard_extension({"id": "billing", "title": "Billing", "entry": "/billing/extension.js"})
    assert builder.remove_dashboard_extension("billing") is True
    assert builder.console_extensions == []

    # CliServerOptions.dashboard_pages: an alias of console_pages (read and write)
    options = CliServerOptions(dashboard_pages={"filesystem": False})
    assert options.console_pages == {"filesystem": False}
    options.dashboard_pages = {"data-explorer": False}
    assert options.console_pages == {"filesystem": False, "data-explorer": False}
    assert options.dashboard_pages is options.console_pages

    none = str(tmp_path / "none")
    jobs = CliJobsBuilder().set_dashboard_dir(none).build()
    assert jobs.console_pages == [] and jobs.dashboard_pages is jobs.console_pages
    assert CliAuditBuilder().set_dashboard_dir(False).build().dashboard_pages == []
    assert CliDatabasesBuilder().set_dashboard_dir(False).build().console_pages == []
    users = CliUsersBuilder().set_dashboard_dir(False).set_users_dashboard_dir(False).build()
    assert [p for p in users.console_pages if p.extension["id"] in ("users", "account", "tokens")] == []
    assert users.dashboard_pages is users.console_pages
    assert isinstance(CliAdminBuilder().set_dashboard_path(none), CliAdminBuilder)


def test_find_dashboard_module_looks_in_the_old_folder_find_console_module_in_console(tmp_path):
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "dashboard" / "extension.js").write_text("")
    assert find_dashboard_module(str(tmp_path)) == str(tmp_path / "dashboard")
    assert find_console_module(str(tmp_path)) is None
    (tmp_path / "console").mkdir()
    (tmp_path / "console" / "extension.js").write_text("")
    assert find_console_module(str(tmp_path)) == str(tmp_path / "console")


# =========================================================================== routes


def test_extensions_and_the_marketplace_answer_on_both_paths_with_the_same_protection(start):
    h = start(users={
        "viewer": ["admin:access"],
        "old": ["admin:access", "dashboard:install"],
        "new": ["admin:access", "console:install"],
    })
    h.net.publish(TICKETS, [{"version": "1.0.0"}])
    c = h.client
    for path in (
        f"{V1}/console/extensions", f"{V1}/dashboard/extensions", BASE, LEGACY_BASE, f"{BASE}/plugins",
        f"{LEGACY_BASE}/plugins", f"{BASE}/installed", f"{LEGACY_BASE}/installed",
    ):
        assert c.get(path).status_code == 401, path
        assert h.get(path, "viewer").status_code == 200, path
    assert h.get(f"{V1}/dashboard/extensions", "viewer").json() == h.get(f"{V1}/console/extensions", "viewer").json()
    assert h.get(LEGACY_BASE, "viewer").json() == {"marketplaceUrl": MARKET, "install": "verified", "consoleApi": 1, "dashboardApi": 1}

    # Changes: 401 without sign-in, 403 naming console:install without either permission, on both paths
    for base in (BASE, LEGACY_BASE):
        assert c.post(f"{base}/installed", json={"name": TICKETS}).status_code == 401
        refused = c.post(f"{base}/installed", headers=h.auth("viewer"), json={"name": TICKETS})
        assert refused.status_code == 403
        assert "console:install" in refused.json()["error"]
        assert c.delete(f"{base}/installed/{TICKETS}", headers=h.auth("viewer")).status_code == 403

    # Either permission passes on either path
    assert c.post(f"{LEGACY_BASE}/installed", headers=h.auth("new"), json={"name": TICKETS}).status_code == 201
    assert c.delete(f"{BASE}/installed/{TICKETS}", headers=h.auth("old")).status_code == 200
    assert c.post(f"{BASE}/installed", headers=h.auth("old"), json={"name": TICKETS}).status_code == 201
    assert c.put(f"{LEGACY_BASE}/installed/{TICKETS}", headers=h.auth("old"), json={}).status_code == 200
    assert c.delete(f"{LEGACY_BASE}/installed/{TICKETS}", headers=h.auth("new")).status_code == 200


def test_the_route_permissions_list_both_paths_with_the_same_entries(start):
    h = start()
    by_path = {p.path: (p.read, p.write) for p in h.admin.route_permissions}
    assert by_path[f"{V1}/console/marketplace"] == ("admin:access", "console:install")
    assert by_path[f"{V1}/dashboard/marketplace"] == by_path[f"{V1}/console/marketplace"]


# =========================================================================== permissions


def test_permission_matching_either_name_any_case_and_the_wildcards():
    for granted in ("dashboard:install", "console:install", "Dashboard:Install", "dashboard:*", "console:*", "*:install", "*"):
        for required in ("console:install", "dashboard:install"):
            assert cli_permission_matches(granted, required), f"{granted} -> {required}"
            assert users_permission_matches(granted, required), f"users: {granted} -> {required}"
    assert not cli_permission_matches("dashboard:install", "console:read")
    assert not cli_permission_matches("dashboard:*", "config:write")
    assert has_cli_permission(["jobs:read", "dashboard:install"], "console:install")
    assert users_has_permission(["console:*"], "dashboard:install")
    assert canonical_cli_permission(" Dashboard:Install ") == "console:install"
    assert canonical_cli_permission("jobs:read") == "jobs:read"
    assert equivalent_cli_permissions("console:install") == ["console:install", "dashboard:install"]
    assert equivalent_cli_permissions("dashboard:*") == ["dashboard:*", "console:*"]
    assert equivalent_cli_permissions("jobs:read") == ["jobs:read"]
    assert with_cli_permission_aliases(["jobs:read", "dashboard:install", "dashboard:*"]) == [
        "jobs:read", "dashboard:install", "dashboard:*", "console:install", "console:*",
    ]
    assert with_cli_permission_aliases(["console:install", "dashboard:install"]) == ["console:install", "dashboard:install"]


def test_the_catalog_lists_console_install_only_the_deprecated_constant_keeps_its_value(start):
    import qodalis_cli_server_abstractions as abstractions

    h = start(users={})
    names = [p["name"] for p in h.get(f"{V1}/permissions", "root").json()]
    assert "console:install" in names
    assert "dashboard:install" not in names
    assert abstractions.CONSOLE_INSTALL_PERMISSION == "console:install"
    assert abstractions.DASHBOARD_INSTALL_PERMISSION == "dashboard:install"


def test_a_group_holding_the_old_name_installs_and_the_session_lists_console_install(start):
    h = start(users={"old": ["admin:access", "commands:execute", "dashboard:install"], "wild": ["admin:access", "dashboard:*"]})
    h.net.publish(TICKETS, [{"version": "1.0.0"}])
    assert h.post({"name": TICKETS}, "wild").status_code == 201
    assert h.delete(TICKETS, "old").status_code == 200
    # The terminal command checks console:install too
    assert f"Installed {TICKETS}@1.0.0" in h.run(f"admin console install {TICKETS}", "old").text

    assert h.get(f"{V1}/sessions/current", "old").json()["permissions"] == [
        "admin:access", "commands:execute", "dashboard:install", "console:install",
    ]
    assert h.get(f"{V1}/sessions/current", "wild").json()["permissions"] == ["admin:access", "dashboard:*", "console:*"]


def test_api_tokens_scoped_to_either_name_work_for_a_user_granted_the_other(start):
    h = start(users={"old": ["admin:access", "dashboard:install", "tokens:read"]})
    h.net.publish(TICKETS, [{"version": "1.0.0"}])

    def create(name: str, permissions: list[str]) -> str:
        res = h.client.post(f"{V1}/tokens", headers=h.auth("old"), json={"name": name, "permissions": permissions})
        assert res.status_code == 201, res.text
        return res.json()["token"]

    new_scope = create("new-scope", ["admin:access", "console:install"])
    old_scope = create("old-scope", ["admin:access", "dashboard:install"])
    read_only = create("read-only", ["admin:access"])
    bearer = lambda token: {"Authorization": f"Bearer {token}"}  # noqa: E731
    assert h.client.post(f"{BASE}/installed", headers=bearer(new_scope), json={"name": TICKETS}).status_code == 201
    assert h.client.delete(f"{LEGACY_BASE}/installed/{TICKETS}", headers=bearer(old_scope)).status_code == 200
    assert h.client.post(f"{BASE}/installed", headers=bearer(read_only), json={"name": TICKETS}).status_code == 403


def test_without_sign_in_both_command_names_are_refused_naming_console_install(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}])
    h = start(net=net, anonymous_admin=False)
    for line in (f"admin console install {TICKETS}", f"admin dashboard install {TICKETS}"):
        assert h.run(line).text == (
            "Error: sign-in required: protect the server (users plugin) or set allow_anonymous_admin=True (console:install)"
        )
    assert h.run("admin dashboard").text.startswith("No Console plugins installed")
    allowed = start(net=net, anonymous_admin=True)
    assert allowed.run(f"admin dashboard install {TICKETS}").text.startswith(f"Installed {TICKETS}@1.0.0")


def test_a_hosts_auth_context_matching_names_exactly_passes_for_a_grant_under_the_other_name():
    def Needs(command: str, permissions: list[str]) -> CliCommandProcessor:  # noqa: N802 - a processor class's instance
        async def handle_async(self: Any, cmd: Any, cancellation_event: Any = None) -> str:
            return "ran"

        cls = type("Needs", (CliCommandProcessor,), {
            "command": command, "description": "needs a permission", "required_permissions": permissions,
            "handle_async": handle_async,
        })
        return cls()

    class ExactAuth:
        """A host's auth context: exact names, as a host's own adapter might match them."""

        def __init__(self, granted: list[str]) -> None:
            self.permissions = granted

        def can(self, permission: str) -> bool:
            return permission in self.permissions

    for granted, required in (
        (["commands:execute", "dashboard:install"], "console:install"),
        (["commands:execute", "console:install"], "dashboard:install"),
    ):
        result = create_cli_server(CliServerOptions(configure=lambda b, r=required: b.add_processor(Needs("needs", [r])).add_processor(
            Needs("other", ["jobs:manage"]),
        )))
        inner = result.app

        async def host_auth(scope: dict, receive: Any, send: Any, inner: Any = inner, granted: list[str] = granted) -> None:
            if scope["type"] in ("http", "websocket"):
                set_auth_context(scope, ExactAuth(granted))
            await inner(scope, receive, send)

        client = TestClient(host_auth)
        ran = client.post(f"{V1}/execute", json={"command": "needs"})
        assert ran.status_code == 200, ran.text
        assert ran.json()["outputs"][0]["value"] == "ran", f"{granted} -> {required}"
        assert client.post(f"{V1}/execute", json={"command": "other"}).status_code == 403
    assert auth_can(ExactAuth(["dashboard:install"]), "console:install") is True
    assert auth_can(ExactAuth(["dashboard:install"]), "jobs:read") is False


# =========================================================================== events


def test_install_update_and_remove_publish_both_events_with_the_same_payload(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}, {"version": "1.1.0"}])
    h = start(net=net)
    current, legacy = extension_events(h)
    assert h.post({"name": TICKETS, "version": "1.0.0"}).status_code == 201
    assert h.put(TICKETS, {}).status_code == 200
    assert h.delete(TICKETS).status_code == 200
    assert [e.data["action"] for e in current] == ["install", "update", "remove"]
    assert [e.data for e in legacy] == [e.data for e in current]
    assert current[1].data == {"action": "update", "name": TICKETS, "version": "1.1.0", "id": "tickets", "previousVersion": "1.0.0"}
    assert current[0].audience.permission == "admin:access"
    assert legacy[0].audience.permission == "admin:access"
    # The audit log uses the new event names
    assert [a.event for a in h.audit if a.event.endswith(("install", "update", "remove"))] == [
        "console.plugin.install", "console.plugin.update", "console.plugin.remove",
    ]


# =========================================================================== config provider


def test_the_provider_is_found_under_its_old_id_over_rest_the_config_command_and_config_changed(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "config": SETTINGS}], title="Tickets")
    h = start(net=net, anonymous_admin=True)
    assert h.post({"name": TICKETS}).status_code == 201
    changed: list[Any] = []
    h.result.event_bus.subscribe("config:changed", changed.append)

    via_old = h.get(f"{CONFIG}/dashboard-plugins").json()
    assert via_old["id"] == "console-plugins"
    assert via_old["title"] == "Console plugins"
    assert via_old == h.get(f"{CONFIG}/console-plugins").json()
    listed = [p["id"] for p in h.get(CONFIG).json()["providers"]]
    assert "console-plugins" in listed
    assert "dashboard-plugins" not in listed

    patched = h.client.patch(f"{CONFIG}/dashboard-plugins/tickets", headers=h.auth(), json={"changes": {"refreshSeconds": 45}})
    assert patched.status_code == 200, patched.text
    assert "refreshSeconds = 90" in h.run("config set dashboard-plugins.tickets.refreshSeconds 90").text
    assert "console-plugins.tickets  Tickets" in h.run("config get dashboard-plugins.tickets").text
    assert h.get(f"{BASE}/installed/{TICKETS}/config").json()["values"] == {"refreshSeconds": 90}
    assert "refreshSeconds" in h.run("config reset dashboard-plugins.tickets.refreshSeconds").text
    assert len(changed) == 3
    assert all(e.data["provider"] == "console-plugins" for e in changed)


def test_the_hosts_store_set_for_the_old_id_is_the_providers_store(start):
    store = InMemoryConfigStore()
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "config": SETTINGS}], title="Tickets")
    h = start(net=net, config=CliServerConfigOptions(stores={"dashboard-plugins": store}))
    assert h.result.builder.config_registry.store_of("console-plugins") is store
    assert h.post({"name": TICKETS, "config": {"refreshSeconds": 60}}).status_code == 201
    assert asyncio.run(store.read("console-plugins", "tickets")).values == {"refreshSeconds": 60}


def test_values_saved_under_the_old_id_are_copied_once_and_left_in_place(start, tmp_path, caplog):
    store = InMemoryConfigStore()
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "config": SETTINGS}], title="Tickets")
    directory = str(tmp_path / "console-plugins")
    first = start(net=net, dir=directory, config=CliServerConfigOptions(store=store))
    assert first.post({"name": TICKETS}).status_code == 201
    # As a server before the rename saved them
    asyncio.run(store.write("dashboard-plugins", "tickets", {"refreshSeconds": 120}))
    assert asyncio.run(store.read("console-plugins", "tickets")).version == 0

    with caplog.at_level(logging.INFO, logger="qcli-admin"):
        second = start(net=net, dir=directory, config=CliServerConfigOptions(store=store), anonymous_admin=True)
        assert second.get(f"{BASE}/installed/{TICKETS}/config").json()["values"] == {"refreshSeconds": 120}
    assert asyncio.run(store.read("console-plugins", "tickets")).values == {"refreshSeconds": 120}
    assert asyncio.run(store.read("dashboard-plugins", "tickets")).values == {"refreshSeconds": 120}
    assert "copied the settings of Console plugin tickets from dashboard-plugins to console-plugins" in caplog.messages

    # Reset under the new id: not copied again at the next start
    assert "refreshSeconds" in second.run("config reset console-plugins.tickets.refreshSeconds").text
    third = start(net=net, dir=directory, config=CliServerConfigOptions(store=store))
    assert third.get(f"{BASE}/installed/{TICKETS}/config").json()["values"] == {"refreshSeconds": 30}


# =========================================================================== data folder


def test_a_fresh_data_directory_gets_the_new_folder_and_nothing_is_created(tmp_path):
    assert resolve_console_plugins_dir(str(tmp_path)) == os.path.join(str(tmp_path), "console-plugins")
    assert not os.path.exists(tmp_path / "console-plugins")


def test_only_the_old_folder_is_renamed_with_one_log_line(tmp_path, caplog):
    old = tmp_path / "dashboard-plugins"
    old.mkdir()
    (old / "installed.json").write_text('{"plugins":[]}')
    with caplog.at_level(logging.INFO, logger="qcli-admin"):
        assert resolve_console_plugins_dir(str(tmp_path)) == os.path.join(str(tmp_path), "console-plugins")
    assert (tmp_path / "console-plugins" / "installed.json").read_text() == '{"plugins":[]}'
    assert not old.exists()
    assert caplog.messages == [f"moved the Console plugins folder {old} to {tmp_path / 'console-plugins'}"]


def test_with_both_folders_the_new_one_is_used_and_the_old_one_left_alone(tmp_path):
    (tmp_path / "dashboard-plugins").mkdir()
    (tmp_path / "console-plugins").mkdir()
    assert resolve_console_plugins_dir(str(tmp_path)) == os.path.join(str(tmp_path), "console-plugins")
    assert (tmp_path / "dashboard-plugins").exists()


def test_a_failed_move_keeps_the_old_folder_with_a_warning(tmp_path, monkeypatch, caplog):
    (tmp_path / "dashboard-plugins").mkdir()

    def refuse(*_: Any) -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(os, "rename", refuse)
    with caplog.at_level(logging.WARNING, logger="qcli-admin"):
        assert resolve_console_plugins_dir(str(tmp_path)) == os.path.join(str(tmp_path), "dashboard-plugins")
    assert "could not move the Console plugins folder" in caplog.text
    assert "using it where it is: read-only file system" in caplog.text


def test_a_server_started_on_an_old_data_directory_loads_its_plugins_from_the_moved_folder(tmp_path):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}], title="Tickets")
    data_dir = str(tmp_path / "data")
    admins: list[Any] = []

    def boot() -> tuple[Any, TestClient, dict[str, str]]:
        result = create_cli_server(CliServerOptions(data_dir=data_dir, allow_anonymous_admin=True, notifications={"file": False}))
        admin = CliAdminBuilder().set_marketplace(ConsoleMarketplaceOptions(url=MARKET, fetch=net.fetch)).set_credentials(
            "admin", "pass",
        ).set_jwt_secret("compat-test-secret-0123456789abcdef").build(AdminBuildDeps(
            registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder,
        ))
        admin.log_buffer.uninstall_handler()
        admins.append(admin)
        result.mount_plugin(admin)
        client = TestClient(result.app)
        token = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "pass"}).json()["token"]
        return result, client, {"Authorization": f"Bearer {token}"}

    try:
        _, client, headers = boot()
        assert client.post(f"{BASE}/installed", headers=headers, json={"name": TICKETS}).status_code == 201
        # What the old version left: the same files under the old folder name
        os.rename(os.path.join(data_dir, "console-plugins"), os.path.join(data_dir, "dashboard-plugins"))

        _, client, headers = boot()
        assert os.path.isfile(os.path.join(data_dir, "console-plugins", "installed.json"))
        assert not os.path.exists(os.path.join(data_dir, "dashboard-plugins"))
        ids = [e["id"] for e in client.get(f"{V1}/console/extensions", headers=headers).json()["extensions"]]
        assert "tickets" in ids
        assert client.get("/qcli/modules/tickets/extension.js").status_code == 200
    finally:
        for admin in admins:
            admin.log_buffer.uninstall_handler()


def test_an_explicit_dir_is_used_as_given_even_one_named_dashboard_plugins(start, tmp_path):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}])
    explicit = str(tmp_path / "dashboard-plugins")
    h = start(net=net, dir=explicit)
    assert h.post({"name": TICKETS}).status_code == 201
    assert os.path.isfile(os.path.join(explicit, "installed.json"))
    assert h.admin.marketplace.dir == os.path.abspath(explicit)


# =========================================================================== official module package names


def test_id_derivation_and_official_detection_from_either_family():
    for name in (NEW_JOBS, LEGACY_JOBS):
        assert official_console_module_id(name) == "jobs"
        assert console_plugin_id(name, "other-id") == "jobs"
    assert official_console_module_id("@acme/console-module-jobs") is None
    assert console_plugin_id("@acme/console-module-tickets") == "tickets"
    assert console_plugin_id("@acme/console-plugin-tickets") == "tickets"
    assert console_plugin_id("@acme/cli-dashboard-tickets") == "tickets"
    assert console_module_package_names("jobs") == (NEW_JOBS, LEGACY_JOBS)
    assert same_console_plugin(NEW_JOBS, LEGACY_JOBS)
    assert same_console_plugin(LEGACY_JOBS, NEW_JOBS)
    assert not same_console_plugin(NEW_JOBS, "@qodalis/console-module-audit")
    assert not same_console_plugin("@acme/a", "@acme/b")


def test_module_builds_under_either_package_name_the_copy_script_takes_the_new_name_first(tmp_path):
    def install(name: str, version: str, banner: bool = False) -> str:
        dist = tmp_path.joinpath("node_modules", *name.split("/"), "dist")
        dist.mkdir(parents=True)
        (dist.parent / "package.json").write_text(json.dumps({"name": name, "version": version}))
        (dist / "extension.js").write_text((f"/*! {NEW_JOBS} {version} */\n" if banner else "") + "export default {};")
        return str(dist)

    # The identity: the package.json of either family, or the banner (any package name)
    legacy = install(LEGACY_JOBS, "1.0.0")
    assert console_module_identity(legacy) == {"package": LEGACY_JOBS, "version": "1.0.0"}

    # copy_console.py of a plugin: the old package when only it is installed, the new one once it is
    plugin = tmp_path / "plugins" / "jobs"
    (plugin / "scripts").mkdir(parents=True)
    shutil.copy(os.path.join(REPO, "plugins", "jobs", "scripts", "copy_console.py"), plugin / "scripts")
    copy = lambda: subprocess.run(  # noqa: E731
        [sys.executable, str(plugin / "scripts" / "copy_console.py")], capture_output=True, text=True, timeout=60,
    )
    out = copy()
    assert out.returncode == 0, out.stderr
    assert "@qodalis/cli-dashboard-module-jobs" in out.stdout
    target = plugin / "qodalis_cli_jobs" / "console"
    assert (target / "extension.js").is_file()
    current = install(NEW_JOBS, "2.0.0", banner=True)
    out = copy()
    assert "@qodalis/console-module-jobs" in out.stdout
    assert console_module_identity(str(target)) == {"package": NEW_JOBS, "version": "2.0.0"}
    assert console_module_identity(current) == {"package": NEW_JOBS, "version": "2.0.0"}
    page = console_module_page(str(target), "/qcli/modules/jobs", {"id": "jobs", "title": "Jobs"})
    assert page.extension["package"] == NEW_JOBS


def test_a_page_added_in_code_from_either_package_name_is_added_in_code_for_both(start):
    net = FakeNet()
    net.publish(NEW_JOBS, [{"version": "1.0.0"}], title="Jobs", aliases=[LEGACY_JOBS])

    def configure(result: Any) -> None:
        result.builder.add_console_extension({
            "id": "jobs", "title": "Jobs", "entry": "/qcli/modules/jobs/extension.js", "package": LEGACY_JOBS, "version": "1.0.0",
        })

    h = start(net=net, configure=configure)
    assert item_of(h, NEW_JOBS)["installed"] == {"version": "1.0.0", "source": "code"}
    refused = h.post({"name": NEW_JOBS})
    assert refused.status_code == 409
    assert refused.json()["error"].startswith("already added in code")


def test_a_record_under_the_old_name_is_updated_to_the_new_package_same_id(start):
    net = FakeNet()
    # What an older marketplace listed: the old name
    net.publish(LEGACY_JOBS, [{"version": "1.0.0"}], title="Jobs")
    h = start(net=net)
    assert h.post({"name": LEGACY_JOBS}).status_code == 201
    assert os.path.isfile(os.path.join(h.dir, "@qodalis+cli-dashboard-module-jobs", "1.0.0", "extension.js"))

    # The marketplace now: the new name, the old one an alias, the same version
    del net.plugins[LEGACY_JOBS]
    net.publish(NEW_JOBS, [{"version": "1.0.0"}], title="Jobs", aliases=[LEGACY_JOBS])
    [installed] = h.get(f"{BASE}/installed").json()
    assert (installed["name"], installed["version"], installed["id"], installed["updateAvailable"]) == (LEGACY_JOBS, "1.0.0", "jobs", True)
    item = item_of(h, NEW_JOBS)
    assert (item["installed"], item["updateAvailable"]) == ({"version": "1.0.0", "source": "marketplace"}, True)
    # Installing the new name while the old one is installed: it is the same plugin
    assert h.post({"name": NEW_JOBS}).json() == {"error": f"already installed: {LEGACY_JOBS}@1.0.0"}
    # The update checker offers it
    checked = h.client.post(f"{V1}/updates/check", headers=h.auth()).json()
    [offered] = checked["consolePlugins"]
    assert (offered["kind"], offered["name"], offered["current"], offered["latest"], offered["source"]) == (
        "dashboard", NEW_JOBS, "1.0.0", "1.0.0", "marketplace",
    )

    current, _ = extension_events(h)
    updated = h.put(LEGACY_JOBS, {})
    assert updated.status_code == 200, updated.text
    assert (updated.json()["name"], updated.json()["version"], updated.json()["id"]) == (NEW_JOBS, "1.0.0", "jobs")
    assert not os.path.exists(os.path.join(h.dir, "@qodalis+cli-dashboard-module-jobs"))
    assert os.path.isfile(os.path.join(h.dir, "@qodalis+console-module-jobs", "1.0.0", "extension.js"))
    with open(os.path.join(h.dir, "installed.json"), encoding="utf-8") as f:
        assert [[p["name"], p["id"]] for p in json.load(f)["plugins"]] == [[NEW_JOBS, "jobs"]]
    assert [e.data for e in current] == [{"action": "update", "name": NEW_JOBS, "version": "1.0.0", "id": "jobs", "previousVersion": "1.0.0"}]
    [after] = h.get(f"{BASE}/installed").json()
    assert (after["name"], after["updateAvailable"]) == (NEW_JOBS, False)
    assert h.get(f"{V1}/updates").json()["consolePlugins"] == []
    assert h.client.get("/qcli/modules/jobs/extension.js").status_code == 200
    # Either name finds it now
    assert h.get(f"{BASE}/installed/{LEGACY_JOBS}/config").status_code == 200


# =========================================================================== updates, the Console API, kind


def test_both_update_lists_hold_the_same_items_and_a_file_written_before_the_rename_is_read(start, tmp_path):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}])
    h = start(net=net)
    assert h.post({"name": TICKETS}).status_code == 201
    net.publish(TICKETS, [{"version": "1.0.0"}, {"version": "1.1.0"}])
    checked = h.client.post(f"{V1}/updates/check", headers=h.auth()).json()
    assert len(checked["consolePlugins"]) == 1
    assert checked["dashboardPlugins"] == checked["consolePlugins"]
    assert list(checked)[3:5] == ["consolePlugins", "dashboardPlugins"]

    file = tmp_path / "updates.json"
    item = {
        "kind": "dashboard", "name": TICKETS, "package": TICKETS, "title": "T", "current": "1.0.0", "latest": "1.1.0",
        "source": "marketplace", "updateAvailable": True, "canUpdate": True,
    }
    file.write_text(json.dumps({
        "checkedAt": "2026-11-30T00:00:00.000Z", "server": None, "dashboardPlugins": [item], "serverPlugins": [], "codePlugins": [],
    }))
    result = UpdateChecker(UpdateCheckerDeps(server_version=lambda: None, fetch=net.fetch, file=str(file))).result()
    assert result["consolePlugins"] == [item]
    assert result["dashboardPlugins"] == [item]
    assert result["count"] == 1


def test_the_update_checkers_deps_under_the_old_name_dashboard(tmp_path):
    market = ConsoleMarketplace(
        ConsoleMarketplaceOptions(url=MARKET, dir=str(tmp_path), fetch=FakeNet().fetch),
        ConsoleMarketplaceDeps(extension_ids=lambda: [], add_extension=lambda e: None, remove_extension=lambda i: False),
    )
    checker = UpdateChecker(UpdateCheckerDeps(server_version=lambda: None, fetch=FakeNet().fetch, dashboard=market))
    assert checker._console is market


def test_console_api_wins_over_dashboard_api_and_dashboard_api_alone_still_counts(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0", "consoleApi": 2, "dashboardApi": 1}])
    net.publish("@acme/cli-dashboard-reports", [{"version": "1.0.0", "consoleApi": 1, "dashboardApi": 2}])
    net.publish("@acme/cli-dashboard-legacy", [{"version": "1.0.0", "dashboardApi": 2}])
    h = start(net=net)
    assert h.post({"name": TICKETS}).json() == {"error": "needs Console API 2"}
    assert h.post({"name": "@acme/cli-dashboard-reports"}).status_code == 201
    assert h.post({"name": "@acme/cli-dashboard-legacy"}).json() == {"error": "needs Console API 2"}
    # The server asks the marketplace with the old query, which every marketplace understands
    asked = lambda: any("/plugins?" in c and "kind=dashboard" in c and "dashboardApi=1" in c for c in net.calls)  # noqa: E731
    assert not asked()
    assert h.get(f"{BASE}/plugins").status_code == 200
    assert asked()


def test_a_record_of_kind_console_is_a_console_plugin(start):
    net = FakeNet()
    net.ignores_kind = True
    net.publish("@acme/console-plugin-notes", [{"version": "1.0.0"}], kind="console")
    net.publish("weather", [{"version": "1.0.0"}], kind="server")
    h = start(net=net)
    assert [i["name"] for i in h.get(f"{BASE}/plugins").json()["items"]] == ["@acme/console-plugin-notes"]
    installed = h.post({"name": "@acme/console-plugin-notes"})
    assert installed.status_code == 201, installed.text
    assert installed.json()["id"] == "notes"


# =========================================================================== terminal


def test_every_sub_command_under_admin_console_and_its_alias_admin_dashboard(start):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}, {"version": "1.1.0"}], title="Tickets")
    h = start(net=net, anonymous_admin=True)
    command = next(p for p in h.result.registry.find_processor("admin").processors if p.command == "console")
    assert command.aliases == ["dashboard"]
    run = lambda line: h.run(line).plain  # noqa: E731
    assert run(f"admin dashboard install {TICKETS}@1.0.0").split("\n")[0] == f'Installed {TICKETS}@1.0.0: the Console page "Tickets" (/x/tickets).'
    assert f"1 Console plugin(s) from {MARKET}" in run("admin console")
    assert run("admin dashboard list") == run("admin console list")
    assert run("admin dashboard search tickets") == run("admin console search tickets")
    assert run(f"admin dashboard info {TICKETS}") == run(f"admin console info {TICKETS}")
    assert "1.1.0" in run(f"admin dashboard update {TICKETS}")
    assert TICKETS in run(f"admin dashboard remove {TICKETS} --yes")
    assert run("admin console").startswith("No Console plugins installed")


def test_a_protected_server_checks_console_install_for_admin_dashboard_install_too(start):
    h = start(users={"viewer": ["admin:access", "commands:execute"], "old": ["admin:access", "commands:execute", "dashboard:install"]})
    h.net.publish(TICKETS, [{"version": "1.0.0"}])
    refused = h.run(f"admin dashboard install {TICKETS}", "viewer")
    assert refused.status == 403
    assert refused.body["error"] == "missing permission: console:install"
    assert f"Installed {TICKETS}@1.0.0" in h.run(f"admin dashboard install {TICKETS}", "old").plain


# =========================================================================== plugin members


def test_mount_plugin_reads_the_old_members(tmp_path):
    result = create_cli_server()
    (tmp_path / "extension.js").write_text("export default {};")
    page = console_module_page(str(tmp_path), "/qcli/modules/legacy-page", {"id": "legacy-page", "title": "Legacy page"})

    async def old_ui(scope: dict, receive: Any, send: Any) -> None:
        await PlainTextResponse("old ui")(scope, receive, send)

    class OldPlugin:
        prefix = "/api/legacy"
        router = APIRouter()
        dashboard_prefix = "/legacy-ui"
        dashboard_app = staticmethod(old_ui)
        dashboard_extensions = [{"id": "legacy-ext", "title": "Legacy", "entry": "/legacy/extension.js"}]
        dashboard_pages = [page]

    result.mount_plugin(OldPlugin())
    client = TestClient(result.app)
    assert client.get("/legacy-ui/").text == "old ui"
    assert [e.id for e in result.builder.console_extensions] == ["legacy-ext", "legacy-page"]
    assert client.get("/qcli/modules/legacy-page/extension.js").status_code == 200


def test_the_admin_plugin_on_a_server_builder_with_only_the_old_methods(tmp_path):
    result = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    real = result.builder

    class OldBuilder:
        """A builder of a server before the rename: add_dashboard_extension, remove_dashboard_extension,
        dashboard_extensions (and the rest of the real one)."""

        add_console_extension = None
        remove_console_extension = None
        console_extensions = None

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

        def add_dashboard_extension(self, extension: Any) -> Any:
            return real.add_console_extension(extension)

        def remove_dashboard_extension(self, extension_id: str) -> bool:
            return real.remove_console_extension(extension_id)

        @property
        def dashboard_extensions(self) -> list[Any]:
            return real.console_extensions

    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}])
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("compat-test-secret-0123456789abcdef").set_marketplace(
        ConsoleMarketplaceOptions(url=MARKET, dir=str(tmp_path / "plugins"), fetch=net.fetch),
    ).build(AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=OldBuilder()))
    try:
        assert admin.marketplace is not None
        assert admin.dashboard_prefix == admin.console_prefix == "/qcli/admin"
        assert admin.dashboard_app is admin.console_app
        result.mount_plugin(admin)
        client = TestClient(result.app)
        token = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "pass"}).json()["token"]
        res = client.post(f"{BASE}/installed", headers={"Authorization": f"Bearer {token}"}, json={"name": TICKETS})
        assert res.status_code == 201, res.text
        assert "tickets" in [e.id for e in real.console_extensions]
    finally:
        admin.log_buffer.uninstall_handler()
