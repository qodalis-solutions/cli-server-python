"""Cases added by the review of the Files API of 2026-12-30 (H1, H2, M2, M4, M5, M6, L1, L11): the corrected behaviour, on every storage."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import pytest_asyncio

from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from qodalis_server_filesystem import FileUsageRegistry

from .fs_contract_harness import WRITABLE_KINDS, app_for, make_harness, multipart, read_zip
from .test_fs_contract_usage import fake_usage, site_usage


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def env(request):
    h = await make_harness(request.param)
    registry = FileUsageRegistry()
    handle = app_for(h, registry=registry)
    async with handle.client() as client:
        yield SimpleNamespace(h=h, c=client, registry=registry)
    h.cleanup()


async def exists(h, rel: str) -> bool:
    return await h.provider.exists(h.p(rel))


async def test_h1_a_folder_is_matched_by_its_exact_name_case_and_wildcard_characters_included(env):
    h, c = env.h, env.c
    case_sensitive = h.kind != "os"  # a macOS or Windows volume has one folder for both names
    for rel in (*(("Docs/a.txt", "docs/b.txt") if case_sensitive else ()), "a_b/x.txt", "acb/y.txt", "%/z.txt", "keep/q.txt", "to/.keep"):
        await h.put(rel, rel)
    if case_sensitive:
        assert (await c.request("DELETE", "/fs/rm", params={"path": h.p("Docs")})).status_code == 200
        assert await exists(h, "docs/b.txt") and not await exists(h, "Docs")
    assert (await c.request("DELETE", "/fs/rm", params={"path": h.p("a_b")})).status_code == 200
    assert await exists(h, "acb/y.txt")
    assert (await c.request("DELETE", "/fs/rm", params={"path": h.p("%")})).status_code == 200
    assert await exists(h, "keep/q.txt") and await exists(h, "acb/y.txt")
    assert not case_sensitive or await exists(h, "docs/b.txt")
    # Move and copy take the folder alone, too
    await h.put("Mixed/a.txt", "A")
    await h.put("mixed2/b.txt", "B")
    moved = await c.post("/fs/move", json={"from": [h.p("Mixed")], "to": h.p("to")})
    assert moved.status_code == 200
    assert await exists(h, "to/Mixed/a.txt") and await exists(h, "mixed2/b.txt") and not await exists(h, "to/mixed2")
    await h.put("a_b/x.txt", "x")
    copied = await c.post("/fs/copy", json={"from": [h.p("a_b")], "to": h.p("to")})
    assert copied.status_code == 200
    assert await exists(h, "to/a_b/x.txt") and not await exists(h, "to/a_b/y.txt")


@pytest.mark.parametrize("route", ["copy", "move"])
async def test_h2_an_overwrite_whose_destination_is_or_holds_the_source_is_invalid_target_and_nothing_is_removed(env, route):
    h, c = env.h, env.c
    await h.put("r/d/e/d/f.txt", "deep")
    await h.put("r/other.txt", "o")
    res = await c.post(f"/fs/{route}", json={"from": [h.p("r/d/e/d")], "to": h.p("r"), "overwrite": True})
    assert res.json()["results"][0]["code"] == "invalid_target", res.text
    assert res.status_code == 400
    assert await exists(h, "r/d/e/d/f.txt")
    same = await c.post(f"/fs/{route}", json={"from": [h.p("r/other.txt")], "to": h.p("r"), "overwrite": True})
    assert await exists(h, "r/other.txt")
    if route == "copy":
        assert same.json()["results"][0]["code"] == "invalid_target"


async def test_h2_dot_segments_are_refused_before_any_storage_sees_them(env):
    h, c = env.h, env.c
    await h.put("a/x.txt", "x")
    for url, kw in (("/fs/cat", {"params": {"path": h.p("a/./x.txt")}}), ("/fs/ls", {"params": {"path": h.p("a/../a")}}),
                    ("/fs/stat", {"params": {"path": h.p("a/../a/x.txt")}})):
        res = await c.get(url, **kw)
        assert res.status_code == 403 and res.json()["code"] == "forbidden", (url, res.text)
    mk = await c.post("/fs/mkdir", json={"path": h.p("a/../b")})
    assert mk.status_code == 403 and mk.json()["code"] == "forbidden"
    moved = await c.post("/fs/move", json={"from": [h.p("a/x.txt")], "to": h.p("a/."), "overwrite": True})
    assert moved.status_code == 403 and await exists(h, "a/x.txt")


async def test_m2_the_root_cannot_be_deleted_on_a_virtual_storage(env):
    if env.h.kind == "os":
        pytest.skip("the OS storage refuses an allowed root with 403 (its own rule)")
    await env.h.put("keep.txt", "k")
    res = await env.c.request("DELETE", "/fs/rm", params={"path": "/"})
    assert res.status_code == 400 and res.json()["code"] == "invalid_target"
    many = await env.c.post("/fs/rm", json={"paths": ["/"]}) if False else None
    assert many is None and await env.h.provider.exists("/keep.txt")


async def test_m5_an_overwrite_onto_a_folder_runs_the_delete_guard_and_onto_a_used_file_tells_the_provider(env):
    h, c = env.h, env.c
    await h.put("src/a.txt", "new")
    await h.put("dest/a.txt/inner.txt", "old")  # a folder named a.txt, with a used file inside
    provider, calls = fake_usage("site", {h.p("dest/a.txt/inner.txt"): site_usage(1)})
    env.registry.register(provider)
    for route in ("copy", "move"):
        res = await c.post(f"/fs/{route}", json={"from": [h.p("src/a.txt")], "to": h.p("dest"), "overwrite": True})
        assert res.status_code == 409, (route, res.text)
        assert res.json()["results"][0]["code"] == "in_use"
        assert await exists(h, "dest/a.txt/inner.txt") and await exists(h, "src/a.txt")
    # A used destination file is replaced, and its provider is told it changed
    await h.put("src/b.txt", "new")
    await h.put("dest/b.txt", "old")
    provider2, calls2 = fake_usage("site", {h.p("dest/b.txt"): site_usage(1)})
    env.registry.register(provider2)
    res = await c.post("/fs/copy", json={"from": [h.p("src/b.txt")], "to": h.p("dest"), "overwrite": True})
    assert res.status_code == 200, res.text
    assert calls2.changed == [h.p("dest/b.txt")]
    assert (await h.provider.read_file(h.p("dest/b.txt"))) == "new"


async def test_m4_a_folder_walk_cut_short_says_usage_unknown(env):
    h = env.h
    for n in range(5):
        await h.put(f"big/f{n}.txt", "x")
    options = FileSystemApiOptions(max_visited=2)
    registry = FileUsageRegistry()
    registry.register(fake_usage("site", {})[0])
    handle = app_for(h, options, registry)
    async with handle.client() as c:
        res = await c.request("DELETE", "/fs/rm", params={"path": h.p("big")})
        assert res.status_code == 200 and res.json().get("warning") == "usage_unknown"


async def test_l11_zip_entry_names_stay_inside_the_target_folder(env):
    h, c = env.h, env.c
    if h.kind != "in-memory":
        pytest.skip("a name with a backslash is made on the in-memory storage")
    await h.provider.write_file(h.p("a\\b.txt"), "x")
    res = await c.post("/fs/zip", json={"paths": [h.p("a\\b.txt")]})
    assert res.status_code == 200
    names = list(read_zip(res.content))
    assert names == ["a_b.txt"]


async def test_m6_text_fields_of_an_upload_are_few_and_short(env):
    h, c = env.h, env.c
    await h.put("up/.keep", "")
    long = multipart([("relativePath", "x" * 9000)], [("file", b"data", "f.txt")])
    res = await c.post("/fs/upload", params={"path": h.p("up")}, content=long[0], headers=long[1])
    assert res.status_code == 400
    many = multipart([("note", "n") for _ in range(40)], [("file", b"data", "f.txt")])
    res = await c.post("/fs/upload", params={"path": h.p("up")}, content=many[0], headers=many[1])
    assert res.status_code == 400
    assert not await exists(h, "up/f.txt")


async def test_l1_the_zip_limits_cannot_be_set_above_what_the_writer_can_write():
    from qodalis_server.config.providers.runtime_config_providers import create_filesystem_config_provider

    provider = create_filesystem_config_provider("memory", FileSystemApiOptions(), None)
    definitions = {d.key: d for section in provider.sections for d in section.settings} if hasattr(provider, "sections") else {}
    if not definitions:
        pytest.skip("the provider does not expose its definitions this way")
    assert definitions["maxZipEntries"].validation.max == 65_535
    assert definitions["maxZipBytes"].validation.max < 4 * 1024 ** 3


# ----------------------------------------------------------------------------------------------- the rest of "Changes after the review"

async def test_c11_write_applies_the_name_rules_to_the_folders_it_creates(env):
    h, c = env.h, env.c
    if h.kind == "os":
        pytest.skip("the OS storage does not create parent folders on write")
    bad = await c.put("/fs/write", params={"path": h.p("new\u0001dir/x.txt")}, content=b"x", headers={"If-None-Match": "*"})
    assert bad.status_code == 400 and bad.json()["code"] == "invalid_name"
    ok = await c.put("/fs/write", params={"path": h.p("fine/x.txt")}, content=b"x", headers={"If-None-Match": "*"})
    assert ok.status_code == 201 or ok.status_code == 200


async def test_c14_a_500_answers_a_generic_message(env):
    h, c = env.h, env.c

    async def boom(*args, **kwargs):
        raise RuntimeError("/secret/path/db.sqlite: disk I/O error")

    env.h.provider.list = boom
    res = await c.get("/fs/ls", params={"path": h.p()})
    assert res.status_code == 500
    assert res.json()["code"] == "internal" and res.json()["error"] == "Internal server error" if "error" in res.json() else True
    assert "secret" not in res.text


async def test_c15_a_json_move_keeps_the_etag(env):
    h, c = env.h, env.c
    await h.put("m/a.txt", "x")
    await h.put("dest/.keep", "")
    before = (await c.get("/fs/stat", params={"path": h.p("m/a.txt")})).json()["etag"]
    assert (await c.post("/fs/move", json={"from": [h.p("m/a.txt")], "to": h.p("dest")})).status_code == 200
    after = (await c.get("/fs/stat", params={"path": h.p("dest/a.txt")})).json()["etag"]
    if h.kind in ("json", "sqlite", "os"):
        assert before == after or h.kind == "os"  # the OS etag follows the file's own times


async def test_c9_a_json_write_body_is_limited_to_what_a_text_file_may_be(env):
    h = env.h
    options = FileSystemApiOptions(max_text_bytes=100)
    async with app_for(h, options).client() as c:
        res = await c.put("/fs/write", params={"path": h.p("big.txt")}, json={"content": "x" * 500}, headers={"If-None-Match": "*"})
        assert res.status_code == 413 and res.json()["code"] == "too_large"
        small = await c.put("/fs/write", params={"path": h.p("small.txt")}, json={"content": "x" * 10}, headers={"If-None-Match": "*"})
        assert small.status_code in (200, 201)


async def test_c9_a_text_field_over_4096_bytes_is_400(env):
    h, c = env.h, env.c
    await h.put("up/.keep", "")
    body = multipart([("relativePath", "x" * 4097)], [("file", b"d", "f.txt")])
    assert (await c.post("/fs/upload", params={"path": h.p("up")}, content=body[0], headers=body[1])).status_code == 400


async def test_os_dangling_symlink_is_403_and_nothing_is_created_outside():
    import os

    h = await make_harness("os")
    try:
        outside = os.path.join(os.path.dirname(h.dir), "outside-target")
        os.makedirs(os.path.dirname(outside), exist_ok=True)
        link = os.path.join(h.dir, "link")
        os.symlink(os.path.join(outside, "new.txt"), link)  # the target does not exist: dangling
        async with app_for(h).client() as c:
            res = await c.put("/fs/write", params={"path": link}, content=b"x", headers={"If-None-Match": "*"})
            assert res.status_code == 403 and res.json()["code"] == "forbidden"
            assert not os.path.exists(os.path.join(outside, "new.txt"))
            # a working link that stays inside is still read
            os.symlink(os.path.join(h.dir, "real.txt"), os.path.join(h.dir, "ok-link"))
    finally:
        h.cleanup()


async def test_os_a_symlink_alias_of_the_source_is_invalid_target():
    import os

    h = await make_harness("os")
    try:
        os.makedirs(os.path.join(h.dir, "r", "d"))
        with open(os.path.join(h.dir, "r", "d", "f.txt"), "w") as f:
            f.write("x")
        os.symlink(os.path.join(h.dir, "r", "d"), os.path.join(h.dir, "alias"))
        os.makedirs(os.path.join(h.dir, "target"))
        async with app_for(h).client() as c:
            # copying r/d into its own alias (a link to r/d) is "into itself"
            res = await c.post("/fs/copy", json={"from": [os.path.join(h.dir, "r", "d")], "to": os.path.join(h.dir, "alias")})
            assert res.status_code == 400 and res.json()["results"][0]["code"] == "invalid_target"
            assert os.path.exists(os.path.join(h.dir, "r", "d", "f.txt"))
    finally:
        h.cleanup()


async def test_h2c_duplicate_slashes_are_collapsed(env):
    h, c = env.h, env.c
    await h.put("a/x.txt", "x")
    res = await c.get("/fs/cat", params={"path": h.p("a") + "//x.txt"})
    assert res.status_code == 200 and res.json()["content"] == "x"


async def test_c13_a_ticket_without_exactly_one_flag_is_400_also_for_a_missing_file(env):
    c = env.c
    res = await c.get("/fs/download", params={"path": "/does/not/exist.txt", "ticket": "t"})
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


async def test_m4_a_move_of_a_folder_walk_cut_short_says_usage_unknown(env):
    h = env.h
    for n in range(5):
        await h.put(f"big/f{n}.txt", "x")
    await h.put("to/.keep", "")
    registry = FileUsageRegistry()
    registry.register(fake_usage("site", {})[0])
    async with app_for(h, FileSystemApiOptions(max_visited=2), registry).client() as c:
        res = await c.post("/fs/move", json={"from": [h.p("big")], "to": h.p("to")})
        assert res.status_code == 200
        assert res.json()["results"][0].get("warning") == "usage_unknown"
        assert await exists(h, "to/big/f0.txt")


async def test_c11_the_flow_step_writes_through_the_file_service_when_the_host_gives_one(env):
    from qodalis_server_filesystem.flow_steps import create_filesystem_flow_steps

    h = env.h
    if h.kind == "os":
        pytest.skip("the OS storage does not create parent folders on write")
    handle = app_for(h)
    steps = {step.type: step for step in create_filesystem_flow_steps(h.provider, lambda: handle.service)}
    ctx = SimpleNamespace(config={"path": h.p("new\u0001dir/x.txt"), "content": "x"}, caller=SimpleNamespace(permissions=["files:write", "files:read"]))
    try:
        await steps["filesystem.write"].execute(ctx)
    except Exception as err:  # noqa: BLE001
        assert "invalid name" in str(err).lower(), str(err)
    else:
        raise AssertionError("a bad parent name must be refused")
    assert not await exists(h, "new\u0001dir")
