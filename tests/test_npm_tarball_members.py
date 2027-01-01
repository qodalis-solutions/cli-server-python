"""The tarball reader's gzip layer: linear time over many members, and the ``options`` rules (same as the TS reader)."""
from __future__ import annotations

import gzip
import io
import tarfile
import time
import zlib

import pytest

from qodalis_server_admin.services.npm_tarball import TarballError, read_npm_tarball


def _tar(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in files.items():
            info = tarfile.TarInfo("package/" + name)
            info.size = len(content)
            info.mtime = 0
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _member(raw: bytes) -> bytes:
    return gzip.compress(raw, mtime=0)


@pytest.mark.parametrize("members", [pytest.param(50, id="small"), pytest.param(30000, id="full", marks=pytest.mark.heavy)])
def test_many_members_are_refused_early(members):
    empty = _member(b"")
    tar = _tar({"index.html": b"<p>hi</p>", "a/b.txt": b"x" * 1000})
    data = empty * members + _member(tar)
    started = time.monotonic()
    with pytest.raises(TarballError) as err:
        read_npm_tarball(data)
    assert err.value.code == "too_many_members"
    if members >= 30000:
        assert time.monotonic() - started < 2.0


def test_members_up_to_the_limit_are_read():
    empty = _member(b"")
    tar = _tar({"index.html": b"<p>hi</p>"})
    assert read_npm_tarball(empty * 3 + _member(tar)) == {"index.html": b"<p>hi</p>"}
    with pytest.raises(TarballError) as err:
        read_npm_tarball(empty * 4 + _member(tar))
    assert err.value.code == "too_many_members"


def _dir_header(name: str) -> bytes:
    h = bytearray(512)
    h[0:len(name)] = name.encode()
    h[100:108] = b"0000755\0"
    h[108:116] = b"0000000\0"
    h[116:124] = b"0000000\0"
    h[124:136] = b"00000000000\0"
    h[136:148] = b"00000000000\0"
    h[156] = ord("5")
    h[257:265] = b"ustar\x0000"
    h[148:156] = b"        "
    h[148:156] = b"%06o\0 " % sum(h)
    return bytes(h)


@pytest.mark.parametrize("folders", [pytest.param(2000, id="small"), pytest.param(80000, id="full", marks=pytest.mark.heavy)])
def test_many_folders_are_refused_fast_and_small(folders):
    import tracemalloc

    tar = b"".join(_dir_header(f"package/d{i}/") for i in range(folders)) + b"\0" * 1024
    data = gzip.compress(tar, mtime=0)
    del tar
    tracemalloc.start()
    started = time.monotonic()
    with pytest.raises(TarballError) as err:
        read_npm_tarball(data)
    elapsed = time.monotonic() - started
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert err.value.code == "too_many_entries"
    if folders >= 80000:
        assert elapsed < 2.0
    assert peak < 50 * 1024 * 1024


def test_entry_limit_boundary():
    def archive(n: int) -> bytes:
        return gzip.compress(b"".join(_dir_header(f"package/d{i}/") for i in range(n)) + b"\0" * 1024, mtime=0)

    assert read_npm_tarball(archive(1600)) == {}
    with pytest.raises(TarballError) as err:
        read_npm_tarball(archive(1601))
    assert err.value.code == "too_many_entries"


def test_depth_limit():
    ok = "/".join(f"d{i}" for i in range(31)) + "/f.txt"  # 32 segments below package/
    deep = "/".join(f"d{i}" for i in range(32)) + "/f.txt"  # 33
    assert read_npm_tarball(_member(_tar({ok: b"x"})))[ok] == b"x"
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_member(_tar({deep: b"x"})))
    assert err.value.code == "too_deep"


def test_tar_split_over_members_and_trailing_zeros():
    tar = _tar({"f.txt": b"abc"})
    cut = 700
    data = _member(tar[:cut]) + _member(tar[cut:]) + b"\0" * 10
    assert read_npm_tarball(data) == {"f.txt": b"abc"}


def test_member_larger_than_a_feed_chunk():
    payload = bytes(range(256)) * 2000
    data = _member(_tar({"big.bin": payload}))
    assert read_npm_tarball(data)["big.bin"] == payload


def test_cut_and_corrupt_members_are_bad_gzip():
    data = _member(_tar({"f.txt": b"abc"}))
    for broken in (data[:-3], data[:-1], data[:15]):
        with pytest.raises(TarballError) as err:
            read_npm_tarball(broken)
        assert err.value.code == "bad_gzip"
    flipped = bytearray(data)
    flipped[-8] ^= 1
    with pytest.raises(TarballError) as err:
        read_npm_tarball(bytes(flipped))
    assert err.value.code == "bad_gzip"


def test_too_large_while_inflating():
    data = _member(_tar({"f.txt": b"a" * 5000}))
    with pytest.raises(TarballError) as err:
        read_npm_tarball(data, {"maxInflatedBytes": 2000})
    assert err.value.code == "too_large"


# options: what the TS reader does (`typeof v === 'number' && v > 0 && v < default`): a fraction is a limit as it is, compared with
# `>` (1.5 allows 1 file, 1024.5 allows 1024 bytes); NaN, Infinity, 0 and negatives are ignored; booleans are not numbers.
_TWO_FILES = _member(_tar({"a.txt": b"x" * 1024, "b.txt": b"y"}))
_ONE_FILE = _member(_tar({"a.txt": b"x" * 1024}))


def test_fractional_option_limits():
    assert set(read_npm_tarball(_ONE_FILE, {"maxFiles": 1.5})) == {"a.txt"}
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_TWO_FILES, {"maxFiles": 1.5})
    assert err.value.code == "too_many_files"
    assert len(read_npm_tarball(_ONE_FILE, {"maxFileBytes": 1024.5})["a.txt"]) == 1024
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE, {"maxFileBytes": 1023.5})
    assert err.value.code == "file_too_large"
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE, {"maxTotalBytes": 1023.5})
    assert err.value.code == "too_large"
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE, {"maxInflatedBytes": 1.5})
    assert err.value.code == "too_large"
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE, {"maxNameBytes": 12.5})
    assert err.value.code == "name_too_long"
    assert set(read_npm_tarball(_ONE_FILE, {"maxNameBytes": 13.5})) == {"a.txt"}


def test_fractional_inflated_limit_boundary():
    tar_size = len(_tar({"a.txt": b"x" * 1024}))
    assert set(read_npm_tarball(_ONE_FILE, {"maxInflatedBytes": tar_size + 0.5})) == {"a.txt"}
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE, {"maxInflatedBytes": tar_size - 0.5})
    assert err.value.code == "too_large"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0, 0.0, -1, -0.5, True, False, None, "1", 1e99])
def test_ignored_option_values(value):
    for key in ("maxFiles", "maxFileBytes", "maxTotalBytes", "maxInflatedBytes", "maxNameBytes", "maxTrailingZeros"):
        assert set(read_npm_tarball(_TWO_FILES + b"\0", {key: value})) == {"a.txt", "b.txt"}


def test_trailing_zeros_fraction():
    assert set(read_npm_tarball(_ONE_FILE + b"\0\0", {"maxTrailingZeros": 2.5})) == {"a.txt"}
    with pytest.raises(TarballError) as err:
        read_npm_tarball(_ONE_FILE + b"\0\0\0", {"maxTrailingZeros": 2.5})
    assert err.value.code == "trailing_data"
