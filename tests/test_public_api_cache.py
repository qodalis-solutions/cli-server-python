"""The public API's route cache (contracts 12.1, 20.2 and 22): ``guard(permission, cache=...)`` and ``cached(...)``: per-token entries by default, ``shared`` for one
entry, hits counted in the quota, a guard after the cache stores nothing, no token id or a cookie means no caching."""

from __future__ import annotations

import time
from contextlib import contextmanager

from fastapi import Depends
from fastapi.testclient import TestClient

from tests.test_public_api_quota import Host, Srv

_BUILT = {"cached": 0, "shared": 0, "stacked": 0, "after": 0}


class CacheHost(Host):
    def __init__(self) -> None:
        super().__init__()
        api, app = self.api, self.result.app
        for name in _BUILT:
            _BUILT[name] = 0

        def built(name: str) -> dict:
            _BUILT[name] += 1
            return {"built": _BUILT[name]}

        @app.get("/v1/cached")
        async def cached(caller=Depends(api.guard("rates:read", cache={"ttl": 60, "tags": ["rates"]}))):
            return built("cached")

        @app.get("/v1/shared")
        async def shared(caller=Depends(api.guard("rates:read", cache={"ttl": 60, "tags": ["rates"], "shared": True}))):
            return built("shared")

        @app.get("/v1/stacked")
        async def stacked(a=Depends(api.guard("rates:read", cache={"ttl": 60, "shared": True})), b=Depends(api.guard("banks:read"))):
            return built("stacked")

        @app.get("/v1/after")
        async def after(a=Depends(api.guard("rates:read")), b=Depends(api.guard("banks:read")), c=Depends(api.cached(ttl=60, shared=True))):
            return built("after")


@contextmanager
def _cache_srv():
    host = CacheHost()
    with TestClient(host.app) as client:
        yield Srv(host, client)


def _token(srv: Srv, name: str, perms: list[str]) -> tuple:
    user = srv.user(name, perms)
    return user, srv.token(user, permissions=perms)["token"]


def test_by_default_the_entry_is_the_tokens_own_a_second_request_is_a_hit_the_quota_counts_hits_and_a_cookie_or_missing_token_never_gets_one():
    with _cache_srv() as srv:
        alice, a = _token(srv, "alice", ["rates:read"])
        bob, b = _token(srv, "bob", ["rates:read"])
        first = srv.get("/v1/cached", a)
        assert first.headers["x-cache"] == "MISS" and first.json() == {"built": 1}
        other = srv.get("/v1/cached", b)
        assert other.headers["x-cache"] == "MISS" and other.json() == {"built": 2}
        hit = srv.get("/v1/cached", a)
        assert hit.headers["x-cache"] == "HIT" and hit.json() == {"built": 1}
        assert srv.account_count(alice.id, "2026-11-19") == 2 or srv.account_count(alice.id, srv.host.clock.now.strftime("%Y-%m-%d")) == 2
        assert srv.get("/v1/cached", None).status_code == 401
        assert srv.get("/v1/cached", "qd_pat_wrong").status_code == 401
        cookie = srv.c.get("/v1/cached", headers={"Authorization": f"Bearer {a}", "Cookie": "a=b"})
        assert "x-cache" not in cookie.headers
        assert srv.call(srv.host.result.cache.delete_by_tag, "public-api:rates") == 2
        assert srv.get("/v1/cached", a).headers["x-cache"] == "MISS"


def test_with_shared_one_entry_serves_every_token_and_each_hit_is_still_counted():
    with _cache_srv() as srv:
        alice, a = _token(srv, "alice", ["rates:read"])
        bob, b = _token(srv, "bob", ["rates:read"])
        assert srv.get("/v1/shared", a).headers["x-cache"] == "MISS"
        hit = srv.get("/v1/shared", b)
        assert hit.headers["x-cache"] == "HIT" and hit.json() == {"built": 1}
        assert srv.account_count(bob.id, srv.host.clock.now.strftime("%Y-%m-%d")) == 1
        assert srv.get("/v1/shared", None).status_code == 401


def test_the_cache_option_on_a_guard_followed_by_another_guard_never_stores():
    with _cache_srv() as srv:
        both, tb = _token(srv, "alice", ["rates:read", "banks:read"])
        one, to = _token(srv, "bob", ["rates:read"])
        for _ in range(3):
            assert srv.get("/v1/stacked", tb).status_code == 200
        keys, total = srv.call(srv.host.result.cache.keys, "public-api", "", 1, 10)
        assert total == 0
        assert srv.get("/v1/stacked", to).status_code == 403


def test_cached_after_every_guard_serves_hits_to_tokens_that_passed_all_of_them():
    with _cache_srv() as srv:
        both, tb = _token(srv, "alice", ["rates:read", "banks:read"])
        other, tc = _token(srv, "carol", ["rates:read", "banks:read"])
        one, to = _token(srv, "bob", ["rates:read"])
        assert srv.get("/v1/after", tb).headers["x-cache"] == "MISS"
        hit = srv.get("/v1/after", tc)
        assert hit.headers["x-cache"] == "HIT" and hit.json() == {"built": 1}
        assert srv.account_count(other.id, srv.host.clock.now.strftime("%Y-%m-%d")) == 1
        assert srv.get("/v1/after", to).status_code == 403


def test_a_per_token_entry_is_private_in_the_entry_route_value_never_shown():
    with _cache_srv() as srv:
        alice, a = _token(srv, "alice", ["rates:read"])
        srv.get("/v1/cached", a)
        keys, total = srv.call(srv.host.result.cache.keys, "public-api", "", 1, 10)
        assert total == 1 and "|token:" in keys[0].key
        from qodalis_server.cache import is_private_cache_key

        assert is_private_cache_key(keys[0].key)
