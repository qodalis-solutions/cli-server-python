"""Uploads are spooled to temp files and streamed to the storage: limits on the stream, no leftovers (cases ``stream-1`` to
``stream-9`` of ``plugins/filesystem/CONTRACT.md``; port of the Node ``fs-streaming.test.ts``)."""

from __future__ import annotations

import asyncio
import os
import tempfile
from typing import Any, AsyncIterator

import pytest

from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions
from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions

from .fs_contract_harness import app_for, multipart


@pytest.fixture()
def tmp(tmp_path, monkeypatch) -> str:
    """The temp folder of the server (``TMPDIR``): empty after every case."""
    folder = tmp_path / "tmp"
    folder.mkdir()
    monkeypatch.setenv("TMPDIR", str(folder))
    monkeypatch.setattr(tempfile, "tempdir", None)
    return str(folder)


def leftovers(tmp: str) -> list[str]:
    return os.listdir(tmp)


class SpyProvider(InMemoryFileStorageProvider):
    """A storage that records how it was written: ``streamed`` for ``write_stream``, ``buffered`` for ``upload_file`` / ``write_file``."""

    def __init__(self) -> None:
        super().__init__()
        self.streamed: list[str] = []
        self.buffered: list[str] = []

    async def write_stream(self, path: str, content: AsyncIterator[bytes], size: int) -> None:
        self.streamed.append(path)
        data = b"".join([chunk async for chunk in content])
        assert len(data) == size
        await InMemoryFileStorageProvider.write_file(self, path, data)

    async def upload_file(self, path: str, content: bytes) -> None:
        self.buffered.append(path)
        await InMemoryFileStorageProvider.write_file(self, path, content)

    async def write_file(self, path: str, content: str | bytes) -> None:
        self.buffered.append(path)
        await InMemoryFileStorageProvider.write_file(self, path, content)


def big(n: int) -> bytes:
    return b"\x07" * n


async def upload(client, fields: list[tuple[str, str]], files: list[tuple[bytes, str]]):
    body, headers = multipart(fields, [("file", content, name) for content, name in files])
    return await client.post("/fs/upload", content=body, headers=headers)


async def test_stream_1_a_multi_file_upload_reaches_the_storage_as_streams_and_the_temp_folder_is_empty_after(tmp) -> None:
    spy = SpyProvider()
    await spy.mkdir("/d", True)
    async with app_for(spy).client() as client:
        res = await upload(client, [("path", "/d")], [(big(300_000), "a.bin"), (b"hi", "b.txt")])
    assert res.status_code == 200
    assert [r["size"] for r in res.json()["results"]] == [300_000, 2]
    assert spy.streamed == ["/d/a.bin", "/d/b.txt"]
    assert spy.buffered == []
    stream = await spy.get_download_stream("/d/a.bin")
    assert sum([len(c) async for c in stream]) == 300_000
    assert leftovers(tmp) == []


async def test_stream_2_the_legacy_single_file_form_is_streamed_too(tmp) -> None:
    spy = SpyProvider()
    async with app_for(spy).client() as client:
        res = await upload(client, [("path", "/one.bin")], [(big(1000), "x.bin")])
    assert res.status_code == 200
    assert res.json() == {"path": "/one.bin", "size": 1000}
    assert spy.streamed == ["/one.bin"]
    assert leftovers(tmp) == []


async def test_stream_3_the_per_file_limit_stops_the_stream(tmp) -> None:
    spy = SpyProvider()
    async with app_for(spy, FileSystemApiOptions(max_upload_bytes=1000)).client() as client:
        res = await upload(client, [("path", "/d")], [(big(5000), "a.bin")])
    assert res.status_code == 413
    assert res.json()["code"] == "too_large"
    assert spy.streamed == []
    assert leftovers(tmp) == []


async def test_stream_4_the_total_limit_is_enforced_on_the_stream_not_only_on_content_length(tmp) -> None:
    spy = SpyProvider()
    await spy.mkdir("/d", True)
    options = FileSystemApiOptions(max_upload_bytes=100_000, max_upload_total_bytes=150_000)
    async with app_for(spy, options).client() as client:
        # no Content-Length: the body is sent chunked
        body, headers = multipart([("path", "/d")], [("file", big(90_000), "a.bin"), ("file", big(90_000), "b.bin")])

        async def chunks() -> AsyncIterator[bytes]:
            for at in range(0, len(body), 16_384):
                yield body[at:at + 16_384]

        res = await client.post("/fs/upload", content=chunks(), headers=headers)
    assert res.status_code == 413
    assert res.json()["code"] == "too_large"
    assert spy.streamed == []
    assert leftovers(tmp) == []


async def test_stream_4b_the_total_passes_on_the_third_file_nothing_is_stored_and_exactly_the_limit_is_accepted(tmp) -> None:
    spy = SpyProvider()
    await spy.mkdir("/d", True)
    options = FileSystemApiOptions(max_upload_bytes=100_000, max_upload_total_bytes=200_000)
    async with app_for(spy, options).client() as client:
        res = await upload(
            client, [("path", "/d"), ("conflict", "replace")],
            [(big(80_000), "a.bin"), (big(80_000), "b.bin"), (big(80_000), "c.bin")],
        )
        assert res.status_code == 413
        body = res.json()
        assert body["code"] == "too_large" and body["limit"] == 200_000
        assert await spy.list("/d") == []
        assert leftovers(tmp) == []
        # exactly at the limit is accepted
        ok = await upload(client, [("path", "/d")], [(big(100_000), "a.bin"), (big(100_000), "b.bin")])
    assert ok.status_code == 200
    assert sorted(e.name for e in await spy.list("/d")) == ["a.bin", "b.bin"]


