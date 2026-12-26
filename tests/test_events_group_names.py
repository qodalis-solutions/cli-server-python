"""Reserved group names (contract 34): on RabbitMQ ``paused.*`` and ``instance.*`` are queues of another group or of a copy, ``*.dead`` and ``*.retry.*`` are the
dead and retry queues of a group."""

from __future__ import annotations

import pytest

from qodalis_cli_server_abstractions.events import EVENT_GROUP_NAME


@pytest.mark.parametrize("name", ["paused.flows", "paused.a.b", "instance.abc", "a.b.dead", "a.b.retry.x", "a.b\n"])
def test_a_reserved_group_name_is_refused(name):
    assert not EVENT_GROUP_NAME.match(name)


@pytest.mark.parametrize("name", ["a.retry", "a.dead.b", "a.paused", "pausedx.flows", "instancex.abc", "flows.triggers"])
def test_a_name_that_only_looks_like_a_reserved_one_is_valid(name):
    assert EVENT_GROUP_NAME.match(name)
