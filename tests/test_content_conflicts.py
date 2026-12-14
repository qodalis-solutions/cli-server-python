"""A lost race on a write outside a transaction is a 409 (unique, primary key, deadlock, serialization)."""

from __future__ import annotations

import pytest

from qodalis_cli_content import ContentError
from qodalis_cli_content.sql_store import SqlContentStore, _conflict_as_409


@pytest.mark.parametrize("text", ["UNIQUE constraint failed", "duplicate key value violates", "Violation of PRIMARY KEY constraint",
                                  "Deadlock found when trying to get lock", "could not serialize access", "Transaction was deadlocked"])
async def test_conflict_errors_become_409(text):
    async def write():
        raise RuntimeError(text)

    with pytest.raises(ContentError) as err:
        await _conflict_as_409(write)()
    assert err.value.status == 409


async def test_other_errors_pass_through_and_the_store_writes_are_wrapped():
    async def write():
        raise RuntimeError("connection reset")

    with pytest.raises(RuntimeError):
        await _conflict_as_409(write)()
    for name in ("set_comment_count", "delete_source", "save_source", "add_revision", "update_comment"):
        assert hasattr(getattr(SqlContentStore, name), "__wrapped__"), name
