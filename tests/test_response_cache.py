"""The response cache middleware (contract 12.1 and 20.2): what is stored and served, who never gets it, the key, the bounds, headers, HEAD, 304, large answers."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from qodalis_cli.cache import CliCache
from qodalis_cli_server_abstractions import CliResponseCacheMiddleware
from qodalis_cli_server_abstractions.cache import MemoryCacheStore


def build(**options):
    calls = {"n": 0}
    cache = CliCache(MemoryCacheStore())

    async def items(request):
        calls["n"] += 1
        return JSONResponse({"n": calls["n"], "q": dict(request.query_params)}, headers={"X-Handler": "yes", "Cache-Control": "public, max-age=60"})

    async def cookie(request):
        calls["n"] += 1
        r = JSONResponse({"n": calls["n"]})
        r.set_cookie("a", "b")
        return r

    async def private(request):
        calls["n"] += 1
        return JSONResponse({"n": calls["n"]}, headers={"Cache-Control": "private"})

    async def big(request):
        calls["n"] += 1
        return Response(b"x" * 3000, media_type="text/plain")

    async def stream(request):
        calls["n"] += 1

        async def gen():
            for _ in range(6):
                yield b"y" * 500

        return StreamingResponse(gen(), media_type="text/plain")

    async def own_etag(request):
        calls["n"] += 1
        return JSONResponse({"a": 1}, headers={"ETag": 'W/"mine"'})

    app = Starlette(routes=[Route("/items", items, methods=["GET", "HEAD", "POST"]), Route("/cookie", cookie), Route("/private", private), Route("/big", big),
                            Route("/stream", stream), Route("/etag", own_etag)])
    app.add_middleware(CliResponseCacheMiddleware, cache=cache, ttl=30, tags=["http:test"], **options)
    return TestClient(app), calls, cache


def test_a_miss_is_stored_and_a_hit_replays_status_headers_and_body_with_x_cache_age_and_an_etag():
    c, calls, cache = build()
    first = c.get("/items?a=1")
    assert (first.status_code, first.headers["x-cache"]) == (200, "MISS") and first.headers["etag"].startswith('"')
    second = c.get("/items?a=1")
    assert second.headers["x-cache"] == "HIT" and second.json() == first.json() and calls["n"] == 1
    assert second.headers["x-handler"] == "yes" and second.headers["cache-control"] == "public, max-age=60" and second.headers["etag"] == first.headers["etag"] and "age" in second.headers
    assert c.get("/items?a=2").headers["x-cache"] == "MISS" and calls["n"] == 2


def test_a_matching_etag_answers_304_without_a_body_and_head_is_served_from_get_and_never_makes_an_entry():
    c, calls, _ = build()
    c.get("/items")
    etag = c.get("/items").headers["etag"]
    not_modified = c.get("/items", headers={"If-None-Match": etag})
    assert not_modified.status_code == 304 and not_modified.content == b""
    head = c.head("/items")
    assert head.status_code == 200 and head.content == b"" and head.headers["x-cache"] == "HIT"
    c2, calls2, _ = build()
    assert c2.head("/items").status_code == 200
    assert c2.get("/items").headers["x-cache"] == "MISS" and calls2["n"] == 2


def test_credentials_other_methods_and_unstorable_answers_pass_through_with_no_x_cache_where_uncacheable():
    c, calls, _ = build()
    for headers in ({"Authorization": "Bearer x"}, {"Cookie": "a=b"}, {"X-Api-Key": "k"}):
        r = c.get("/items", headers=headers)
        assert "x-cache" not in r.headers
    assert calls["n"] == 3 and "x-cache" not in c.post("/items").headers
    assert c.get("/cookie").headers["x-cache"] == "MISS"
    c.cookies.clear()
    assert c.get("/cookie").headers["x-cache"] == "MISS"
    c.cookies.clear()
    assert c.get("/private").headers["x-cache"] == "MISS" and c.get("/private").headers["x-cache"] == "MISS"
    # an answer with Set-Cookie is not stored, and a hit never carries one
    assert "set-cookie" not in c.get("/items").headers


def test_the_handlers_own_etag_is_kept_one_is_computed_only_without():
    c, _, _ = build()
    assert c.get("/etag").headers["etag"] == 'W/"mine"' and c.get("/etag").headers["etag"] == 'W/"mine"'


def test_the_host_and_the_vary_headers_are_part_of_the_key_and_the_query_list_bounds_the_parameters():
    c, calls, _ = build(vary=["accept-language"], query=["a"])
    c.get("/items?a=1")
    assert c.get("/items?a=1").headers["x-cache"] == "HIT"
    assert c.get("/items?a=1", headers={"Accept-Language": "de"}).headers["x-cache"] == "MISS"
    assert c.get("/items?a=1", headers={"Host": "other.example"}).headers["x-cache"] == "MISS"
    # a parameter the route does not know passes through uncached
    assert "x-cache" not in c.get("/items?a=1&zzz=1").headers


def test_a_path_holds_at_most_max_variants_entries_without_a_query_list():
    c, calls, _ = build(max_variants=3)
    for i in range(6):
        c.get(f"/items?p={i}")
    # beyond the bound an answer is passed through, not stored (no X-Cache)
    assert [c.get(f"/items?p={i}").headers.get("x-cache") for i in range(6)] == ["HIT", "HIT", "HIT", None, None, None]


def test_a_large_answer_is_passed_through_as_it_comes_and_not_stored_a_streamed_small_one_is_stored():
    c, calls, _ = build(max_entry_bytes=2000)
    first = c.get("/big")
    assert first.content == b"x" * 3000 and c.get("/big").headers.get("x-cache") != "HIT"
    s1 = c.get("/stream")
    assert s1.content == b"y" * 3000 and "x-cache" not in s1.headers or s1.headers.get("x-cache") != "HIT"
    assert c.get("/stream").headers.get("x-cache") != "HIT"
    c2, _, _ = build()
    assert c2.get("/stream").content == b"y" * 3000 and c2.get("/stream").headers["x-cache"] == "HIT"
