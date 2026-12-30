"""A third-party storage that only has the original members of ``IFileStorageProvider`` still gets the whole filesystem API: the new
members (roots, etag, ranges, bytes, conditional write, search) come from the one helper, ``storage_ops`` (cases ``min-*`` of the
Node server's ``plugins/filesystem/CONTRACT.md``)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import AsyncIterator

import pytest_asyncio

from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from qodalis_server_filesystem import (
    FileEntry,
    FileStat,
    IFileStorageProvider,
    default_etag,
    storage_ops,
)
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider

from .fs_contract_harness import app_for, read_zip


class MinimalProvider(IFileStorageProvider):
    """Only the members the interface had before the filesystem API grew: nothing else is reachable through it."""

    def __init__(self, inner: IFileStorageProvider, delay_ms: int = 0) -> None:
        self._inner = inner
        self._delay = delay_ms / 1000

    @property
    def name(self) -> str:
        return "minimal"

    async def list(self, path: str) -> list[FileEntry]:
        if self._delay:
            await asyncio.sleep(self._delay)
        # the entries and stats of such a storage have no etag or mime either
        return [replace(e, etag=None, mime=None) for e in await self._inner.list(path)]

    async def read_file(self, path: str) -> str:
        return await self._inner.read_file(path)

    async def write_file(self, path: str, content: str | bytes) -> None:
        await self._inner.write_file(path, content)

    async def stat(self, path: str) -> FileStat:
        return replace(await self._inner.stat(path), etag=None, mime=None)

    async def mkdir(self, path: str, recursive: bool = False) -> None:
        await self._inner.mkdir(path, recursive)

    async def remove(self, path: str, recursive: bool = False) -> None:
        await self._inner.remove(path, recursive)

    async def copy(self, src: str, dest: str) -> None:
        await self._inner.copy(src, dest)

    async def move(self, src: str, dest: str) -> None:
        await self._inner.move(src, dest)

    async def exists(self, path: str) -> bool:
        return await self._inner.exists(path)

    async def get_download_stream(self, path: str) -> AsyncIterator[bytes]:
        return await self._inner.get_download_stream(path)

    async def upload_file(self, path: str, content: bytes) -> None:
        await self._inner.upload_file(path, content)


@pytest_asyncio.fixture
async def env():
    inner = InMemoryFileStorageProvider()
    provider = MinimalProvider(inner)
    await inner.mkdir("/data/sub", True)
    await inner.write_file("/data/a.txt", "0123456789")
    await inner.write_file("/data/sub/Report.md", "r")
    clients = []

    def client(options: FileSystemApiOptions | None = None, p: IFileStorageProvider | None = None):
        c = app_for(p or provider, options).client()
        clients.append(c)
        return c

    yield SimpleNamespace(inner=inner, provider=provider, client=client)
    for c in clients:
        await c.aclose()


async def test_min_1_the_provider_really_lacks_the_new_members(env) -> None:
    for member in ["roots", "etag", "read_range", "read_bytes", "write_file_if", "write_stream", "search"]:
        assert getattr(env.provider, member, None) is None, member


async def test_min_2_roots_default_to_one_writable_root_and_the_default_etag(env) -> None:
    c = env.client()
    res = await c.get("/fs/roots")
    assert res.status_code == 200
    assert res.json()["items"] == [{"path": "/", "name": "/", "writable": True}]
    stat = await env.provider.stat("/data/a.txt")
    expected = default_etag(stat.size, stat.modified)
    assert len(expected) == 32 and all(ch in "0123456789abcdef" for ch in expected)
    assert await storage_ops(env.provider).etag("/data/a.txt") == expected
    res = await c.get("/fs/stat", params={"path": "/data/a.txt"})
    assert res.status_code == 200
    assert res.json()["etag"] == expected
    assert res.headers["etag"] == f'"{expected}"'
    listed = next(e for e in (await c.get("/fs/ls", params={"path": "/data"})).json()["entries"] if e["name"] == "a.txt")
    assert listed["etag"] == expected


async def test_min_3_ranges_304_and_cat_work_from_the_default_read_range_and_read_bytes(env) -> None:
    c = env.client()
    params = {"path": "/data/a.txt"}
    res = await c.get("/fs/download", params=params, headers={"Range": "bytes=2-4"})
    assert (res.status_code, res.content) == (206, b"234")
    res = await c.get("/fs/download", params=params, headers={"Range": "bytes=-3"})
    assert (res.status_code, res.content) == (206, b"789")
    etag = (await c.get("/fs/download", params=params)).headers["etag"]
    assert (await c.get("/fs/download", params=params, headers={"If-None-Match": etag})).status_code == 304
    cat = await c.get("/fs/cat", params=params)
    assert cat.status_code == 200 and cat.json()["content"] == "0123456789"
    small = env.client(FileSystemApiOptions(max_text_bytes=5))
    assert (await small.get("/fs/cat", params=params)).status_code == 413


async def test_min_4_the_conditional_write_compares_the_etag_then_writes(env) -> None:
    c = env.client()
    etag = (await c.get("/fs/stat", params={"path": "/data/a.txt"})).json()["etag"]
    path = {"path": "/data/a.txt"}
    text = {"Content-Type": "text/plain"}
    assert (await c.put("/fs/write", params=path, content=b"x", headers={**text, "If-Match": '"stale"'})).status_code == 412
    ok = await c.put("/fs/write", params=path, content=b"changed-content", headers={**text, "If-Match": f'"{etag}"'})
    assert ok.status_code == 200
    assert ok.json()["etag"] != etag
    assert await env.inner.read_file("/data/a.txt") == "changed-content"
    assert (await c.put("/fs/write", params=path, content=b"x", headers={**text, "If-None-Match": "*"})).status_code == 409
    new = await c.put("/fs/write", params={"path": "/data/new.txt"}, content=b"new", headers={**text, "If-None-Match": "*"})
    assert new.status_code == 200


async def test_min_5_concurrent_writes_with_one_if_match_are_serialised_by_the_default_lock(env) -> None:
    c = env.client()
    etag = (await c.get("/fs/stat", params={"path": "/data/a.txt"})).json()["etag"]

    def send(body: bytes):
        return c.put("/fs/write", params={"path": "/data/a.txt"}, content=body, headers={"If-Match": f'"{etag}"', "Content-Type": "text/plain"})

    results = await asyncio.gather(send(b"first-writer"), send(b"second-writer-longer"), send(b"third"))
    assert sorted(r.status_code for r in results) == [200, 412, 412]


async def test_min_6_search_is_the_bounded_breadth_first_walk_over_list(env) -> None:
    found = await env.client().get("/fs/search", params={"path": "/", "q": "report"})
    assert found.status_code == 200
    assert [e["path"] for e in found.json()["items"]] == ["/data/sub/Report.md"]
    cut = await env.client(FileSystemApiOptions(max_visited=2)).get("/fs/search", params={"path": "/", "q": "report"})
    assert cut.status_code == 200
    assert cut.json()["truncated"] is True


async def test_min_7_a_search_that_runs_past_the_timeout_stops_and_says_truncated(env) -> None:
    slow = MinimalProvider(env.inner, 25)
    res = await env.client(FileSystemApiOptions(search_timeout_ms=40), slow).get("/fs/search", params={"path": "/", "q": "nothing-matches"})
    assert res.status_code == 200
    assert res.json()["truncated"] is True


async def test_min_8_zip_move_copy_rename_upload_and_rm_go_through_the_plain_members(env) -> None:
    c = env.client()
    zip_res = await c.post("/fs/zip", json={"paths": ["/data"]})
    assert zip_res.status_code == 200
    assert sorted(read_zip(zip_res.content)) == ["data/", "data/a.txt", "data/sub/", "data/sub/Report.md"]
    assert (await c.post("/fs/rename", json={"path": "/data/a.txt", "name": "b.txt"})).status_code == 200
    assert (await c.post("/fs/copy", json={"from": ["/data/b.txt"], "to": "/data/sub"})).status_code == 200
    assert (await c.post("/fs/move", json={"from": ["/data/sub/b.txt"], "to": "/"})).status_code == 200
    up = await c.post("/fs/upload", data={"path": "/data", "conflict": "rename"}, files={"file": ("b.txt", b"u")})
    assert up.status_code == 200
    assert await env.inner.exists("/data/b (2).txt") is True
    assert (await c.request("DELETE", "/fs/rm", params={"path": "/data"})).status_code == 200
    assert await env.inner.exists("/data") is False
