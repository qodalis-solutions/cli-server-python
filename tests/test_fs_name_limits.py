"""A name the storage cannot hold: the OS storage answers 400 ``invalid_name`` (never 500) when the operating system refuses a name as
too long (``ENAMETOOLONG``: Linux counts 255 BYTES per name, macOS counts differently); the source stays and nothing is left behind.
The other storages keep accepting such names."""

from __future__ import annotations

import errno
import os
import shutil
from types import SimpleNamespace

import pytest
import pytest_asyncio

from tests.fs_contract_harness import WRITABLE_KINDS, app_for, make_harness

TEXT = {"Content-Type": "text/plain"}
CREATE = {"If-None-Match": "*", "Content-Type": "text/plain"}
ASCII_255 = "a" * 255
EMOJI_100 = "\U0001F600" * 100  # 400 bytes: refused by Linux, accepted by macOS
EMOJI_255 = "\U0001F600" * 255  # 1020 bytes: refused by both
MARK = "qdlong"  # a path with this segment is refused by the injected error


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def env(request):
    h = await make_harness(request.param)
    await h.put("src/a.txt", "a")
    await h.put("src/sub/b.txt", "b")
    await h.put("dst/.keep", "")
    await h.put("up/.keep", "")
    async with app_for(h).client() as c:
        yield SimpleNamespace(h=h, c=c, kind=request.param)
    h.cleanup()


@pytest_asyncio.fixture
async def os_env():
    h = await make_harness("os")
    await h.put("src/a.txt", "a")
    await h.put("src/sub/b.txt", "b")
    await h.put("dst/.keep", "")
    await h.put("up/.keep", "")
    os.mkdir(os.path.join(h.dir, MARK))  # a folder whose segment the injected error refuses, made before the injection
    async with app_for(h).client() as c:
        yield SimpleNamespace(h=h, c=c)
    h.cleanup()


def leftovers(h) -> list[str]:
    found = []
    for folder, _dirs, files in os.walk(h.dir):
        found += [os.path.join(folder, f) for f in files if f.endswith(".qdtmp")]
    return found


def row_of(res):
    return res.json()["results"][0]


# ----- (a) 255 ASCII characters work on every platform


async def test_a_255_ascii_name_is_accepted_by_every_creating_operation(env) -> None:
    h, c = env.h, env.c
    n = ASCII_255
    assert (await c.post("/fs/mkdir", json={"path": h.p(f"{n}-x"[:255])})).status_code == 200
    assert (await c.put("/fs/write", params={"path": h.p(f"dst/{n}")}, content=b"x", headers=CREATE)).status_code == 200
    assert (await c.post("/fs/rename", json={"path": h.p("src/a.txt"), "name": n})).status_code == 200
    moved = await c.post("/fs/move", json={"from": [h.p(f"src/{n}")], "to": h.p("up")})
    assert moved.status_code == 200, moved.text
    copied = await c.post("/fs/copy", json={"from": [h.p(f"up/{n}")], "to": h.p("src")})
    assert copied.status_code == 200, copied.text
    up = await c.post("/fs/upload", data={"path": h.p("up/f.txt")}, files={"file": ("f.txt", b"z")})
    assert up.status_code == 200
    # a 255-character file name through the multipart upload, and as a folder in a relativePath (missing folders are created)
    up_name = await c.post("/fs/upload", data={"path": h.p(f"up/{'u' * 255}")}, files={"file": ("f.txt", b"z")})
    assert up_name.status_code == 200, up_name.text
    up_folder = await c.post("/fs/upload", data={"path": h.p("up"), "conflict": "fail"}, files={"file": ("w" * 255, b"z")})
    assert up_folder.status_code == 200, up_folder.text
    up_rel = await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"{'d' * 255}/{'e' * 255}"}, files={"file": ("z.txt", b"z")})
    assert up_rel.status_code == 200, up_rel.text
    nested = await c.put("/fs/write", params={"path": h.p(f"new/{'m' * 255}/f.txt")}, content=b"x", headers=CREATE)
    assert nested.status_code == 200, nested.text


# ----- (b) a name of 100 emoji (400 bytes)


async def test_a_100_emoji_name_is_200_or_400_invalid_name_on_the_os_storage_and_200_elsewhere(env) -> None:
    h, c = env.h, env.c
    n = EMOJI_100
    answers = {
        "mkdir": await c.post("/fs/mkdir", json={"path": h.p(n)}),
        "write": await c.put("/fs/write", params={"path": h.p(f"dst/{n}")}, content=b"x", headers=CREATE),
        "rename": await c.post("/fs/rename", json={"path": h.p("src/a.txt"), "name": n}),
        "upload": await c.post("/fs/upload", data={"path": h.p(f"up/{n}")}, files={"file": ("f.txt", b"z")}),
        "upload-folder": await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"{n[:-1]}/z.txt"}, files={"file": ("z.txt", b"z")}),
        "missing-folders": await c.put("/fs/write", params={"path": h.p(f"new/{n}/f.txt")}, content=b"x", headers=CREATE),
    }
    for op, res in answers.items():
        if env.kind != "os":
            assert res.status_code == 200, (op, res.text)
            continue
        assert res.status_code in (200, 400), (op, res.status_code, res.text)
        if res.status_code == 400:
            body = res.json()
            code = body["code"] if "code" in body else row_of(res)["code"]
            assert code == "invalid_name", (op, body)
    if env.kind == "os":
        if answers["rename"].status_code == 400:
            assert os.path.exists(os.path.join(h.dir, "src", "a.txt"))
        if answers["missing-folders"].status_code == 400:
            assert not os.path.exists(os.path.join(h.dir, "new"))
        assert leftovers(h) == []


