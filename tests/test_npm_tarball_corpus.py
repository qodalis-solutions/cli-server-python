"""The shared strict tar reader: the shared corpus (site-engine/vectors/npm-tarballs.json, copied to tests/fixtures/site/ by
scripts/sync-site-engine.py) gives the same answers as the Plugin store's and the Node server's reader."""
from __future__ import annotations

import base64
import hashlib
import json
import os

import pytest

from qodalis_server_admin.services.npm_tarball import TARBALL_LIMITS, TarballError, read_npm_tarball

CORPUS = os.path.join(os.path.dirname(__file__), "fixtures", "site", "npm-tarballs.json")
with open(CORPUS, encoding="utf-8") as _f:
    DATA = json.load(_f)


def test_limits_are_the_readers():
    assert DATA["limits"] == TARBALL_LIMITS


def test_corpus_size():
    assert len(DATA["cases"]) >= 80


@pytest.mark.parametrize("case", DATA["cases"], ids=[c["name"] for c in DATA["cases"]])
def test_case(case):
    raw = base64.b64decode(case["gzipBase64"])
    expect = case["expect"]
    if "refuse" in expect:
        with pytest.raises(TarballError) as err:
            read_npm_tarball(raw)
        assert err.value.code == expect["refuse"]
    else:
        files = read_npm_tarball(raw)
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
