"""Filesystem API contract, write side (``write`` cases, and ``ro-1`` for the read-only storage), case by case on every storage.
The case ids are those of the Node server's ``plugins/filesystem/CONTRACT.md``; this file ports the first part of ``fs-contract.test.ts``."""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote

import pytest
import pytest_asyncio

from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from tests.fs_contract_harness import ALL_BYTES, WRITABLE_KINDS, app_for, make_harness

ETAG_RE = re.compile(r"^[0-9A-Za-z._-]+$")
OCTET = {"Content-Type": "application/octet-stream"}
TEXT = {"Content-Type": "text/plain"}


class Ctx:
    def __init__(self, kind, h):
        self.kind = kind
        self.h = h
        self._clients = []

    def client(self, **options):
        c = app_for(self.h, FileSystemApiOptions(**options) if options else None).client()
        self._clients.append(c)
        return c

    async def close(self):
        for c in self._clients:
            await c.aclose()


async def _make(kind):
    h = await make_harness(kind)
    return Ctx(kind, h)


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def ctx(request):
    c = await _make(request.param)
    yield c
    await c.close()
    c.h.cleanup()


@pytest_asyncio.fixture
async def ro_ctx():
    c = await _make("read-only")
    yield c
    await c.close()
    c.h.cleanup()


async def etag_of(c, h, rel):
    return (await c.get("/fs/stat", params={"path": h.p(rel)})).json()["etag"]


# ------------------------------------------------------------------ read-only
async def test_ro_1_every_change_is_403_and_reads_still_work(ro_ctx):
    h = ro_ctx.h
    await h.put("keep.txt", "keep")
    await h.put("dest/x.txt", "x")
    a = ro_ctx.client()
    etag = await etag_of(a, h, "keep.txt")
    refused = [
        await a.put("/fs/write", params={"path": h.p("keep.txt")}, headers={"If-Match": f'"{etag}"', **TEXT}, content=b"new"),
        await a.put("/fs/write", params={"path": h.p("new.txt")}, headers={"If-None-Match": "*", **TEXT}, content=b"new"),
        await a.post("/fs/mkdir", json={"path": h.p("d")}),
        await a.post("/fs/rename", json={"path": h.p("keep.txt"), "name": "x.txt"}),
        await a.post("/fs/move", json={"from": [h.p("keep.txt")], "to": h.p("dest")}),
        await a.post("/fs/copy", json={"from": [h.p("keep.txt")], "to": h.p()}),
        await a.request("DELETE", "/fs/rm", params={"path": h.p("keep.txt")}),
        await a.post("/fs/upload", data={"path": h.p(), "conflict": "fail"}, files={"file": ("u.txt", b"x")}),
    ]
    assert refused[0].status_code == 403
    assert refused[0].json()["code"] == "forbidden"
    assert refused[1].status_code == 403
    assert refused[2].status_code == 403
    # batch answers: every item failed with forbidden, so the status is the first error's
    assert refused[3].status_code == 403
    assert refused[4].status_code == 403
    assert refused[4].json()["results"][0]["code"] == "forbidden"
    assert refused[5].status_code == 403
    assert refused[6].status_code == 403
    assert refused[7].status_code == 403
    assert refused[7].json()["results"][0]["code"] == "forbidden"
    assert (await a.get("/fs/cat", params={"path": h.p("keep.txt")})).json()["content"] == "keep"
    ranged = await a.get(f"/fs/download?path={quote(h.p('keep.txt'), safe='')}", headers={"Range": "bytes=1-2"})
    assert ranged.content == b"ee"
    assert (await a.get("/fs/search", params={"path": h.p(), "q": "keep"})).json()["total"] == 1
    assert len((await a.get("/fs/ls", params={"path": h.p()})).json()["entries"]) == 2


# ------------------------------------------------------------------ write
async def test_write_1_no_precondition_is_428(ctx):
    h = ctx.h
    res = await ctx.client().put("/fs/write", params={"path": h.p("n.txt")}, headers=OCTET, content=b"x")
    assert res.status_code == 428
    assert res.json()["code"] == "precondition_required"
    assert not await h.provider.exists(h.p("n.txt"))


