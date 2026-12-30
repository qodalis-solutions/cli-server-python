"""The json and sqlite storages keep a change counter per file: etags cost no content read and change with every write.

Ported case by case from the Node ``fs-native-etags.test.ts``; also covers the bytes cases (``bytes-1`` and a round trip of
all 256 byte values) at provider level.
"""

from __future__ import annotations

import importlib
import json
import sqlite3

import pytest

from qodalis_server_filesystem import FileStorageConflictError, FileStorageExistsError, WriteCondition

_json = importlib.import_module("plugins.filesystem-json")
_sqlite = importlib.import_module("plugins.filesystem-sqlite")

ALL_BYTES = bytes(range(256))


async def _open(kind: str, directory):
    if kind == "json":
        return _json.JsonFileStorageProvider(_json.JsonFileProviderOptions(file_path=str(directory / "fs.json")))
    provider = _sqlite.SqliteFileStorageProvider(_sqlite.SqliteProviderOptions(db_path=str(directory / "fs.db")))
    await provider.list("/")  # runs the migrations
    return provider


async def _read_all(provider, path: str) -> bytes:
    return b"".join([c async for c in await provider.get_download_stream(path)])


@pytest.fixture(params=["json", "sqlite"])
def kind(request) -> str:
    return request.param


async def test_etag_member_agrees_everywhere_directories_have_none(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.mkdir("/d", True)
    await provider.write_file("/d/a.txt", "one")
    etag = await provider.etag("/d/a.txt")
    assert etag and all(c in "0123456789abcdef-" for c in etag)
    assert (await provider.stat("/d/a.txt")).etag == etag
    assert next(e for e in await provider.list("/d") if e.name == "a.txt").etag == etag
    assert (await provider.stat("/d")).etag is None
    assert next(e for e in await provider.list("/") if e.name == "d").etag is None
    with pytest.raises(Exception):
        await provider.etag("/d")
    with pytest.raises(Exception):
        await provider.etag("/nope")


async def test_every_write_changes_it_reads_and_mkdir_do_not(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.write_file("/a.txt", "aaaa")
    seen = {await provider.etag("/a.txt")}
    for body in ("bbbb", "cccc", "dddd", "aaaa"):
        await provider.write_file("/a.txt", body)
        seen.add(await provider.etag("/a.txt"))
    assert len(seen) == 5
    stable = await provider.etag("/a.txt")
    await provider.read_file("/a.txt")
    await provider.mkdir("/other", True)
    await provider.write_file("/b.txt", "zzzz")
    assert await provider.etag("/a.txt") == stable


async def test_deleted_and_recreated_never_gets_old_etag_copy_has_its_own(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.write_file("/a.txt", "x")
    first = await provider.etag("/a.txt")
    await provider.remove("/a.txt")
    await provider.write_file("/a.txt", "x")
    assert await provider.etag("/a.txt") != first
    await provider.copy("/a.txt", "/c.txt")
    assert await provider.etag("/c.txt") != await provider.etag("/a.txt")


async def test_stat_list_and_etag_never_read_the_content(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.write_file("/a.txt", "x")
    reads: list[str] = []
    for name in ("read_file", "get_download_stream", "read_bytes", "read_range"):
        original = getattr(provider, name, None)
        if original is None:
            continue

        def spy(*a, _n=name, _o=original, **k):
            reads.append(_n)
            return _o(*a, **k)

        setattr(provider, name, spy)
    await provider.stat("/a.txt")
    await provider.list("/")
    await provider.etag("/a.txt")
    assert reads == []


async def test_survives_a_restart_and_write_file_if_checks_natively(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.write_file("/a.txt", "x")
    etag = await provider.etag("/a.txt")
    again = await _open(kind, tmp_path)
    assert await again.etag("/a.txt") == etag
    await again.write_file("/b.txt", "y")
    assert await again.etag("/b.txt") != etag

    with pytest.raises(FileStorageConflictError):
        await again.write_file_if("/a.txt", b"z", WriteCondition(if_match="stale"))
    with pytest.raises(FileStorageConflictError) as gone:
        await again.write_file_if("/nope.txt", b"z", WriteCondition(if_match=etag))
    assert gone.value.etag is None
    with pytest.raises(FileStorageExistsError):
        await again.write_file_if("/a.txt", b"z", WriteCondition(if_none_match="*"))
    written = await again.write_file_if("/a.txt", b"z", WriteCondition(if_match=etag))
    assert written == await again.etag("/a.txt")
    assert written != etag
    assert await again.read_file("/a.txt") == "z"
    created = await again.write_file_if("/new.txt", b"n", WriteCondition(if_none_match="*"))
    assert created == await again.etag("/new.txt")


async def test_failed_conditional_write_leaves_the_file_and_etag_alone(kind, tmp_path):
    provider = await _open(kind, tmp_path)
    await provider.write_file("/a.txt", "keep")
    etag = await provider.etag("/a.txt")
    with pytest.raises(FileStorageConflictError) as err:
        await provider.write_file_if("/a.txt", b"nope", WriteCondition(if_match="stale"))
    assert err.value.etag == etag
    assert await provider.read_file("/a.txt") == "keep"
    assert await provider.etag("/a.txt") == etag
    # the transaction was closed: a plain write still works
    await provider.write_file("/b.txt", "ok")


# ---------------------------------------------------------------------------
# Bytes (bytes-1 and the round trip of every byte value)
# ---------------------------------------------------------------------------


async def test_bytes_unchanged_after_a_reload_text_stays_text(kind, tmp_path):
    """bytes-1: non-UTF-8 bytes come back unchanged after a reload, text stays text; size is the byte length."""
    first = await _open(kind, tmp_path)
    await first.upload_file("/pic.bin", ALL_BYTES)
    await first.write_file("/note.txt", "héllo")
    second = await _open(kind, tmp_path)
    assert await _read_all(second, "/pic.bin") == ALL_BYTES
    assert (await second.stat("/pic.bin")).size == 256
    assert next(e for e in await second.list("/") if e.name == "pic.bin").size == 256
    assert await second.read_file("/note.txt") == "héllo"
    assert (await second.stat("/note.txt")).size == len("héllo".encode("utf-8"))
    assert await _read_all(second, "/note.txt") == "héllo".encode("utf-8")
    assert await second.read_bytes("/pic.bin", 10) == ALL_BYTES[:10]
    assert b"".join([c async for c in second.read_range("/pic.bin", 250, 255)]) == ALL_BYTES[250:]


async def test_json_stores_non_text_as_base64_text_as_text(tmp_path):
    provider = await _open("json", tmp_path)
    await provider.upload_file("/pic.bin", ALL_BYTES)
    await provider.write_file("/note.txt", "héllo")
    raw = (tmp_path / "fs.json").read_text(encoding="utf-8")
    assert '"encoding": "base64"' in raw
    assert "héllo" in raw
    saved = json.loads(raw)
    assert set(saved) == {"generation", "counter", "root"}
    nodes = {n["name"]: n for n in saved["root"]["children"]}
    assert nodes["pic.bin"]["encoding"] == "base64"
    assert "encoding" not in nodes["note.txt"]
    # overwriting base64 with text drops the encoding
    await provider.write_file("/pic.bin", "now text")
    again = await _open("json", tmp_path)
    assert await again.read_file("/pic.bin") == "now text"
    assert await _read_all(again, "/pic.bin") == b"now text"


async def test_sqlite_stores_text_as_text_and_other_bytes_as_blob(tmp_path):
    provider = await _open("sqlite", tmp_path)
    await provider.upload_file("/pic.bin", ALL_BYTES)
    await provider.upload_file("/utf8.txt", "héllo".encode("utf-8"))
    await provider.write_file("/note.txt", "héllo")
    conn = sqlite3.connect(tmp_path / "fs.db")
    kinds = dict(conn.execute('SELECT "Name", typeof("Content") FROM "QdFiles" WHERE "Type" = \'file\''))
    conn.close()
    assert kinds == {"pic.bin": "blob", "utf8.txt": "text", "note.txt": "text"}
    # copy keeps the bytes
    await provider.copy("/pic.bin", "/copy.bin")
    assert await _read_all(provider, "/copy.bin") == ALL_BYTES


async def test_json_file_in_the_format_before_counters_is_read_and_numbered(tmp_path):
    old = {
        "name": "",
        "type": "directory",
        "content": "",
        "children": [
            {"name": "a.txt", "type": "file", "content": "hi", "children": [], "created_at": "2020-01-01T00:00:00+00:00",
             "modified_at": "2020-01-01T00:00:00+00:00", "size": 2, "permissions": "-rw-r--r--"},
            {"name": "b.txt", "type": "file", "content": "yo", "children": [], "created_at": "2020-01-01T00:00:00+00:00",
             "modified_at": "2020-01-01T00:00:00+00:00", "size": 2, "permissions": "-rw-r--r--"},
        ],
        "created_at": "2020-01-01T00:00:00+00:00",
        "modified_at": "2020-01-01T00:00:00+00:00",
        "size": 0,
        "permissions": "drwxr-xr-x",
    }
    (tmp_path / "fs.json").write_text(json.dumps(old), encoding="utf-8")
    provider = await _open("json", tmp_path)
    a, b = await provider.etag("/a.txt"), await provider.etag("/b.txt")
    assert a != b
    assert await provider.read_file("/a.txt") == "hi"
    saved = json.loads((tmp_path / "fs.json").read_text(encoding="utf-8"))
    assert saved["counter"] == 2
    again = await _open("json", tmp_path)
    assert await again.etag("/a.txt") == a
    await again.write_file("/c.txt", "new")
    assert await again.etag("/c.txt") not in (a, b)


async def test_sqlite_database_without_revision_column_is_upgraded(tmp_path):
    """An existing database (migrations 1 and 2 applied, no ``Revision``) upgrades and keeps its data."""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE "QdFiles" (
            "Id" INTEGER PRIMARY KEY AUTOINCREMENT, "Path" TEXT NOT NULL UNIQUE, "Name" TEXT NOT NULL,
            "Type" TEXT NOT NULL CHECK("Type" IN ('file', 'directory')), "Content" TEXT,
            "Size" INTEGER NOT NULL DEFAULT 0, "Permissions" TEXT DEFAULT '644',
            "CreatedAt" TEXT NOT NULL, "ModifiedAt" TEXT NOT NULL, "ParentPath" TEXT);
        INSERT INTO "QdFiles" ("Path","Name","Type","Content","Size","CreatedAt","ModifiedAt","ParentPath")
            VALUES ('/', '', 'directory', NULL, 0, 'x', 'x', NULL),
                   ('/old.txt', 'old.txt', 'file', 'old', 3, 'x', 'x', '/');
        """
    )
    conn.commit()
    conn.close()
    provider = _sqlite.SqliteFileStorageProvider(_sqlite.SqliteProviderOptions(db_path=str(path)))
    assert await provider.read_file("/old.txt") == "old"
    first = await provider.etag("/old.txt")
    await provider.write_file("/old.txt", "newer")
    assert await provider.etag("/old.txt") != first


async def test_a_storage_made_again_never_repeats_an_etag_for_a_path_with_other_bytes(kind, tmp_path):
    import os
    import time

    first = await _open(kind, tmp_path)
    await first.write_file("/a.png", "one")
    before = await first.etag("/a.png")
    if hasattr(first, "close"):
        first.close()
    for name in ("fs.json", "fs.db", "fs.db-wal", "fs.db-shm"):
        if os.path.exists(tmp_path / name):
            os.remove(tmp_path / name)
    time.sleep(0.005)
    again = await _open(kind, tmp_path)
    await again.write_file("/a.png", "two, other bytes")
    assert await again.etag("/a.png") != before


async def test_a_deleted_and_created_again_file_gets_another_etag_and_a_reopened_storage_keeps_etags(kind, tmp_path):
    p = await _open(kind, tmp_path)
    await p.write_file("/a.txt", "one")
    first = await p.etag("/a.txt")
    await p.remove("/a.txt")
    await p.write_file("/a.txt", "two")
    second = await p.etag("/a.txt")
    assert second != first
    if hasattr(p, "close"):
        p.close()
    reopened = await _open(kind, tmp_path)
    assert await reopened.etag("/a.txt") == second


async def test_the_json_generation_is_hex_and_a_bad_one_in_the_file_is_replaced(tmp_path):
    provider = await _open("json", tmp_path)
    await provider.mkdir("/d", True)
    path = tmp_path / "fs.json"
    saved = json.loads(path.read_text())
    assert __import__("re").fullmatch(r"[0-9a-f]{4,20}", saved["generation"])
    for bad in ('a"b', "x\r\nSet-Cookie: 1", 5):
        saved["generation"] = bad
        path.write_text(json.dumps(saved))
        again = await _open("json", tmp_path)
        await again.mkdir("/e", True)
        assert __import__("re").fullmatch(r"[0-9a-f]{4,20}", json.loads(path.read_text())["generation"])
