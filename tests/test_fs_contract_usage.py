"""The file usage registry of the filesystem API (cases ``usage-*`` of the Node server's ``plugins/filesystem/CONTRACT.md``): a plugin
that links to files registers a provider; delete asks it, move and rename tell it, a failing provider never blocks the operation."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio

from qodalis_server_filesystem import FileUsage, FileUsageRegistry

from .fs_contract_harness import WRITABLE_KINDS, app_for, make_harness


def usage_dict(u: FileUsage) -> dict[str, Any]:
    d: dict[str, Any] = {"plugin": u.plugin, "label": u.label}
    if u.link is not None:
        d["link"] = u.link
    return d


def site_usage(n: int = 2) -> list[FileUsage]:
    return [FileUsage(plugin="site", label=f"Site Blog: {n} pages", link="/sites/1/media")]


def dicts(usages: list[FileUsage]) -> list[dict[str, Any]]:
    return [usage_dict(u) for u in usages]


def fake_usage(plugin: str, used: dict[str, list[FileUsage]], **extra: Any):
    """A usage provider over a map ``path -> usages``; records what it was told."""
    calls = SimpleNamespace(usages=[], under=[], moved=[], removed=[], changed=[])

    async def usages(paths):
        calls.usages.append(list(paths))
        return {p: used[p] for p in paths if p in used}

    def on_moved(src, dest):
        calls.moved.append((src, dest))

    def on_removed(path):
        calls.removed.append(path)

    def on_changed(path):
        calls.changed.append(path)

    members = {"plugin": plugin, "usages": usages, "on_moved": on_moved, "on_removed": on_removed, "on_changed": on_changed, **extra}
    return SimpleNamespace(**members), calls


@pytest_asyncio.fixture(params=WRITABLE_KINDS)
async def env(request):
    h = await make_harness(request.param)
    registry = FileUsageRegistry()
    await h.put("pics/hero.png", "png")
    await h.put("pics/other.png", "png2")
    await h.put("pics/sub/deep.jpg", "jpg")
    await h.put("free.txt", "free")
    handle = app_for(h, registry=registry)
    async with handle.client() as client:
        yield SimpleNamespace(h=h, registry=registry, c=client)
    h.cleanup()


async def test_usage_1_post_usage_answers_where_each_path_is_used(env) -> None:
    h, c = env.h, env.c
    env.registry.register(fake_usage("site", {h.p("pics/hero.png"): site_usage(2), h.p("pics/sub/deep.jpg"): site_usage(1)})[0])
    res = await c.post("/fs/usage", json={"paths": [h.p("pics/hero.png"), h.p("free.txt"), h.p("pics")]})
    assert res.status_code == 200
    assert res.json()["items"] == [
        {"path": h.p("pics/hero.png"), "usages": dicts(site_usage(2))},
        {"path": h.p("free.txt"), "usages": []},
        {"path": h.p("pics"), "usages": [*dicts(site_usage(2)), *dicts(site_usage(1))]},
    ]
    empty = await c.post("/fs/usage", json={"paths": []})
    assert empty.status_code == 400 and empty.json()["code"] == "invalid_request"
    missing = await c.post("/fs/usage", json={"paths": [h.p("nope")]})
    assert missing.status_code == 404 and missing.json()["code"] == "not_found"


async def test_usage_2_usages_under_is_used_for_a_folder_when_the_provider_has_it(env) -> None:
    h, c = env.h, env.c

    async def under(folder):
        return {f"{folder}/hero.png": site_usage(3)}

    provider, calls = fake_usage("site", {}, usages_under=under)
    env.registry.register(provider)
    res = await c.post("/fs/usage", json={"paths": [h.p("pics")]})
    assert res.status_code == 200
    assert res.json()["items"][0]["usages"] == dicts(site_usage(3))
    assert calls.usages == []


async def test_usage_3_deleting_a_used_file_is_409_in_use_force_deletes_it(env) -> None:
    h, c = env.h, env.c
    provider, calls = fake_usage("site", {h.p("pics/hero.png"): site_usage()})
    env.registry.register(provider)
    refused = await c.request("DELETE", "/fs/rm", params={"path": h.p("pics/hero.png")})
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == "in_use"
    assert body["usages"] == [{"path": h.p("pics/hero.png"), "usages": dicts(site_usage())}]
    assert await h.provider.exists(h.p("pics/hero.png")) is True
    assert calls.removed == []
    forced = await c.request("DELETE", "/fs/rm", params={"path": h.p("pics/hero.png"), "force": 1})
    assert forced.status_code == 200
    assert await h.provider.exists(h.p("pics/hero.png")) is False
    assert calls.removed == [h.p("pics/hero.png")]
    # an unused file is deleted without any question
    assert (await c.request("DELETE", "/fs/rm", params={"path": h.p("free.txt")})).status_code == 200


async def test_usage_4_a_folder_with_a_used_file_inside_is_409_in_use_too(env) -> None:
    h, c = env.h, env.c
    provider, calls = fake_usage("site", {h.p("pics/sub/deep.jpg"): site_usage(1)})
    env.registry.register(provider)
    refused = await c.request("DELETE", "/fs/rm", params={"path": h.p("pics")})
    assert refused.status_code == 409
    assert refused.json()["usages"] == [{"path": h.p("pics/sub/deep.jpg"), "usages": dicts(site_usage(1))}]
    assert await h.provider.exists(h.p("pics/hero.png")) is True
    assert (await c.request("DELETE", "/fs/rm", params={"path": h.p("pics"), "force": 1})).status_code == 200
    assert calls.removed == [h.p("pics/sub/deep.jpg")]


async def test_usage_5_post_rm_answers_per_item(env) -> None:
    h, c = env.h, env.c
    env.registry.register(fake_usage("site", {h.p("pics/hero.png"): site_usage()})[0])
    res = await c.post("/fs/rm", json={"paths": [h.p("pics/hero.png"), h.p("free.txt")]})
    assert res.status_code == 200
    results = res.json()["results"]
    assert results[0]["from"] == h.p("pics/hero.png") and results[0]["code"] == "in_use"
    assert results[0]["usages"] == [{"path": h.p("pics/hero.png"), "usages": dicts(site_usage())}]
    assert results[1]["from"] == h.p("free.txt") and results[1]["deleted"] is True
    forced = await c.post("/fs/rm", json={"paths": [h.p("pics/hero.png")], "force": True})
    assert forced.status_code == 200
    assert forced.json()["results"][0]["deleted"] is True
    every = await c.post("/fs/rm", json={"paths": [h.p("pics/other.png"), h.p("nope")]})
    assert every.status_code == 200
    assert every.json()["results"][1]["code"] == "not_found"


async def test_usage_6_rename_tells_the_provider_the_new_path(env) -> None:
    h, c = env.h, env.c
    provider, calls = fake_usage("site", {h.p("pics/hero.png"): site_usage()})
    env.registry.register(provider)
    res = await c.post("/fs/rename", json={"path": h.p("pics/hero.png"), "name": "banner.png"})
    assert res.status_code == 200
    assert calls.moved == [(h.p("pics/hero.png"), h.p("pics/banner.png"))]
    # an unused file: no call
    assert (await c.post("/fs/rename", json={"path": h.p("free.txt"), "name": "freed.txt"})).status_code == 200
    assert len(calls.moved) == 1


async def test_usage_7_moving_a_folder_tells_the_provider_every_used_file_moved(env) -> None:
    h, c = env.h, env.c
    provider, calls = fake_usage("site", {h.p("pics/hero.png"): site_usage(), h.p("pics/sub/deep.jpg"): site_usage(1)})
    env.registry.register(provider)
    await h.provider.mkdir(h.p("archive"), True)
    res = await c.post("/fs/move", json={"from": [h.p("pics")], "to": h.p("archive")})
    assert res.status_code == 200
    assert sorted(calls.moved) == sorted([
        (h.p("pics/hero.png"), h.p("archive/pics/hero.png")),
        (h.p("pics/sub/deep.jpg"), h.p("archive/pics/sub/deep.jpg")),
    ])
    assert await h.provider.exists(h.p("archive/pics/hero.png")) is True


async def test_usage_8_copy_does_not_touch_usage_overwrite_tells_changed(env) -> None:
    h, c = env.h, env.c
    provider, calls = fake_usage("site", {h.p("pics/hero.png"): site_usage()})
    env.registry.register(provider)
    assert (await c.post("/fs/copy", json={"from": [h.p("pics/hero.png")], "to": h.p("pics")})).status_code == 200
    assert calls.moved == []
    assert calls.changed == []
    etag = (await c.get("/fs/stat", params={"path": h.p("pics/hero.png")})).json()["etag"]
    put = await c.put("/fs/write", params={"path": h.p("pics/hero.png")}, content=b"changed bytes",
                      headers={"If-Match": f'"{etag}"', "Content-Type": "application/octet-stream"})
    assert put.status_code == 200
    assert calls.changed == [h.p("pics/hero.png")]
    up = await c.post("/fs/upload", data={"path": h.p("pics"), "conflict": "replace"}, files={"file": ("hero.png", b"again")})
    assert up.status_code == 200
    assert calls.changed == [h.p("pics/hero.png"), h.p("pics/hero.png")]
    fresh = await c.post("/fs/upload", data={"path": h.p("pics"), "conflict": "replace"}, files={"file": ("unused.png", b"fresh")})
    assert fresh.status_code == 200
    assert len(calls.changed) == 2


async def test_usage_9_a_provider_that_throws_never_blocks_the_operation(env) -> None:
    h, c = env.h, env.c

    async def boom(paths):
        raise RuntimeError("boom")

    env.registry.register(SimpleNamespace(plugin="broken", usages=boom))
    renamed = await c.post("/fs/rename", json={"path": h.p("free.txt"), "name": "r.txt"})
    assert renamed.status_code == 200
    assert renamed.json() == {"path": h.p("r.txt"), "warning": "usage_unknown"}
    removed = await c.request("DELETE", "/fs/rm", params={"path": h.p("r.txt")})
    assert removed.status_code == 200
    assert removed.json() == {"deleted": h.p("r.txt"), "warning": "usage_unknown"}
    batch = await c.post("/fs/rm", json={"paths": [h.p("pics/other.png")]})
    assert batch.status_code == 200
    first = batch.json()["results"][0]
    assert first["deleted"] is True and first["warning"] == "usage_unknown"
    asked = await c.post("/fs/usage", json={"paths": [h.p("pics/hero.png")]})
    assert asked.status_code == 200
    assert asked.json()["items"] == [{"path": h.p("pics/hero.png"), "usages": []}]
    assert asked.json()["warning"] == "usage_unknown"

    # a hook that throws after the move: the move stays
    def failing_hook(src, dest):
        raise RuntimeError("hook failed")

    hooked, _ = fake_usage("hooked", {h.p("pics/hero.png"): site_usage()}, on_moved=failing_hook)
    env.registry.register(hooked)
    moved = await c.post("/fs/rename", json={"path": h.p("pics/hero.png"), "name": "h2.png"})
    assert moved.status_code == 200
    assert moved.json()["warning"] == "usage_unknown"
    assert await h.provider.exists(h.p("pics/h2.png")) is True


async def test_usage_10_several_plugins_are_merged_asked_and_told(env) -> None:
    h, c = env.h, env.c
    a, a_calls = fake_usage("site", {h.p("pics/hero.png"): site_usage()})
    b, b_calls = fake_usage("content", {h.p("pics/hero.png"): [FileUsage(plugin="content", label="Article Hello")]})
    env.registry.register(a)
    env.registry.register(b)
    res = await c.post("/fs/usage", json={"paths": [h.p("pics/hero.png")]})
    assert res.status_code == 200
    assert [u["plugin"] for u in res.json()["items"][0]["usages"]] == ["site", "content"]
    refused = await c.request("DELETE", "/fs/rm", params={"path": h.p("pics/hero.png")})
    assert refused.status_code == 409
    assert len(refused.json()["usages"][0]["usages"]) == 2
    assert (await c.post("/fs/rename", json={"path": h.p("pics/hero.png"), "name": "x.png"})).status_code == 200
    assert len(a_calls.moved) == 1
    assert len(b_calls.moved) == 1
