"""Contract cases of the filesystem API (``CONTRACT.md``): upload and zip, on every storage that can be written."""

from __future__ import annotations

import re

import pytest_asyncio

from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from tests.fs_contract_harness import ALL_BYTES, WRITABLE_KINDS, app_for, make_harness, multipart, read_zip

ETAG = re.compile(r"^[0-9A-Za-z._-]+$")


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def h(request):
    harness = await make_harness(request.param)
    yield harness
    harness.cleanup()


@pytest_asyncio.fixture
async def clients(h):
    """Makes a client of an app with the given options; closes them all afterwards."""
    opened = []

    def make(**options):
        client = app_for(h, FileSystemApiOptions(**options)).client()
        opened.append(client)
        return client

    yield make
    for client in opened:
        await client.aclose()


@pytest_asyncio.fixture
async def c(clients):
    return clients()


async def upload(client, fields, files):
    """POST /fs/upload with a hand-built multipart body (the supertest ``field``/``attach`` calls of the Node tests)."""
    body, headers = multipart(fields, files)
    return await client.post("/fs/upload", content=body, headers=headers)


async def download(client, path):
    res = await client.get("/fs/download", params={"path": path})
    assert res.status_code == 200
    return res.content


# ---------------------------------------------------------------------- upload


@pytest_asyncio.fixture
async def up(h):
    await h.provider.mkdir(h.p("up"), True)


async def test_up_1_the_form_of_before_one_file_path_is_the_files_own_path(h, c, up):
    """Replaces what is there, answers { path, size }."""
    await h.put("up/old.bin", "old")
    res = await upload(c, [("path", h.p("up/old.bin"))], [("file", ALL_BYTES, "ignored.bin")])
    assert res.status_code == 200
    assert res.json() == {"path": h.p("up/old.bin"), "size": 256}
    assert await download(c, h.p("up/old.bin")) == ALL_BYTES


async def test_up_2_several_files_into_a_folder_default_conflict_is_fail(h, c, up):
    files = [("file", b"one", "a.txt"), ("file", b"two", "b.txt")]
    first = await upload(c, [("path", h.p("up"))], files)
    assert first.status_code == 200
    results = first.json()["results"]
    assert [{k: v for k, v in r.items() if k != "etag"} for r in results] == [
        {"from": "a.txt", "path": h.p("up/a.txt"), "size": 3},
        {"from": "b.txt", "path": h.p("up/b.txt"), "size": 3},
    ]
    assert all(ETAG.match(r["etag"]) for r in results)
    again = await upload(c, [("path", h.p("up"))], files)
    assert again.status_code == 409
    assert [r["code"] for r in again.json()["results"]] == ["exists", "exists"]
    partial = await upload(c, [("path", h.p("up"))], [("file", b"x", "a.txt"), ("file", b"y", "c.txt")])
    assert partial.status_code == 200
    assert partial.json()["results"][0]["code"] == "exists"
    assert partial.json()["results"][1]["path"] == h.p("up/c.txt")
    assert await h.provider.read_file(h.p("up/a.txt")) == "one"


async def test_up_3_conflict_replace_overwrites_conflict_rename_adds_a_counter(h, c, up):
    await h.put("up/a.txt", "old")
    replaced = await upload(c, [("path", h.p("up")), ("conflict", "replace")], [("file", b"new", "a.txt")])
    assert replaced.status_code == 200
    assert replaced.json()["results"][0]["path"] == h.p("up/a.txt")
    assert await h.provider.read_file(h.p("up/a.txt")) == "new"
    renamed = await upload(c, [("path", h.p("up")), ("conflict", "rename")], [("file", b"third", "a.txt")])
    assert renamed.status_code == 200
    assert renamed.json()["results"][0]["from"] == "a.txt"
    assert renamed.json()["results"][0]["path"] == h.p("up/a (2).txt")
    assert await h.provider.read_file(h.p("up/a (2).txt")) == "third"
    assert await h.provider.read_file(h.p("up/a.txt")) == "new"


