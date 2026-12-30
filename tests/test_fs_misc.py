"""The mime table, the ``fs:changed`` events of the new operations, the permissions the gate asks for, the MCP tools and the JSON
storage's bytes (cases ``mime-*``, ``events-1``, ``gate-1``, ``mcp-1`` and ``bytes-1`` of the Node server's
``plugins/filesystem/CONTRACT.md``)."""

from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

import pytest

from qodalis_server.filesystem.event_publishing_provider import EventPublishingFileStorageProvider
from qodalis_server.mcp.core import McpCallContext
from qodalis_server.mcp.features import FilesystemMcpToolProvider
from qodalis_server.filesystem.file_service import FileService
from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from qodalis_server_filesystem import DEFAULT_MIME, FileUsageRegistry, kind_of_mime, mime_of
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider
from qodalis_server_users.server_protection import http_permission

from .fs_contract_harness import app_for, make_harness


def test_mime_1_the_extension_after_the_last_dot_lower_cased() -> None:
    assert mime_of("a.PNG") == "image/png"
    assert mime_of("archive.tar.gz") == "application/gzip"
    assert mime_of("x.svg") == "image/svg+xml"
    assert mime_of("font.WOFF2") == "font/woff2"
    assert mime_of("doc.docx") == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert mime_of("notes.md") == "text/markdown"
    assert mime_of("data.json") == "application/json"
    assert mime_of("clip.mp4") == "video/mp4"
    for name in ["noext", ".env", "file.", "a.unknownext", ""]:
        assert mime_of(name) == DEFAULT_MIME, name


def test_mime_2_the_kind_groups() -> None:
    assert kind_of_mime("image/svg+xml") == "image"
    assert kind_of_mime("video/webm") == "video"
    assert kind_of_mime("audio/mpeg") == "audio"
    assert kind_of_mime("font/woff") == "font"
    assert kind_of_mime("application/vnd.ms-fontobject") == "font"
    for m in [
        "application/pdf", "text/plain", "text/markdown", "text/csv", "application/msword",
        "application/vnd.oasis.opendocument.text", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ]:
        assert kind_of_mime(m) == "document", m
    for m in ["application/zip", "application/octet-stream", "text/html", "application/json"]:
        assert kind_of_mime(m) is None, m


async def test_events_1_each_operation_publishes_one_fs_changed_with_its_action() -> None:
    events: list[dict] = []

    class Bus:
        async def publish(self, name, data, audience=None):
            assert name == "fs:changed"
            events.append(data)

    provider = EventPublishingFileStorageProvider(InMemoryFileStorageProvider(), Bus())
    async with app_for(provider).client() as c:
        assert (await c.post("/fs/mkdir", json={"path": "/d"})).status_code == 200
        put = await c.put("/fs/write", params={"path": "/d/a.txt"}, content=b"a", headers={"If-None-Match": "*", "Content-Type": "text/plain"})
        assert put.status_code == 200
        up = await c.post("/fs/upload", data={"path": "/d", "conflict": "fail"}, files={"file": ("u.txt", b"u")})
        assert up.status_code == 200
        assert (await c.post("/fs/rename", json={"path": "/d/a.txt", "name": "b.txt"})).status_code == 200
        await provider.mkdir("/e")
        assert (await c.post("/fs/move", json={"from": ["/d/b.txt"], "to": "/e"})).status_code == 200
        assert (await c.post("/fs/copy", json={"from": ["/e/b.txt"], "to": "/d"})).status_code == 200
        assert (await c.request("DELETE", "/fs/rm", params={"path": "/d"})).status_code == 200
    assert [e["action"] for e in events] == ["mkdir", "write", "upload", "move", "mkdir", "move", "copy", "delete"]
    assert events[3]["path"] == "/d/a.txt" and events[3]["newPath"] == "/d/b.txt"
    assert events[1]["path"] == "/d/a.txt"


def test_gate_1_reading_is_files_read_everything_that_changes_is_files_write() -> None:
    def need(method: str, op: str) -> str | None:
        return http_permission(f"/api/qd/fs/{op}", method)

    for method, op in [("GET", "roots"), ("GET", "ls"), ("GET", "cat"), ("GET", "stat"), ("GET", "download"), ("GET", "search"),
                       ("POST", "zip"), ("POST", "usage"), ("POST", "ticket")]:
        assert need(method, op) == "files:read", f"{method} {op}"
    for method, op in [("PUT", "write"), ("POST", "rename"), ("POST", "move"), ("POST", "copy"), ("POST", "upload"),
                       ("POST", "mkdir"), ("DELETE", "rm"), ("POST", "rm")]:
        assert need(method, op) == "files:write", f"{method} {op}"


async def _call(tools, name: str, args: dict):
    tool = next((t for t in tools if t.name == name), None)
    if tool is None:
        raise AssertionError(f"no tool {name}")
    return await tool.call(args, McpCallContext())


