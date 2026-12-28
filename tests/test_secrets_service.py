"""The secrets service: values in memory and on disk, scopes, change events, two copies over one shared settings store, a lost or wrong master key, a
corrupt file, redaction and limits."""

from __future__ import annotations

import asyncio
import json
import os
import stat

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import CliSecretKeys, generate_secret_key, load_secret_keys
from qodalis_cli.secrets.secret_stores import ConfigStoreSecretStore, JsonFileSecretStore
from qodalis_cli_server_abstractions import (
    CliSecretFilter,
    CliSecretSetOptions,
    InMemoryConfigStore,
    SecretNoKeyError,
    SecretScopeError,
    SecretValueError,
)


class Log:
    """A logger that keeps what it is told."""

    def __init__(self) -> None:
        self.warnings: list[str] = []

    def debug(self, message, *args) -> None:
        pass

    def info(self, message, *args) -> None:
        pass

    def warning(self, message, *args) -> None:
        self.warnings.append(message % args if args else message)

    def error(self, message, *args) -> None:
        self.warnings.append(message % args if args else message)


def keys_of(byte: int, tmp: str) -> CliSecretKeys:
    return load_secret_keys({"QCLI_SECRETS_KEY": (bytes([byte]) * 32).hex()}, tmp, allow_generated=False)


@pytest.fixture
def dir_(tmp_path):
    return str(tmp_path)


@pytest.fixture
def made(dir_):
    """``make(**options)`` builds a service over ``<dir>/secrets.json`` with the key ``01..``; every service made is stopped at the end."""
    services: list[CliSecrets] = []

    def make(**options) -> CliSecrets:
        options.setdefault("store", JsonFileSecretStore(os.path.join(dir_, "secrets.json")))
        options.setdefault("keys", keys_of(1, dir_))
        options.setdefault("logger", Log())
        service = CliSecrets(**options)
        services.append(service)
        return service

    yield make
    for service in services:
        service.stop()


async def test_set_then_get_sync_and_get_return_the_value_list_never_carries_a_value_field(made):
    s = made()
    await s.start()
    info = await s.set("db:password", "p@ss w\u00f6rd", CliSecretSetOptions(description="the db"))
    assert (info.name, info.owner, info.managed, info.version, info.readable, info.description) == ("db:password", None, False, 1, True, "the db")
    assert s.get_sync("db:password") == "p@ss w\u00f6rd"
    assert await s.get("db:password") == "p@ss w\u00f6rd"
    assert await s.resolve("secret://db:password") == "p@ss w\u00f6rd"
    assert s.resolve_sync("plain") == "plain"
    assert s.resolve_sync("secret://missing") is None
    listed = await s.list()
    assert listed["total"] == 1
    assert "value" not in listed["items"][0].to_dict()
    assert not hasattr(listed["items"][0], "value")
    assert "p@ss" not in json.dumps([i.to_dict() for i in listed["items"]])
    again = await s.set("db:password", "changed")
    assert again.version == 2
    assert again.rotated_at >= info.rotated_at
    assert await s.delete("db:password") is True
    assert await s.delete("db:password") is False
    assert s.get_sync("db:password") is None


async def test_the_json_file_is_mode_0600_and_holds_no_plain_value(made, dir_):
    file = os.path.join(dir_, "secrets.json")
    s = made()
    await s.start()
    await s.set("token", "super-secret-value")
    assert stat.S_IMODE(os.stat(file).st_mode) == 0o600
    text = open(file, encoding="utf-8").read()
    assert "super-secret-value" not in text
    parsed = json.loads(text)
    assert parsed["format"] == 1
    item = parsed["items"][0]
    assert (item["name"], item["version"], item["owner"], item["managed"]) == ("token", 1, None, False)
    assert len(item["kid"]) == 16
    # a new service over the same file reads it back
    s.stop()
    nxt = made()
    await nxt.start()
    assert nxt.get_sync("token") == "super-secret-value"


async def test_a_scoped_view_cannot_read_or_overwrite_another_plugins_secret_and_can_read_a_shared_one(made):
    s = made()
    await s.start()
    await s.set("shared", "S")
    await s.set("a:own", "A", CliSecretSetOptions(owner="a"))
    a, b = s.scoped("a"), s.scoped("b")
    assert a.get_sync("shared") == "S"
    assert a.get_sync("a:own") == "A"
    assert b.get_sync("a:own") is None
    assert await b.get("a:own") is None
    assert await b.describe("a:own") is None
    with pytest.raises(SecretScopeError):
        await b.set("a:own", "X")
    with pytest.raises(SecretScopeError):
        await a.set("shared", "X")
    with pytest.raises(SecretScopeError):
        await b.delete("a:own")
    made_ = await b.set("b:new", "B", CliSecretSetOptions(owner="other"))
    assert made_.owner == "b"
    assert sorted(i.name for i in (await b.list())["items"]) == ["b:new", "shared"]
    assert s.get_sync("a:own") == "A"


