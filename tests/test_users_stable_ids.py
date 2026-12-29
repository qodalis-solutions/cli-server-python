"""An account can get an id of the host's choosing, so a host that keeps records by account id outside the users store (the demo's tasks) survives a
restart (Node: users-stable-ids.test.ts)."""

from __future__ import annotations

import re

import pytest
from qodalis_server_users import InMemoryUserStore


def id_of(name: str) -> str:
    return f"id-of-{name.lower()}"


@pytest.mark.asyncio
async def test_the_store_gives_each_new_account_the_id_the_host_asks_for_and_a_random_one_when_it_does_not() -> None:
    stable = InMemoryUserStore(id_of)
    ann = await stable.create_user("Ann", "ann@x.test")
    assert ann.id == "id-of-ann"
    found = await stable.get_user("id-of-ann")
    assert found is not None and found.name == "Ann"
    bob = await InMemoryUserStore().create_user("bob", "bob@x.test")
    assert re.fullmatch(r"[0-9a-f-]{32,36}", bob.id)


@pytest.mark.asyncio
async def test_a_second_store_on_a_restart_gives_the_same_ids() -> None:
    first = await InMemoryUserStore(id_of).create_user("root", "root@localhost")
    second = await InMemoryUserStore(id_of).create_user("root", "root@localhost")
    assert first.id == second.id == "id-of-root"