async def test_write_2_if_none_match_creates_from_raw_bytes(ctx):
    h = ctx.h
    c = ctx.client()
    res = await c.put("/fs/write", params={"path": h.p("new.bin")}, headers={"If-None-Match": "*", **OCTET}, content=ALL_BYTES)
    assert res.status_code == 200
    body = res.json()
    assert body["size"] == 256
    assert ETAG_RE.match(body["etag"])
    assert isinstance(body["modified"], str)
    assert res.headers["etag"] == f'"{body["etag"]}"'
    back = await c.get(f"/fs/download?path={quote(h.p('new.bin'), safe='')}")
    assert back.status_code == 200
    assert back.content == ALL_BYTES
    assert await etag_of(c, h, "new.bin") == body["etag"]


async def test_write_3_if_none_match_on_existing_is_409(ctx):
    h = ctx.h
    await h.put("e.txt", "orig")
    res = await ctx.client().put("/fs/write", params={"path": h.p("e.txt")}, headers={"If-None-Match": "*", **TEXT}, content=b"new")
    assert res.status_code == 409
    assert res.json()["code"] == "exists"
    assert await h.provider.read_file(h.p("e.txt")) == "orig"


async def test_write_4_if_match_overwrites_raw_or_json(ctx):
    h = ctx.h
    await h.put("o.txt", "v1")
    c = ctx.client()
    e1 = await etag_of(c, h, "o.txt")
    second = await c.put("/fs/write", params={"path": h.p("o.txt")}, headers={"If-Match": f'"{e1}"', **OCTET}, content=b"version-2")
    assert second.status_code == 200
    assert second.json()["etag"] != e1
    assert second.json()["size"] == 9
    assert await h.provider.read_file(h.p("o.txt")) == "version-2"
    third = await c.put("/fs/write", params={"path": h.p("o.txt")}, headers={"If-Match": f'"{second.json()["etag"]}"'}, json={"content": "json body ✓"})
    assert third.status_code == 200
    assert third.json()["size"] == len("json body ✓".encode("utf-8"))
    assert await h.provider.read_file(h.p("o.txt")) == "json body ✓"


async def test_write_5_stale_if_match_is_412_with_current_etag(ctx):
    h = ctx.h
    await h.put("s.txt", "v1")
    c = ctx.client()
    e1 = await etag_of(c, h, "s.txt")
    await h.put("s.txt", "changed-by-someone")
    current = await etag_of(c, h, "s.txt")
    res = await c.put("/fs/write", params={"path": h.p("s.txt")}, headers={"If-Match": f'"{e1}"', **TEXT}, content=b"mine")
    assert res.status_code == 412
    body = res.json()
    assert body["code"] == "conflict" and body["etag"] == current
    assert await h.provider.read_file(h.p("s.txt")) == "changed-by-someone"


async def test_write_6_if_match_on_missing_file_is_412_with_null_etag(ctx):
    h = ctx.h
    res = await ctx.client().put("/fs/write", params={"path": h.p("gone.txt")}, headers={"If-Match": '"abc"', **TEXT}, content=b"x")
    assert res.status_code == 412
    body = res.json()
    assert body["code"] == "conflict" and body["etag"] is None
    assert not await h.provider.exists(h.p("gone.txt"))


async def test_write_7_over_max_upload_bytes_is_413(ctx):
    h = ctx.h
    c = ctx.client(max_upload_bytes=100)
    res = await c.put("/fs/write", params={"path": h.p("big")}, headers={"If-None-Match": "*", **OCTET}, content=bytes([1]) * 101)
    assert res.status_code == 413
    body = res.json()
    assert body["code"] == "too_large" and body["limit"] == 100
    assert not await h.provider.exists(h.p("big"))
    ok = await c.put("/fs/write", params={"path": h.p("ok")}, headers={"If-None-Match": "*", **OCTET}, content=bytes([1]) * 100)
    assert ok.status_code == 200


