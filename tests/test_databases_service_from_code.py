"""A databases plugin added from code (``result.mount_plugin(CliDatabasesBuilder()...build())``) publishes the shared
``databases`` service, like the plugin's own entry does: the reports plugin installed from the Plugin store and loaded by the
server-plugins loader keeps its tables in that database (the Node server's fix, ported)."""

from __future__ import annotations

import json
import sqlite3
from importlib.metadata import version
from typing import Any

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import CliDatabasesBuilder, CliMigrationDatabaseOptions, sqlite_connection

from .command_helpers import V1
from .server_plugin_helpers import forget_fixture_modules, write_installed

REPORTS_PACKAGE = "qodalis-cli-server-plugin-reports"


def _host(tmp_path: Any, db: sqlite3.Connection, mount_database: bool = True) -> Any:
    result = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data")))
    if mount_database:
        result.mount_plugin(
            CliDatabasesBuilder()
            .add_database("marketplace", CliMigrationDatabaseOptions(sqlite_connection(db), apply_on_startup=True))
            .build(),
        )
    return result


def _install_reports(tmp_path: Any, database: str) -> None:
    plugins = str(tmp_path / "data" / "server-plugins")
    write_installed(plugins, [{"name": "reports", "package": REPORTS_PACKAGE, "version": version(REPORTS_PACKAGE), "integrity": "", "bundled": True}])
    (tmp_path / "data" / "plugin-settings.json").write_text(json.dumps({"reports": {"settings": {"values": {"database": database}, "version": 1}}}))


def test_an_installed_reports_plugin_uses_a_database_the_host_registered_from_code(tmp_path):
    forget_fixture_modules()
    db = sqlite3.connect(":memory:", check_same_thread=False)
    _install_reports(tmp_path, "marketplace")
    result = _host(tmp_path, db)
    with TestClient(result.app) as client:
        state = next(s.to_dict() for s in result.server_plugins.states() if s.name == "reports")
        assert state["status"] == "loaded", state
        assert result.builder.plugin_services.has("databases")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"QcliReports", "QcliReportRuns", "QcliReportSchedules", "QcliReportFavorites", "QcliReportSettings"} <= tables
        assert "qcli-reports" in client.get(f"{V1}/databases/marketplace/migrations").json()["sources"]


def test_without_a_databases_plugin_the_installed_reports_plugin_needs_configuration(tmp_path):
    forget_fixture_modules()
    _install_reports(tmp_path, "marketplace")
    result = _host(tmp_path, sqlite3.connect(":memory:"), mount_database=False)
    with TestClient(result.app):
        state = next(s.to_dict() for s in result.server_plugins.states() if s.name == "reports")
        assert state["status"] != "loaded", state
