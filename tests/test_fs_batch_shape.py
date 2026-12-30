"""Every batch route (move, copy, POST rm, upload) answers ``{results: [...]}``: one entry per input, in request order (Node twin:
``fs-batch-shape.test.ts``)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest_asyncio

from .fs_contract_harness import app_for, make_harness


@pytest_asyncio.fixture(params=["in-memory", "os"])
async def env(request):
    h = await make_harness(request.param)
    await h.put("a.txt", "a")
    await h.put("b.txt", "b")
    await h.put("c.txt", "c")
    await h.put("dest/.keep", "")
    async with app_for(h).client() as c:
        yield SimpleNamespace(h=h, c=c)
    h.cleanup()


def check(body: dict[str, Any], inputs: list[str], failing: list[str]) -> None:
    """The invariants of an answer to ``inputs``: the key, the length, the order, ``from`` echoing the input, and ok/failed items."""
    assert list(body.keys()) == ["results"]
    assert len(body["results"]) == len(inputs)
    for i, r in enumerate(body["results"]):
        assert r["from"] == inputs[i], f"item {i}"
        if inputs[i] in failing:
            assert isinstance(r.get("error"), str), f"item {i}"
            assert isinstance(r.get("code"), str), f"item {i}"
            assert "path" not in r or r["path"] is None, f"item {i}"
        else:
            assert "error" not in r, f"item {i}"
            assert "code" not in r, f"item {i}"
            assert isinstance(r.get("path"), str), f"item {i}"


async def test_move_results_in_request_order_a_missing_item_fails_alone(env) -> None:
    h, c = env.h, env.c
    src = [h.p("c.txt"), h.p("missing.txt"), h.p("a.txt")]
    res = await c.post("/fs/move", json={"from": src, "to": h.p("dest")})
    assert res.status_code == 200
    check(res.json(), src, [h.p("missing.txt")])
    assert res.json()["results"][1]["code"] == "not_found"
    assert [r.get("path") for r in res.json()["results"]] == [h.p("dest/c.txt"), None, h.p("dest/a.txt")]
    gone = [h.p("nope1"), h.p("nope2")]
    none = await c.post("/fs/move", json={"from": gone, "to": h.p("dest")})
    assert none.status_code == 404
    check(none.json(), gone, gone)


async def test_copy_the_same_shape_the_same_input_twice_is_two_results(env) -> None:
    h, c = env.h, env.c
    src = [h.p("a.txt"), h.p("a.txt"), h.p("nope")]
    res = await c.post("/fs/copy", json={"from": src, "to": h.p("dest")})
    assert res.status_code == 200
    check(res.json(), src, [h.p("nope")])
    assert res.json()["results"][0]["path"] == h.p("dest/a.txt")
    assert res.json()["results"][1]["path"] == h.p("dest/a (2).txt")


async def test_post_rm_per_item_deleted_or_the_error(env) -> None:
    h, c = env.h, env.c
    paths = [h.p("b.txt"), h.p("missing"), h.p("c.txt")]
    res = await c.post("/fs/rm", json={"paths": paths})
    assert res.status_code == 200
    check(res.json(), paths, [h.p("missing")])
    assert all(r.get("deleted") is True for r in res.json()["results"] if "error" not in r)
    gone = [h.p("x"), h.p("y")]
    none = await c.post("/fs/rm", json={"paths": gone})
    assert none.status_code == 404
    check(none.json(), gone, gone)


async def test_upload_one_result_per_file_in_request_order(env) -> None:
    h, c = env.h, env.c
    res = await c.post(
        "/fs/upload",
        data={"path": h.p("dest"), "relativePath": ["x/one.txt", "two.txt", "three.txt"]},
        files=[("file", ("one.txt", b"1")), ("file", ("two.txt", b"22")), ("file", ("three.txt", b"333"))],
    )
    assert res.status_code == 200
    check(res.json(), ["x/one.txt", "two.txt", "three.txt"], [])
    assert [r["size"] for r in res.json()["results"]] == [1, 2, 3]
    assert all(isinstance(r.get("etag"), str) and len(r["etag"]) > 0 for r in res.json()["results"])
    again = await c.post("/fs/upload", data={"path": h.p("dest")}, files=[("file", ("new.txt", b"n")), ("file", ("two.txt", b"2"))])
    assert again.status_code == 200
    check(again.json(), ["new.txt", "two.txt"], ["two.txt"])
    assert again.json()["results"][1]["code"] == "exists"
    all_clash = await c.post(
        "/fs/upload", data={"path": h.p("dest"), "conflict": "fail"}, files=[("file", ("two.txt", b"2")), ("file", ("three.txt", b"3"))],
    )
    assert all_clash.status_code == 409
    check(all_clash.json(), ["two.txt", "three.txt"], ["two.txt", "three.txt"])


async def test_a_bad_list_is_400_invalid_request_for_every_batch_route(env) -> None:
    h, c = env.h, env.c
    dest = h.p("dest")
    requests: list[tuple[str, dict[str, Any]]] = [
        ("move", {"to": dest}),
        ("move", {"from": [], "to": dest}),
        ("move", {"from": "a.txt", "to": dest}),
        ("move", {"from": [h.p("a.txt"), ""], "to": dest}),
        ("copy", {"from": [1], "to": dest}),
        ("copy", {"from": [f"/f{i}" for i in range(1001)], "to": dest}),
        ("rm", {"paths": []}),
        ("rm", {}),
        ("rm", {"paths": "a.txt"}),
    ]
    for op, body in requests:
        res = await c.post(f"/fs/{op}", json=body)
        assert res.status_code == 400, f"{op} {str(body)[:40]}"
        assert res.json()["code"] == "invalid_request"
        assert "results" not in res.json()
    no_file = await c.post("/fs/upload", data={"path": dest})
    assert (no_file.status_code, no_file.json().get("code"), no_file.json().get("results")) == (400, "invalid_request", None)


async def test_exactly_1000_items_is_accepted(env) -> None:
    h, c = env.h, env.c
    paths = [h.p(f"none{i}") for i in range(1000)]
    res = await c.post("/fs/rm", json={"paths": paths})
    assert res.status_code == 404
    assert len(res.json()["results"]) == 1000
