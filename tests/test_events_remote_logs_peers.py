"""Forwarded logs: a sender's rate bucket is forgotten after two minutes without a line, a new copy is never refused for good (contract 32)."""

from __future__ import annotations

from qodalis_cli.events.copies import LOG_REMOTE_EVENT, MAX_COPIES
from qodalis_cli.events.remote_logs import PEER_TTL_MS, RemoteLogs
from qodalis_cli_server_abstractions.events import create_cli_event


class Bus:
    instance_id = "me"
    transport_name = "database"


def line(instance: str, message: str = "boom"):
    return create_cli_event(LOG_REMOTE_EVENT, {"instanceId": instance, "host": instance, "level": "error", "message": message})


def test_after_200_senders_a_new_copy_is_still_heard_once_the_old_ones_were_idle_for_two_minutes():
    now = [1_000_000.0]
    got: list = []
    logs = RemoteLogs(Bus(), lambda: got.append, clock=lambda: now[0])
    for i in range(MAX_COPIES):
        logs._receive(line(f"old-{i}"))
        now[0] += 3600  # one an hour
    assert len(got) == MAX_COPIES
    logs._receive(line("new-copy"))
    assert [e["instanceId"] for e in got][-1] == "new-copy"
    assert len(logs._peers) <= MAX_COPIES


def test_when_every_remembered_sender_spoke_within_two_minutes_the_stalest_makes_room():
    now = [1_000_000.0]
    got: list = []
    logs = RemoteLogs(Bus(), lambda: got.append, clock=lambda: now[0])
    for i in range(MAX_COPIES):
        logs._receive(line(f"old-{i}"))
        now[0] += 0.1
    logs._receive(line("new-copy"))
    assert got[-1]["instanceId"] == "new-copy"
    assert len(logs._peers) == MAX_COPIES and "old-0" not in logs._peers and "new-copy" in logs._peers


def test_an_idle_sender_is_forgotten_after_the_ttl():
    now = [1_000_000.0]
    logs = RemoteLogs(Bus(), lambda: (lambda e: None), clock=lambda: now[0])
    logs._receive(line("a"))
    assert PEER_TTL_MS == 120_000
    now[0] += 121
    for i in range(MAX_COPIES):
        logs._receive(line(f"b-{i}"))
    assert "a" not in logs._peers
