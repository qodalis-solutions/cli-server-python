"""Usage counters (spec 1b.5): per secret and consumer, 90 days, flushed to a file; never_used and last_used_at follow from them."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import pytest

from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli.secrets.secret_usage import SecretUsageStore
from qodalis_cli_server_abstractions import CliSecretFilter, CliSecretPut

DAY = 86_400_000


def ms_of(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000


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


class TestTheUsageStore:
    def test_counts_per_consumer_and_day_keeps_the_first_and_last_use_and_drops_what_is_older_than_90_days(self, tmp_path, clock):
        u = SecretUsageStore(file=str(tmp_path / "secrets-usage.json"), now=clock)
        u.record("a", "plugin:weather")
        u.record("a", "plugin:weather")
        clock.ms += DAY
        u.record("a", "flow:nightly")
        u.record("a", "plugin:weather")
        rows = u.consumers("a")
        assert len(rows) == 2
        weather = next(r for r in rows if r["consumer"] == "plugin:weather")
        assert weather == {"consumer": "plugin:weather", "firstUsedAt": "2026-12-28T12:00:00.000Z", "lastUsedAt": "2026-12-29T12:00:00.000Z", "count": 3,
                           "days": {"2026-12-28": 2, "2026-12-29": 1}}
        assert u.last_used_at("a") == "2026-12-29T12:00:00.000Z"
        assert u.last_used_at("b") is None
        clock.ms += 89 * DAY
        assert len(u.consumers("a")) == 2
        clock.ms += 2 * DAY
        assert u.consumers("a") == []
        assert u.last_used_at("a") is None
        u.stop()

    def test_is_flushed_at_stop_read_again_at_start_holds_no_value_and_a_deleted_secret_is_forgotten(self, tmp_path, clock):
        file = str(tmp_path / "secrets-usage.json")
        u = SecretUsageStore(file=file, now=clock)
        u.record("db/pw", "connection:main")
        assert not os.path.exists(file)
        u.flush()
        with open(file, encoding="utf-8") as f:
            assert json.load(f)["format"] == 1
        u.record("db/pw", "connection:main")
        u.stop()
        again = SecretUsageStore(file=file, now=clock)
        again.load()
        row = again.consumers("db/pw")[0]
        assert (row["consumer"], row["count"]) == ("connection:main", 2)
        again.forget("db/pw")
        again.stop()
        third = SecretUsageStore(file=file, now=clock)
        third.load()
        assert third.consumers("db/pw") == []
        third.stop()

    def test_the_file_is_one_line_of_json_with_the_keys_node_writes(self, tmp_path, clock):
        file = str(tmp_path / "secrets-usage.json")
        u = SecretUsageStore(file=file, now=clock)
        u.record("a", "flow:x")
        u.stop()
        with open(file, encoding="utf-8") as f:
            text = f.read()
        assert text == '{"format":1,"items":{"a":{"flow:x":{"firstUsedAt":"2026-12-28T12:00:00.000Z","lastUsedAt":"2026-12-28T12:00:00.000Z","days":{"2026-12-28":1}}}}}'

    def test_survives_a_damaged_file_and_a_missing_one_and_keeps_memory_only_with_file_false(self, tmp_path, clock):
        file = tmp_path / "secrets-usage.json"
        file.write_text("{not json")
        u = SecretUsageStore(file=str(file), now=clock)
        u.load()
        u.record("a", "x")
        assert u.last_used_at("a") is not None
        u.stop()
        mem = SecretUsageStore(file=False, now=clock)
        mem.record("a", "x")
        mem.stop()
        assert os.listdir(tmp_path) == ["secrets-usage.json"]


class TestTheVaultCountsUse:
    @pytest.fixture
    def make(self, tmp_path, clock):
        made: list[CliSecrets] = []

        def build():
            usage = SecretUsageStore(file=False, now=clock)
            s = CliSecrets(
                store=JsonFileSecretStore(str(tmp_path / "secrets.json")),
                keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([1]) * 32).hex()}, str(tmp_path), allow_generated=False),
                logger=Log(), now=clock, usage=usage,
            )
            made.append(s)
            return s, usage

        yield build
        for s in made:
            s.stop()

    async def test_a_consumer_view_counts_each_successful_read_a_plugin_view_counts_as_plugin_id_a_plain_read_counts_nothing(self, make):
        s, usage = make()
        await s.start()
        await s.set("shared", "shared-value-1")
        await s.put("p", CliSecretPut(type="login", fields={"password": "pw-value-1111", "username": "ann"}))
        s.get_sync("shared")
        assert usage.consumers("shared") == []
        flow = s.use("flow:nightly")
        assert flow.get_sync("shared") == "shared-value-1"
        assert flow.resolve_sync("secret://p#username") == "ann"
        assert flow.get_sync("missing") is None
        assert flow.resolve_sync("plain text") == "plain text"
        assert len(usage.consumers("shared")) == 1
        row = usage.consumers("p")[0]
        assert (row["consumer"], row["count"]) == ("flow:nightly", 1)
        assert usage.consumers("missing") == []
        assert s.scoped("weather").get_sync("shared") == "shared-value-1"
        assert sorted(r["consumer"] for r in usage.consumers("shared")) == ["flow:nightly", "plugin:weather"]

    async def test_last_used_at_is_in_the_info_never_used_filters_and_last_used_at_sorts_never_used_last_and_delete_forgets_the_counters(self, make, clock):
        s, usage = make()
        await s.start()
        for name in "abc":
            await s.set(name, f"{name}-value-1111")
        s.use("x").get_sync("b")
        clock.ms += DAY
        s.use("x").get_sync("a")
        assert (await s.describe("a")).last_used_at == "2026-12-29T12:00:00.000Z"
        assert (await s.describe("c")).last_used_at is None
        names = lambda r: [i.name for i in r["items"]]  # noqa: E731
        assert names(await s.list(CliSecretFilter(never_used=True))) == ["c"]
        assert names(await s.list(CliSecretFilter(sort="lastUsedAt", dir="desc"))) == ["a", "b", "c"]
        assert names(await s.list(CliSecretFilter(sort="lastUsedAt"))) == ["b", "a", "c"]
        clock.ms += 100 * DAY
        assert names(await s.list(CliSecretFilter(never_used=True))) == ["a", "b", "c"]
        await s.delete("a")
        assert usage.consumers("a") == []