async def test_write_8_bad_file_name_is_400_invalid_name(ctx):
    h = ctx.h
    c = ctx.client()
    for name in ["trailing.", " lead", "trail ", "a\\b", ".."]:
        res = await c.put("/fs/write", params={"path": f"{h.p()}/{name}".replace("//", "/")}, headers={"If-None-Match": "*", **TEXT}, content=b"x")
        assert res.status_code == 400, name
        assert res.json()["code"] == "invalid_name", name


async def test_write_9_invalid_request_shapes(ctx):
    h = ctx.h
    c = ctx.client()
    res = await c.put("/fs/write", params={"path": h.p("j.txt")}, headers={"If-None-Match": "*"}, json={"other": 1})
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    await h.put("dir/x", "x")
    res = await c.put("/fs/write", params={"path": h.p("dir")}, headers={"If-None-Match": "*", **TEXT}, content=b"x")
    assert res.status_code == 400 and res.json()["code"] == "is_a_directory"
    res = await c.put("/fs/write", params={"path": h.p("x.txt")}, headers={"If-Match": '"a", "b"', **TEXT}, content=b"x")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    # no path (the Node case sends a bare string body: supertest labels it application/x-www-form-urlencoded; httpx content= sends no type)
    res = await c.put("/fs/write", headers={"If-None-Match": "*", "Content-Type": "application/x-www-form-urlencoded"}, content=b"x")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


async def test_write_10_two_writers_one_wins(ctx):
    h = ctx.h
    await h.put("race.txt", "v1")
    c = ctx.client()
    e1 = await etag_of(c, h, "race.txt")

    def send(body):
        return c.put("/fs/write", params={"path": h.p("race.txt")}, headers={"If-Match": f'"{e1}"', **TEXT}, content=body)

    results = await asyncio.gather(send(b"writer-one"), send(b"writer-two-longer"))
    assert sorted(r.status_code for r in results) == [200, 412]


async def test_write_11_if_match_quoted_weak_or_bare(ctx):
    h = ctx.h
    await h.put("q.txt", "v1")
    c = ctx.client()
    etag = await etag_of(c, h, "q.txt")
    for i, form in enumerate([lambda e: f'"{e}"', lambda e: f'W/"{e}"', lambda e: e]):
        res = await c.put("/fs/write", params={"path": h.p("q.txt")}, headers={"If-Match": form(etag), **TEXT}, content=f"v{i}-{'x' * (i * 17 + 3)}".encode())
        assert res.status_code == 200, i
        etag = res.json()["etag"]


async def test_write_parents_a_write_or_an_upload_to_a_path_whose_parent_folders_are_missing_creates_them(ctx):
    h = ctx.h
    c = ctx.client()
    res = await c.put("/fs/write", params={"path": h.p("np/q/new.txt")}, headers={"If-None-Match": "*", **TEXT}, content=b"hello")
    assert res.status_code == 200
    assert await h.provider.read_file(h.p("np/q/new.txt")) == "hello"
    assert (await h.provider.stat(h.p("np/q"))).type == "directory"
    legacy = await c.post("/fs/upload", data={"path": h.p("up/r/legacy.txt")}, files={"file": ("legacy.txt", b"L")})
    assert legacy.status_code == 200
    assert await h.provider.read_file(h.p("up/r/legacy.txt")) == "L"
    rel = await c.post("/fs/upload", data={"path": h.p(), "relativePath": "nu/v/rel.txt"}, files={"file": ("rel.txt", b"R")})
    assert rel.status_code == 200
    assert await h.provider.read_file(h.p("nu/v/rel.txt")) == "R"
    # a failed If-Match creates nothing
    refused = await c.put("/fs/write", params={"path": h.p("zz/yy/f.txt")}, headers={"If-Match": '"nope"', **TEXT}, content=b"x")
    assert refused.status_code in (404, 412)
    assert not await h.provider.exists(h.p("zz"))
