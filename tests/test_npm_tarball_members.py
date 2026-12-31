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


def test_many_members_take_linear_time():
    empty = _member(b"")
    tar = _tar({"index.html": b"<p>hi</p>", "a/b.txt": b"x" * 1000})
    # the tar is split over the last members: empty members first, then the real data
    data = empty * 30000 + _member(tar)
    started = time.monotonic()
    files = read_npm_tarball(data)
    assert time.monotonic() - started < 2.0
    assert files == {"index.html": b"<p>hi</p>", "a/b.txt": b"x" * 1000}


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
