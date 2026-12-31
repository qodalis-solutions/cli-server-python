"""The site plugin installed from its entry point (``builder.add_plugin``) next to the databases and jobs plugins (Node: site-plugin-entry.test.ts):
the tables in the database of the databases plugin (``qd-site`` migration source), the purge job, the shared service, uploads under the data
folder, sites surviving a restart, the console page, the builder's own pieces (job fallback timer, event bus) and the package metadata.
This server never renders: the entry always runs on the client path (``/info`` says ``client``, ``/publish`` answers 409)."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tomllib
from importlib.metadata import entry_points
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions
from qodalis_server_databases import QdDatabasesBuilder, QdMigrationDatabaseOptions, sqlite_connection
from qodalis_server_databases import plugin as databases_entry
from qodalis_server_jobs import plugin as jobs_entry
from qodalis_server_site import QdSiteBuilder
from qodalis_server_site import plugin as site_entry
from qodalis_server_site.builder import PURGE_JOB_ID
from qodalis_server_site.migrations import SITE_TABLES

from .site_helpers import PNG, fake_build_site

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
V1 = "/api/v1/qd"


def server(data_dir: Any, configure: Any) -> Any:
    """The media of a site are files of Files: the server keeps its files in ``<data>/files`` (an OS storage, so they survive a restart)."""
    files = os.path.join(str(data_dir), "files")
    os.makedirs(files, exist_ok=True)

    def with_files(b: Any) -> None:
        b.set_file_storage_provider(OsFileStorageProvider(OsProviderOptions(allowed_paths=[os.path.realpath(files)])))
        configure(b)

    return create_qd_server(QdServerOptions(data_dir=str(data_dir), allow_anonymous_admin=True, configure=with_files))


def start_full(data_dir: Any, site_options: dict | None = None) -> Any:
    """databases (SQLite file ``site.db``), jobs, then site on the database ``main``."""
    options = {"database": "main"} if site_options is None else site_options

    def configure(b: Any) -> None:
        b.add_plugin(databases_entry, {"dialect": "sqlite", "connectionString": "site.db"})
        b.add_plugin(jobs_entry)
        b.add_plugin(site_entry, options)

    return server(data_dir, configure)


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def media_files(data_dir: Any, *parts: str) -> list[str]:
    return sorted(os.listdir(os.path.join(str(data_dir), *parts)))


def test_loads_after_databases_and_jobs_sqlite_tables_the_purge_job_the_shared_service_the_installed_listing(tmp_path):
    result = start_full(tmp_path / "data")
    with TestClient(result.app) as client:
        loaded = result.server_plugins.states()
        assert [(s.name, s.status) for s in loaded] == [("databases", "loaded"), ("jobs", "loaded"), ("site", "loaded")]
        site = states(result)["site"]
        assert site["package"] == "qodalis-server-plugin-site" and site["source"] == "code"
        assert result.builder.plugin_services.has("site.blocks") and not result.builder.plugin_services.has("site")
        migrations = client.get(f"{V1}/databases/main/migrations").json()
        assert "qd-site" in migrations["sources"]
        assert next(m for m in migrations["migrations"] if m["source"] == "qd-site")["id"] == "1"
        assert next(m for m in migrations["migrations"] if m["source"] == "qd-site")["status"] == "applied"
        job = client.get(f"{V1}/jobs/{PURGE_JOB_ID}").json()
        assert (job["interval"], job["group"], job["tags"]) == ("1h", "site", ["site"])
        assert client.get(f"{V1}/site/info").json()["render"] == "client"


def test_keeps_sites_pages_uploads_and_published_versions_across_a_restart_uploads_are_files_of_files(tmp_path):
    data = tmp_path / "data"
    first = start_full(data)
    with TestClient(first.app) as client:
        site = client.post(f"{V1}/site/sites", json={"name": "Persistent", "pathPrefix": "/p"}).json()
        image = client.post(f"{V1}/site/sites/{site['id']}/media", data={"alt": "Pic"}, files={"file": ("pic.png", PNG, "application/octet-stream")})
        assert image.status_code == 201
        bundle = client.post(f"{V1}/site/sites/{site['id']}/bundle", json={"publish": [site["homePageId"]]}).json()
        built = fake_build_site(bundle["bundle"])
        version = client.post(f"{V1}/site/sites/{site['id']}/versions", json={
            "stamp": bundle["stamp"], "publish": [site["homePageId"]], "files": built["files"], "routes": built["routes"],
        })
        assert version.status_code == 201
        # The bytes are a file of Files, in the site's media folder (the first writable root + /site-media/<site>)
        assert image.json()["path"].endswith("/site-media/persistent/pic.png")
        assert media_files(data, "files", "site-media", "persistent") == ["pic.png"]
    second = start_full(data)
    with TestClient(second.app) as client:
        listing = client.get(f"{V1}/site/sites").json()
        assert listing["total"] == 1 and listing["items"][0]["name"] == "Persistent" and isinstance(listing["items"][0]["activeVersionId"], str)
        assert client.get("/p").status_code == 200
        assert client.get(image.json()["url"]).content == PNG


def test_the_settings_drive_it_max_upload_mb_and_cache_seconds(tmp_path):
    data = tmp_path / "data"
    result = start_full(data, {"database": "main", "maxUploadMb": 1, "cacheSeconds": 7})
    with TestClient(result.app) as client:
        site = client.post(f"{V1}/site/sites", json={"name": "S", "pathPrefix": "/s"}).json()
        big = PNG + bytes(1024 * 1024)
        assert client.post(f"{V1}/site/sites/{site['id']}/media", data={"alt": "x"}, files={"file": ("big.png", big, "application/octet-stream")}).status_code == 413
        ok = client.post(f"{V1}/site/sites/{site['id']}/media", data={"alt": "x"}, files={"file": ("ok.png", PNG, "application/octet-stream")})
        assert media_files(data, "files", "site-media", "s") == ["ok.png"]
        bundle = client.post(f"{V1}/site/sites/{site['id']}/bundle", json={"publish": [site["homePageId"]]}).json()
        built = fake_build_site(bundle["bundle"])
        assert client.post(f"{V1}/site/sites/{site['id']}/versions", json={
            "stamp": bundle["stamp"], "publish": [site["homePageId"]], "files": built["files"], "routes": built["routes"],
        }).status_code == 201
        assert client.get("/s").headers["cache-control"] == "public, max-age=7"


def test_without_a_database_setting_it_is_in_memory_a_named_database_that_is_not_loaded_needs_configuration(tmp_path):
    memory = server(tmp_path / "data", lambda b: b.add_plugin(site_entry))
    with TestClient(memory.app) as client:
        state = states(memory)["site"]
        assert state["status"] == "loaded"
        site = client.post(f"{V1}/site/sites", json={"name": "Mem", "pathPrefix": "/mem"})
        assert site.status_code == 201
        up = client.post(f"{V1}/site/sites/{site.json()['id']}/media", data={"alt": "x"}, files={"file": ("a.png", PNG, "application/octet-stream")})
        assert up.status_code == 201
        assert "jobs" not in client.get(f"{V1}/capabilities").json()

    # Node: the plugin fails with "the databases plugin is not loaded"; Python reports needs-configuration (the loader's state for a missing plugin)
    failing = server(tmp_path / "data2", lambda b: b.add_plugin(site_entry, {"database": "main"}))
    with TestClient(failing.app):
        state = states(failing)["site"]
        assert state["status"] == "needs-configuration"
        assert "databases" in " ".join(state.get("missing") or [])


def test_configure_builder_adds_to_the_same_plugin_publish_answers_409_render_on_client_and_info_says_client(tmp_path):
    seen: list[Any] = []

    def configure_site(sb: QdSiteBuilder) -> None:
        seen.append(sb)
        sb.render("client")

    result = server(tmp_path / "data", lambda b: b.add_plugin(site_entry, {"configure": configure_site}))
    with TestClient(result.app) as client:
        assert len(seen) == 1
        assert client.get(f"{V1}/site/info").json()["render"] == "client"
        site = client.post(f"{V1}/site/sites", json={"name": "C", "pathPrefix": "/c"}).json()
        res = client.post(f"{V1}/site/sites/{site['id']}/publish", json={"publish": [site["homePageId"]]})
        assert (res.status_code, res.json()["code"]) == (409, "render_on_client")
        # the client path works: bundle then versions
        body = client.post(f"{V1}/site/sites/{site['id']}/bundle", json={"publish": [site["homePageId"]]}).json()
        built = fake_build_site(body["bundle"])
        version = client.post(f"{V1}/site/sites/{site['id']}/versions", json={
            "stamp": body["stamp"], "publish": [site["homePageId"]], "files": built["files"], "routes": built["routes"],
        })
        assert version.status_code == 201
        assert client.get("/c").status_code == 200


def test_the_package_metadata_follows_its_entry_the_entry_is_load_order_60():
    with open(os.path.join(ROOT, "plugins", "site", "pyproject.toml"), "rb") as f:
        project = tomllib.load(f)
    assert project["project"]["name"] == "qodalis-server-plugin-site"
    assert project["project"]["entry-points"]["qodalis_server.plugins"] == {"site": "qodalis_server_site.plugin:create_plugin"}
    assert site_entry.plugin.id == "site" and site_entry.plugin.package == "qodalis-server-plugin-site"
    assert site_entry.plugin.optional == {"databases": "*", "jobs": "*", "filesystem": "*"}
    assert site_entry.order == 60
    assert [s.key for s in site_entry.settings()] == ["database", "maxUploadMb", "cacheSeconds", "submissionsPerHour", "submissionsPerFormPerHour", "dataMaxRows", "dataCacheSeconds", "keepVersions", "themeScripts", "disabledBlockPacks"]
    # the installed package metadata registers the entry point
    registered = [e for e in entry_points(group="qodalis_server.plugins") if e.name == "site"]
    assert [e.value for e in registered] == ["qodalis_server_site.plugin:create_plugin"]


# ------------------------------------------------------------------------------------------------------------------ the builder


def test_use_database_creates_the_qd_tables_with_the_prefix_of_the_database_the_migration_source_is_qd_site():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    databases = QdDatabasesBuilder().add_database("main", QdMigrationDatabaseOptions(sqlite_connection(db), table_prefix="Web")).build()
    plugin = QdSiteBuilder().use_database(databases, "main").set_console_dir(False).background(False).build()
    asyncio.run(plugin.start())
    tables = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'"))
    # Node leaves the history tables unprefixed (QdMigrations); the Python databases plugin prefixes them too
    assert tables == sorted([f"Web{t}" for t in SITE_TABLES] + ["WebMigrationRuns", "WebMigrations"])
    assert len(SITE_TABLES) == 17
    assert all(t.startswith("Site") and t[4].isupper() for t in SITE_TABLES)
    runner = databases.databases.database("main")
    status = asyncio.run(runner.status())
    migration = next(m for m in status if m.source == "qd-site")
    assert (migration.id, migration.status) == ("1", "applied")
    plugin.dispose()
    db.close()


def test_an_unknown_database_name_is_an_error():
    databases = QdDatabasesBuilder().build()
    with pytest.raises(Exception, match="nope"):
        QdSiteBuilder().use_database(databases, "nope")


def test_without_a_job_scheduler_the_purge_runs_on_a_timer_every_hour_and_stops_on_dispose_with_one_it_registers_the_job(monkeypatch):
    from qodalis_server_site import builder as builder_module

    async def scenario() -> None:
        real_sleep = asyncio.sleep
        slept: list[float] = []

        async def fake_sleep(seconds: float, *a: Any) -> None:
            slept.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(builder_module.asyncio, "sleep", fake_sleep)
        plugin = QdSiteBuilder().set_console_dir(False).build()
        calls: list[int] = []

        async def purge() -> int:
            calls.append(1)
            if len(calls) >= 2:
                plugin.dispose()
            return 0

        plugin.service.purge_submissions = purge  # type: ignore[method-assign]
        assert plugin.find_scheduler() is False
        for _ in range(20):
            await real_sleep(0)
        # two hours: two purges, then dispose stopped the timer
        assert len(calls) == 2 and set(slept) == {3600}
        count = len(calls)
        for _ in range(20):
            await real_sleep(0)
        assert len(calls) == count

        registered: list[tuple[Any, Any]] = []

        class Scheduler:
            registrations: dict = {}

            def register(self, job: Any, options: Any) -> str:
                registered.append((job, options))
                self.registrations[options.id] = job
                return options.id

        with_scheduler = QdSiteBuilder().set_console_dir(False).use_jobs(Scheduler()).build()
        assert with_scheduler.find_scheduler() is True
        assert len(registered) == 1
        options = registered[0][1]
        assert (options.id, options.interval, options.group) == (PURGE_JOB_ID, "1h", "site")

        class Ran:
            def __init__(self) -> None:
                self.properties: dict = {}
                self.discarded = False

            def discard(self) -> None:
                self.discarded = True

        ran = Ran()
        await registered[0][0].execute_async(ran, asyncio.Event())
        assert ran.properties["removed"] == 0 and ran.discarded
        with_scheduler.dispose()

        off = QdSiteBuilder().set_console_dir(False).background(False).build()
        never: list[int] = []

        async def never_purge() -> int:
            never.append(1)
            return 0

        off.service.purge_submissions = never_purge  # type: ignore[method-assign]
        assert off.find_scheduler() is False
        for _ in range(20):
            await real_sleep(0)
        assert never == []

    asyncio.run(scenario())


def test_declares_its_events_and_the_shared_service_the_event_bus_carries_site_changed_and_site_published():
    plugin = QdSiteBuilder().set_console_dir(False).background(False).build()
    assert [(e.type, e.audience) for e in plugin.events] == [
        ("site:changed", "internal"),
        ("site:data-changed", "internal"),
        ("site:published", {"permission": "site:read"}),
        ("site:action-pressed", {"permission": "site:edit"}),
        ("site:form-submitted", {"permission": "site:forms"}),
        ("site:page-saved", {"permission": "site:read"}),
        ("site:page-published", {"permission": "site:read"}),
        ("site:theme-applied", {"permission": "site:read"}),
        ("site:theme-installed", {"permission": "site:themes"}),
        ("site:theme-removed", {"permission": "site:themes"}),
        ("site:address-changed", {"permission": "site:read"}),
        ("site:submission-status-changed", {"permission": "site:forms"}),
        ("site:page-unpublished", {"permission": "site:read"}),
        ("site:publish-failed", {"permission": "site:read"}),
        ("site:media-added", {"permission": "site:read"}),
        ("site:page-not-found", {"permission": "site:read"}),
    ]
    assert plugin.shared == [("site.blocks", plugin.service.blocks)]
    assert [(r.path, r.read, r.write) for r in plugin.route_permissions] == [("/api/v1/qd/site", "site:read", "site:read")]
    assert plugin.public_qd_routes == ["/api/qd/site/public/*"]
    assert [prefix for prefix, _ in plugin.extra_routers] == ["/api/qd/site/public"]
    assert plugin.console_pages == []
    # on a server the bus carries site:changed (every copy reads its routing table again) and site:published
    from .site_helpers import Api, start_site

    h = start_site("memory")
    try:
        a = Api(h)
        site = a.site()
        assert any(e["type"] == "site:changed" for e in h.events)
        res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()
        built = fake_build_site(res["bundle"])
        assert a.post(f"/sites/{site['id']}/versions", {"stamp": res["stamp"], "publish": [site["homePageId"]], "files": built["files"], "routes": built["routes"]}).status_code == 201
        assert any(e["type"] == "site:published" for e in h.events)
    finally:
        h.dispose()


def test_the_console_page_is_listed_when_its_build_is_there_group_content_permission_site_read_11_titles(tmp_path):
    (tmp_path / "extension.js").write_text("export default {};")
    plugin = QdSiteBuilder().set_console_dir(str(tmp_path)).background(False).build()
    assert len(plugin.console_pages) == 1
    page = plugin.console_pages[0]
    assert page.prefix == "/qd/modules/site"
    extension = page.extension
    assert (extension["id"], extension["title"], extension["group"], extension["permission"]) == ("site", "Site", "content", "site:read")
    assert extension["entry"].startswith("/qd/modules/site/extension.js")
    assert sorted(extension["titles"]) == ["de", "es", "fr", "it", "ja", "ko", "pt", "ro", "ru", "zh"]
    plugin.dispose()


def test_the_per_form_total_setting_reaches_the_builder(tmp_path, monkeypatch):
    seen: list[int] = []
    original = QdSiteBuilder.submissions_per_form_per_hour

    def record(self, count):
        seen.append(count)
        return original(self, count)

    monkeypatch.setattr(QdSiteBuilder, "submissions_per_form_per_hour", record)
    with TestClient(start_full(tmp_path / "data", {"database": "main", "submissionsPerFormPerHour": 4}).app):
        pass
    assert seen == [4]
