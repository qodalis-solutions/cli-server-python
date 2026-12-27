"""The notifications service: dedupe by key, resolve and resolve_missing, permission filtering, per-user read and
dismissed state, order and filters, persistence, retention, invalid input and the ``notification:changed`` events."""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta, timezone

import pytest

from qodalis_cli import CliEventBus
from qodalis_cli.notifications import (
    CliNotificationService,
    CliNotificationViewer,
    flush_all_notification_services,
)
from qodalis_cli_server_abstractions import CLI_NOTIFICATION_CHANGED_EVENT


def viewer(user_id: str, permissions: tuple[str, ...] = ()) -> CliNotificationViewer:
    return CliNotificationViewer(user_id, lambda p: "*" in permissions or p in permissions)


ALICE = viewer("alice", ("admin:access",))
BOB = viewer("bob")


def note(key: str, **extra):
    return {"key": key, "kind": "test", "severity": "info", "title": f"Title {key}", "message": "Details", **extra}


def at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class Clock:
    def __init__(self, start: str) -> None:
        self.now = at(start)

    def __call__(self) -> datetime:
        return self.now


async def test_dedupes_by_key_identical_content_changes_nothing_changed_content_is_unread_again():
    bus = CliEventBus()
    events = []
    bus.subscribe(CLI_NOTIFICATION_CHANGED_EVENT, events.append)
    clock = Clock("2026-11-26T10:00:00Z")
    s = CliNotificationService(event_bus=lambda: bus, now=clock)
    first = s.notify(note("a"))
    assert first["key"] == "a" and first["kind"] == "test" and first["title"] == "Title a" and first["read"] is False
    assert re.fullmatch(r"n_[0-9a-f]{16}", first["id"])

    s.mark_read(ALICE, first["id"])
    # identical: no update, still read, no event
    s.notify(note("a"))
    assert len(s.list(ALICE)["items"]) == 1
    assert s.list(ALICE)["items"][0]["read"] is True

    clock.now = at("2026-11-26T11:00:00Z")
    updated = s.notify(note("a", severity="warning", title="Changed"))
    assert updated["id"] == first["id"]
    assert updated["createdAt"] == "2026-11-26T10:00:00.000Z"
    assert updated["updatedAt"] == "2026-11-26T11:00:00.000Z"
    listed = s.list(ALICE)
    assert listed["unreadCount"] == 1
    assert [(n["title"], n["severity"], n["read"]) for n in listed["items"]] == [("Changed", "warning", False)]
    await _settle()
    assert [e.data["action"] for e in events] == ["created", "read", "updated"]


async def _settle() -> None:
    import asyncio

    for _ in range(5):
        await asyncio.sleep(0)


def test_resolve_removes_a_key_and_resolve_missing_keeps_only_the_listed_keys_of_a_prefix():
    s = CliNotificationService()
    s.notify(note("update:a"))
    s.notify(note("update:b"))
    s.notify(note("other"))
    assert s.resolve("update:a") is True
    assert s.resolve("update:a") is False
    s.notify(note("update:c"))
    assert s.resolve_missing("update:", ["update:c"]) == 1
    assert sorted(n["key"] for n in s.list(ALICE)["items"]) == ["other", "update:c"]
    assert s.get("update:b") is None


def test_filters_by_required_permission_and_hidden_ones_cannot_be_read_dismissed_or_cleared():
    s = CliNotificationService()
    s.notify(note("public"))
    s.notify(note("admin", requiredPermission="admin:access"))
    assert sorted(n["key"] for n in s.list(ALICE)["items"]) == ["admin", "public"]
    assert [n["key"] for n in s.list(BOB)["items"]] == ["public"]
    assert s.unread_count(BOB) == 1
    hidden = s.get("admin")
    assert s.mark_read(BOB, hidden["id"]) is None
    assert s.dismiss(BOB, hidden["id"]) is False
    assert s.clear(BOB, hidden["id"]) is False
    # a wildcard permission sees it
    assert "admin" in [n["key"] for n in s.list(viewer("root", ("*",)))["items"]]


def test_keeps_the_read_state_per_user_read_all_and_dismiss_affect_only_that_user():
    s = CliNotificationService()
    a = s.notify(note("a"))
    s.notify(note("b"))
    s.mark_read(ALICE, a["id"])
    assert s.unread_count(ALICE) == 1
    assert s.unread_count(BOB) == 2
    assert [n["key"] for n in s.list(ALICE, unread=True)["items"]] == ["b"]
    assert s.mark_all_read(BOB) == 2
    assert s.unread_count(BOB) == 0
    assert s.unread_count(ALICE) == 1

    assert s.dismiss(ALICE, a["id"]) is True
    assert [n["key"] for n in s.list(ALICE)["items"]] == ["b"]
    assert len(s.list(BOB)["items"]) == 2
    # clear removes it for everyone
    assert s.clear(BOB, a["id"]) is True
    assert [n["key"] for n in s.list(BOB)["items"]] == ["b"]


