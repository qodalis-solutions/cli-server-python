"""The link secret: configured wins; a database store shares one generated secret (``reports.linkSecret``) between processes; the
memory store keeps it in the state directory."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from qodalis_server_databases import sqlite_connection
from qodalis_server_reports import QdReportsBuilder, MemoryReportsStore
from qodalis_server_reports.link_secret import LINK_SECRET_KEY
from qodalis_server_reports.sql_store import SqlReportsStore

EXPIRY = 4_000_000_000


def connection(path: Path) -> Any:
    return sqlite_connection(sqlite3.connect(str(path), check_same_thread=False))


def plugin(tmp_path: Path, name: str, store: Any, secret: str | None = None, state: str | None = None) -> Any:
    builder = QdReportsBuilder().files_dir(str(tmp_path / "files")).set_console_dir(False).background(False).use_store(store)
    if secret:
        builder.link_secret(secret)
    else:
        builder.link_secret_state_dir(state or str(tmp_path / name))
    return builder.build()


async def test_two_instances_on_one_database_share_the_secret_and_each_others_links(tmp_path: Path) -> None:
    db = tmp_path / "r.db"
    a = plugin(tmp_path, "a", SqlReportsStore(connection(db)))
    b = plugin(tmp_path, "b", SqlReportsStore(connection(db)))
    await a.service.start()
    await b.service.start()
    assert a.service.link_secret == b.service.link_secret
    assert len(a.service.link_secret) == 64
    token = a.service.make_token("run1", "csv", EXPIRY)
    assert b.service.make_token("run1", "csv", EXPIRY) == token
    stored = await SqlReportsStore(connection(db)).shared_setting(LINK_SECRET_KEY, "other")
    assert stored == a.service.link_secret


async def test_a_secret_file_of_an_older_version_seeds_the_database_row(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "link-secret").write_text("old-file-secret", encoding="utf-8")
    db = tmp_path / "r.db"
    a = plugin(tmp_path, "a", SqlReportsStore(connection(db)), state=str(state))
    await a.service.start()
    assert a.service.link_secret == "old-file-secret"
    # a second process without the file reads the seeded row
    b = plugin(tmp_path, "b", SqlReportsStore(connection(db)))
    await b.service.start()
    assert b.service.link_secret == "old-file-secret"


async def test_a_configured_secret_wins_over_the_database(tmp_path: Path) -> None:
    db = tmp_path / "r.db"
    a = plugin(tmp_path, "a", SqlReportsStore(connection(db)))
    await a.service.start()
    b = plugin(tmp_path, "b", SqlReportsStore(connection(db)), secret="configured")
    await b.service.start()
    assert b.service.link_secret == "configured"
    assert a.service.link_secret != "configured"


async def test_the_memory_store_keeps_the_secret_in_the_state_directory(tmp_path: Path) -> None:
    a = plugin(tmp_path, "state", MemoryReportsStore())
    await a.service.start()
    written = (tmp_path / "state" / "link-secret").read_text(encoding="utf-8")
    assert a.service.link_secret == written and len(written) == 64
    b = plugin(tmp_path, "state", MemoryReportsStore())
    await b.service.start()
    assert b.service.link_secret == written
