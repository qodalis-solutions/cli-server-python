"""The cache sections of the shared vectors (2026-12-25 events-transport-and-cache design, section 16): cache keys, ETags, conditional requests, response cache
keys and what a response cache stores.  The file is copied byte for byte from the contract folder; a case that fails is reported, never edited."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_cli_server_abstractions import (
    cache_key_problem,
    cache_namespace_of,
    cli_etag,
    cli_not_modified,
    cli_response_cache_key,
    cli_response_not_stored_reason,
    cli_response_uncacheable,
)

FILE = json.loads((Path(__file__).parent / "fixtures" / "2026-12-25-events-cache-vectors.json").read_text(encoding="utf-8"))


def expand(value):
    """``{"$repeat": [text, n]}`` stands for the text repeated n times, anywhere in a value."""
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        if "$repeat" in value:
            text, n = value["$repeat"]
            return text * n
        return {k: expand(v) for k, v in value.items()}
    return value


def label(value) -> str:
    return json.dumps(value)[:70]


@pytest.mark.parametrize("case", [expand(c) for c in FILE["cacheKeys"]["valid"]], ids=lambda c: label(c["key"]))
def test_valid_cache_keys(case):
    assert cache_key_problem(case["key"]) is None
    assert cache_namespace_of(case["key"]) == case["namespace"]


@pytest.mark.parametrize("key", [expand(k) for k in FILE["cacheKeys"]["invalid"]], ids=label)
def test_invalid_cache_keys(key):
    assert cache_key_problem(key) is not None


@pytest.mark.parametrize("case", [expand(c) for c in FILE["etag"]], ids=lambda c: label(c["body"]))
def test_etag(case):
    assert cli_etag(case["body"]) == case["etag"]


@pytest.mark.parametrize("case", FILE["notModified"], ids=lambda c: label(c))
def test_not_modified(case):
    assert cli_not_modified(case["headers"], case["validators"]) is case["result"]


@pytest.mark.parametrize("case", FILE["responseCacheKeys"], ids=lambda c: label(c))
def test_response_cache_keys(case):
    assert cli_response_cache_key(host=case.get("host", ""), path=case["path"], query=case["query"], headers=case["headers"], vary=case.get("vary"), scope=case.get("scope")) == case["key"]


@pytest.mark.parametrize("case", FILE["responseCacheable"]["requests"], ids=lambda c: label(c))
def test_response_cacheable_requests(case):
    assert cli_response_uncacheable(case["method"], case["headers"], case.get("principal", False), case.get("afterGuard", False)) is case["uncacheable"]


@pytest.mark.parametrize("case", FILE["responseCacheable"]["responses"], ids=lambda c: label(c))
def test_response_cacheable_responses(case):
    reason = cli_response_not_stored_reason(status=case["status"], headers=case["headers"], bytes=case["bytes"], max_entry_bytes=case.get("maxEntryBytes", 1_048_576))
    assert reason == case["reason"]
