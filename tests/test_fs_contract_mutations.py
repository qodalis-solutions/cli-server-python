"""Contract cases of the filesystem API (``CONTRACT.md``): mkdir, rename, move, copy and rm, on every storage that can be written."""

from __future__ import annotations

import pytest
import pytest_asyncio

from tests.fs_contract_harness import WRITABLE_KINDS, app_for, make_harness


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def h(request):
    harness = await make_harness(request.param)
    yield harness
    harness.cleanup()


@pytest_asyncio.fixture
async def c(h):
    async with app_for(h).client() as client:
        yield client


# ---------------------------------------------------------------------- mkdir


async def test_mkdir_1_creates_folders_and_parents_and_answers_path_a_bad_final_name_is_400_invalid_name(h, c):
    res = await c.post("/fs/mkdir", json={"path": h.p("a/b/c")})
    assert res.status_code == 200
    assert res.json() == {"path": h.p("a/b/c")}
    assert (await h.provider.stat(h.p("a/b/c"))).type == "directory"
    bad = await c.post("/fs/mkdir", json={"path": h.p("x/bad.")})
    assert bad.status_code == 400 and bad.json()["code"] == "invalid_name"
    empty = await c.post("/fs/mkdir", json={})
    assert empty.status_code == 400 and empty.json()["code"] == "invalid_request"


# ---------------------------------------------------------------------- rename


async def test_rename_1_gives_a_file_or_folder_a_new_name_in_the_same_folder(h, c):
    await h.put("docs/a.txt", "a")
    await h.put("docs/sub/x.txt", "x")
    file = await c.post("/fs/rename", json={"path": h.p("docs/a.txt"), "name": "b.txt"})
    assert file.status_code == 200
    assert file.json() == {"path": h.p("docs/b.txt")}
    assert await h.provider.exists(h.p("docs/a.txt")) is False
    assert await h.provider.read_file(h.p("docs/b.txt")) == "a"
    assert (await c.post("/fs/rename", json={"path": h.p("docs/sub"), "name": "renamed"})).status_code == 200
    assert await h.provider.read_file(h.p("docs/renamed/x.txt")) == "x"
    # the same name is a no-op
    assert (await c.post("/fs/rename", json={"path": h.p("docs/b.txt"), "name": "b.txt"})).status_code == 200


async def test_rename_2_a_taken_name_is_409_exists_a_missing_path_404(h, c):
    await h.put("a.txt", "a")
    await h.put("b.txt", "b")
    res = await c.post("/fs/rename", json={"path": h.p("a.txt"), "name": "b.txt"})
    assert res.status_code == 409
    assert res.json()["code"] == "exists"
    assert await h.provider.read_file(h.p("b.txt")) == "b"
    missing = await c.post("/fs/rename", json={"path": h.p("zzz"), "name": "q"})
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found"


BAD_NAMES = ["", ".", "..", "a/b", "a\\b", "a\u0000b", "a\u0007b", "a\nb", "a\u007fb", " lead", "trail ", "dot.", "x" * 256, "😀" * 256]


async def test_rename_3_the_name_rules(h, c):
    """1-255 code points, no / \\ NUL or control, not . or .., no leading or trailing space, no trailing dot."""
    await h.put("a.txt", "a")
    for name in BAD_NAMES:
        res = await c.post("/fs/rename", json={"path": h.p("a.txt"), "name": name})
        assert res.status_code == 400, repr(name)
        assert res.json()["code"] == "invalid_name", repr(name)
    missing = await c.post("/fs/rename", json={"path": h.p("a.txt")})
    assert missing.status_code == 400
    assert missing.json()["code"] == "invalid_request"
    for name in ["x" * 255, "😀" * 100, "with space.txt", ".dotfile", "ünï.txt"]:
        res = await c.post("/fs/rename", json={"path": h.p("a.txt"), "name": name})
        if h.kind == "os" and name == "😀" * 100 and res.status_code == 400:
            # Linux holds 255 BYTES per name (400 here); macOS accepts it: the source stays either way
            assert res.json()["code"] == "invalid_name"
            assert await h.provider.exists(h.p("a.txt"))
            continue
        assert res.status_code == 200, name
        back = await c.post("/fs/rename", json={"path": f"{h.p()}/{name}".replace("//", "/"), "name": "a.txt"})
        assert back.status_code == 200, name


# ---------------------------------------------------------------------- move


@pytest_asyncio.fixture
async def moves(h):
    await h.put("src/a.txt", "a")
    await h.put("src/b.txt", "b")
    await h.put("src/folder/inner.txt", "inner")
    await h.put("dest/keep.txt", "k")


