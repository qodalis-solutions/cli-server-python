"""Ranks are planned inside the write transaction: a tie that survives a renumbering puts the card at the end instead of failing, and the
store plans the place of a move itself.  (The API race of a column renumbered between the plan and the write is in the service tests.)"""

from __future__ import annotations

import pytest

from qodalis_server_tasks.model import plan_placement, plan_placement_async

from .tasks_helpers import KINDS, at, change, new_task, open_store, paging, seed

TIED = {"last": {"id": "z", "rank": "c"}, "before": {"anchor": {"id": "b", "rank": "b"}, "prev": {"id": "a", "rank": "b"}}}


def test_plan_placement_plans_from_the_window_renumbers_once_on_a_tie_and_plans_again():
    renumbered = [0]
    ok = {"last": {"id": "z", "rank": "c"}, "before": {"anchor": {"id": "b", "rank": "b"}, "prev": {"id": "a", "rank": "a"}}}
    plan = plan_placement(lambda: ok if renumbered[0] else TIED, lambda: renumbered.__setitem__(0, renumbered[0] + 1))
    assert renumbered[0] == 1
    assert "a" < plan["rank"] < "b"


async def test_a_tie_that_survives_the_renumbering_puts_the_card_at_the_end_and_never_raises():
    renumbered = [0]

    def bump() -> None:
        renumbered[0] += 1

    plan = plan_placement(lambda: TIED, bump)
    assert renumbered[0] == 1
    assert plan["rank"] > "c"

    async def read():
        return TIED

    async def renumber():
        bump()

    later = await plan_placement_async(read, renumber)
    assert renumbered[0] == 2
    assert later["rank"] > "c"


@pytest.mark.parametrize("kind", KINDS)
async def test_the_store_plans_the_place_of_a_move_itself_even_when_the_neighbours_tie(kind):
    ts = await open_store(kind)
    try:
        store = ts.store
        s = await seed(store)
        col = s.statuses[0]["id"]
        a = await store.create_task(new_task(s.project["id"], col, rank="b"), at(1))
        b = await store.create_task(new_task(s.project["id"], col, rank="b"), at(1))
        x = await store.create_task(new_task(s.project["id"], s.statuses[1]["id"], rank="m"), at(1))
        # Equal ranks order by id: the card goes before the later of the two, so its neighbours are the tied pair
        later = sorted([a, b], key=lambda t: t["id"])[1]
        moved = await store.update_task(x["id"], change(set={"statusId": col}, place={"statusId": col, "before": later["id"]}, now=at(2)))
        assert moved["ok"] is True
        order = [t["id"] for t in (await store.board_page(s.project["id"], col, paging()))["items"]]
        assert len(order) == 3
        assert order.index(x["id"]) == order.index(later["id"]) - 1
        assert len({t["rank"] for t in (await store.board_page(s.project["id"], col, paging()))["items"]}) == 3
    finally:
        await ts.close()
