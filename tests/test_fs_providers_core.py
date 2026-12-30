"""Provider-level contract of the in-memory and OS storages (etag, ranges, conditional and streamed writes, roots, links)."""

from __future__ import annotations

import asyncio
import os

import pytest

from qodalis_server_filesystem import (
    FileStorageConflictError,
    FileStorageExistsError,
    FileStorageIsADirectoryError,
    FileStoragePermissionError,
)
from qodalis_server_filesystem.models import WriteCondition
from qodalis_server_filesystem.provider_defaults import storage_ops
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions


@pytest.fixture(params=["memory", "os"])
def env(request, tmp_path):
    """(provider, base folder path)."""
    if request.param == "memory":
        return InMemoryFileStorageProvider(), "/data"
    root = tmp_path / "root"
    root.mkdir()
    return OsFileStorageProvider(OsProviderOptions(allowed_paths=[str(root)])), str(root)


async def _prepare(env):
    provider, base = env
    if isinstance(provider, InMemoryFileStorageProvider):
        await provider.mkdir(base, recursive=True)
    return provider, base


async def _collect(stream) -> bytes:
    return b"".join([c async for c in stream])


async def test_list_stat_etag_agree(env) -> None:
    provider, base = await _prepare(env)
    await provider.write_file(f"{base}/a.txt", "hello")
    await provider.mkdir(f"{base}/dir")
    entry = next(e for e in await provider.list(base) if e.name == "a.txt")
    stat = await provider.stat(f"{base}/a.txt")
    etag = await provider.etag(f"{base}/a.txt")
    assert entry.etag == stat.etag == etag
    assert len(etag) == 32
    folder = next(e for e in await provider.list(base) if e.name == "dir")
    assert folder.etag is None
    assert (await provider.stat(f"{base}/dir")).etag is None
    with pytest.raises(FileStorageIsADirectoryError):
        await provider.etag(f"{base}/dir")


async def test_etag_changes_on_every_write(env) -> None:
    provider, base = await _prepare(env)
    seen = set()
    for _ in range(20):
        await provider.write_file(f"{base}/same.txt", "x")  # same size, written back to back
        if isinstance(provider, OsFileStorageProvider):
            # the file system keeps a finite mtime resolution: give it a tick
            await asyncio.sleep(0.01)
        seen.add(await provider.etag(f"{base}/same.txt"))
    assert len(seen) == 20


async def test_bytes_unchanged_for_all_values(env) -> None:
    provider, base = await _prepare(env)
    data = bytes(range(256))
    await provider.write_file(f"{base}/all.bin", data)
    assert await _collect(await provider.get_download_stream(f"{base}/all.bin")) == data
    assert (await provider.stat(f"{base}/all.bin")).size == 256
    assert await storage_ops(provider).read_bytes(f"{base}/all.bin", 1000) == data


async def test_read_range_and_read_bytes(env) -> None:
    provider, base = await _prepare(env)
    data = bytes(range(256)) * 1000  # 256000 bytes, more than one chunk
    await provider.write_file(f"{base}/r.bin", data)
    ops = storage_ops(provider)
    assert await _collect(ops.read_range(f"{base}/r.bin", 0, 9)) == data[:10]
    assert await _collect(ops.read_range(f"{base}/r.bin", 100, 100)) == data[100:101]
    assert await _collect(ops.read_range(f"{base}/r.bin", 70000, 200000)) == data[70000:200001]
    assert await _collect(ops.read_range(f"{base}/r.bin", len(data) - 5, len(data) - 1)) == data[-5:]
    assert await ops.read_bytes(f"{base}/r.bin", 7) == data[:7]
    assert await ops.read_bytes(f"{base}/r.bin", 10**9) == data


async def test_write_file_if(env) -> None:
    provider, base = await _prepare(env)
    p = f"{base}/c.txt"
    ops = storage_ops(provider)
    first = await ops.write_file_if(p, b"1", WriteCondition(if_none_match="*"))
    assert first == await provider.etag(p)
    with pytest.raises(FileStorageExistsError):
        await ops.write_file_if(p, b"2", WriteCondition(if_none_match="*"))
    if isinstance(provider, OsFileStorageProvider):
        await asyncio.sleep(0.01)
    second = await ops.write_file_if(p, b"22", WriteCondition(if_match=first))
    assert second != first and second == await provider.etag(p)
    with pytest.raises(FileStorageConflictError) as err:
        await ops.write_file_if(p, b"3", WriteCondition(if_match=first))
    assert err.value.etag == second
    assert await provider.read_file(p) == "22"
    await provider.remove(p)
    with pytest.raises(FileStorageConflictError) as gone:
        await ops.write_file_if(p, b"4", WriteCondition(if_match=first))
    assert gone.value.etag is None
    assert not await provider.exists(p)