async def test_up_4_relative_path_creates_the_folders_each_segment_follows_the_name_rules(h, c, up):
    res = await upload(
        c,
        [("path", h.p("up")), ("relativePath", "pics/2026/a.png"), ("relativePath", "pics/b.png")],
        [("file", b"A", "a.png"), ("file", b"B", "b.png")],
    )
    assert res.status_code == 200
    results = res.json()["results"]
    assert [r["path"] for r in results] == [h.p("up/pics/2026/a.png"), h.p("up/pics/b.png")]
    assert results[0]["from"] == "pics/2026/a.png"
    assert await h.provider.read_file(h.p("up/pics/2026/a.png")) == "A"
    for bad in ["../x.png", "a/../x.png", "./x.png", "/abs/x.png", "a//x.png", "a/ b/x.png", "a/b./x.png", "a\\b.png", "dir/", "a/\u0000/x.png"]:
        r = await upload(c, [("path", h.p("up")), ("relativePath", bad)], [("file", b"z", "z.png")])
        assert r.status_code == 400, repr(bad)
        assert r.json()["results"][0]["code"] == "invalid_name", repr(bad)
    assert await h.provider.exists(h.p("x.png")) is False


async def test_up_5_relative_path_for_only_some_files_is_400_invalid_request(h, c, up):
    res = await upload(c, [("path", h.p("up")), ("relativePath", "a/x.png")], [("file", b"1", "x.png"), ("file", b"2", "y.png")])
    assert res.status_code == 400
    assert res.json()["code"] == "invalid_request"


async def test_up_6_too_many_files_400_a_file_over_the_limit_413_nothing_is_written(h, clients, up):
    many = await upload(
        clients(max_upload_files=2), [("path", h.p("up"))], [("file", b"1", "1.txt"), ("file", b"2", "2.txt"), ("file", b"3", "3.txt")],
    )
    assert many.status_code == 400
    assert many.json()["code"] == "too_many_files"
    big = await upload(clients(max_upload_bytes=4), [("path", h.p("up"))], [("file", b"ok", "ok.txt"), ("file", b"toolarge", "big.txt")])
    assert big.status_code == 413
    assert big.json()["code"] == "too_large"
    assert len(await h.provider.list(h.p("up"))) == 0


async def test_up_7_bad_requests(h, c, up):
    """Missing folder 404, a file as folder not_a_directory, a bad conflict, no path, no file, a name that breaks the rules."""
    await h.put("plain.txt", "p")
    x = [("file", b"x", "x.txt")]
    missing = await upload(c, [("path", h.p("nowhere")), ("conflict", "fail")], x)
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found"
    file = await upload(c, [("path", h.p("plain.txt")), ("conflict", "fail")], x)
    assert file.status_code == 400
    assert file.json()["code"] == "not_a_directory"
    merge = await upload(c, [("path", h.p("up")), ("conflict", "merge")], x)
    assert merge.status_code == 400
    assert merge.json()["code"] == "invalid_request"
    no_path = await upload(c, [], x)
    assert no_path.status_code == 400
    assert no_path.json()["code"] == "invalid_request"
    no_file = await upload(c, [("path", h.p("up")), ("conflict", "fail")], [])
    assert no_file.status_code == 400
    assert no_file.json()["code"] == "invalid_request"
    bad = await upload(c, [("path", h.p("up")), ("conflict", "fail")], [("file", b"x", "bad.")])
    assert bad.status_code == 400
    assert bad.json()["results"][0]["code"] == "invalid_name"


async def test_up_8_binary_content_is_stored_unchanged(h, c, up):
    res = await upload(c, [("path", h.p("up")), ("conflict", "fail")], [("file", ALL_BYTES, "all.bin")])
    assert res.status_code == 200
    assert await download(c, h.p("up/all.bin")) == ALL_BYTES
    assert (await h.provider.stat(h.p("up/all.bin"))).size == 256


