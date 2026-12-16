"""The content plugin's entry point: added in code (``builder.add_plugin``) with its settings and options, on the databases
and jobs plugins, and the demo server."""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
from typing import Any

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_content import plugin as content
from qodalis_cli_jobs import plugin as jobs
from qodalis_cli_databases import plugin as databases

from .content_helpers import ADMIN, PUBLIC, Feeds

RSS = "https://ecb.example/feed.xml"


def server(tmp_path: Any, configure: Any) -> Any:
    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def test_entry_in_memory_with_sources_jobs_and_a_public_base_url(tmp_path):
    def configure(b: Any) -> None:
        b.add_plugin(jobs)
        b.add_plugin(content, {"publicBaseUrl": "https://example.com/blog", "cacheSeconds": 5, "fetcher": Feeds({RSS: "rss.xml"}),
                               "sources": [{"id": "ecb", "name": "ECB", "feed_url": RSS, "require_approval": False}]})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        assert states(result)["content"]["status"] == "loaded"
        assert result.builder.plugin_services.get("content") is not None
        assert client.get(f"{ADMIN}/sources/ecb").status_code in (200, 401)  # anonymous server: open
        listing = client.get(f"{PUBLIC}/articles")
        assert listing.status_code == 200 and listing.headers["cache-control"] == "public, max-age=5"
        ids = {j["id"] for j in client.get("/api/v1/qcli/jobs").json()}
        assert {"content-publish-scheduled", "content-import:ecb"} <= ids
        assert client.post(f"{ADMIN}/sources/ecb/fetch").json()["added"] == 2
        assert client.get(f"{PUBLIC}/sitemap.xml").text.count("https://example.com/blog/") == 2


def test_entry_on_the_databases_plugin_keeps_the_content_in_its_database(tmp_path):
    def configure(b: Any) -> None:
        b.add_plugin(databases, {"dialect": "sqlite", "connectionString": "main.db"})
        b.add_plugin(content, {"database": "main"})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        assert states(result)["content"]["status"] == "loaded"
        created = client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Persisted", "status": "published"})
        assert created.status_code == 201
        assert client.get(f"{PUBLIC}/articles/persisted").status_code == 200
    db = sqlite3.connect(tmp_path / "data" / "plugin-data" / "databases" / "main.db")
    try:
        assert db.execute('SELECT "Title" FROM "QcliContentArticles"').fetchall() == [("Persisted",)]
        assert db.execute('SELECT "Source" FROM "QcliMigrations"').fetchall() == [("qcli-content",), ("qcli-content",)]
    finally:
        db.close()


def test_entry_naming_a_database_without_the_databases_plugin_needs_configuration(tmp_path):
    result = server(tmp_path, lambda b: b.add_plugin(content, {"database": "main"}))
    with TestClient(result.app):
        state = states(result)["content"]
        assert state["status"] == "needs-configuration" and "databases" in " ".join(state.get("missing") or [])


def test_entry_declares_its_settings_and_optional_dependencies():
    from qodalis_cli_content.plugin import plugin as info, settings

    assert info.id == "content" and info.package == "qodalis-cli-server-plugin-content" and info.optional == {"databases": "*"}
    assert [s.key for s in settings()] == ["database", "publicBaseUrl", "publicApiBaseUrl", "cacheSeconds", "feedTitle", "feedDescription"]


def test_the_demo_server_serves_the_public_api_without_sign_in():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    demo = os.path.join(root, "demo")
    sys.path.insert(0, demo)
    try:
        spec = importlib.util.spec_from_file_location("qcli_demo_main_content", os.path.join(demo, "main.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(demo)
    result = module.create_demo_server()
    with TestClient(result.app) as client:
        assert client.get(f"{PUBLIC}/articles").status_code == 200  # protected server, anonymous reader
        assert client.get(f"{PUBLIC}/feed.xml").status_code == 200
        assert client.get(f"{ADMIN}/stats").status_code == 401
