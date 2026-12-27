"""Meeting points M3 and M4 of the data explorer rework: the schema cache namespace is private, and the health list scrubs connection secrets."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_data_explorer import plugin as data_explorer_entry
from qodalis_cli_data_explorer_sql import SqlDataExplorerProvider
from qodalis_cli_server_abstractions import CliServiceHealth

from .command_helpers import V1, add_users, protect
from .data_explorer_fakes import opts


def test_the_schema_cache_namespace_is_private_the_cache_api_lists_its_keys_and_never_shows_a_value(tmp_path: Path) -> None:
    file = str(tmp_path / "s.db")
    db = sqlite3.connect(file)
    db.executescript("CREATE TABLE secret_table_name (id INTEGER PRIMARY KEY, secret_column_name TEXT);")
    db.commit()
    db.close()
    provider = SqlDataExplorerProvider(file)

    def configure(b) -> None:
        b.add_plugin(data_explorer_entry, {"savedQueries": "memory"})
        b.add_data_explorer_provider(provider, opts(name="lite", description="SQLite", dialect="sqlite"))

    cli = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path / "data")))
    protect(cli)
    try:
        with TestClient(cli.app) as c:
            tokens = add_users(c, {"manager": ["cache:read", "cache:manage", "data:query", "commands:execute"]})
            h = {"Authorization": f"Bearer {tokens['manager']}"}
            assert c.get("/api/qcli/data-explorer/schema?source=lite", headers=h).status_code == 200
            keys = c.get(f"{V1}/cache/keys?namespace=data-explorer", headers=h).json()["items"]
            assert keys and all(k["key"].startswith("data-explorer:schema:") and k["private"] is True for k in keys)
            for k in keys:
                entry = c.get(f"{V1}/cache/entry", params={"key": k["key"]}, headers=h).json()
                assert entry["private"] is True and entry["value"] == "" and entry["size"] > 10
                assert "secret_table_name" not in json.dumps(entry) and "secret_column_name" not in json.dumps(entry)
    finally:
        provider.dispose()


CONNECTION_ERROR = "login failed for Server=db.internal;User Id=sa;Password=hunter2; Database=app"
URL_ERROR = "could not connect to postgres://svc:hunter2@db.internal:5432/app (Bearer abcdef123456 refused)"


def test_the_health_list_masks_connection_strings_and_tokens_in_a_last_error_and_a_description() -> None:
    health = CliServiceHealth()
    health.register("db", "Main", "Server=db.internal;pwd=hunter2;Database=app")
    health.report_failure("db", RuntimeError(CONNECTION_ERROR))
    entry = health.state()[0]
    assert "hunter2" not in entry["lastError"] and "hunter2" not in entry["description"]
    assert "Password=***" in entry["lastError"] and "db.internal" in entry["lastError"]
    health.report_failure("db", URL_ERROR)
    last = health.state()[0]["lastError"]
    assert "hunter2" not in last and "abcdef123456" not in last and "svc" not in last and "postgres://db.internal:5432/app" in last
    health.report_failure("db", "password=hunter2 and token=abc12345")
    assert "hunter2" not in health.state()[0]["lastError"] and "abc12345" not in health.state()[0]["lastError"]