async def test_move_1_moves_files_and_folders_into_a_folder_with_per_item_results(h, c, moves):
    res = await c.post("/fs/move", json={"from": [h.p("src/a.txt"), h.p("src/folder")], "to": h.p("dest")})
    assert res.status_code == 200
    assert res.json()["results"] == [
        {"from": h.p("src/a.txt"), "path": h.p("dest/a.txt")},
        {"from": h.p("src/folder"), "path": h.p("dest/folder")},
    ]
    assert await h.provider.exists(h.p("src/a.txt")) is False
    assert await h.provider.read_file(h.p("dest/folder/inner.txt")) == "inner"
    assert await h.provider.read_file(h.p("dest/a.txt")) == "a"


async def test_move_2_some_failing_is_200_with_the_error_on_the_item_all_failing_the_first_errors_status(h, c, moves):
    some = await c.post("/fs/move", json={"from": [h.p("src/nope.txt"), h.p("src/b.txt")], "to": h.p("dest")})
    assert some.status_code == 200
    results = some.json()["results"]
    assert results[0]["from"] == h.p("src/nope.txt")
    assert results[0]["code"] == "not_found"
    assert isinstance(results[0]["error"], str)
    assert results[1] == {"from": h.p("src/b.txt"), "path": h.p("dest/b.txt")}
    none = await c.post("/fs/move", json={"from": [h.p("src/nope.txt"), h.p("src/nope2.txt")], "to": h.p("dest")})
    assert none.status_code == 404
    assert [r["code"] for r in none.json()["results"]] == ["not_found", "not_found"]


async def test_move_3_a_folder_into_itself_or_below_itself_is_invalid_target(h, c, moves):
    itself = await c.post("/fs/move", json={"from": [h.p("src/folder")], "to": h.p("src/folder")})
    assert itself.status_code == 400
    assert itself.json()["results"][0]["code"] == "invalid_target"
    await h.put("src/folder/deep/x", "x")
    below = await c.post("/fs/move", json={"from": [h.p("src/folder")], "to": h.p("src/folder/deep")})
    assert below.status_code == 400
    assert below.json()["results"][0]["code"] == "invalid_target"
    assert await h.provider.exists(h.p("src/folder/inner.txt")) is True


async def test_move_4_a_name_clash_is_409_exists_overwrite_replaces_the_same_folder_is_a_noop(h, c, moves):
    await h.put("dest/a.txt", "old")
    clash = await c.post("/fs/move", json={"from": [h.p("src/a.txt")], "to": h.p("dest")})
    assert clash.status_code == 409
    assert clash.json()["results"][0]["code"] == "exists"
    assert await h.provider.read_file(h.p("dest/a.txt")) == "old"
    over = await c.post("/fs/move", json={"from": [h.p("src/a.txt")], "to": h.p("dest"), "overwrite": True})
    assert over.status_code == 200
    assert await h.provider.read_file(h.p("dest/a.txt")) == "a"
    assert await h.provider.exists(h.p("src/a.txt")) is False
    same = await c.post("/fs/move", json={"from": [h.p("src/b.txt")], "to": h.p("src")})
    assert same.status_code == 200
    assert same.json()["results"][0] == {"from": h.p("src/b.txt"), "path": h.p("src/b.txt")}
    assert await h.provider.read_file(h.p("src/b.txt")) == "b"


async def test_move_5_missing_target_404_file_as_target_not_a_directory_bad_body_invalid_request(h, c, moves):
    missing = await c.post("/fs/move", json={"from": [h.p("src/a.txt")], "to": h.p("nowhere")})
    assert missing.status_code == 404
    assert missing.json()["code"] == "not_found"
    file = await c.post("/fs/move", json={"from": [h.p("src/a.txt")], "to": h.p("src/b.txt")})
    assert file.status_code == 400
    assert file.json()["code"] == "not_a_directory"
    bodies = [{}, {"from": [], "to": h.p("dest")}, {"from": "x", "to": h.p("dest")}, {"from": [h.p("src/a.txt")]}, {"from": [1], "to": h.p("dest")}]
    for body in bodies:
        res = await c.post("/fs/move", json=body)
        assert res.status_code == 400, body
        assert res.json()["code"] == "invalid_request", body


# ---------------------------------------------------------------------- copy


@pytest_asyncio.fixture
async def copies(h):
    await h.put("src/a.txt", "a")
    await h.put("src/.env", "e")
    await h.put("src/docs/inner.txt", "inner")