def test_a_dismissed_notification_comes_back_when_its_content_changes():
    s = CliNotificationService()
    a = s.notify(note("a"))
    s.dismiss(ALICE, a["id"])
    assert s.list(ALICE)["items"] == []
    s.notify(note("a", message="New details"))
    [item] = s.list(ALICE)["items"]
    assert (item["key"], item["read"], item["message"]) == ("a", False, "New details")


def test_lists_newest_first_and_filters_by_severity_and_limit():
    clock = Clock("2026-11-26T10:00:00Z")

    def tick():
        clock.now += timedelta(seconds=1)
        return clock.now

    s = CliNotificationService(now=tick)
    s.notify(note("a"))
    s.notify(note("b", severity="error"))
    s.notify(note("c"))
    assert [n["key"] for n in s.list(ALICE)["items"]] == ["c", "b", "a"]
    assert [n["key"] for n in s.list(ALICE, severity="error")["items"]] == ["b"]
    assert [n["key"] for n in s.list(ALICE, limit=2)["items"]] == ["c", "b"]
    assert s.list(ALICE, limit=2)["unreadCount"] == 3


def test_persists_across_a_restart_read_and_dismissed_state_included(tmp_path):
    file = str(tmp_path / "data" / "notifications.json")
    s1 = CliNotificationService(file=file)
    a = s1.notify(note("a", requiredPermission="admin:access", link="/plugins", data={"n": 1}))
    b = s1.notify(note("b"))
    s1.mark_read(ALICE, a["id"])
    s1.dismiss(BOB, b["id"])
    s1.flush()
    with open(file, encoding="utf-8") as f:
        saved = json.load(f)
    assert saved["version"] == 1 and len(saved["items"]) == 2
    assert next(i for i in saved["items"] if i["key"] == "a")["readBy"] == ["alice"]

    s2 = CliNotificationService(file=file)
    item = next(n for n in s2.list(ALICE)["items"] if n["key"] == "a")
    assert (item["id"], item["read"], item["link"], item["data"]) == (a["id"], True, "/plugins", {"n": 1})
    assert s2.list(BOB)["items"] == []
    assert s2.resolve("a") is True
    s2.flush()
    assert CliNotificationService(file=file).get("a") is None
    # no temporary file left behind
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == ["notifications.json"]


def test_caps_the_list_and_drops_notifications_30_days_after_their_last_change():
    clock = Clock("2026-11-01T00:00:00Z")
    s = CliNotificationService(max_items=3, now=clock)
    for k in ("a", "b", "c", "d"):
        clock.now += timedelta(minutes=1)
        s.notify(note(k))
    assert [n["key"] for n in s.list(ALICE)["items"]] == ["d", "c", "b"]
    clock.now = at("2026-12-01T00:02:30Z")
    assert [n["key"] for n in s.list(ALICE)["items"]] == ["d", "c"]
    clock.now = at("2026-12-02T00:00:00Z")
    assert s.list(ALICE)["items"] == []


def test_options_are_checked():
    with pytest.raises(ValueError, match="max_items"):
        CliNotificationService(max_items=0)
    with pytest.raises(ValueError, match="max_age_days"):
        CliNotificationService(max_age_days=0)


