"""The Plugin store and the PyPI registry are in the health list from the start; the update check is the check that makes them ok or failing (contract 37)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_admin import UpdateChecker, UpdateCheckerDeps
from qodalis_cli_server_abstractions import CliServiceHealth

from .test_updates import CORE, PYPI, FakePypi, FakeServerMarketplace


def _rig(store_error: Exception | None = None, pypi_down: bool = False):
    health = CliServiceHealth()
    health.register("plugin-store", "Plugin store", "https://plugins.test")
    health.register("pypi-registry", "PyPI registry", PYPI)
    pypi = FakePypi({CORE: "1.0.0b33"})
    pypi.down = pypi_down
    server = FakeServerMarketplace([])
    server.fail = store_error
    checker = UpdateChecker(UpdateCheckerDeps(
        server_version=lambda: "1.0.0b33", fetch=pypi.fetch, pypi_url=PYPI, server=server, health=lambda: health,
    ))
    return health, checker, server


def _state(health: CliServiceHealth, service_id: str) -> dict[str, Any]:
    return next(s for s in health.state() if s["id"] == service_id)


async def test_both_are_unknown_until_the_first_check_and_ok_after_one_that_read_them():
    health, checker, _ = _rig()
    assert _state(health, "plugin-store")["state"] == "unknown"
    assert _state(health, "pypi-registry")["state"] == "unknown"
    await checker.check()
    assert _state(health, "plugin-store")["state"] == "ok"
    assert _state(health, "pypi-registry")["state"] == "ok"


async def test_a_store_that_cannot_be_read_fails_plugin_store_only_and_the_next_good_check_restores_it():
    health, checker, _ = _rig(store_error=RuntimeError("the Plugin store is unreachable"))
    await checker.check()
    store = _state(health, "plugin-store")
    assert (store["state"], store["lastError"]) == ("failing", "the Plugin store is unreachable")
    assert _state(health, "pypi-registry")["state"] == "ok"
    await checker.check()
    assert _state(health, "plugin-store")["state"] == "ok"


async def test_an_unreachable_registry_fails_pypi_registry_only():
    health, checker, _ = _rig(pypi_down=True)
    await checker.check()
    assert _state(health, "pypi-registry")["state"] == "failing"
    assert _state(health, "plugin-store")["state"] == "ok"


def test_the_admin_plugin_lists_the_plugin_store_and_the_pypi_registry_from_the_start():
    from qodalis_cli import create_cli_server
    from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder

    result = create_cli_server()
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-server-health-tests-xx").build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    admin.log_buffer.uninstall_handler()
    result.mount_plugin(admin)
    store, registry = _state(result.service_health, "plugin-store"), _state(result.service_health, "pypi-registry")
    assert (store["name"], store["description"], store["state"]) == ("Plugin store", "https://plugins.qodalis.com", "unknown")
    assert (registry["name"], registry["description"], registry["state"]) == ("PyPI registry", "https://pypi.org", "unknown")


def test_the_plugin_store_and_the_pypi_registry_leave_the_health_list_when_the_admin_plugin_stops_and_late_reports_do_not_bring_them_back():
    """Contract 38: an entry does not outlive what it describes."""
    from qodalis_cli import create_cli_server
    from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder

    result = create_cli_server()
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-server-health-tests-xx").build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    admin.log_buffer.uninstall_handler()
    result.mount_plugin(admin)

    def listed(service_id: str) -> bool:
        return any(s["id"] == service_id for s in result.service_health.state())

    assert listed("plugin-store")
    admin.dispose()
    assert not listed("plugin-store") and not listed("pypi-registry")
    result.service_health.report_ok("plugin-store")  # a check still running when the plugin stopped
    assert not listed("plugin-store")