async def test_copy_1_copies_files_and_folders_into_a_folder_and_keeps_the_source(h, c, copies):
    await h.provider.mkdir(h.p("dest"), True)
    res = await c.post("/fs/copy", json={"from": [h.p("src/a.txt"), h.p("src/docs")], "to": h.p("dest")})
    assert res.status_code == 200
    assert res.json()["results"] == [
        {"from": h.p("src/a.txt"), "path": h.p("dest/a.txt")},
        {"from": h.p("src/docs"), "path": h.p("dest/docs")},
    ]
    assert await h.provider.read_file(h.p("src/a.txt")) == "a"
    assert await h.provider.read_file(h.p("dest/docs/inner.txt")) == "inner"


async def test_copy_2_a_name_clash_without_overwrite_gets_a_counter(h, c, copies):
    """" (2)", " (3)" before the extension (folders: after the name; a leading dot is no extension)."""
    await h.provider.mkdir(h.p("src"), True)

    async def twice(item: str) -> list[str]:
        paths = []
        for _ in range(2):
            res = await c.post("/fs/copy", json={"from": [item], "to": h.p("src")})
            assert res.status_code == 200
            paths.append(res.json()["results"][0]["path"])
        return paths

    assert await twice(h.p("src/a.txt")) == [h.p("src/a (2).txt"), h.p("src/a (3).txt")]
    assert await twice(h.p("src/docs")) == [h.p("src/docs (2)"), h.p("src/docs (3)")]
    assert await twice(h.p("src/.env")) == [h.p("src/.env (2)"), h.p("src/.env (3)")]
    assert await h.provider.read_file(h.p("src/a (3).txt")) == "a"


async def test_copy_3_overwrite_replaces_the_file_at_the_destination(h, c, copies):
    await h.put("dest/a.txt", "old")
    res = await c.post("/fs/copy", json={"from": [h.p("src/a.txt")], "to": h.p("dest"), "overwrite": True})
    assert res.status_code == 200
    assert res.json()["results"][0]["path"] == h.p("dest/a.txt")
    assert await h.provider.read_file(h.p("dest/a.txt")) == "a"


async def test_copy_4_a_folder_into_itself_or_below_itself_is_invalid_target_a_missing_source_is_404(h, c, copies):
    a = await c.post("/fs/copy", json={"from": [h.p("src/docs")], "to": h.p("src/docs")})
    assert a.status_code == 400
    assert a.json()["results"][0]["code"] == "invalid_target"
    b = await c.post("/fs/copy", json={"from": [h.p("src")], "to": h.p("src/docs")})
    assert b.status_code == 400
    assert b.json()["results"][0]["code"] == "invalid_target"
    m = await c.post("/fs/copy", json={"from": [h.p("nope")], "to": h.p("src")})
    assert m.status_code == 404
    assert m.json()["results"][0]["code"] == "not_found"


# ---------------------------------------------------------------------- rm


@pytest_asyncio.fixture
async def removals(h):
    await h.put("d/a.txt", "a")
    await h.put("d/sub/b.txt", "b")
    await h.put("solo.txt", "s")


async def test_rm_1_delete_rm_deletes_a_file_or_a_whole_folder_and_answers_deleted(h, c, removals):
    one = await c.delete("/fs/rm", params={"path": h.p("solo.txt")})
    assert one.status_code == 200
    assert one.json() == {"deleted": h.p("solo.txt")}
    assert (await c.delete("/fs/rm", params={"path": h.p("d")})).status_code == 200
    assert await h.provider.exists(h.p("d")) is False
    again = await c.delete("/fs/rm", params={"path": h.p("d")})
    assert again.status_code == 404
    assert again.json()["code"] == "not_found"
    none = await c.delete("/fs/rm")
    assert none.status_code == 400
    assert none.json()["code"] == "invalid_request"


async def test_rm_2_recursive_0_refuses_a_folder_with_content(h, c, removals):
    res = await c.delete("/fs/rm", params={"path": h.p("d"), "recursive": 0})
    assert res.status_code == 400
    assert res.json()["code"] == "is_a_directory"
    assert await h.provider.exists(h.p("d/a.txt")) is True


async def test_rm_3_post_rm_deletes_several_with_per_item_results(h, c, removals):
    some = await c.post("/fs/rm", json={"paths": [h.p("solo.txt"), h.p("nope"), h.p("d")]})
    assert some.status_code == 200
    results = some.json()["results"]
    assert results[0] == {"from": h.p("solo.txt"), "path": h.p("solo.txt"), "deleted": True}
    assert results[1]["from"] == h.p("nope")
    assert results[1]["code"] == "not_found"
    assert results[2]["deleted"] is True
    assert await h.provider.exists(h.p("d")) is False
    assert (await c.post("/fs/rm", json={"paths": [h.p("nope")]})).status_code == 404
    assert (await c.post("/fs/rm", json={"paths": []})).status_code == 400