async def test_write_file_if_concurrent_one_winner(env) -> None:
    provider, base = await _prepare(env)
    p = f"{base}/race.txt"
    ops = storage_ops(provider)
    start = await ops.write_file_if(p, b"0", WriteCondition(if_none_match="*"))
    results = await asyncio.gather(
        *[ops.write_file_if(p, f"w{i}".encode(), WriteCondition(if_match=start)) for i in range(8)],
        return_exceptions=True,
    )
    wins = [r for r in results if isinstance(r, str)]
    losses = [r for r in results if isinstance(r, FileStorageConflictError)]
    assert len(wins) == 1 and len(losses) == 7


async def test_write_stream(env) -> None:
    provider, base = await _prepare(env)
    p = f"{base}/s/f.bin"
    await provider.mkdir(f"{base}/s", recursive=True)

    async def chunks():
        yield b"abc"
        yield b"def"

    await storage_ops(provider).write_stream(p, chunks(), 6)
    assert await provider.read_file(p) == "abcdef"


async def test_os_write_stream_atomic(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    provider = OsFileStorageProvider(OsProviderOptions(allowed_paths=[str(root)]))
    target = root / "sub" / "f.bin"

    async def good():
        yield b"abc"
        yield b"def"

    await provider.write_stream(str(target), good(), 6)  # also creates the folder
    assert target.read_bytes() == b"abcdef"

    async def failing():
        yield b"partial"
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await provider.write_stream(str(target), failing(), 6)
    assert target.read_bytes() == b"abcdef"
    assert os.listdir(target.parent) == ["f.bin"]

    async def one():
        yield b"x"

    with pytest.raises(FileStorageIsADirectoryError):
        await provider.write_stream(str(target.parent), one(), 1)
    assert not [n for n in os.listdir(root) if n.endswith(".qdtmp")]


async def test_roots(env, tmp_path) -> None:
    provider, base = env
    roots = await storage_ops(provider).roots()
    if isinstance(provider, OsFileStorageProvider):
        assert [(r.name, r.writable) for r in roots] == [("root", True)]
        assert roots[0].path == os.path.realpath(base)
    else:
        assert [(r.path, r.name, r.writable) for r in roots] == [("/", "/", True)]


@pytest.fixture()
def linked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    root = tmp_path / "root"
    inside = root / "inside"
    (inside / "target").mkdir(parents=True)
    (inside / "target" / "t.txt").write_text("t")
    (inside / "real.txt").write_text("real")
    os.symlink(outside / "secret.txt", inside / "link-file")
    os.symlink(outside, inside / "link-dir")
    os.symlink(inside / "target", inside / "link-inner")
    return OsFileStorageProvider(OsProviderOptions(allowed_paths=[str(root)])), inside


async def test_symlinks_marked_and_escape_denied(linked) -> None:
    provider, inside = linked
    entries = await provider.list(str(inside))
    assert sorted(e.name for e in entries if e.symlink) == ["link-dir", "link-file", "link-inner"]
    by_name = {e.name: e for e in entries}
    assert by_name["link-dir"].type == "directory"
    assert by_name["link-inner"].type == "directory"
    assert by_name["link-file"].type == "file"
    assert not by_name["real.txt"].symlink
    with pytest.raises(FileStoragePermissionError):
        await provider.read_file(str(inside / "link-file"))
    with pytest.raises(FileStoragePermissionError):
        await provider.list(str(inside / "link-dir"))
    with pytest.raises(FileStoragePermissionError):
        await provider.write_file(str(inside / "link-dir" / "new.txt"), "x")
    with pytest.raises(FileStoragePermissionError):
        await provider.list(str(inside / ".." / ".." / "outside"))
    # a link that stays inside the root works
    assert await provider.read_file(str(inside / "link-inner" / "t.txt")) == "t"


async def test_search_skips_links(linked) -> None:
    from qodalis_server_filesystem.models import SearchOptions

    provider, inside = linked
    opts = SearchOptions(limit=50, max_visited=1000)
    assert (await storage_ops(provider).search(str(inside), "secret", opts)).items == []
    found = await storage_ops(provider).search(str(inside), "t.txt", opts)
    assert [h.path for h in found.items] == [str(inside / "target" / "t.txt")]
