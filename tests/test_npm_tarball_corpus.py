"""The shared strict tar reader: the shared corpus (site-engine/vectors/npm-tarballs.json, copied to tests/fixtures/site/ by
scripts/sync-site-engine.py) gives the same answers as the Plugin store's and the Node server's reader."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
import zlib

import pytest

from qodalis_server_admin.services.npm_tarball import TARBALL_LIMITS, TarballError, read_npm_tarball

CORPUS = os.path.join(os.path.dirname(__file__), "fixtures", "site", "npm-tarballs.json")
with open(CORPUS, encoding="utf-8") as _f:
    DATA = json.load(_f)


def test_limits_are_the_readers():
    assert DATA["limits"] == TARBALL_LIMITS


def test_corpus_size():
    assert len(DATA["cases"]) == 199


@pytest.mark.parametrize("case", DATA["cases"], ids=[c["name"] for c in DATA["cases"]])
def test_case(case):
    raw = base64.b64decode(case["gzipBase64"])
    expect = case["expect"]
    options = case.get("options")
    if "refuse" in expect:
        with pytest.raises(TarballError) as err:
            read_npm_tarball(raw, options)
        assert err.value.code == expect["refuse"]
    else:
        files = read_npm_tarball(raw, options)
        assert {path: hashlib.sha256(content).hexdigest() for path, content in files.items()} == expect["files"]


def test_options_only_lower_the_limits():
    case = next(c for c in DATA["cases"] if c["name"] == "minimal")
    raw = base64.b64decode(case["gzipBase64"])
    assert read_npm_tarball(raw, {"maxFiles": 1000000})
    with pytest.raises(TarballError) as err:
        read_npm_tarball(raw, {"maxInflatedBytes": 100})
    assert err.value.code == "too_large"
    with pytest.raises(TarballError) as err:
        read_npm_tarball(raw, {"maxFileBytes": 1})
    assert err.value.code == "file_too_large"


def test_no_input():
    for raw in (b"", b"\x1f\x8b", b"x" * 40):
        with pytest.raises(TarballError) as err:
            read_npm_tarball(raw)
        assert err.value.code == "bad_gzip"


# ---------------------------------------------------------------- rules of the canonical header the corpus does not cover


def _tar(entries, pax=b""):
    """A ustar archive of ``(name, body)`` entries (a ``None`` body is a folder), with an optional pax header first."""
    def block(name, body, type_):
        h = bytearray(512)
        h[0:len(name)] = name
        h[100:108] = b"0000644\0"
        h[124:136] = b"%011o\0" % len(body)
        h[148:156] = b" " * 8
        h[156] = ord(type_)
        h[257:265] = b"ustar\x0000"
        h[148:156] = b"%06o\0 " % sum(h)
        pad = (-len(body)) % 512
        return bytes(h) + body + b"\0" * pad

    out = b""
    if pax:
        out += block(b"PaxHeader", pax, "x")
    for name, body in entries:
        out += block(name, b"" if body is None else body, "5" if body is None else "0")
    return out + b"\0" * 1024


def _member(raw, flags=0, extra=b"", name=b"", comment=b"", crc=None, size=None):
    header = struct.pack("<BBBBIBB", 0x1F, 0x8B, 8, flags, 0, 0, 3)
    if flags & 4:
        header += struct.pack("<H", len(extra)) + extra
    if flags & 8:
        header += name + b"\0"
    if flags & 16:
        header += comment + b"\0"
    if flags & 2:
        header += struct.pack("<H", zlib.crc32(header) & 0xFFFF)
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = c.compress(raw) + c.flush()
    crc = zlib.crc32(raw) if crc is None else crc
    size = len(raw) if size is None else size
    return header + body + struct.pack("<II", crc, size)


ONE = _tar([(b"package/a.txt", b"hello")])


def _code(raw, options=None):
    with pytest.raises(TarballError) as err:
        read_npm_tarball(raw, options)
    return err.value.code


def test_every_gzip_header_flag_is_read():
    assert read_npm_tarball(_member(ONE, flags=2 | 4 | 8 | 16, extra=b"xyz", name=b"a.tar", comment=b"c")) == {"a.txt": b"hello"}


def test_gzip_header_refusals():
    assert _code(_member(ONE, flags=0x20)) == "bad_gzip"
    good = bytearray(_member(ONE, flags=2))
    good[10] ^= 0xFF
    assert _code(bytes(good)) == "bad_gzip"
    assert _code(b"\x1f\x8b\x07" + _member(ONE)[3:]) == "bad_gzip"


def test_gzip_size_and_crc_are_checked_per_member():
    assert _code(_member(ONE, size=len(ONE) + 1)) == "bad_gzip"
    assert _code(_member(ONE, crc=1)) == "bad_gzip"
    # the second member is the broken one
    assert _code(_member(ONE[:512]) + _member(ONE[512:], crc=7)) == "bad_gzip"
    assert read_npm_tarball(_member(ONE[:512]) + _member(ONE[512:])) == {"a.txt": b"hello"}


def test_gzip_trailing_bytes():
    assert read_npm_tarball(_member(ONE) + b"\0" * 1024) == {"a.txt": b"hello"}
    assert _code(_member(ONE) + b"\0" * 1025) == "trailing_data"
    assert _code(_member(ONE) + b"\0" * 10, {"maxTrailingZeros": 5}) == "trailing_data"
    assert _code(_member(ONE) + b"\0\0x") == "trailing_data"
    assert _code(_member(ONE) + b"x\0\0") == "bad_gzip"


def test_inflated_limit_is_exact():
    raw = _member(_tar([]))
    assert read_npm_tarball(raw, {"maxInflatedBytes": 1024}) == {}
    assert _code(raw, {"maxInflatedBytes": 1023}) == "too_large"


def test_names_are_ascii_bytes_only():
    for name in (b"package/caf\xc3\xa9.txt", b"package/\xef\xbb\xbfa.txt", b"package/a\\b.txt", b"package/a\x7f.txt"):
        assert _code(_member(_tar([(name, b"x")]))) == "bad_path"


def test_case_folding_is_ascii_only_and_conflicts_both_orders():
    assert _code(_member(_tar([(b"package/a.txt", b"1"), (b"package/A.TXT", b"2")]))) == "duplicate"
    assert _code(_member(_tar([(b"package/a", b"1"), (b"package/A/b", b"2")]))) == "conflict"
    assert _code(_member(_tar([(b"package/A/b", b"2"), (b"package/a", b"1")]))) == "conflict"
    assert read_npm_tarball(_member(_tar([(b"package/a/", None), (b"package/a/b", b"2")]))) == {"a/b": b"2"}


def test_pax_rules():
    assert read_npm_tarball(_member(_tar([(b"package/a", b"1")], pax=b""))) == {"a": b"1"}
    assert _code(_member(_tar([(b"package/a", b"1")], pax=b"x" * (64 * 1024 + 1)))) == "bad_pax"
    assert _code(_member(_tar([(b"package/a", b"1")], pax=b"20 mtime=1\n9 uid=1\n"))) == "bad_pax"