async def test_mcp_1_fs_tools_share_the_service_of_the_routes() -> None:
    h = await make_harness("in-memory")
    try:
        registry = FileUsageRegistry()

        async def usages(paths):
            return {p: [SimpleNamespace(plugin="site", label="Site Blog: 1 pages", link=None)] for p in paths if p == "/docs/b.txt"}

        registry.register(SimpleNamespace(plugin="site", usages=usages))
        service = FileService(h.provider, FileSystemApiOptions(), registry)
        tools = FilesystemMcpToolProvider(h.provider, service).get_tools(McpCallContext())
        names = [t.name for t in tools]
        for n in ["fs_write", "fs_rename", "fs_move", "fs_copy", "fs_search", "fs_usage"]:
            assert n in names, n
        perms = {t.name: t.required_permissions for t in tools}
        assert perms["fs_rename"] == ["files:write"]
        assert perms["fs_search"] == ["files:read"]
        assert perms["fs_usage"] == ["files:read"]

        await _call(tools, "fs_mkdir", {"path": "/docs"})
        created = await _call(tools, "fs_write", {"path": "/docs/a.txt", "content": "one", "createOnly": True})
        assert created.is_error is False
        etag = created.structured["etag"]
        assert re.fullmatch(r"[0-9A-Za-z._-]+", etag)
        assert (await _call(tools, "fs_write", {"path": "/docs/a.txt", "content": "two", "createOnly": True})).is_error is True
        assert (await _call(tools, "fs_write", {"path": "/docs/a.txt", "content": "stale", "ifMatch": "nope"})).is_error is True
        assert (await _call(tools, "fs_write", {"path": "/docs/a.txt", "content": "second", "ifMatch": etag})).is_error is False
        # without a precondition the write overwrites, as before
        assert (await _call(tools, "fs_write", {"path": "/docs/a.txt", "content": "third"})).is_error is False
        assert await h.provider.read_file("/docs/a.txt") == "third"

        assert (await _call(tools, "fs_rename", {"path": "/docs/a.txt", "name": "b.txt"})).is_error is False
        assert (await _call(tools, "fs_rename", {"path": "/docs/b.txt", "name": "bad/name"})).is_error is True
        await _call(tools, "fs_mkdir", {"path": "/more"})
        copied = await _call(tools, "fs_copy", {"from": ["/docs/b.txt"], "to": "/more"})
        assert copied.is_error is False
        assert await h.provider.exists("/more/b.txt") is True
        again = await _call(tools, "fs_copy", {"from": ["/docs/b.txt"], "to": "/more"})
        assert again.structured["results"][0]["path"] == "/more/b (2).txt"
        assert (await _call(tools, "fs_move", {"from": ["/more/b (2).txt"], "to": "/docs"})).is_error is False
        assert (await _call(tools, "fs_move", {"from": ["/nowhere"], "to": "/docs"})).is_error is True

        found = await _call(tools, "fs_search", {"path": "/", "q": "B"})
        assert [i["path"] for i in found.structured["items"]] == ["/docs/b (2).txt", "/docs/b.txt", "/more/b.txt"]
        usage = await _call(tools, "fs_usage", {"paths": ["/docs/b.txt", "/more/b.txt"]})
        assert [len(i["usages"]) for i in usage.structured["items"]] == [1, 0]
        # delete honours the usage guard; force passes it
        assert (await _call(tools, "fs_delete", {"path": "/docs/b.txt"})).is_error is True
        assert (await _call(tools, "fs_delete", {"path": "/docs/b.txt", "force": True})).is_error is False
        # the old tools keep their shape
        read = await _call(tools, "fs_read", {"path": "/more/b.txt"})
        assert read.text == "third"
    finally:
        h.cleanup()


async def test_bytes_1_the_json_file_storage_keeps_non_utf8_bytes(tmp_path) -> None:
    import importlib

    module = importlib.import_module("plugins.filesystem-json")
    file = str(tmp_path / "fs.json")
    data = bytes(range(256))
    first = module.JsonFileStorageProvider(module.JsonFileProviderOptions(file_path=file))
    await first.upload_file("/pic.bin", data)
    await first.write_file("/note.txt", "héllo")
    second = module.JsonFileStorageProvider(module.JsonFileProviderOptions(file_path=file))
    stream = await second.get_download_stream("/pic.bin")
    assert b"".join([c async for c in stream]) == data
    assert (await second.stat("/pic.bin")).size == 256
    assert await second.read_file("/note.txt") == "héllo"
    with open(file, encoding="utf-8") as f:
        stored = json.load(f)
    text = json.dumps(stored, ensure_ascii=False)
    assert re.search(r'"encoding":\s*"base64"', text)
    assert "héllo" in text
