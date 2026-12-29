"""Installed server plugins: the builder's list and the admin endpoint."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from qodalis_server import QdServerOptions, create_qd_server  # noqa: E402
from qodalis_server.extensions import QdBuilder  # noqa: E402
from qodalis_server.models.qd_installed_plugin import (  # noqa: E402
    QdInstalledPlugin,
    distribution_of,
    short_plugin_name,
)
from qodalis_server.services import CliCommandRegistry  # noqa: E402
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder  # noqa: E402
from qodalis_server_filesystem.providers import InMemoryFileStorageProvider  # noqa: E402
from qodalis_server_jobs import QdJobsBuilder  # noqa: E402
from qodalis_server_abstractions.jobs import QdJobOptions  # noqa: E402
from qodalis_server_users import QdUsersBuilder  # noqa: E402
from qodalis_server_weather import WeatherModule  # noqa: E402
from tests.test_admin_plugin import _StubEventSocketManager, _StubRegistry  # noqa: E402
from tests.test_jobs import DummyJob  # noqa: E402

CORE = "qodalis-server"
USERS = "qodalis-server-plugin-users"
ADMIN = "qodalis-server-plugin-admin"
JOBS = "qodalis-server-plugin-jobs"
AUDIT = "qodalis-server-plugin-audit"


class _HostPlugin:
    """A plugin object of the host's own code (no distribution)."""


def _ids(builder: QdBuilder) -> list[str]:
    return [p.id for p in builder.installed_plugins]


class TestQdBuilderInstalledPlugins:
    def test_core_is_listed_first(self) -> None:
        builder = QdBuilder(CliCommandRegistry())
        assert _ids(builder) == [CORE]
        assert builder.installed_plugins[0].name == "Core"

    def test_modules_and_providers_list_their_packages_once(self) -> None:
        builder = QdBuilder(CliCommandRegistry())
        builder.add_module(WeatherModule())
        builder.add_module(WeatherModule())
        builder.set_file_storage_provider(InMemoryFileStorageProvider())

        assert _ids(builder) == [
            CORE,
            "qodalis-server-plugin-weather",
            "qodalis-server-plugin-filesystem",
        ]

    def test_packages_declare_their_icons(self) -> None:
        builder = QdBuilder(CliCommandRegistry())
        builder.add_module(WeatherModule())
        builder.set_file_storage_provider(InMemoryFileStorageProvider())
        builder.add_installed_plugin(USERS)
        builder.add_installed_plugin("acme-billing", icon="💳")
        builder.add_installed_plugin("acme-other")

        assert {p.name: p.icon for p in builder.installed_plugins} == {
            "Core": "🖥️",
            "Weather": "🌤️",
            "Filesystem": "📁",
            "Users": "👥",
            "acme-billing": "💳",
            "acme-other": None,
        }
        assert builder.installed_plugins[0].to_dict()["icon"] == "🖥️"
        assert WeatherModule().icon == "🌤️"

    def test_host_code_is_not_listed_but_a_named_package_is(self) -> None:
        builder = QdBuilder(CliCommandRegistry())
        builder.add_installed_plugin(_HostPlugin())
        builder.add_installed_plugin("acme-billing", name="Billing", description="Billing commands")

        assert _ids(builder) == [CORE, "acme-billing"]
        billing = builder.installed_plugins[1]
        assert (billing.name, billing.version, billing.description) == (
            "Billing", None, "Billing commands",
        )

    def test_mounted_plugins_are_listed_in_order(self) -> None:
        result = create_qd_server(QdServerOptions())
        users = QdUsersBuilder().set_default_admin_password("rootpass").build()
        jobs = QdJobsBuilder().add_job(DummyJob(), QdJobOptions(name="a")).build()
        admin = QdAdminBuilder().set_credentials("a", "b").set_jwt_secret("x" * 32).build(
            AdminBuildDeps(
                registry=result.registry,
                event_socket_manager=result.event_socket_manager,
                builder=result.builder,
            )
        )

        result.mount_plugin(admin)
        result.mount_plugin(users)
        result.mount_plugin(jobs)
        result.mount_plugin(_HostPlugin())
        result.mount_plugin(jobs)

        assert _ids(result.builder) == [CORE, ADMIN, USERS, AUDIT, JOBS]
        plugin = result.builder.installed_plugins[2]
        assert plugin.name == "Users"
        assert plugin.version
        assert "User management" in (plugin.description or "")


