"""The OS provider opens a file once and checks the file that was really opened (no check-then-open): a folder or the file itself swapped for a symbolic link after the
path check does not lead out of the roots, and the reads run in threads."""

from __future__ import annotations

import asyncio
import os
import threading

import pytest

from qodalis_server_filesystem.errors import FileStoragePermissionError
from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    (root / "sub").mkdir(parents=True)
    outside.mkdir()
    (root / "sub" / "a.txt").write_text("0123456789")
    (root / "b.txt").write_text("inside")
    (outside / "a.txt").write_text("SECRET-FROM-OUTSIDE")
    (outside / "b.txt").write_text("SECRET-FILE")
    provider = OsFileStorageProvider(OsProviderOptions(allowed_paths=[str(root)]))
    return provider, root, outside


def swap_folder_for_link(root, outside):
    """What a local user with write access to the root does between the check and the open."""
    os.rename(root / "sub", root / "sub-real")
    os.symlink(outside, root / "sub")


async def collect(stream) -> bytes:
    return b"".join([c async for c in stream])


async def test_the_range_stream_still_returns_the_right_bytes(world):
    provider, root, _ = world
    got = await collect(provider.read_range(str(root / "sub" / "a.txt"), 2, 5))
    assert got == b"2345"
    assert await collect(provider.read_range(str(root / "sub" / "a.txt"), 0, 99)) == b"0123456789"
    assert await collect(await provider.get_download_stream(str(root / "b.txt"))) == b"inside"
    assert await provider.read_bytes(str(root / "b.txt"), 3) == b"ins"
    assert await provider.read_file(str(root / "b.txt")) == "inside"


async def test_a_folder_swapped_for_a_link_after_the_check_does_not_escape_the_range_stream(world):
    provider, root, outside = world
    stream = provider.read_range(str(root / "sub" / "a.txt"), 0, 99)  # the path check happens here
    swap_folder_for_link(root, outside)
    with pytest.raises(FileStoragePermissionError):
        await collect(stream)


async def test_a_folder_swapped_after_the_check_does_not_escape_the_download_or_read_bytes(world):
    provider, root, outside = world
    stream = await provider.get_download_stream(str(root / "sub" / "a.txt"))
    swap_folder_for_link(root, outside)
    with pytest.raises(FileStoragePermissionError):
        await collect(stream)
    assert os.path.islink(root / "sub")
    with pytest.raises(FileStoragePermissionError):
        await provider.read_bytes(str(root / "sub" / "a.txt"), 100)


async def test_the_file_itself_swapped_for_a_link_after_the_check_is_refused(world):
    provider, root, outside = world
    target = str(root / "b.txt")
    original_validate = provider._validate

    def validate_then_swap(path):
        resolved = original_validate(path)
        os.remove(root / "b.txt")
        os.symlink(outside / "b.txt", root / "b.txt")  # the last segment becomes a link
        return resolved

    provider._validate = validate_then_swap
    with pytest.raises(FileStoragePermissionError):
        await provider.read_bytes(target, 100)


async def test_a_write_through_a_swapped_folder_neither_truncates_nor_writes_outside(world):
    provider, root, outside = world
    original_validate = provider._validate

    def validate_then_swap(path):
        resolved = original_validate(path)
        swap_folder_for_link(root, outside)
        return resolved

    provider._validate = validate_then_swap
    with pytest.raises(FileStoragePermissionError):
        await provider.write_file(str(root / "sub" / "a.txt"), "overwritten")
    assert (outside / "a.txt").read_text() == "SECRET-FROM-OUTSIDE"


async def test_the_open_and_the_reads_do_not_run_on_the_event_loop(world):
    provider, root, _ = world
    loop_thread = threading.get_ident()
    seen: list[int] = []
    original = provider._open_checked

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return original(*args, **kwargs)

    provider._open_checked = spy
    await collect(provider.read_range(str(root / "b.txt"), 0, 3))
    await provider.read_bytes(str(root / "b.txt"), 3)
    await provider.read_file(str(root / "b.txt"))
    await collect(await provider.get_download_stream(str(root / "b.txt")))
    assert len(seen) == 4 and all(t != loop_thread for t in seen)
    assert asyncio.get_running_loop().is_running()
