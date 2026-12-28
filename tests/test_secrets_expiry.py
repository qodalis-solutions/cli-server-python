"""Expiry, rotation and the hourly check (spec 1b.3): the fixture's status rule, the service, rotate, and one notification per change of state."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_expiry import secret_status_of
from qodalis_cli.secrets.secret_expiry_monitor import SecretExpiryMonitor
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_server_abstractions import CliSecretFilter, CliSecretPut, SecretFieldsError

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json")
with open(FIXTURE, encoding="utf-8") as _f:
    VECTORS = json.load(_f)
DAY = 86_400_000


def ms_of(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000


def iso(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(ms % 1000):03d}Z"


class Log:
    def debug(self, *a) -> None: ...

    info = warning = error = debug


class Clock:
    def __init__(self) -> None:
        self.ms = ms_of("2026-12-28T12:00:00.000Z")

    def __call__(self) -> float:
        return self.ms


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def made(tmp_path, clock):
    services: list[CliSecrets] = []

    def make() -> CliSecrets:
        s = CliSecrets(
            store=JsonFileSecretStore(str(tmp_path / "secrets.json")),
            keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([1]) * 32).hex()}, str(tmp_path), allow_generated=False),
            logger=Log(), now=clock, due_soon_days=lambda: 14,
        )
        services.append(s)
        return s

    yield make
    for s in services:
        s.stop()


@pytest.mark.parametrize("case", VECTORS["secretStatus"]["cases"], ids=lambda c: c["name"])
def test_the_status_rule_of_the_fixture(case):
    got = secret_status_of(now=ms_of(case["now"]), rotated_at=case["rotatedAt"], expires_at=case.get("expiresAt"), rotate_every_days=case.get("rotateEveryDays"), due_soon_days=case["dueSoonDays"])
    assert got["status"] == case["status"]
    assert got.get("rotationDueAt") == case.get("rotationDueAt")


class TestExpiryOnASecret:
    async def test_is_set_derived_and_cleared_with_none_a_change_of_dates_makes_no_version(self, made, clock):
        s = made()
        await s.start()
        created = await s.put("a/b", CliSecretPut(value="value-one-1", expires_at=iso(clock.ms + 5 * DAY), rotate_every_days=30, on_expiry="block"))
        assert (created.expires_at, created.rotate_every_days, created.on_expiry, created.status, created.version) == (iso(clock.ms + 5 * DAY), 30, "block", "due_soon", 1)
        assert created.rotation_due_at == iso(ms_of(created.rotated_at) + 30 * DAY)
        moved = await s.put("a/b", CliSecretPut(expires_at=iso(clock.ms + 90 * DAY)))
        assert (moved.status, moved.version, moved.on_expiry) == ("ok", 1, "block")
        cleared = await s.put("a/b", CliSecretPut(expires_at=None, rotate_every_days=None, on_expiry="warn"))
        assert cleared.expires_at is None and cleared.rotate_every_days is None and cleared.rotation_due_at is None
        assert (cleared.on_expiry, cleared.status, cleared.version) == ("warn", "ok", 1)

    async def test_refuses_a_bad_date_a_rotation_period_outside_1_to_3650_and_an_unknown_on_expiry_naming_the_field(self, made):
        s = made()
        await s.start()
        for body, field in [
            ({"expires_at": "tomorrow"}, "expiresAt"), ({"rotate_every_days": 0}, "rotateEveryDays"), ({"rotate_every_days": 3651}, "rotateEveryDays"),
            ({"rotate_every_days": 1.5}, "rotateEveryDays"), ({"on_expiry": "ignore"}, "onExpiry"),
        ]:
            with pytest.raises(SecretFieldsError) as err:
                await s.put("x", CliSecretPut(value="abcd-efgh", **body))
            assert field in err.value.fields
        assert await s.describe("x") is None

    async def test_an_expired_secret_still_resolves_with_warn_and_is_unresolved_with_block_overdue_never_blocks(self, made, clock):
        s = made()
        await s.start()
        await s.put("w", CliSecretPut(value="warn-value-1", expires_at=iso(clock.ms + DAY)))
        await s.put("b", CliSecretPut(value="block-value-1", expires_at=iso(clock.ms + DAY), on_expiry="block"))
        await s.put("o", CliSecretPut(value="overdue-val-1", rotate_every_days=1, on_expiry="block"))
        assert s.get_sync("b") == "block-value-1"
        clock.ms += 2 * DAY
        assert (await s.describe("w")).status == "expired"
        assert s.get_sync("w") == "warn-value-1"
        assert s.get_sync("b") is None
        assert s.resolve_sync("secret://b") is None
        info = await s.describe("b")
        assert (info.status, info.readable) == ("expired", True)
        assert (await s.describe("o")).status == "overdue"
        assert s.get_sync("o") == "overdue-val-1"

    async def test_a_certificate_expires_at_its_not_after_unless_it_has_its_own_date(self, made, clock):
        s = made()
        await s.start()
        old = VECTORS["secretFields"]["certificates"]["expired"]["certificate"]
        info = await s.put("tls/old", CliSecretPut(type="certificate", fields={"certificate": old}))
        assert info.status == "expired"
        assert info.expires_at == info.certificate["notAfter"]
        own = await s.put("tls/old2", CliSecretPut(type="certificate", fields={"certificate": old}, expires_at=iso(clock.ms + 400 * DAY)))
        assert own.status == "ok"

    async def test_list_filters_by_status_and_sorts_by_expires_at_the_secrets_with_no_date_last(self, made, clock):
        s = made()
        await s.start()
        await s.put("far", CliSecretPut(value="far-value-xx", expires_at=iso(clock.ms + 300 * DAY)))
        await s.put("soon", CliSecretPut(value="soon-value-x", expires_at=iso(clock.ms + 3 * DAY)))
        await s.put("none", CliSecretPut(value="none-value-x"))
        await s.put("gone", CliSecretPut(value="gone-value-x", expires_at=iso(clock.ms - DAY)))
        names = lambda r: [i.name for i in r["items"]]  # noqa: E731
        assert names(await s.list(CliSecretFilter(status="due_soon"))) == ["soon"]
        assert names(await s.list(CliSecretFilter(status="expired"))) == ["gone"]
        assert names(await s.list(CliSecretFilter(sort="expiresAt"))) == ["gone", "soon", "far", "none"]
        assert names(await s.list(CliSecretFilter(sort="expiresAt", dir="desc"))) == ["far", "soon", "gone", "none"]

    async def test_the_record_keeps_the_dates_after_the_description_in_the_order_node_writes_them(self, made, tmp_path, clock):
        s = made()
        await s.start()
        await s.put("k", CliSecretPut(value="value-one-1", description="d", expires_at=iso(clock.ms + DAY), rotate_every_days=7, on_expiry="block"))
        with open(tmp_path / "secrets.json", encoding="utf-8") as f:
            keys = list(json.load(f)["items"][0].keys())
        assert keys == ["name", "owner", "managed", "createdAt", "updatedAt", "format", "type", "description", "expiresAt", "rotateEveryDays", "onExpiry", "version",
                        "rotatedAt", "kid", "wrappedKey", "value", "fields"]


class TestRotate:
    async def test_a_text_secret_gets_a_generated_value_as_a_new_version_with_the_comment_and_no_value_is_returned(self, made):
        s = made()
        await s.start()
        await s.put("t", CliSecretPut(value="old-value-123"))
        info = await s.rotate("t", {"generate": {"kind": "token"}, "comment": "quarterly", "by": "ann"})
        assert info.version == 2
        assert s.get_sync("t") not in json.dumps(info.to_dict())
        import re

        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", s.get_sync("t"))
        first = (await s.versions("t"))["items"][0]
        assert (first.version, first.created_by, first.comment, first.current) == (2, "ann", "quarterly", True)
        assert await s.reveal_version("t", 1) == "old-value-123"

    async def test_a_login_rotates_its_password_by_default_a_keyvalue_needs_the_field_a_given_value_is_used_a_certificate_cannot_rotate(self, made):
        import re

        s = made()
        await s.start()
        await s.put("l", CliSecretPut(type="login", fields={"username": "ann", "password": "pw-original-1"}))
        await s.rotate("l", {"generate": {"kind": "password", "length": 20}})
        assert s.get_sync("l", "username") == "ann"
        assert len(s.get_sync("l")) == 20
        await s.put("kv", CliSecretPut(type="keyvalue", fields={"A": "one-111", "B": "two-222"}))
        with pytest.raises(SecretFieldsError):
            await s.rotate("kv", {"generate": {"kind": "hex"}})
        await s.rotate("kv", {"generate": {"kind": "hex", "length": 4}, "field": "B"})
        assert s.get_sync("kv", "A") == "one-111"
        assert re.fullmatch(r"[0-9a-f]{8}", s.get_sync("kv", "B"))
        await s.rotate("l", {"value": "given-by-hand-1", "comment": "by hand"})
        assert s.get_sync("l") == "given-by-hand-1"
        with pytest.raises(SecretFieldsError):
            await s.rotate("l", {})
        with pytest.raises(SecretFieldsError):
            await s.rotate("l", {"value": "x", "generate": {"kind": "hex"}})
        await s.put("c", CliSecretPut(type="certificate", fields={"certificate": VECTORS["secretFields"]["certificates"]["a"]["certificate"]}))
        with pytest.raises(SecretFieldsError):
            await s.rotate("c", {"generate": {"kind": "hex"}, "field": "certificate"})

    async def test_rotation_sets_rotated_at_which_moves_the_rotation_due_date(self, made, clock):
        s = made()
        await s.start()
        await s.put("r", CliSecretPut(value="rot-value-1", rotate_every_days=30))
        clock.ms += 40 * DAY
        assert (await s.describe("r")).status == "overdue"
        await s.rotate("r", {"generate": {"kind": "hex"}})
        info = await s.describe("r")
        assert (info.status, info.rotated_at) == ("ok", iso(clock.ms))


class Notes:
    """The notification service as the monitor needs it."""

    def __init__(self, start=None) -> None:
        self.items: dict[str, dict] = dict(start or {})

    def notify(self, n):
        self.items[n["key"]] = dict(n)
        return n

    def resolve(self, key):
        return self.items.pop(key, None) is not None

    def resolve_missing(self, prefix, keep):
        kept = set(keep)
        gone = [k for k in self.items if k.startswith(prefix) and k not in kept]
        for k in gone:
            del self.items[k]
        return len(gone)

    def get(self, key):
        return self.items.get(key)


def monitor_rig(secrets, clock, notes=None):
    notes = notes or Notes()
    events: list[dict] = []
    health: list[tuple] = []
    monitor = SecretExpiryMonitor(
        secrets=secrets, notifications=notes, publish=events.append,
        health_ok=lambda: health.append(("ok", None)), health_failing=lambda m: health.append(("failing", m)), now=clock,
    )
    return notes, events, health, monitor


class TestTheHourlyCheck:
    async def test_one_notification_one_event_and_a_health_entry_for_each_change_of_state_none_repeated_resolved_when_ok_again_no_value_in_any(self, made, clock):
        s = made()
        await s.start()
        await s.put("db/pw", CliSecretPut(value="super-secret-value-1", expires_at=iso(clock.ms + 3 * DAY)))
        await s.put("fine", CliSecretPut(value="fine-value-111"))
        await s.put("old", CliSecretPut(value="old-secret-111", expires_at=iso(clock.ms - DAY)))
        notes, events, health, monitor = monitor_rig(s, clock)
        monitor.check()
        assert sorted(notes.items) == ["secret.expiry:db/pw", "secret.expiry:old"]
        old = notes.items["secret.expiry:old"]
        assert (old["kind"], old["severity"], old["requiredPermission"], old["data"]) == ("secret", "error", "secrets:admin", {"name": "old", "status": "expired"})
        soon = notes.items["secret.expiry:db/pw"]
        assert (soon["severity"], soon["data"]["status"]) == ("warning", "due_soon")
        assert sorted(f"{e['name']}:{e['status']}" for e in events) == ["db/pw:due_soon", "old:expired"]
        assert health[-1] == ("failing", "1 secret expired, 1 due soon")
        monitor.check()
        monitor.check()
        assert len(events) == 2
        clock.ms += 4 * DAY
        monitor.check()
        assert "db/pw:expired" in [f"{e['name']}:{e['status']}" for e in events]
        assert len(events) == 3
        await s.put("db/pw", CliSecretPut(expires_at=iso(clock.ms + 200 * DAY)))
        monitor.check()
        assert "secret.expiry:db/pw" not in notes.items
        await s.delete("old")
        monitor.check()
        assert not notes.items
        assert health[-1][0] == "ok"
        blob = json.dumps([list(notes.items.values()), events, health])
        assert "super-secret" not in blob and "old-secret" not in blob and "fine-value" not in blob

    async def test_a_restart_with_the_notifications_kept_makes_no_new_event_for_an_unchanged_state_and_one_for_a_changed_state(self, made, clock):
        s = made()
        await s.start()
        await s.put("x", CliSecretPut(value="x-value-11111", expires_at=iso(clock.ms + DAY)))
        notes, events, _, monitor = monitor_rig(s, clock)
        monitor.check()
        assert len(events) == 1
        _, second_events, _, second = monitor_rig(s, clock, notes)
        second.check()
        assert second_events == []
        clock.ms += 2 * DAY
        _, third_events, _, third = monitor_rig(s, clock, notes)
        third.check()
        assert [e["status"] for e in third_events] == ["expired"]

    async def test_start_checks_at_once_and_stop_ends_the_timer(self, made, clock):
        s = made()
        await s.start()
        await s.put("x", CliSecretPut(value="x-value-11111", expires_at=iso(clock.ms + DAY)))
        _, events, _, monitor = monitor_rig(s, clock)
        monitor.start()
        assert len(events) == 1
        monitor.stop()