class TestInstalledPluginMetadata:
    def test_short_names(self) -> None:
        assert short_plugin_name(CORE) == "Core"
        assert short_plugin_name(USERS) == "Users"
        assert short_plugin_name("qodalis-server-plugin-data-explorer-sql") == "Data Explorer Sql"
        assert short_plugin_name("acme-billing") == "acme-billing"

    def test_distribution_of_a_qodalis_object(self) -> None:
        assert distribution_of(WeatherModule()) == "qodalis-server-plugin-weather"
        assert distribution_of(QdBuilder) == CORE
        assert distribution_of(_HostPlugin) is None

    def test_a_package_that_is_not_installed_has_no_version(self) -> None:
        plugin = QdInstalledPlugin.from_distribution("qodalis-server-plugin-not-installed")
        assert plugin.to_dict() == {
            "id": "qodalis-server-plugin-not-installed",
            "name": "Not Installed",
            "version": None,
            "description": None,
            "icon": None,
        }


# ---------------------------------------------------------------------------
# Admin: GET /plugins/installed and the status's enabled features
# ---------------------------------------------------------------------------

@pytest.fixture()
def builder() -> QdBuilder:
    builder = QdBuilder(CliCommandRegistry())
    builder.set_file_storage_provider(InMemoryFileStorageProvider())
    return builder


@pytest.fixture()
async def client(builder: QdBuilder):
    admin = QdAdminBuilder().set_credentials("admin", "pw").set_jwt_secret("s" * 32).build(
        AdminBuildDeps(
            registry=_StubRegistry(),
            event_socket_manager=_StubEventSocketManager(),
            builder=builder,
        )
    )
    builder.add_installed_plugin(ADMIN)
    app = FastAPI()
    app.include_router(admin.router, prefix="/api/v1/qd")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        res = await c.post("/api/v1/qd/auth/login", json={"username": "admin", "password": "pw"})
        c.headers["Authorization"] = f"Bearer {res.json()['token']}"
        yield c


class TestAdminInstalledPlugins:
    async def test_lists_the_installed_packages(self, client: AsyncClient, builder: QdBuilder) -> None:
        builder.add_installed_plugin(USERS)

        res = await client.get("/api/v1/qd/plugins/installed")

        assert res.status_code == 200
        body = res.json()
        assert [p["id"] for p in body] == [
            CORE, "qodalis-server-plugin-filesystem", ADMIN, USERS,
        ]
        assert body[0]["name"] == "Core"
        # Every item has its plugin id (a host package's derived from its name)
        assert set(body[3]) == {"id", "name", "version", "description", "icon", "pluginId"}
        assert body[3]["pluginId"] == "users"
        assert body[3]["icon"] == "👥"

    async def test_requires_authentication(self, client: AsyncClient) -> None:
        del client.headers["Authorization"]
        assert (await client.get("/api/v1/qd/plugins/installed")).status_code == 401

    async def test_status_reports_audit_when_the_audit_plugin_is_installed(
        self, client: AsyncClient, builder: QdBuilder,
    ) -> None:
        res = await client.get("/api/v1/qd/status")
        assert res.json()["enabledFeatures"] == ["filesystem"]

        # The users plugin alone no longer reports it: the audit plugin serves the log.
        builder.add_installed_plugin(USERS)
        builder.add_installed_plugin(JOBS)
        res = await client.get("/api/v1/qd/status")
        assert res.json()["enabledFeatures"] == ["filesystem", "jobs"]

        builder.add_installed_plugin(AUDIT)
        res = await client.get("/api/v1/qd/status")
        assert res.json()["enabledFeatures"] == ["filesystem", "jobs", "audit"]