# ---------------------------------------------------------------------- zip


@pytest_asyncio.fixture
async def zipped(h):
    await h.put("z/a.txt", "alpha")
    await h.put("z/bin.dat", ALL_BYTES)
    await h.put("z/dir/inner.txt", "inner")
    await h.put("z/dir/sub/deep.txt", "deep")
    await h.provider.mkdir(h.p("z/empty"), True)
    await h.put("other/x.txt", "x")


async def zip_of(clients, paths, options=None, name=None):
    body = {"paths": paths, **({"name": name} if name else {})}
    return await clients(**(options or {})).post("/fs/zip", json=body)


async def test_zip_1_streams_a_zip_with_entries_relative_to_their_common_folder(h, clients, zipped):
    res = await zip_of(clients, [h.p("z/a.txt"), h.p("z/bin.dat"), h.p("z/dir"), h.p("z/empty")])
    assert res.status_code == 200
    assert res.headers["content-type"] == "application/zip"
    assert res.headers["content-disposition"] == 'attachment; filename="files.zip"'
    files = read_zip(res.content)
    assert sorted(files) == ["a.txt", "bin.dat", "dir/", "dir/inner.txt", "dir/sub/", "dir/sub/deep.txt", "empty/"]
    assert files["a.txt"] == b"alpha"
    assert files["bin.dat"] == ALL_BYTES
    assert files["dir/sub/deep.txt"] == b"deep"
    assert files["empty/"] is None


async def test_zip_2_the_common_folder_is_the_closest_shared_one_and_name_is_validated(h, clients, zipped):
    res = await zip_of(clients, [h.p("z/dir/inner.txt"), h.p("z/dir/sub")])
    assert sorted(read_zip(res.content)) == ["inner.txt", "sub/", "sub/deep.txt"]
    res = await zip_of(clients, [h.p("z/dir/inner.txt"), h.p("other/x.txt")])
    assert sorted(read_zip(res.content)) == ["other/x.txt", "z/dir/inner.txt"]
    res = await zip_of(clients, [h.p("z/dir")])
    assert res.headers["content-disposition"] == 'attachment; filename="dir.zip"'
    assert sorted(read_zip(res.content)) == ["dir/", "dir/inner.txt", "dir/sub/", "dir/sub/deep.txt"]
    res = await zip_of(clients, [h.p("z/a.txt")], name="my archive")
    assert res.headers["content-disposition"] == 'attachment; filename="my archive.zip"'
    res = await zip_of(clients, [h.p("z/a.txt")], name="named.ZIP")
    assert res.headers["content-disposition"] == 'attachment; filename="named.ZIP"'


async def test_zip_3_more_than_the_limits_is_413_too_large_as_json_before_any_zip_byte(h, clients, zipped):
    entries = await zip_of(clients, [h.p("z")], {"max_zip_entries": 3})
    assert entries.status_code == 413
    assert "json" in entries.headers["content-type"]
    assert entries.json()["code"] == "too_large"
    assert entries.json()["limit"] == 3
    size = await zip_of(clients, [h.p("z")], {"max_zip_bytes": 100})
    assert size.status_code == 413
    assert size.json()["code"] == "too_large"
    assert size.json()["limit"] == 100
    assert (await zip_of(clients, [h.p("z/a.txt")], {"max_zip_entries": 1, "max_zip_bytes": 5})).status_code == 200


async def test_zip_4_bad_input(h, clients, zipped):
    """No paths 400, a missing path 404, a bad name 400 invalid_name, the root 400."""
    assert (await zip_of(clients, [])).status_code == 400
    assert (await zip_of(clients, [h.p("z/missing")])).status_code == 404
    bad = await zip_of(clients, [h.p("z/a.txt")], name="bad/name")
    assert bad.status_code == 400
    assert bad.json()["code"] == "invalid_name"
    assert (await zip_of(clients, ["/"])).status_code == 400
