"""CliRedisConfigStore (qodalis-cli-server-plugin-config-redis): the store
contract on a fake Redis (fakeredis when installed with Lua support, else an
in-test fake running the write script's logic), keys and hashes, the atomic
version check under concurrent writers, TTL, describe() without
credentials, and per-provider use in a server.  With QCLI_TEST_REDIS (a
redis:// URL) the contract also runs against a real Redis.

Ported from cli-server-node ``src/__tests__/config-redis.test.ts``."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sys
import time
import uuid
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.create_cli_server import CliServerConfigOptions
from qodalis_cli.models.cli_installed_plugin import CliInstalledPlugin
from qodalis_cli_config_redis import (
    DEFAULT_REDIS_CONFIG_KEY_PREFIX,
    REDIS_CONFIG_VERSIONS_SCRIPT,
    REDIS_CONFIG_WRITE_SCRIPT,
    CliRedisConfigStore,
)
from qodalis_cli_server_abstractions.config import (
    CliConfigConflictError,
    CliConfigSectionDefinition,
    CliConfigSettingDefinition,
    CliConfigStoredSection,
    CliStoredConfigProvider,
    InMemoryConfigStore,
    cli_config_context,
    describe_cli_config_store_line,
)
from tests.config_store_contract import ConfigStoreContract

try:  # fakeredis runs Lua scripts only with lupa installed
    import fakeredis  # type: ignore[import-not-found]
    import lupa  # type: ignore[import-not-found]  # noqa: F401

    HAS_FAKEREDIS = True
except ImportError:
    HAS_FAKEREDIS = False


class FakeRedis:
    """The commands the store uses, in memory: HGETALL, and EVAL of the write
    script (checked to be that script) with its compare-and-set semantics.
    ``before_eval`` runs before each script, to let a test write in between
    (another server)."""

    def __init__(self, options: Optional[dict[str, Any]] = None) -> None:
        self.options = {"host": "cache", "port": 6379, "db": 0} if options is None else options
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int] = {}
        self.calls: list[str] = []
        self.before_eval: Optional[Callable[[], Awaitable[None]]] = None
        self.closed = False

    async def hgetall(self, key: str) -> dict[bytes, bytes]:
        self.calls.append(f"HGETALL {key}")
        await asyncio.sleep(0)  # a round trip: other writers may run meanwhile
        return {k.encode(): v.encode() for k, v in self.hashes.get(key, {}).items()}

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        if script == REDIS_CONFIG_VERSIONS_SCRIPT:
            keys = [str(a) for a in args[:numkeys]]
            self.calls.append(f"EVAL-VERSIONS {' '.join(keys)}")
            return [int(self.hashes.get(k, {}).get("version", "0")) for k in keys]
        assert script == REDIS_CONFIG_WRITE_SCRIPT
        assert numkeys == 1
        hook, self.before_eval = self.before_eval, None
        if hook is not None:
            await hook()
        key, expected, values, updated_at, ttl = (str(a) for a in args)
        self.calls.append(f"EVAL {key} {expected}")
        # The script runs atomically: no await from here on
        current_hash = self.hashes.get(key, {})
        current = int(current_hash.get("version", "0"))
        if current != int(expected):
            return [0, current]
        nxt = current + 1
        self.hashes[key] = {**current_hash, "version": str(nxt), "values": values, "updatedAt": updated_at}
        if int(ttl) > 0:
            self.ttls[key] = int(ttl)
        return [1, nxt]

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def real_redis(monkeypatch):
    """The real redis package, also when another test module replaced it in
    ``sys.modules`` with a mock (the data explorer providers' tests do);
    their modules are put back afterwards."""
    for name in [m for m in sys.modules if m == "redis" or m.startswith("redis.")]:
        if not hasattr(sys.modules[name], "__file__"):
            monkeypatch.delitem(sys.modules, name)
    for name in ("redis", "redis.asyncio"):
        monkeypatch.setitem(sys.modules, name, importlib.import_module(name))


# ---------------------------------------------------------------------------
# The store contract
# ---------------------------------------------------------------------------


class TestStoreContractOnAFakeRedis(ConfigStoreContract):
    @pytest.fixture
    async def store(self):
        yield CliRedisConfigStore(client=FakeRedis())


@pytest.mark.skipif(not HAS_FAKEREDIS, reason="fakeredis with lupa not installed")
class TestStoreContractOnFakeredis(ConfigStoreContract):
    @pytest.fixture
    async def store(self):
        client = fakeredis.FakeAsyncRedis()
        yield CliRedisConfigStore(client=client)
        await client.aclose()


# ---------------------------------------------------------------------------
# CliRedisConfigStore
# ---------------------------------------------------------------------------


class TestCliRedisConfigStore:
    async def test_versions_asks_the_versions_of_the_sections_in_one_script_call_0_for_a_section_with_nothing_stored(self):
        redis = FakeRedis()
        store = CliRedisConfigStore(client=redis)
        await store.write("p", "s", {"a": 1})
        await store.write("p", "s", {"a": 2})
        assert await store.versions([("p", "s"), ("p", "none")]) == [2, 0]
        assert [c for c in redis.calls if c.startswith("EVAL-VERSIONS")] == [
            f"EVAL-VERSIONS {store.key_of('p', 's')} {store.key_of('p', 'none')}"
        ]
        assert await store.versions([]) == []

    async def test_one_hash_per_provider_section_under_the_key_prefix(self):
        redis = FakeRedis()
        store = CliRedisConfigStore(client=redis)
        assert store.key_prefix == DEFAULT_REDIS_CONFIG_KEY_PREFIX
        await store.write("jobs", "history", {"maxAge": "30d", "tags": ["a"]})
        assert list(redis.hashes) == ["qcli:config:jobs:history"]
        stored = redis.hashes["qcli:config:jobs:history"]
        assert json.loads(stored["values"]) == {"maxAge": "30d", "tags": ["a"]}
        assert stored["version"] == "1"
        assert datetime.fromisoformat(stored["updatedAt"].replace("Z", "+00:00")).tzinfo is not None
        assert stored["updatedAt"].endswith("Z")
        custom = CliRedisConfigStore(client=redis, key_prefix="app:settings/")
        await custom.write("jobs", "history", {"a": 1})
        assert custom.key_of("jobs", "history") == "app:settings/jobs:history"
        assert "app:settings/jobs:history" in redis.hashes
        assert (await store.read("jobs", "history")).version == 1

    def test_is_the_database_source_persistent(self):
        store = CliRedisConfigStore(client=FakeRedis())
        assert store.source == "database"
        assert store.describe().persistent is True

    def test_describes_itself_by_host_port_database_and_prefix(self):
        assert CliRedisConfigStore(client=FakeRedis()).describe().to_dict() == {
            "kind": "redis", "title": "Redis", "detail": "cache:6379/0, prefix qcli:config", "persistent": True,
        }
        other = CliRedisConfigStore(client=FakeRedis({"host": "redis.internal", "port": 6380, "db": 3}), key_prefix="app:")
        assert other.describe().detail == "redis.internal:6380/3, prefix app"
        assert describe_cli_config_store_line(other.describe()) == "Redis (redis.internal:6380/3, prefix app), kept across restarts"
        socket = CliRedisConfigStore(client=FakeRedis({"path": "/run/redis.sock"}), key_prefix="")
        assert socket.describe().detail == "/run/redis.sock/0"
        assert CliRedisConfigStore(client=FakeRedis({})).describe().detail == "localhost:6379/0, prefix qcli:config"

    async def test_describe_never_shows_the_password_or_user_of_a_url(self, real_redis):
        store = CliRedisConfigStore(url="redis://admin:s3cr3t-pass@cache.internal:6390/4", key_prefix="qcli:cfg:")
        only = CliRedisConfigStore(url="redis://:another-secret@localhost:6379")
        try:
            described = store.describe().to_dict()
            assert described == {
                "kind": "redis", "title": "Redis", "detail": "cache.internal:6390/4, prefix qcli:cfg", "persistent": True,
            }
            assert "s3cr3t" not in json.dumps(described) and "admin" not in json.dumps(described)
            assert "another-secret" not in json.dumps(only.describe().to_dict())
            socket = CliRedisConfigStore(url="unix:///run/redis.sock?db=2")
            assert socket.describe().detail == "/run/redis.sock/2, prefix qcli:config"
            await socket.close()
        finally:
            await store.close()
            await only.close()

    def test_needs_a_client_or_a_url_and_refuses_a_bad_ttl(self):
        with pytest.raises(ValueError, match="CliRedisConfigStore needs a client or a url"):
            CliRedisConfigStore()
        with pytest.raises(ValueError, match="ttl_seconds must be a whole number of seconds"):
            CliRedisConfigStore(client=FakeRedis(), ttl_seconds=-1)
        with pytest.raises(ValueError, match="ttl_seconds"):
            CliRedisConfigStore(client=FakeRedis(), ttl_seconds=1.5)  # type: ignore[arg-type]

    async def test_a_write_with_an_expected_version_that_lost_the_race_is_a_conflict_with_the_winning_version(self):
        redis = FakeRedis()
        store = CliRedisConfigStore(client=redis)
        other = CliRedisConfigStore(client=redis)
        await store.write("p", "s", {"a": 1})

        async def theirs() -> None:
            # Between this server's read and its script, the other one writes
            await other.write("p", "s", {"a": "theirs"})

        redis.before_eval = theirs
        with pytest.raises(CliConfigConflictError) as info:
            await store.write("p", "s", {"a": "mine"}, 1)
        assert info.value.current_version == "2"
        assert await store.read("p", "s") == CliConfigStoredSection({"a": "theirs"}, 2)

    async def test_a_write_without_an_expected_version_that_lost_the_race_is_retried_on_the_new_values(self):
        redis = FakeRedis()
        store = CliRedisConfigStore(client=redis)
        other = CliRedisConfigStore(client=redis)
        await store.write("p", "s", {"a": 1})

        async def theirs() -> None:
            await other.write("p", "s", {"b": 2})

        redis.before_eval = theirs
        assert await store.write("p", "s", {"c": 3}) == CliConfigStoredSection({"a": 1, "b": 2, "c": 3}, 3)
        assert len([c for c in redis.calls if c.startswith("EVAL")]) == 4

    async def test_gives_up_after_max_retries_when_the_section_keeps_changing(self):
        redis = FakeRedis()
        store = CliRedisConfigStore(client=redis, max_retries=2)
        other = CliRedisConfigStore(client=redis)
        racing = [0]

        async def race() -> None:
            racing[0] += 1
            await other.write("p", "s", {"n": racing[0]})
            redis.before_eval = race

        redis.before_eval = race
        with pytest.raises(RuntimeError, match=r"config section p\.s: too many concurrent writes"):
            await store.write("p", "s", {"mine": True})
        redis.before_eval = None
        assert racing[0] == 3

    async def test_ttl_seconds_expires_a_section_after_its_last_change_none_by_default(self):
        redis = FakeRedis()
        await CliRedisConfigStore(client=redis).write("p", "kept", {"a": 1})
        await CliRedisConfigStore(client=redis, ttl_seconds=3600).write("p", "expiring", {"a": 1})
        assert "qcli:config:p:kept" not in redis.ttls
        assert redis.ttls["qcli:config:p:expiring"] == 3600

    async def test_unreadable_values_or_versions_read_as_empty(self):
        redis = FakeRedis()
        redis.hashes["qcli:config:p:s"] = {"values": "{oops", "version": "x"}
        redis.hashes["qcli:config:p:t"] = {"values": "[1,2]", "version": "4"}
        store = CliRedisConfigStore(client=redis)
        assert await store.read("p", "s") == CliConfigStoredSection({}, 0)
        assert await store.read("p", "t") == CliConfigStoredSection({}, 4)

    async def test_an_unexpected_script_reply_is_an_error(self):
        redis = FakeRedis()

        async def nope(*args: Any) -> Any:
            return "nope"

        redis.eval = nope  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="unexpected reply from Redis: 'nope'"):
            await CliRedisConfigStore(client=redis).write("p", "s", {"a": 1})

    async def test_close_ends_only_a_client_it_created(self, real_redis):
        shared = FakeRedis()
        await CliRedisConfigStore(client=shared).close()
        assert shared.closed is False
        owned = CliRedisConfigStore(url="redis://localhost:6379/0")
        await owned.close()

    def test_is_listed_as_an_installed_plugin_package(self):
        plugin = CliInstalledPlugin.from_distribution("qodalis-cli-server-plugin-config-redis")
        assert plugin.name == "Config Redis"
        assert plugin.icon == "🔴"
        assert plugin.version is None or plugin.version.startswith("1.")


# ---------------------------------------------------------------------------
# One provider of a server
# ---------------------------------------------------------------------------


class TestCliRedisConfigStoreForOneProviderOfAServer:
    def test_a_provider_in_redis_the_rest_in_the_default_store(self):
        redis = FakeRedis({"host": "cache", "port": 6379, "db": 0})
        redis_store = CliRedisConfigStore(client=redis)
        fallback = InMemoryConfigStore()
        limits = {"maxAge": "30d"}
        provider = CliStoredConfigProvider(
            id="history",
            title="History",
            sections=[CliConfigSectionDefinition(id="main", settings=[
                CliConfigSettingDefinition(
                    key="maxAge", type="string", default="30d", apply=lambda v: limits.__setitem__("maxAge", str(v)),
                ),
            ])],
        )
        cli = create_cli_server(CliServerOptions(
            config=CliServerConfigOptions(store=fallback, stores={"history": redis_store}),
            configure=lambda b: b.add_config_provider(provider),
        ))
        context = cli_config_context(None, "api")
        with TestClient(cli.app) as client:
            views = {p["id"]: p for p in client.portal.call(cli.config.list, context)}
            assert views["history"]["store"] == {
                "kind": "redis", "title": "Redis", "detail": "cache:6379/0, prefix qcli:config", "persistent": True,
            }
            assert views["custom"]["store"] == {"kind": "memory", "title": "In memory", "detail": "", "persistent": False}
            client.portal.call(cli.config.update, "history", "main", {"changes": {"maxAge": "7d"}}, context)
            assert limits["maxAge"] == "7d"
            assert json.loads(redis.hashes["qcli:config:history:main"]["values"]) == {"maxAge": "7d"}
            assert client.portal.call(fallback.read, "history", "main") == CliConfigStoredSection({}, 0)
            res = client.post("/api/v1/qcli/execute", json={
                "command": "config", "chainCommands": ["list"], "rawCommand": "config list",
            })
            rows = res.json()["outputs"][1]["rows"]
            assert any(r[0] == "history" and r[6] == "Redis (cache:6379/0, prefix qcli:config)" for r in rows)


    def test_a_save_while_redis_is_down_is_a_503_with_the_code_and_the_config_health_entry_fails(self, real_redis):
        from redis import exceptions as rex

        class Down(FakeRedis):
            down = False

            async def hgetall(self, key: str) -> Any:
                if self.down:
                    raise rex.TimeoutError("Timeout reading from socket")
                return await super().hgetall(key)

        redis = Down({"host": "cache", "port": 6379, "db": 0})
        store = CliRedisConfigStore(client=redis)
        provider = CliStoredConfigProvider(
            id="history", title="History",
            sections=[CliConfigSectionDefinition(id="main", settings=[CliConfigSettingDefinition(key="maxAge", type="string", default="30d")])],
        )
        cli = create_cli_server(CliServerOptions(
            config=CliServerConfigOptions(store=InMemoryConfigStore(), stores={"history": store}),
            configure=lambda b: b.add_config_provider(provider),
        ))
        cli.builder.service_health.register("config", "Settings store")
        context = cli_config_context(None, "api")
        with TestClient(cli.app) as client:
            from qodalis_cli_server_abstractions.config import CliConfigError

            redis.down = True  # after the start, which reads the stored values
            with pytest.raises(CliConfigError) as info:
                client.portal.call(cli.config.update, "history", "main", {"changes": {"maxAge": "7d"}}, context)
            body = info.value.to_dict()
            assert info.value.status == 503 and body["code"] == "store_unavailable" and body["error"].startswith("the settings store (Redis) cannot be reached")
            assert next(s for s in cli.builder.service_health.state() if s["id"] == "config")["state"] == "failing"
            cli.builder.stop_config_recovery()


# ---------------------------------------------------------------------------
# A real Redis (QCLI_TEST_REDIS)
# ---------------------------------------------------------------------------

REDIS_URL = os.environ.get("QCLI_TEST_REDIS")
RUN_PREFIX = f"qcli:test:{os.getpid()}:{int(time.time() * 1000)}:"


async def _remove_test_keys() -> None:
    import redis.asyncio as aioredis

    client = aioredis.Redis.from_url(REDIS_URL)
    try:
        keys = [k async for k in client.scan_iter(match=f"{RUN_PREFIX}*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


@pytest.mark.skipif(not REDIS_URL, reason="QCLI_TEST_REDIS not set")
class TestStoreContractOnARealRedis(ConfigStoreContract):
    @pytest.fixture
    async def store(self, real_redis):
        store = CliRedisConfigStore(url=REDIS_URL, key_prefix=f"{RUN_PREFIX}{uuid.uuid4().hex}:")
        try:
            yield store
        finally:
            await store.close()
            await _remove_test_keys()


@pytest.mark.skipif(not REDIS_URL, reason="QCLI_TEST_REDIS not set")
async def test_real_redis_two_stores_racing_on_one_section_no_change_lost_stale_versions_refused(real_redis):
    a = CliRedisConfigStore(url=REDIS_URL, key_prefix=f"{RUN_PREFIX}race:")
    b = CliRedisConfigStore(url=REDIS_URL, key_prefix=f"{RUN_PREFIX}race:")
    try:
        await asyncio.gather(*((a if i % 2 else b).write("p", "s", {f"k{i}": i}) for i in range(10)))
        final = await a.read("p", "s")
        assert final.version == 10
        assert len(final.values) == 10
        with pytest.raises(CliConfigConflictError):
            await b.write("p", "s", {"k0": "x"}, 3)
    finally:
        await a.close()
        await b.close()
        await _remove_test_keys()


# ---------------------------------------------------------------------------
# Pool and time limits
# ---------------------------------------------------------------------------


def test_the_store_has_a_pool_that_waits_and_every_wait_on_redis_ends():
    import redis.asyncio as aioredis

    store = CliRedisConfigStore(url="redis://localhost:1/0")
    pool = store.client.connection_pool
    assert isinstance(pool, aioredis.BlockingConnectionPool) and 8 <= pool.max_connections <= 256
    assert pool.connection_kwargs["socket_timeout"] == 2 and pool.connection_kwargs["socket_connect_timeout"] == 2 and pool.timeout == 2
    assert store.describe().detail.startswith("localhost:1/0")


async def test_a_redis_that_accepts_and_never_answers_fails_the_call_within_the_time_limit(real_redis):
    """What a paused Redis does: the connection opens and nothing comes back.  The call raises; it does not hang."""
    async def silent(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(30)

    server = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    store = CliRedisConfigStore(url=f"redis://127.0.0.1:{port}/0", command_timeout_ms=300)
    try:
        started = time.monotonic()
        for call in (lambda: store.read("p", "s"), lambda: store.write("p", "s", {"a": 1}), lambda: store.versions([("p", "s")])):
            with pytest.raises(Exception) as info:
                await call()
            assert "imeout" in type(info.value).__name__ or "imeout" in str(info.value) or isinstance(info.value, (TimeoutError, ConnectionError))
        assert time.monotonic() - started < 5
    finally:
        await store.close()
        server.close()


@pytest.mark.skipif(not REDIS_URL, reason="QCLI_TEST_REDIS not set")
async def test_real_redis_hundreds_of_concurrent_reads_and_writes_wait_for_a_connection_and_none_fails(real_redis):
    store = CliRedisConfigStore(url=REDIS_URL, key_prefix=f"{RUN_PREFIX}pool:")
    try:
        await store.write("p", "s", {"a": 1})
        results = await asyncio.gather(*([store.read("p", "s") for _ in range(400)] + [store.write("p", f"w{i % 20}", {"i": i}) for i in range(100)]), return_exceptions=True)
        assert [r for r in results if isinstance(r, Exception)] == []
        assert (await store.versions([("p", "s")])) == [1]
    finally:
        await store.close()
        await _remove_test_keys()


async def test_a_redis_that_cannot_be_reached_is_a_503_not_a_server_error(real_redis):
    from redis import exceptions as rex

    from qodalis_cli_server_abstractions.config import CliConfigError, CliConfigStoreUnavailableError

    class Down:
        async def hgetall(self, *a: Any) -> Any:
            raise rex.ConnectionError("Connection refused")

        async def eval(self, *a: Any) -> Any:
            raise rex.TimeoutError("Timeout reading")

    store = CliRedisConfigStore(client=Down())
    for call in (lambda: store.read("p", "s"), lambda: store.write("p", "s", {"a": 1}, 0), lambda: store.versions([("p", "s")])):
        with pytest.raises(CliConfigStoreUnavailableError) as info:
            await call()
        assert isinstance(info.value, CliConfigError) and info.value.status == 503 and info.value.code == "store_unavailable"
        body = info.value.to_dict()
        assert body["error"].startswith("the settings store (Redis) cannot be reached: ") and body["code"] == "store_unavailable" and set(body) == {"error", "code"}

    class Broken:
        async def hgetall(self, *a: Any) -> Any:
            raise rex.ResponseError("WRONGTYPE")

    with pytest.raises(rex.ResponseError):  # a wrong answer is not an outage
        await CliRedisConfigStore(client=Broken()).read("p", "s")


def test_the_config_route_answers_503_while_the_store_is_down():
    from redis import exceptions as rex

    from qodalis_cli_admin.controllers.config_controller import _error
    from qodalis_cli_server_abstractions.config import CliConfigStoreUnavailableError

    response = _error(CliConfigStoreUnavailableError("the config store (Redis) cannot be reached: TimeoutError"))
    assert response.status_code == 503 and json.loads(response.body) == {"error": "the config store (Redis) cannot be reached: TimeoutError", "code": "store_unavailable"}
    assert _error(rex.ConnectionError("x")).status_code == 500


# ---------------------------------------------------------------------------
# Fail fast (contract 40): after a command was not answered or the connection was refused, the store answers "unavailable" at once for a second
# ---------------------------------------------------------------------------


class _Counting:
    def __init__(self, error: Exception) -> None:
        self.calls = 0
        self.error: Optional[Exception] = error
        self.pings = 0

    async def hgetall(self, *a: Any) -> Any:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return {}

    async def ping(self) -> Any:
        self.pings += 1
        if self.error is not None:
            raise self.error
        return True


@pytest.mark.parametrize("make", [lambda rex: rex.TimeoutError("Timeout reading from socket"), lambda rex: rex.ConnectionError("Connection refused")], ids=["timeout", "refused"])
async def test_after_a_timeout_or_a_refused_connection_the_store_answers_503_at_once_for_a_second(real_redis, make):
    from redis import exceptions as rex

    from qodalis_cli_server_abstractions.config import CliConfigStoreUnavailableError

    client = _Counting(make(rex))
    store = CliRedisConfigStore(client=client)
    with pytest.raises(CliConfigStoreUnavailableError):
        await store.read("p", "s")
    for _ in range(20):
        with pytest.raises(CliConfigStoreUnavailableError):
            await store.read("p", "s")
    assert client.calls == 1  # the other twenty never reached Redis
    # a ping always goes to Redis: it fails while Redis is down, and an answer closes the window
    with pytest.raises(CliConfigStoreUnavailableError):
        await store.ping()
    assert client.pings == 1
    client.error = None
    await store.ping()
    assert (await store.read("p", "s")).version == 0 and client.calls == 2


async def test_a_reply_of_redis_does_not_open_the_settings_window(real_redis):
    from redis import exceptions as rex

    client = _Counting(rex.ResponseError("WRONGTYPE"))
    store = CliRedisConfigStore(client=client)
    for _ in range(3):
        with pytest.raises(rex.ResponseError):
            await store.read("p", "s")
    assert client.calls == 3


async def test_the_window_ends_after_its_time(real_redis):
    from redis import exceptions as rex

    from qodalis_cli_server_abstractions.config import CliConfigStoreUnavailableError

    client = _Counting(rex.TimeoutError("x"))
    store = CliRedisConfigStore(client=client, fail_fast_seconds=0.2)
    with pytest.raises(CliConfigStoreUnavailableError):
        await store.read("p", "s")
    await asyncio.sleep(0.25)
    client.error = None
    await store.read("p", "s")
    assert client.calls == 2