async def test_managed_secrets_are_listed_with_managed_true(made):
    s = made()
    await s.start()
    await s.set("config:p:key", "v", CliSecretSetOptions(managed=True, owner="p"))
    await s.set("plain", "v")
    managed = await s.list(CliSecretFilter(managed=True))
    assert [i.name for i in managed["items"]] == ["config:p:key"]
    assert managed["items"][0].managed is True
    assert [i.name for i in (await s.list(CliSecretFilter(q="PLA")))["items"]] == ["plain"]
    assert (await s.list(CliSecretFilter(owner="p")))["total"] == 1
    assert (await s.list(CliSecretFilter(owner=None)))["total"] == 1
    assert len((await s.list(CliSecretFilter(size=1, page=2)))["items"]) == 1
    with pytest.raises(SecretValueError):
        await s.set("connection:x", "v")


async def test_on_change_fires_for_set_and_delete(made):
    published: list[str] = []
    s = made(publish=lambda name, change: published.append(f"{change}:{name}"))
    await s.start()
    seen: list[str] = []
    off = s.on_change(lambda name, change: seen.append(f"{change}:{name}"))
    await s.set("x", "v")
    await s.delete("x")
    off()
    await s.set("y", "v")
    assert seen == ["set:x", "deleted:x"]
    assert published == ["set:x", "deleted:x", "set:y"]


async def test_a_second_service_on_the_same_config_store_secret_store_sees_a_write_after_refresh(dir_):
    settings = InMemoryConfigStore()
    keys = keys_of(1, dir_)
    one = CliSecrets(store=ConfigStoreSecretStore(settings), keys=keys, logger=Log())
    two = CliSecrets(store=ConfigStoreSecretStore(settings), keys=keys, logger=Log())
    try:
        await one.start()
        await two.start()
        seen: list[str] = []
        two.on_change(lambda name, change: seen.append(f"{change}:{name}"))
        await one.set("shared:key", "from one")
        assert two.get_sync("shared:key") is None
        await two.refresh()
        assert two.get_sync("shared:key") == "from one"
        assert seen == ["set:shared:key"]
        await two.set("shared:key", "from two")
        await one.refresh()
        assert one.get_sync("shared:key") == "from two"
        await one.delete("shared:key")
        await two.refresh()
        assert two.get_sync("shared:key") is None
        # the stored record is one JSON string per name under qcli.secrets / items
        await one.set("k2", "v")
        assert list((await settings.read("qcli.secrets", "items")).values) == ["k2"]
    finally:
        one.stop()
        two.stop()


async def test_two_copies_writing_the_same_secret_at_once_do_not_lose_a_version_silently(dir_):
    settings = InMemoryConfigStore()
    keys = keys_of(1, dir_)
    one = CliSecrets(store=ConfigStoreSecretStore(settings), keys=keys, logger=Log())
    two = CliSecrets(store=ConfigStoreSecretStore(settings), keys=keys, logger=Log())
    try:
        await one.start()
        await two.start()
        await one.set("k", "v1")
        # two has not refreshed: its write is based on version 0 and must not overwrite
        with pytest.raises(Exception) as err:
            await two.set("k", "v2")
        assert getattr(err.value, "code", None) == "conflict"
        await two.refresh()
        await two.set("k", "v2")
        assert "k" in (await settings.read("qcli.secrets", "items")).values
    finally:
        one.stop()
        two.stop()


async def test_a_shared_store_with_a_generated_key_is_not_writable_and_set_throws_no_key(made, dir_):
    keys = load_secret_keys({}, dir_, allow_generated=True)
    assert keys.source == "generated"
    log = Log()
    s = CliSecrets(store=ConfigStoreSecretStore(InMemoryConfigStore()), keys=keys, logger=log)
    await s.start()
    try:
        assert s.status().writable is False
        assert "QCLI_SECRETS_KEY" in "\n".join(log.warnings)
        with pytest.raises(SecretNoKeyError):
            await s.set("a", "b")
        with pytest.raises(SecretNoKeyError) as err:
            await s.set("a", "b")
        assert err.value.code == "no_key"
        # the same key with a file store is writable
        local = made(keys=keys)
        await local.start()
        assert (local.status().writable, local.status().key_source) == (True, "generated")
    finally:
        s.stop()


