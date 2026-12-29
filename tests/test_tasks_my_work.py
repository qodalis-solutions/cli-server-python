"""My work: the providers other plugins register (the time limit, ``unavailable``, the merge), the registry's rules, and a server without sign-in
(Node: tasks-my-work.test.ts)."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_tasks.my_work import MyWorkProvider, MyWorkRegistry

from .tasks_api_helpers import expect, make_project, make_task, match, world


def item(kind: str, id_: str, **over: Any) -> dict[str, Any]:
    return {"kind": kind, "id": id_, "title": f"Approve {id_}", "subtitle": "refunds", "url": f"/x/flows?task={id_}", "dueAt": None, "priority": None, "state": "open", "source": "x",
            "createdAt": "2026-12-26T10:00:00.000Z", **over}


def provider(**over: Any) -> Any:
    async def lst(_user, query):
        return [item("approval", "a1"), item("approval", "a2", priority="urgent")][: query["limit"]]

    async def count(_user):
        return {"approval": 2}

    base = {"source": "flows", "kinds": ["approval"], "list": lst, "count": count}
    base.update(over)
    return SimpleNamespace(**base)


USER = SimpleNamespace(user_id="u1", can=lambda _p: True)


def test_the_registry_registers_and_refuses():
    registry = MyWorkRegistry(2000)
    off = registry.register(provider())
    assert registry.kinds() == ["approval"]
    assert registry.sources() == ["flows"]
    with pytest.raises(ValueError, match="registered"):
        registry.register(provider())
    with pytest.raises(ValueError, match="approval is taken"):
        registry.register(provider(source="other"))
    for kind in ["assigned", "due", "mentioned", "watching"]:
        with pytest.raises(ValueError, match="taken"):
            registry.register(provider(source="x", kinds=[kind]))
    with pytest.raises(ValueError, match="source"):
        registry.register(provider(source="Bad Source"))
    with pytest.raises(ValueError, match="kinds"):
        registry.register(provider(source="y", kinds=[]))
    with pytest.raises(ValueError, match="not a kind"):
        registry.register(provider(source="y", kinds=["Not A Kind"]))
    with pytest.raises(ValueError, match="list and count"):
        registry.register(SimpleNamespace(source="y", kinds=["k"]))
    off()
    assert registry.kinds() == []
    registry.register(provider(source="other"))


async def test_a_provider_over_the_limit_is_out_and_named_in_unavailable():
    registry = MyWorkRegistry(200)

    async def after(seconds, value):
        await asyncio.sleep(seconds)
        return value

    async def count_of(kind):
        return {kind: 1}

    registry.register(provider(source="fast", kinds=["fast"], list=lambda *_: after(0, [item("fast", "f1")]), count=lambda *_: count_of("fast")))
    registry.register(provider(source="edge", kinds=["edge"], list=lambda *_: after(0.1, [item("edge", "e1")]), count=lambda *_: count_of("edge")))
    registry.register(provider(source="slow", kinds=["slow"], list=lambda *_: after(0.4, [item("slow", "s1")]), count=lambda *_: count_of("slow")))
    registry.register(provider(source="slowcount", kinds=["slowcount"], list=lambda *_: after(0, [item("slowcount", "c1")]), count=lambda *_: after(0.5, {"slowcount": 1})))

    async def broken(*_):
        raise RuntimeError("down")

    registry.register(provider(source="broken", kinds=["broken"], list=broken, count=lambda *_: count_of("broken")))
    got = await registry.collect(USER, None, 10)
    assert sorted(i["id"] for i in got["items"]) == ["e1", "f1"]
    assert got["totals"] == {"edge": 1, "fast": 1}
    assert got["unavailable"] == ["broken", "slow", "slowcount"]


async def test_a_provider_answers_for_its_own_kinds_and_a_kind_asks_one_provider_only():
    registry = MyWorkRegistry(2000)
    calls: list[str] = []

    async def flows_list(_u, q):
        calls.append(f"flows:{q['kinds']}:{q['limit']}")
        return [item("approval", "a1"), item("forged", "z", source="tasks"), item("assigned", "y")]

    async def flows_count(_u):
        return {"approval": 3, "assigned": 9}

    async def other_list(_u, q):
        calls.append(f"other:{q['kinds']}")
        return []

    async def other_count(_u):
        return {"review": 1}

    registry.register(provider(list=flows_list, count=flows_count))
    registry.register(provider(source="other", kinds=["review"], list=other_list, count=other_count))
    all_ = await registry.collect(USER, None, 5)
    assert [[i["kind"], i["id"], i["source"]] for i in all_["items"]] == [["approval", "a1", "flows"]]
    assert all_["totals"] == {"approval": 3, "review": 1}
    calls.clear()
    one = await registry.collect(USER, "review", 5)
    assert one["totals"] == {"review": 1}
    assert calls == ["other:['review']"]
    assert (await registry.collect(USER, "unknown", 5))["items"] == []


def test_the_dataclass_provider_works_too():
    registry = MyWorkRegistry(2000)

    async def lst(_u, _q):
        return []

    async def count(_u):
        return {}

    registry.register(MyWorkProvider(source="dc", kinds=["dck"], list=lst, count=count))
    assert registry.kinds() == ["dck"]


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_merges_the_tasks_with_what_providers_add(store):
    with world(store, {"ann": ["tasks:use"]}, configure=lambda b: b.set_my_work_timeout(1500)) as w:
        make_project(w, "ann")
        make_task(w, "ann", "RB", title="mine", priority="low", assignees=["ann"])

        async def lst(_u, _q):
            time.sleep(0.3)  # a stall of the event loop (a busy machine): longer than the old 150 ms limit, far shorter than the slow provider's wait
            return [item("approval", "a1", priority="high"), item("approval", "a2")]

        async def count(_u):
            return {"approval": 2}

        async def forever(_u, _q):
            await asyncio.sleep(60)

        async def slow_count(_u):
            return {"slow": 1}

        off = w.tasks.service.my_work.register(provider(list=lst, count=count))
        w.tasks.service.my_work.register(provider(source="slow", kinds=["slow"], list=forever, count=slow_count))
        res = w.api("get", "/my-work", "ann")
        assert res.status_code == 200
        assert res.json()["totals"] == {"assigned": 1, "due": 0, "mentioned": 0, "watching": 1, "approval": 2}
        assert res.json()["unavailable"] == ["slow"]
        assert res.json()["total"] == 4
        assert [f"{i['kind']}:{i['id']}" for i in res.json()["items"]] == ["approval:a1", "assigned:RB-1", "watching:RB-1", "approval:a2"]
        match(res.json()["items"][0], {"source": "flows", "url": "/x/flows?task=a1"})
        # the kind of a provider as a filter: only that provider is asked, the slow one is not even named
        only = w.api("get", "/my-work?kind=approval", "ann")
        match(only.json(), {"total": 2, "unavailable": []})
        assert [i["id"] for i in only.json()["items"]] == ["a1", "a2"]
        assert [i["id"] for i in w.api("get", "/my-work?kind=approval&size=1&page=2", "ann").json()["items"]] == ["a2"]
        # a provider that is removed is gone
        off()
        assert w.api("get", "/my-work?kind=approval", "ann").status_code == 400
        assert "approval" not in w.api("get", "/my-work", "ann").json()["totals"]


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_a_provider_gets_the_caller(store):
    with world(store, {"ann": ["tasks:use", "flows:tasks"]}) as w:
        seen: dict[str, Any] = {}

        async def lst(u, _q):
            seen.update(userId=u.user_id, flows=u.can("flows:tasks"), admin=u.can("tasks:admin"))
            return []

        async def count(_u):
            return {}

        w.tasks.service.my_work.register(provider(list=lst, count=count))
        expect(w.api("get", "/my-work", "ann"), 200)
        assert seen == {"userId": w.ids["ann"], "flows": True, "admin": False}


def test_a_server_without_the_users_plugin_everyone_is_the_system():
    with world("memory", anonymous=True) as w:
        p = w.api("post", "/projects", None, {"key": "RB", "name": "RateBell", "private": True})
        assert p.status_code == 201
        assert p.json()["role"] == "admin"
        assert w.api("get", "/projects/RB/members").json()["items"] == []
        t = w.api("post", "/tasks", None, {"project": "RB", "title": "x", "assignees": ["someone"]})
        assert t.status_code == 201
        match(t.json(), {"ref": "RB-1", "reporter": None})
        assert t.json()["assignees"] == [{"id": "someone", "name": "someone"}]
        assert w.api("get", "/tasks").json()["total"] == 1
        # the system can put members (without a directory they are taken as written) and watch nothing
        assert w.api("put", "/tasks/RB-1/watch").status_code == 400
        assert w.api("get", "/my-work").json()["total"] == 0
        assert w.api("delete", "/projects/RB?confirm=RB").status_code == 204


@pytest.mark.parametrize("store", ["memory", "sql"])
def test_twenty_creates_at_once_get_rb_1_to_rb_20(store):
    with world(store, {"ann": ["tasks:use"], "bob": ["tasks:use"]}) as w:
        make_project(w, "ann")
        with ThreadPoolExecutor(8) as pool:
            made = list(pool.map(lambda i: w.api("post", "/tasks", "ann" if i % 2 else "root", {"project": "RB", "title": f"t{i}"}), range(20)))
        assert all(r.status_code == 201 for r in made)
        assert sorted(r.json()["number"] for r in made) == list(range(1, 21))
        assert len({r.json()["ref"] for r in made}) == 20
        # ranks of one column are distinct enough to order: ties break by id, never an error
        assert w.api("get", "/projects/RB/board", "ann").json()["statuses"][0]["total"] == 20