async def test_stream_5_a_client_that_aborts_in_the_middle_of_an_upload_leaves_no_temp_file(tmp) -> None:
    spy = SpyProvider()
    app = app_for(spy).app
    boundary = "xBOUNDARYx"
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="path"\r\n\r\n/d\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": head, "more_body": True},
        {"type": "http.request", "body": big(200_000), "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": "/fs/upload", "raw_path": b"/fs/upload", "root_path": "", "query_string": b"",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", f"multipart/form-data; boundary={boundary}".encode()),
            (b"content-length", b"5000000"),
        ],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    assert leftovers(tmp) == []
    assert spy.streamed == []


async def test_stream_6_put_write_streams_a_body_over_8_mib_under_the_lock_and_the_condition_still_applies(tmp) -> None:
    spy = SpyProvider()
    options = FileSystemApiOptions(max_upload_bytes=20 * 1024 * 1024)
    octet = {"Content-Type": "application/octet-stream"}
    body = big(9 * 1024 * 1024)
    async with app_for(spy, options).client() as client:
        created = await client.put("/fs/write", params={"path": "/big.bin"}, content=body, headers={**octet, "If-None-Match": "*"})
        assert created.status_code == 200
        assert created.json()["size"] == len(body)
        assert spy.streamed == ["/big.bin"]
        again = await client.put("/fs/write", params={"path": "/big.bin"}, content=body, headers={**octet, "If-None-Match": "*"})
        assert again.status_code == 409
        stale = await client.put("/fs/write", params={"path": "/big.bin"}, content=body, headers={**octet, "If-Match": '"nope"'})
        assert stale.status_code == 412
        assert stale.json()["etag"] == created.json()["etag"]
        ok = await client.put(
            "/fs/write", params={"path": "/big.bin"}, content=big(9 * 1024 * 1024 + 1),
            headers={**octet, "If-Match": f'"{created.json()["etag"]}"'},
        )
        assert ok.status_code == 200
    assert leftovers(tmp) == []


async def test_stream_7_put_write_over_the_limit_is_413_while_streaming_and_without_a_condition_428_before_the_body_is_read(tmp) -> None:
    spy = SpyProvider()
    octet = {"Content-Type": "application/octet-stream"}
    async with app_for(spy, FileSystemApiOptions(max_upload_bytes=1000)).client() as client:
        over = await client.put("/fs/write", params={"path": "/a.bin"}, content=big(5000), headers={**octet, "If-None-Match": "*"})
        assert over.status_code == 413
        assert over.json()["limit"] == 1000
        # the limit also holds without a Content-Length (chunked)

        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(5):
                yield big(1000)

        chunked = await client.put("/fs/write", params={"path": "/a.bin"}, content=chunks(), headers={**octet, "If-None-Match": "*"})
        assert chunked.status_code == 413
        none = await client.put("/fs/write", params={"path": "/a.bin"}, content=big(10), headers=octet)
        assert none.status_code == 428
    assert not await spy.exists("/a.bin")
    assert leftovers(tmp) == []


async def test_stream_8_the_os_storage_streams_into_a_temp_file_beside_the_target_and_renames_it(tmp, tmp_path) -> None:
    # Also covered at provider level in test_fs_providers_core.py; repeated here briefly.
    root = tmp_path / "root"
    root.mkdir()
    provider = OsFileStorageProvider(OsProviderOptions(allowed_paths=[str(root)]))
    target = str(root / "sub" / "f.bin")

    async def parts(*items: bytes) -> AsyncIterator[bytes]:
        for item in items:
            yield item

    async def failing() -> AsyncIterator[bytes]:
        raise RuntimeError("boom")
        yield b""  # pragma: no cover

    await provider.write_stream(target, parts(b"abc", b"def"), 6)
    assert open(target, "rb").read() == b"abcdef"
    with pytest.raises(RuntimeError, match="boom"):
        await provider.write_stream(target, failing(), 6)
    assert open(target, "rb").read() == b"abcdef"
    assert os.listdir(os.path.dirname(target)) == ["f.bin"]
    with pytest.raises(Exception):
        await provider.write_stream(str(root / "sub"), parts(b"x"), 1)


class MinimalProvider:
    """Only the original members of a storage: no ``write_stream``, ``etag``, ``read_range`` ..."""

    name = "minimal"

    def __init__(self) -> None:
        self.mem = InMemoryFileStorageProvider()
        self.written: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name in {"list", "read_file", "write_file", "stat", "mkdir", "remove", "copy", "move", "exists", "get_download_stream"}:
            return getattr(self.mem, name)
        raise AttributeError(name)

    async def upload_file(self, path: str, content: bytes) -> None:
        self.written.append(path)
        await self.mem.upload_file(path, content)


async def test_stream_9_a_storage_with_only_the_original_members_still_gets_the_upload(tmp) -> None:
    minimal = MinimalProvider()
    async with app_for(minimal).client() as client:
        res = await upload(client, [("path", "/m.bin")], [(big(4000), "m.bin")])
    assert res.status_code == 200
    assert minimal.written == ["/m.bin"]
    assert leftovers(tmp) == []