async def test_a_shared_store_without_any_key_is_not_writable_and_writes_are_refused(made, dir_):
    s = made(store=ConfigStoreSecretStore(InMemoryConfigStore()), keys=load_secret_keys({}, dir_, allow_generated=False), generate_key=lambda: generate_secret_key(dir_))
    await s.start()
    assert (s.status().key_source, s.status().writable) == ("none", False)
    with pytest.raises(SecretNoKeyError):
        await s.set("a", "b")
    assert not os.path.exists(os.path.join(dir_, "secrets.key"))
    s.stop()
    bare = made(keys=load_secret_keys({}, dir_, allow_generated=False))
    await bare.start()
    with pytest.raises(SecretNoKeyError):
        await bare.set("a", "b")


async def test_the_key_file_is_created_on_the_first_write_not_at_start(made, dir_):
    log = Log()
    key_file = os.path.join(dir_, "secrets.key")
    s = made(keys=load_secret_keys({}, dir_, allow_generated=False), generate_key=lambda: generate_secret_key(dir_), logger=log)
    await s.start()
    assert not os.path.exists(key_file)
    status = s.status()
    assert (status.key_source, status.writable, status.kid) == ("none", True, None)
    assert log.warnings == []
    await s.set("a", "value one")
    assert stat.S_IMODE(os.stat(key_file).st_mode) == 0o600
    assert (s.status().key_source, s.status().writable) == ("generated", True)
    assert len(s.status().kid) == 16
    assert len([w for w in log.warnings if "generated" in w]) == 1
    kid = s.status().kid
    await s.set("b", "value two")
    assert s.status().kid == kid
    assert len([w for w in log.warnings if "generated" in w]) == 1
    s.stop()
    # a later start finds the file
    nxt = made(keys=load_secret_keys({}, dir_, allow_generated=False), generate_key=lambda: generate_secret_key(dir_))
    await nxt.start()
    assert nxt.get_sync("a") == "value one"
    assert nxt.status().key_source == "generated"


def test_generate_secret_key_reads_the_file_when_another_process_created_it_first(dir_):
    first = generate_secret_key(dir_)
    second = generate_secret_key(dir_)
    assert second.current == first.current
    assert second.source == "generated"
    assert os.listdir(dir_) == ["secrets.key"]


async def test_a_scoped_view_never_sees_creates_or_overwrites_managed_secrets_and_cannot_use_reserved_names(made):
    s = made()
    await s.start()
    await s.set("config:p:k", "managed-value", CliSecretSetOptions(managed=True, owner=None))
    await s.set("connection:c:password", "conn-value", CliSecretSetOptions(managed=True, owner="p"))
    await s.set("shared", "S")
    p, q = s.scoped("p"), s.scoped("q")
    assert p.get_sync("config:p:k") is None
    assert q.get_sync("config:p:k") is None
    assert p.get_sync("connection:c:password") == "conn-value"  # its own managed secret
    assert q.get_sync("connection:c:password") is None
    assert await p.resolve("secret://config:p:k") is None
    assert q.resolve_sync("secret://connection:c:password") is None
    assert await p.describe("config:p:k") is None
    assert [i.name for i in (await p.list())["items"]] == ["connection:c:password", "shared"]
    assert [i.name for i in (await q.list())["items"]] == ["shared"]
    with pytest.raises(SecretValueError):
        await p.set("config:p:new", "x", CliSecretSetOptions(managed=True))
    with pytest.raises(SecretValueError):
        await p.set("connection:p:new", "x")
    with pytest.raises(SecretScopeError):
        await p.set("connection:c:password", "x")
    with pytest.raises(SecretScopeError):
        await p.set("config:p:k", "x")
    with pytest.raises(SecretScopeError):
        await p.delete("connection:c:password")
    own = await p.set("own", "mine", CliSecretSetOptions(managed=True))
    assert own.managed is False
    seen: list[str] = []
    p.on_change(lambda name, change: seen.append(name))
    await s.set("config:p:k", "again", CliSecretSetOptions(managed=True))
    await s.set("shared", "S2")
    await s.set("connection:c:password", "again", CliSecretSetOptions(managed=True))
    assert seen == ["shared", "connection:c:password"]
    assert s.get_sync("config:p:k") == "again"