# ----- (c) the too-long case on every platform


async def test_255_four_byte_characters_are_refused_by_the_os_storage_with_400(os_env) -> None:
    """1020 bytes: refused by Linux (255 bytes per name) and by macOS alike."""
    h, c = os_env.h, os_env.c
    n = EMOJI_255
    for res in (
        await c.post("/fs/mkdir", json={"path": h.p(n)}),
        await c.post("/fs/mkdir", json={"path": h.p(f"{n}/in")}),
        await c.post("/fs/rename", json={"path": h.p("src/a.txt"), "name": n}),
        await c.put("/fs/write", params={"path": h.p(f"new/{n}/f.txt")}, content=b"x", headers=CREATE),
    ):
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "invalid_name"
    up = await c.post("/fs/upload", data={"path": h.p(f"up/{n}")}, files={"file": ("f.txt", b"z")})
    assert up.status_code == 400 and up.json()["code"] == "invalid_name"
    rel = await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"{n}/z.txt"}, files={"file": ("z.txt", b"z")})
    assert rel.status_code == 400 and row_of(rel)["code"] == "invalid_name"
    assert os.path.exists(os.path.join(h.dir, "src", "a.txt"))
    assert not os.path.exists(os.path.join(h.dir, "new"))
    assert leftovers(h) == []


def _refuse_marked_paths(monkeypatch) -> None:
    """Injects ``OSError(ENAMETOOLONG)`` at every file system call that creates a name when a path has the ``qdlong`` segment, so the
    400 path runs on every platform."""

    def hit(args) -> bool:
        return any(isinstance(a, (str, bytes, os.PathLike)) and MARK in os.fsdecode(a).split(os.sep) for a in args)

    def wrap(real):
        def guarded(*args, **kwargs):
            if hit(args[:2]):
                raise OSError(errno.ENAMETOOLONG, "File name too long", os.fsdecode(args[0]))
            return real(*args, **kwargs)
        return guarded

    for owner, attr in ((os, "open"), (os, "mkdir"), (os, "rename"), (os, "replace"), (shutil, "copy2"), (shutil, "move")):
        monkeypatch.setattr(owner, attr, wrap(getattr(owner, attr)))


async def test_a_too_long_name_is_400_invalid_name_for_every_operation_and_nothing_is_left(os_env, monkeypatch) -> None:
    h, c = os_env.h, os_env.c
    before = sorted(
        os.path.relpath(os.path.join(d, f), h.dir) for d, ds, fs in os.walk(h.dir) for f in [*fs, *[x + "/" for x in ds]]
    )
    _refuse_marked_paths(monkeypatch)
    target = h.p(MARK)

    results = {
        "mkdir": await c.post("/fs/mkdir", json={"path": h.p(f"{MARK}/inner")}),
        "mkdir-parents": await c.post("/fs/mkdir", json={"path": h.p(f"fresh/deeper/{MARK}")}),
        "write": await c.put("/fs/write", params={"path": h.p(f"{MARK}/f.txt")}, content=b"x", headers=CREATE),
        "write-missing-folders": await c.put("/fs/write", params={"path": h.p(f"fresh/{MARK}/f.txt")}, content=b"x", headers=CREATE),
        "rename": await c.post("/fs/rename", json={"path": h.p("src/a.txt"), "name": MARK}),
        "rename-folder": await c.post("/fs/rename", json={"path": h.p("src/sub"), "name": MARK}),
        "upload": await c.post("/fs/upload", data={"path": h.p(f"{MARK}/z.txt")}, files={"file": ("z.txt", b"z")}),
        "upload-relative": await c.post("/fs/upload", data={"path": h.p("up"), "relativePath": f"{MARK}/z.txt"}, files={"file": ("z.txt", b"z")}),
        "upload-relative-missing": await c.post(
            "/fs/upload", data={"path": h.p("up"), "relativePath": f"x/{MARK}/z.txt"}, files={"file": ("z.txt", b"z")}),
        "move": await c.post("/fs/move", json={"from": [h.p("src/a.txt")], "to": target}),
        "move-folder": await c.post("/fs/move", json={"from": [h.p("src/sub")], "to": target}),
        "copy": await c.post("/fs/copy", json={"from": [h.p("src/a.txt")], "to": target}),
        "copy-folder": await c.post("/fs/copy", json={"from": [h.p("src/sub")], "to": target}),
    }
    for op, res in results.items():
        assert res.status_code == 400, (op, res.status_code, res.text)
        body = res.json()
        code = body["code"] if "code" in body else row_of(res)["code"]
        message = body.get("error") if "code" in body else row_of(res)["error"]
        assert code == "invalid_name", (op, body)
        assert "does not take a name this long" in message, (op, message)

    after = sorted(
        os.path.relpath(os.path.join(d, f), h.dir) for d, ds, fs in os.walk(h.dir) for f in [*fs, *[x + "/" for x in ds]]
    )
    # the sources are as they were; the only difference is nothing: no destination, no created folder, no temporary file
    assert after == before
    assert open(os.path.join(h.dir, "src", "a.txt")).read() == "a"
    assert open(os.path.join(h.dir, "src", "sub", "b.txt")).read() == "b"
    assert leftovers(h) == []
