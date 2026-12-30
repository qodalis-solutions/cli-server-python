"""Contract cases of the filesystem API (``CONTRACT.md``) that only the OS storage has: paths outside the root and symbolic links."""

from __future__ import annotations

import os

import pytest
import pytest_asyncio

from tests.fs_contract_harness import app_for, make_harness, read_zip


@pytest_asyncio.fixture
async def h():
    harness = await make_harness("os")
    yield harness
    harness.cleanup()


@pytest_asyncio.fixture
async def c(h):
    async with app_for(h).client() as client:
        yield client


@pytest.fixture
def outside(h):
    folder = os.path.join(os.path.dirname(h.dir), "outside")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "secret.txt"), "w") as f:
        f.write("secret")
    return folder


async def test_fs_1_every_route_refuses_what_the_storage_refuses(h, c, outside):
    """A path outside the storage is 403 forbidden, not a crash."""
    secret = os.path.join(outside, "secret.txt")
    assert (await c.get("/fs/cat", params={"path": secret})).status_code == 403
    assert (await c.get("/fs/stat", params={"path": secret})).status_code == 403
    assert (await c.get("/fs/download", params={"path": secret})).status_code == 403
    write = await c.put("/fs/write", params={"path": os.path.join(outside, "new.txt")}, content=b"x", headers={"If-None-Match": "*"})
    assert write.status_code == 403
    assert (await c.post("/fs/rename", json={"path": secret, "name": "x"})).status_code == 403
    assert (await c.post("/fs/move", json={"from": [secret], "to": h.p()})).status_code == 403
    assert (await c.post("/fs/copy", json={"from": [secret], "to": h.p()})).status_code == 403
    assert (await c.post("/fs/zip", json={"paths": [secret]})).status_code == 403
    assert (await c.get("/fs/search", params={"path": outside, "q": "secret"})).status_code == 403
    assert (await c.request("DELETE", "/fs/rm", params={"path": secret})).status_code == 403
    assert os.path.exists(secret)
    # `..` is resolved by the storage before its check
    assert (await c.get("/fs/cat", params={"path": f"{h.p()}/../outside/secret.txt"})).status_code == 400  # a . or .. segment is refused before the storage


@pytest_asyncio.fixture
async def links(h):
    """The symbolic-links setup: a folder outside the root with a secret, and links to it (and one to a folder inside) in the root."""
    outside = os.path.join(os.path.dirname(h.dir), "outside")
    os.makedirs(outside, exist_ok=True)
    with open(os.path.join(outside, "secret.txt"), "w") as f:
        f.write("top secret")
    await h.put("inside/real.txt", "real")
    await h.put("inside/target/t.txt", "t")
    os.symlink(os.path.join(outside, "secret.txt"), os.path.join(h.dir, "inside", "link-file"))
    os.symlink(outside, os.path.join(h.dir, "inside", "link-dir"))
    os.symlink(os.path.join(h.dir, "inside", "target"), os.path.join(h.dir, "inside", "link-inner"))


async def test_sym_1_ls_marks_a_link_reading_through_a_link_that_leaves_the_root_is_403(h, c, links):
    res = await c.get("/fs/ls", params={"path": h.p("inside")})
    assert res.status_code == 200
    names = sorted(e["name"] for e in res.json()["entries"] if e.get("symlink"))
    assert names == ["link-dir", "link-file", "link-inner"]
    assert (await c.get("/fs/cat", params={"path": h.p("inside/link-file")})).status_code == 403
    assert (await c.get("/fs/ls", params={"path": h.p("inside/link-dir")})).status_code == 403


async def test_sym_2_zip_leaves_links_out_selecting_a_link_is_400_invalid_target(h, c, links):
    res = await c.post("/fs/zip", json={"paths": [h.p("inside")]})
    assert res.status_code == 200
    files = read_zip(res.content)
    assert sorted(files) == ["inside/", "inside/real.txt", "inside/target/", "inside/target/t.txt"]
    assert not any(v == b"top secret" for v in files.values())
    link = await c.post("/fs/zip", json={"paths": [h.p("inside/link-file")]})
    assert link.status_code == 400
    assert link.json()["code"] == "invalid_target"


async def test_sym_3_search_does_not_walk_into_a_linked_folder(h, c, links):
    res = await c.get("/fs/search", params={"path": h.p(), "q": "secret"})
    assert res.status_code == 200
    assert res.json()["total"] == 0
    t = await c.get("/fs/search", params={"path": h.p(), "q": "t.txt"})
    assert t.status_code == 200
    assert [e["path"] for e in t.json()["items"]] == [h.p("inside/target/t.txt")]