async def test_starting_with_a_different_key_lists_the_secret_as_unreadable_keeps_the_record_bytes_get_sync_is_none(made, dir_):
    file = os.path.join(dir_, "secrets.json")
    first = made()
    await first.start()
    await first.set("db:password", "right key value")
    first.stop()
    before = open(file, encoding="utf-8").read()
    log = Log()
    second = CliSecrets(store=JsonFileSecretStore(file), keys=keys_of(2, dir_), logger=log)
    await second.start()
    try:
        assert second.get_sync("db:password") is None
        assert await second.get("db:password") is None
        kid_needed = json.loads(before)["items"][0]["kid"]
        item = (await second.list())["items"][0]
        assert (item.name, item.readable, item.kid) == ("db:password", False, kid_needed)
        assert (second.status().unreadable, second.status().writable) == (1, True)
        assert kid_needed in "\n".join(log.warnings)
        assert "right key value" not in "\n".join(log.warnings)
        assert open(file, encoding="utf-8").read() == before
        # other secrets still work and the unreadable record stays as it was
        await second.set("other", "fine")
        assert second.get_sync("other") == "fine"
        kept = next(i for i in json.loads(open(file, encoding="utf-8").read())["items"] if i["name"] == "db:password")
        assert kept == json.loads(before)["items"][0]
    finally:
        second.stop()
    # with the key back it reads again
    third = made()
    await third.start()
    assert third.get_sync("db:password") == "right key value"


async def test_a_previous_key_reads_the_record_and_rekey_wraps_it_under_the_current_key(made, dir_):
    file = os.path.join(dir_, "secrets.json")
    old = made()
    await old.start()
    await old.set("k", "value")
    old.stop()
    rotated = CliSecrets(
        store=JsonFileSecretStore(file),
        keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([9]) * 32).hex(), "QCLI_SECRETS_KEY_PREVIOUS": (bytes([1]) * 32).hex()}, dir_, allow_generated=False),
        logger=Log(),
    )
    await rotated.start()
    try:
        assert rotated.get_sync("k") == "value"
        assert (rotated.status().needs_rekey, rotated.status().unreadable) == (1, 0)
        assert len(rotated.status().previous_kids) == 1
        stored = json.loads(open(file, encoding="utf-8").read())["items"][0]
        assert await rotated.rekey() == {"rewrapped": 1, "unreadable": 0}
        after = json.loads(open(file, encoding="utf-8").read())["items"][0]
        assert after["kid"] == rotated.status().kid
        assert after["value"] == stored["value"]
        assert after["version"] == stored["version"]
        assert rotated.status().needs_rekey == 0
    finally:
        rotated.stop()


async def test_a_corrupt_secrets_json_is_moved_aside_and_the_service_starts_empty(dir_):
    file = os.path.join(dir_, "secrets.json")
    with open(file, "w", encoding="utf-8") as f:
        f.write("{ not json")
    log = Log()
    s = CliSecrets(store=JsonFileSecretStore(file, log), keys=keys_of(1, dir_), logger=log)
    await s.start()
    try:
        assert (await s.list())["total"] == 0
        moved = [f for f in os.listdir(dir_) if f.startswith("secrets.json.corrupt")]
        assert len(moved) == 1
        assert open(os.path.join(dir_, moved[0]), encoding="utf-8").read() == "{ not json"
        assert "corrupt" in "\n".join(log.warnings)
        await s.set("a", "b")
        assert len(json.loads(open(file, encoding="utf-8").read())["items"]) == 1
    finally:
        s.stop()


async def test_values_of_8_plus_characters_are_passed_to_redact_shorter_are_not(made):
    redacted: list[str] = []
    s = made(redact=redacted.append)
    await s.start()
    await s.set("long", "12345678")
    await s.set("short", "1234567")
    assert redacted == ["12345678"]
    s.stop()
    # values already stored are passed at start
    again: list[str] = []
    nxt = made(redact=again.append)
    await nxt.start()
    assert again == ["12345678"]


async def test_a_value_over_64_kib_is_refused(made):
    s = made()
    await s.start()
    await s.set("max", "x" * 65536)
    with pytest.raises(SecretValueError):
        await s.set("big", "x" * 65537)
    # bytes, not characters
    with pytest.raises(SecretValueError):
        await s.set("big2", "\u00e9" * 32769)
    with pytest.raises(SecretValueError):
        await s.set("bad name", "v")
    with pytest.raises(SecretValueError):
        await s.set("", "v")
    assert s.get_sync("big") is None


async def test_the_refresh_timer_of_a_shared_store_runs_every_refresh_ms_and_stop_clears_it(dir_):
    s = CliSecrets(store=ConfigStoreSecretStore(InMemoryConfigStore()), keys=keys_of(1, dir_), logger=Log(), refresh_ms=20)
    calls = [0]
    original = s.refresh

    async def counting() -> None:
        calls[0] += 1
        await original()

    s.refresh = counting  # type: ignore[method-assign]
    await s.start()
    await asyncio.sleep(0.15)
    assert calls[0] >= 3
    s.stop()
    await asyncio.sleep(0.02)
    stopped = calls[0]
    await asyncio.sleep(0.12)
    assert calls[0] == stopped