def test_ignores_a_damaged_file_and_damaged_entries(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{ not json")
    assert CliNotificationService(file=str(bad)).list(ALICE)["items"] == []
    partial = tmp_path / "partial.json"
    now = datetime.now(timezone.utc).isoformat()
    partial.write_text(json.dumps({"version": 1, "items": [
        {"id": "n_1", "key": "ok", "kind": "k", "severity": "info", "title": "T", "message": "", "createdAt": now, "updatedAt": now},
        {"key": "broken"},
    ]}))
    assert [n["key"] for n in CliNotificationService(file=str(partial)).list(ALICE)["items"]] == ["ok"]


def test_refuses_invalid_input():
    s = CliNotificationService()
    with pytest.raises(ValueError, match="key"):
        s.notify(note("bad key with spaces"))
    with pytest.raises(ValueError, match="kind"):
        s.notify(note("k", kind="Bad Kind"))
    with pytest.raises(ValueError, match="severity"):
        s.notify(note("k", severity="fatal"))
    with pytest.raises(ValueError, match="title"):
        s.notify(note("k", title=""))
    with pytest.raises(ValueError, match="message"):
        s.notify(note("k", message="x" * 2001))
    with pytest.raises(ValueError, match="link"):
        s.notify(note("k", link="javascript:alert(1)"))
    with pytest.raises(ValueError, match="link"):
        s.notify(note("k", link="//evil.test"))
    with pytest.raises(ValueError, match="requiredPermission"):
        s.notify(note("k", requiredPermission="admin"))
    with pytest.raises(ValueError, match="8 KB"):
        s.notify(note("k", data={"big": "x" * 9000}))
    assert s.notify(note("k", link="https://example.test/x"))["link"] == "https://example.test/x"
    # snake_case and trimmed texts
    n = s.notify(note("k2", title="  Spaced  ", required_permission="admin:access"))
    assert (n["title"], n["requiredPermission"]) == ("Spaced", "admin:access")
    assert "link" not in s.notify(note("k3"))


async def test_publishes_notification_changed_with_the_item_to_the_permission_or_the_user():
    from .event_helpers import bus_with_core_events

    bus = bus_with_core_events()
    events = []
    bus.subscribe(CLI_NOTIFICATION_CHANGED_EVENT, events.append)
    s = CliNotificationService(event_bus=lambda: bus)
    n = s.notify(note("a", requiredPermission="admin:access"))
    s.mark_read(ALICE, n["id"])
    s.resolve("a")
    s.notify(note("b"))
    s.mark_all_read(BOB)
    await _settle()
    # declared authenticated, narrowed by the publish to the notification's own audience
    assert [(e.data["action"], e.audience.authenticated, e.audience.narrow) for e in events] == [
        ("created", True, {"permission": "admin:access"}),
        ("read", True, {"userId": "alice"}),
        ("resolved", True, {"permission": "admin:access"}),
        ("created", True, None),
        ("read-all", True, {"userId": "bob"}),
    ]
    assert events[0].data["item"]["id"] == n["id"] and events[0].data["item"]["title"] == "Title a"
    assert "readBy" not in events[0].data["item"]
    assert "item" not in events[2].data and events[2].data["key"] == "a"
    assert "id" not in events[4].data


def test_publishes_from_synchronous_code_without_an_event_loop():
    bus = CliEventBus()
    events = []
    bus.subscribe(CLI_NOTIFICATION_CHANGED_EVENT, events.append)
    s = CliNotificationService(event_bus=lambda: bus)
    s.notify(note("sync"))
    assert [e.data["action"] for e in events] == ["created"]


# ---------------------------------------------------------------- limits per recipient


def to(user: str) -> dict:
    return {"audienceUsers": [user]}


class Ticking:
    def __init__(self) -> None:
        self.now = at("2026-12-27T08:00:00Z")

    def __call__(self) -> datetime:
        return self.now

    def tick(self) -> None:
        self.now += timedelta(seconds=1)


def test_keeps_the_newest_200_of_each_recipient_without_pushing_out_others_or_the_notices_for_everyone():
    clock = Ticking()
    s = CliNotificationService(now=clock)
    s.notify(note("notice:1"))
    s.notify(note("notice:2"))
    for i in range(250):
        clock.tick()
        s.notify(note(f"ann:{i}", **to("ann")))
    clock.tick()
    s.notify(note("bob:1", **to("bob")))
    assert len([n for n in s.list(viewer("ann"))["items"] if n["key"].startswith("ann:")]) == 200
    # The oldest of ann's were dropped, the newest kept
    assert s.get("ann:0") is None
    assert s.get("ann:49") is None
    assert s.get("ann:50") is not None
    assert s.get("ann:249") is not None
    assert s.get("bob:1") is not None
    assert s.get("notice:1") is not None
    assert s.get("notice:2") is not None


def test_keeps_500_addressed_to_everyone_separately_from_the_per_recipient_limit():
    clock = Ticking()
    s = CliNotificationService(now=clock, max_items=5, max_items_per_user=2)
    for i in range(8):
        clock.tick()
        s.notify(note(f"e:{i}"))
        s.notify(note(f"u:{i}", **to("ann")))
    assert sorted(n["key"] for n in s.list(viewer("ann"))["items"]) == ["e:3", "e:4", "e:5", "e:6", "e:7", "u:6", "u:7"]


def test_the_defaults_are_200_per_recipient_and_500_for_everyone():
    s = CliNotificationService()
    for i in range(520):
        s.notify(note(f"e:{i}"))
    assert len(s.list(ALICE)["items"]) == 500
    for i in range(201):
        s.notify(note(f"u:{i}", **to("ann")))
    assert len([n for n in s.list(viewer("ann"))["items"] if n["key"].startswith("u:")]) == 200


def test_a_notification_for_two_people_stays_while_one_of_them_still_keeps_it():
    clock = Ticking()
    s = CliNotificationService(now=clock, max_items_per_user=1)
    s.notify(note("both", audienceUsers=["ann", "bob"]))
    clock.tick()
    s.notify(note("ann-only", **to("ann")))
    assert s.get("both") is not None
    assert [n["key"] for n in s.list(viewer("ann"))["items"]] == ["ann-only", "both"]


def test_the_limits_must_be_integers_of_at_least_one():
    with pytest.raises(ValueError):
        CliNotificationService(max_items_per_user=0)
    with pytest.raises(ValueError):
        CliNotificationService(max_items_per_user=True)


# ---------------------------------------------------------------- saving


class FakeScheduler:
    """Collects the scheduled saves; ``advance`` runs those that are due."""

    def __init__(self) -> None:
        self.now = 0.0
        self.pending: list[list] = []

    def __call__(self, delay: float, fn):
        entry = [self.now + delay, fn, False]
        self.pending.append(entry)

        class Handle:
            def cancel(_self) -> None:
                entry[2] = True

        return Handle()

    def advance(self, seconds: float) -> None:
        self.now += seconds
        for entry in list(self.pending):
            if not entry[2] and entry[0] <= self.now + 1e-9:
                self.pending.remove(entry)
                entry[1]()

    def active(self) -> int:
        return sum(1 for e in self.pending if not e[2])


def test_saves_250_ms_after_the_first_change_waiting_once_for_several_changes(tmp_path):
    file = str(tmp_path / "notifications.json")
    clock = FakeScheduler()
    s = CliNotificationService(file=file, scheduler=clock)

    def keys() -> list[str]:
        with open(file, encoding="utf-8") as f:
            return sorted(i["key"] for i in json.load(f)["items"])

    s.notify(note("a"))
    s.notify(note("b"))
    assert not os.path.exists(file)
    clock.advance(0.249)
    assert not os.path.exists(file)
    s.notify(note("c"))
    clock.advance(0.001)
    assert keys() == ["a", "b", "c"]
    assert clock.active() == 0
    # The next change starts a new wait
    s.notify(note("d"))
    clock.advance(0.249)
    assert keys() == ["a", "b", "c"]
    clock.advance(0.001)
    assert keys() == ["a", "b", "c", "d"]


def test_flush_writes_at_once_and_cancels_the_pending_save_nothing_pending_writes_nothing(tmp_path):
    file = str(tmp_path / "notifications.json")
    clock = FakeScheduler()
    s = CliNotificationService(file=file, scheduler=clock)
    s.flush()
    assert not os.path.exists(file)
    s.notify(note("a"))
    s.flush()
    with open(file, encoding="utf-8") as f:
        assert len(json.load(f)["items"]) == 1
    assert clock.active() == 0


def test_the_default_wait_writes_off_the_call_and_never_keeps_the_process_alive(tmp_path):
    file = str(tmp_path / "notifications.json")
    before = threading.active_count()
    s = CliNotificationService(file=file)
    s.notify(note("a"))
    assert not os.path.exists(file)
    # Without a running loop the wait is a daemon timer thread
    assert all(t.daemon for t in threading.enumerate() if isinstance(t, threading.Timer))
    assert threading.active_count() <= before + 1
    s.flush()
    assert os.path.exists(file)


async def test_with_a_running_loop_the_save_waits_on_the_loop(tmp_path):
    import asyncio

    file = str(tmp_path / "notifications.json")
    s = CliNotificationService(file=file)
    s.notify(note("a"))
    assert not os.path.exists(file)
    await asyncio.sleep(0.4)
    assert os.path.exists(file)


def test_a_service_that_was_never_flushed_still_writes_when_the_process_exits(tmp_path):
    file = str(tmp_path / "notifications.json")
    s = CliNotificationService(file=file, scheduler=FakeScheduler())
    s.notify(note("a"))
    assert not os.path.exists(file)
    flush_all_notification_services()
    with open(file, encoding="utf-8") as f:
        assert len(json.load(f)["items"]) == 1
    s.flush()


def test_the_server_flushes_the_notifications_when_it_shuts_down(tmp_path):
    from fastapi.testclient import TestClient

    from qodalis_cli import CliServerOptions, create_cli_server

    file = str(tmp_path / "n" / "notifications.json")
    cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), notifications={"file": file}))
    with TestClient(cli.app):
        cli.notifications.notify(note("a"))
        assert not os.path.exists(file)
    with open(file, encoding="utf-8") as f:
        assert "a" in [i["key"] for i in json.load(f)["items"]]
