"""The name rule on every route that takes a name: U+0000-001F and U+007F-009F are refused with 400 invalid_name (Node twin:
``fs-names.test.ts``)."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest
import pytest_asyncio

from .fs_contract_harness import app_for, make_harness, multipart

CONTROL_CHARS = [*range(0x20), *range(0x7F, 0xA0)]


def label(code: int) -> str:
    return f"U+{code:04X}"


@pytest_asyncio.fixture(params=["in-memory", "os"])
async def env(request):
    h = await make_harness(request.param)
    await h.put("keep/a.txt", "a")
    await h.put("up/.keep", "")
    async with app_for(h).client() as c:
        yield SimpleNamespace(h=h, c=c)
    h.cleanup()


@pytest.mark.parametrize("code", CONTROL_CHARS, ids=[label(c) for c in CONTROL_CHARS])
async def test_control_char_is_refused_by_mkdir_write_rename_upload_and_zip(env, code) -> None:
    h, c = env.h, env.c
    ch = chr(code)
    bad = f"bad{ch}name"
    mk = await c.post("/fs/mkdir", json={"path": h.p(bad)})
    assert mk.status_code == 400
    assert mk.json()["code"] == "invalid_name"
    # an intermediate segment that would be created is checked too
    nested = await c.post("/fs/mkdir", json={"path": h.p(f"{bad}/inner")})
    assert (nested.status_code, nested.json()["code"]) == (400, "invalid_name")

    put = await c.put("/fs/write", params={"path": h.p(bad)}, content=b"x", headers={"If-None-Match": "*", "Content-Type": "text/plain"})
    assert (put.status_code, put.json()["code"]) == (400, "invalid_name")

    rename = await c.post("/fs/rename", json={"path": h.p("keep/a.txt"), "name": bad})
    assert (rename.status_code, rename.json()["code"]) == (400, "invalid_name")

    single = await c.post("/fs/upload", data={"path": h.p(bad)}, files={"file": ("z.txt", b"z")})
    assert (single.status_code, single.json()["code"]) == (400, "invalid_name")
    via_relative = await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"dir/{bad}"}, files={"file": ("z.txt", b"z")})
    assert via_relative.status_code == 400
    assert via_relative.json()["results"][0]["code"] == "invalid_name"
    via_folder = await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"{bad}/z.txt"}, files={"file": ("z.txt", b"z")})
    assert via_folder.status_code == 400
    assert via_folder.json()["results"][0]["code"] == "invalid_name"

    zip_res = await c.post("/fs/zip", json={"paths": [h.p("keep/a.txt")], "name": bad})
    assert zip_res.status_code == 400

    # nothing was created
    assert [e.name for e in await h.provider.list(h.p("keep"))] == ["a.txt"]
    assert [e.name for e in await h.provider.list(h.p("up"))] == [".keep"]


async def test_a_multipart_file_name_with_a_control_character_is_refused(env) -> None:
    h, c = env.h, env.c
    # Node skips LF, CR, quote and NUL (the transport cannot carry them in a header); the raw character reaches the server here
    for code in [x for x in CONTROL_CHARS if x not in (0x0A, 0x0D, 0x22, 0x00)]:
        name = f"f{chr(code)}.txt"
        body, headers = multipart([("path", h.p("up")), ("conflict", "fail")], [("file", b"z", name)])
        res = await c.post("/fs/upload", content=body, headers=headers)
        stored = [e.name for e in await h.provider.list(h.p("up")) if e.name != ".keep"]
        if res.status_code == 200:
            # either the transport stripped the character and the stored name is clean
            assert all(not re.search("[\u0000-\u001f\u007f-\u009f]", n) for n in stored), label(code)
            for n in stored:
                await h.provider.remove(h.p(f"up/{n}"))
        else:
            data = res.json()
            first = (data.get("results") or [{}])[0]
            assert first.get("code", data.get("code")) == "invalid_name", label(code)
            assert stored == [], label(code)


@pytest.mark.parametrize("name", ["a b.txt", "a\u00a0b.txt", "ünï.txt", "日本語.txt", "emoji-😀.txt"])
async def test_the_neighbours_of_the_ranges_are_fine(env, name) -> None:
    h, c = env.h, env.c
    res = await c.put("/fs/write", params={"path": h.p(name)}, content=b"x", headers={"If-None-Match": "*", "Content-Type": "text/plain"})
    assert res.status_code == 200, name


@pytest.mark.parametrize("op", ["move", "copy"])
async def test_moving_or_copying_into_a_folder_that_is_not_there_is_404_and_creates_nothing(env, op) -> None:
    h, c = env.h, env.c
    res = await c.post(f"/fs/{op}", json={"from": [h.p("keep/a.txt")], "to": h.p("bad\u0001dir")})
    assert res.status_code == 404, op
    assert await h.provider.exists(h.p("bad\u0001dir")) is False
