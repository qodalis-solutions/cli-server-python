"""The reports plugin's entry point: added in code (``builder.add_plugin``) with its settings and options, on the databases and jobs
plugins, shared with other plugins, its capabilities and the entry points of the reports, xlsx and pdf packages (ported from the
Node reference ``reports-plugin-entry.test.ts``)."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tomllib
import types
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import plugin as databases
from qodalis_cli_jobs import plugin as jobs
from qodalis_cli_reports import plugin as reports_entry
from qodalis_cli_reports import REPORTS_DEFINITIONS_PREFIX, REPORTS_PROVIDERS_PREFIX, ReportsService
from qodalis_cli_reports.plugin import settings as reports_settings
from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .reports_schedule_helpers import sales_report

V1 = "/api/v1/qcli"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def server(tmp_path: Any, configure: Any) -> Any:
    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def handler(params: Any, context: Any) -> Any:
    return {"columns": ["plan", "n"], "rows": [["free", 3]]}


def full(**extra: Any) -> Any:
    def configure(b: Any) -> None:
        b.add_plugin(databases, {"dialect": "sqlite", "connectionString": "reports.db"})
        b.add_plugin(jobs)
        b.add_plugin(reports_entry, {"database": "main", **extra})

    return configure


def plans_report(**over: Any) -> dict[str, Any]:
    return sales_report(id="plans", title="Plans", datasets=[{"id": "d", "source": {"provider": "code", "source": "app.h"}}],
                        blocks=[{"id": "t", "type": "table", "dataset": "d"}], **over)


class TestOnDatabasesAndJobs:
    def test_sqlite_tables_the_shared_service_capabilities_a_schedule_as_a_job_after_a_restart_and_the_link_secret_kept(self, tmp_path):
        options = {"data_sources": {"app.h": handler}, "public_base_url": "https://qcli.test"}
        first = server(tmp_path, full(**options))
        with TestClient(first.app) as client:
            st = states(first)
            assert [(n, st[n]["status"]) for n in ("databases", "jobs", "reports")] == [("databases", "loaded"), ("jobs", "loaded"), ("reports", "loaded")]
            assert st["reports"]["package"] == "qodalis-cli-server-plugin-reports" and st["reports"]["source"] == "code"
            service = first.builder.plugin_services.get("reports")
            assert isinstance(service, ReportsService)
            caps = client.get(f"{V1}/capabilities").json()
            assert caps["reports"]["schedules"] is True and caps["reports"]["builder"] is False
            assert [f["format"] for f in caps["reports"]["formats"]] == ["csv", "json", "html", "svg"]
            assert len(caps["jobs"]["filters"]) == 6

            assert client.post(f"{V1}/reports", json=plans_report()).status_code == 201
            schedule = client.post(f"{V1}/reports/plans/schedules", json={"name": "Daily", "cron": "0 9 * * *", "formats": ["json"]}).json()
            ids = [j["id"] for j in client.get(f"{V1}/jobs").json()]
            assert f"reports:schedule:{schedule['id']}" in ids
            job = client.get(f"{V1}/jobs/reports:schedule:{schedule['id']}").json()
            assert (job["group"], job["tags"], job["schedule"]) == ("reports", ["reports", "report:plans"], "0 9 * * *")
            assert client.get(f"{V1}/reports/plans/export", params={"format": "json"}).status_code == 200
            run_id = client.get(f"{V1}/reports/plans/runs").json()["items"][0]["id"]
            link = client.post(f"{V1}/reports/plans/runs/{run_id}/link", json={"format": "json"}).json()
            assert link["url"].startswith("https://qcli.test/api/qcli/reports/files/")
            assert client.get(link["url"].replace("https://qcli.test", "")).status_code == 200
            # on a database the secret lives in the shared store, not in a file
            assert not (tmp_path / "data" / "plugin-data" / "reports" / "link-secret").exists()
            assert os.path.isdir(tmp_path / "data" / "reports" / "files" / run_id)
            migrations = client.get(f"{V1}/databases/main/migrations").json()
            assert "qcli-reports" in migrations["sources"]
        db = sqlite3.connect(tmp_path / "data" / "plugin-data" / "databases" / "reports.db")
        try:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            assert {"QcliReports", "QcliReportRuns", "QcliReportSchedules", "QcliReportFavorites", "QcliReportSettings"} <= tables
            assert db.execute('SELECT COUNT(*) FROM "QcliReportRuns"').fetchone() == (1,)
            secret = db.execute('SELECT "Value" FROM "QcliReportSettings" WHERE "Name" = ?', ("reports.linkSecret",)).fetchone()[0]
            assert len(secret) == 64
            assert db.execute('SELECT "Source" FROM "QcliMigrations" WHERE "Source" = ?', ("qcli-reports",)).fetchall()
        finally:
            db.close()

        # after a restart: the report, its run, the schedule's job and the old link are all there
        second = server(tmp_path, full(**options))
        with TestClient(second.app) as client:
            assert client.get(f"{V1}/reports/plans").json()["origin"] == "ui"
            assert client.get(f"{V1}/reports/plans/runs").json()["total"] == 1
            assert f"reports:schedule:{schedule['id']}" in [j["id"] for j in client.get(f"{V1}/jobs").json()]
            assert client.get(link["url"].replace("https://qcli.test", "")).status_code == 200
            assert not (tmp_path / "data" / "plugin-data" / "reports" / "link-secret").exists()
            ran = client.post(f"{V1}/reports/plans/run", json={}).json()
            assert ran["datasets"]["d"]["rows"] == [["free", 3]]


def placeholder_entry(plugin_id: str, order: int, create: Any) -> Any:
    """An entry module of another plugin (``plugin``, ``order`` and ``create_plugin``)."""
    module = types.ModuleType(f"acme_{plugin_id}")
    module.plugin = CliPluginEntryInfo(id=plugin_id, package=f"acme-{plugin_id}")  # type: ignore[attr-defined]
    module.order = order  # type: ignore[attr-defined]
    module.create_plugin = create  # type: ignore[attr-defined]
    return module


class TestSettingsAndOptions:
    def test_the_settings_and_their_defaults(self):
        found = {s.key: s for s in reports_settings()}
        assert list(found) == ["database", "maxRows", "timeoutSeconds", "runRetentionDays", "filesDir", "definitionFiles", "definitionDirectory", "definitionUrls", "definitionUrlToken", "definitionMode", "linkSecret"]
        assert [found[k].default for k in found] == [None, 50000, 60, 30, "", [], "", [], "", "code", ""]
        assert found["linkSecret"].sensitive is True and found["database"].requires_restart is True

    def test_without_a_database_it_is_in_memory_and_the_settings_reach_the_service(self, tmp_path):
        result = server(tmp_path, lambda b: b.add_plugin(reports_entry, {"maxRows": 77, "runRetentionDays": 5, "timeoutSeconds": 9}))
        with TestClient(result.app) as client:
            assert states(result)["reports"]["status"] == "loaded"
            service = result.builder.plugin_services.get("reports")
            assert (service.settings.max_rows, service.settings.run_retention_days, service.settings.timeout_seconds) == (77, 5, 9)
            assert type(service.store).__name__ == "MemoryReportsStore"
            assert client.post(f"{V1}/reports", json=sales_report(datasets=[], blocks=[])).status_code == 201
            assert client.get(f"{V1}/reports/sales").json()["origin"] == "ui"
            assert not (tmp_path / "data" / "plugin-data" / "databases").exists()

    def test_a_database_without_the_databases_plugin_needs_configuration(self, tmp_path):
        result = server(tmp_path, lambda b: b.add_plugin(reports_entry, {"database": "main"}))
        with TestClient(result.app):
            state = states(result)["reports"]
            assert state["status"] == "needs-configuration" and "databases" in " ".join(state.get("missing") or [])
            assert result.builder.plugin_services.get("reports") is None

    def test_a_database_that_is_not_loaded_fails_the_plugin_with_why(self, tmp_path):
        def configure(b: Any) -> None:
            b.add_plugin(databases, {"dialect": "sqlite", "connectionString": "x.db"})
            b.add_plugin(reports_entry, {"database": "missing"})

        result = server(tmp_path, configure)
        with TestClient(result.app):
            state = states(result)["reports"]
            assert state["status"] == "failed" and "unknown database: missing" in state["error"]
            assert states(result)["databases"]["status"] == "loaded"

    def test_the_link_secret_is_generated_once_kept_in_the_plugin_data_and_reused(self, tmp_path):
        path = tmp_path / "data" / "plugin-data" / "reports" / "link-secret"
        first = server(tmp_path, lambda b: b.add_plugin(reports_entry))
        with TestClient(first.app):
            secret = first.builder.plugin_services.get("reports").link_secret
        assert path.read_text().strip() == secret and len(secret) == 64
        second = server(tmp_path, lambda b: b.add_plugin(reports_entry))
        with TestClient(second.app):
            assert second.builder.plugin_services.get("reports").link_secret == secret
        # a setting wins and nothing is written
        other = tmp_path / "other"
        third = create_cli_server(CliServerOptions(data_dir=str(other / "data"), configure=lambda b: b.add_plugin(reports_entry, {"linkSecret": "from-settings"})))
        with TestClient(third.app):
            assert third.builder.plugin_services.get("reports").link_secret == "from-settings"
        assert not (other / "data" / "plugin-data" / "reports" / "link-secret").exists()

    def test_the_code_options(self, tmp_path):
        delivered: list[Any] = []

        class Hook:
            def deliver(self, run: Any, files: Any, schedule: Any) -> None:
                delivered.append(schedule)

        class Exporter:
            format = "txt"
            title = "Text"
            content_type = "text/plain"
            extension = "txt"

            def describe(self, run: Any, options: Any) -> Any:
                return {"extension": "txt", "contentType": "text/plain"}

            def export(self, run: Any, definition: Any, options: Any) -> bytes:
                return run["reportTitle"].encode()

        class Provider:
            id = "custom"
            title = "Custom"

            def sources(self, caller: Any = None) -> Any:
                return [{"id": "one", "title": "One", "capabilities": {"query": False, "builder": False, "schema": False, "parameters": False}}]

            def can_use(self, caller: Any, source: str) -> bool:
                return True

            async def execute(self, request: Any) -> Any:
                return {"columns": ["k"], "rows": [[1]]}

        code_report = {"id": "from.code", "title": "From code", "parameters": [], "datasets": [{"id": "d", "source": {"provider": "custom", "source": "one"}}], "blocks": []}

        def configure(b: Any) -> None:
            b.add_plugin(jobs)
            b.add_plugin(reports_entry, {"reports": [code_report], "data_sources": {"app.h": handler}, "data_providers": [Provider()], "exporters": [Exporter()],
                                         "delivery": Hook(), "public_base_url": "https://qcli.test/"})

        result = server(tmp_path, configure)
        with TestClient(result.app) as client:
            service = result.builder.plugin_services.get("reports")
            assert service.delivery is not None and service.public_base_url == "https://qcli.test/"
            listed = {i["id"]: i["origin"] for i in client.get(f"{V1}/reports").json()["items"]}
            assert listed["from.code"] == "code"
            assert client.post(f"{V1}/reports/from.code/run", json={}).json()["datasets"]["d"]["rows"] == [[1]]
            assert [p["id"] for p in client.get(f"{V1}/reports/providers").json()] and "custom" in [p["id"] for p in client.get(f"{V1}/reports/providers").json()]
            caps = client.get(f"{V1}/capabilities").json()["reports"]
            assert "txt" in [f["format"] for f in caps["formats"]] and caps["delivery"] == ["hook"]
            assert client.get(f"{V1}/reports/from.code/export", params={"format": "txt"}).content == b"From code"
            # an exporter format is a schedule format
            created = client.post(f"{V1}/reports/from.code/schedules", json={"name": "N", "cron": "0 9 * * *", "formats": ["txt"], "delivery": {"kind": "hook"}})
            assert created.status_code == 201
            ran = client.post(f"{V1}/reports/from.code/schedules/{created.json()['id']}/run-now")
            assert ran.status_code == 200 and [s["name"] for s in delivered] == ["N"]
            # a source of the code provider is registered
            sources = client.get(f"{V1}/reports/sources", params={"provider": "code"}).json()
            assert "app.h" in [s["id"] for s in sources]

    def test_background_false_registers_no_jobs_and_no_cleanup(self, tmp_path):
        def configure(b: Any) -> None:
            b.add_plugin(jobs)
            b.add_plugin(reports_entry, {"background": False, "data_sources": {"app.h": handler}})

        result = server(tmp_path, configure)
        with TestClient(result.app) as client:
            service = result.builder.plugin_services.get("reports")
            assert service.background is False and service._tasks == []  # noqa: SLF001
            client.post(f"{V1}/reports", json=plans_report())
            created = client.post(f"{V1}/reports/plans/schedules", json={"name": "Daily", "cron": "0 9 * * *"})
            assert created.status_code == 201
            assert not [j for j in client.get(f"{V1}/jobs").json() if j["id"].startswith("reports:schedule:")]
            assert client.get(f"{V1}/capabilities").json()["reports"]["schedules"] is True


class TestSharedWithOtherPlugins:
    def test_definitions_and_providers_shared_by_earlier_plugins_are_used_and_later_ones_get_the_service(self, tmp_path):
        seen_late: list[Any] = []

        async def shipper(context: Any) -> None:
            def register(reports: Any) -> None:
                reports.add_data_source("jobs.runs", lambda p, c: {"columns": ["n"], "rows": [[1]]})
                reports.add({"id": "jobs.runs", "title": "Runs", "parameters": [], "datasets": [{"id": "d", "source": {"provider": "code", "source": "jobs.runs"}}], "blocks": []})

            context.services.set(f"{REPORTS_DEFINITIONS_PREFIX}jobs", register)

            class Shared:
                id = "shared"
                title = "Shared"

                def sources(self, caller: Any = None) -> Any:
                    return []

                def can_use(self, caller: Any, source: str) -> bool:
                    return True

                async def execute(self, request: Any) -> Any:
                    return {"rows": []}

            context.services.set(f"{REPORTS_PROVIDERS_PREFIX}audit", Shared())

        async def late(context: Any) -> None:
            reports = context.services.get("reports")
            seen_late.append(reports)
            reports.add({"id": "late.report", "title": "Late", "parameters": [], "datasets": [], "blocks": []})

        def configure(b: Any) -> None:
            b.add_plugin(placeholder_entry("shipper", 10, shipper))
            b.add_plugin(reports_entry)
            b.add_plugin(placeholder_entry("late", 90, late))

        result = server(tmp_path, configure)
        with TestClient(result.app) as client:
            assert {n: s["status"] for n, s in states(result).items()} == {"shipper": "loaded", "reports": "loaded", "late": "loaded"}
            assert seen_late == [result.builder.plugin_services.get("reports")]
            listed = client.get(f"{V1}/reports").json()["items"]
            assert sorted((i["id"], i["origin"]) for i in listed) == [("jobs.runs", "code"), ("late.report", "code")]
            assert client.post(f"{V1}/reports/jobs.runs/run", json={}).json()["datasets"]["d"]["rows"] == [[1]]
            assert "shared" in [p["id"] for p in client.get(f"{V1}/reports/providers").json()]

    def test_the_jobs_plugin_ships_its_reports_before_and_after_reports_loads(self, tmp_path):
        result = server(tmp_path, lambda b: (b.add_plugin(jobs), b.add_plugin(reports_entry)))
        with TestClient(result.app) as client:
            ids = [i["id"] for i in client.get(f"{V1}/reports").json()["items"]]
            assert ids and all(i.startswith("jobs.") for i in ids)


class TestCapabilitiesAndPackaging:
    def test_the_plugin_reports_its_capabilities_and_a_mounted_plugin_puts_them_in_the_capabilities_endpoint(self, tmp_path):
        from qodalis_cli_reports import CliReportsBuilder

        plugin = CliReportsBuilder().set_console_dir(False).build()
        assert plugin.capabilities() == {"reports": {"formats": plugin.capabilities()["reports"]["formats"], "queuedFormats": [], "timeoutSeconds": 60, "schedules": False, "delivery": [], "builder": False, "attachments": False}}
        assert [f["format"] for f in plugin.capabilities()["reports"]["formats"]] == ["csv", "json", "html", "svg"]
        assert plugin.capabilities()["reports"]["formats"][0] == {"format": "csv", "title": plugin.capabilities()["reports"]["formats"][0]["title"], "contentType": "text/csv; charset=utf-8"}
        result = create_cli_server(CliServerOptions())
        with TestClient(result.app) as client:
            assert "reports" not in client.get("/api/qcli/capabilities").json()
            result.mount_plugin(plugin)
            for path in ("/api/qcli/capabilities", "/api/v1/qcli/capabilities"):
                body = client.get(path).json()
                assert set(body["reports"]) == {"formats", "queuedFormats", "timeoutSeconds", "schedules", "delivery", "builder", "attachments"}
                assert "os" in body or "shell" in body
        plugin.dispose()

    def test_the_entry_point_names_and_the_plugin_infos(self):
        def entry_points(package: str) -> dict[str, str]:
            with open(os.path.join(ROOT, "plugins", package, "pyproject.toml"), "rb") as f:
                return tomllib.load(f)["project"]["entry-points"]["qodalis_cli.plugins"]

        assert entry_points("reports") == {"reports": "qodalis_cli_reports.plugin:create_plugin"}
        assert entry_points("reports-xlsx") == {"reports-xlsx": "qodalis_cli_reports_xlsx.plugin:create_plugin"}
        assert entry_points("reports-pdf") == {"reports-pdf": "qodalis_cli_reports_pdf.plugin:create_plugin"}
        info = reports_entry.plugin
        assert (info.id, info.package, info.provides) == ("reports", "qodalis-cli-server-plugin-reports", ["reports"])
        assert info.optional == {"jobs": "*", "messaging": "*", "data-explorer": "*"}
        assert reports_entry.order == 70

    async def test_the_xlsx_entry_adds_its_exporter_to_the_shared_service_and_needs_the_reports_plugin(self):
        from qodalis_cli_reports import CliReportsBuilder
        from qodalis_cli_reports_xlsx import plugin as xlsx_entry

        service = CliReportsBuilder().set_console_dir(False).build().service

        class Services:
            def __init__(self, found: dict[str, Any]) -> None:
                self.found = found

            def get(self, name: str) -> Any:
                return self.found.get(name)

            def has(self, name: str) -> bool:
                return name in self.found

        assert await xlsx_entry.create_plugin(SimpleNamespace(services=Services({"reports": service}))) is None
        assert [e.format for e in service.exporters_list()] == ["csv", "json", "html", "svg", "xlsx"]
        assert "xlsx" in [f["format"] for f in service.capabilities()["reports"]["formats"]]
        with pytest.raises(RuntimeError, match="reports plugin is not loaded"):
            await xlsx_entry.create_plugin(SimpleNamespace(services=Services({})))
        assert xlsx_entry.order == 71 and xlsx_entry.plugin.requires == {"reports": "*"}

    def test_the_pdf_entry_on_a_server_adds_pdf_and_png(self, tmp_path):
        from qodalis_cli_reports_pdf import plugin as pdf_entry

        result = server(tmp_path, lambda b: (b.add_plugin(reports_entry), b.add_plugin(pdf_entry)))
        with TestClient(result.app) as client:
            assert states(result)["reports-pdf"]["status"] == "loaded"
            formats = [f["format"] for f in client.get(f"{V1}/capabilities").json()["reports"]["formats"]]
            assert formats == ["csv", "json", "html", "svg", "pdf", "png"]
        assert pdf_entry.order == 71

    def test_the_xlsx_entry_on_a_server_adds_xlsx_to_the_capabilities(self, tmp_path):
        from qodalis_cli_reports_xlsx import plugin as xlsx_entry

        result = server(tmp_path, lambda b: (b.add_plugin(reports_entry), b.add_plugin(xlsx_entry)))
        with TestClient(result.app) as client:
            assert states(result)["reports-xlsx"]["status"] == "loaded"
            assert "xlsx" in [f["format"] for f in client.get(f"{V1}/capabilities").json()["reports"]["formats"]]
