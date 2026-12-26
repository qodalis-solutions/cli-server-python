"""The health list is never empty (contract 37): what the server depends on is listed from the start, with the state it
has.  The vectors are shared with the Node and .NET servers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerConfigOptions, CliServerOptions, create_cli_server
from qodalis_cli.events.memory_transport import MemoryEventTransport
from qodalis_cli.health_descriptions import describe_cache_store, describe_event_transport
from qodalis_cli_server_abstractions import HEALTH_SERVICE, CliServiceHealth, register_plugin_health
from qodalis_cli_server_abstractions.cache import MemoryCacheStore
from qodalis_cli_server_abstractions.config import InMemoryConfigStore

V = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-health-at-start-vectors.json").read_text(encoding="utf-8"))
CORE = {c["id"]: c for c in V["core"]}


class _T:
    def __init__(self, name: str, describe=None) -> None:
        self.name = name
        if describe is not None:
            self.describe = describe


def _entry(result, service_id: str):
    return next((s for s in result.service_health.state() if s["id"] == service_id), None)


def _attention(result) -> list:
    return asyncio.run(result.attention.get())["items"]


# ---------------------------------------------------------------------------------------- the shared vectors


@pytest.mark.parametrize("kind,text", [(k, t) for k, t in CORE["events"]["descriptionByTransport"].items() if ":" not in k and k != "other"])
def test_the_events_transport_is_described_as_the_vectors_say(kind, text):
    assert describe_event_transport(_T(kind)) == text


def test_a_transport_that_words_itself_and_one_that_does_not():
    assert describe_event_transport(_T("database", lambda: CORE["events"]["descriptionByTransport"]["database:postgres"])) == "database (PostgreSQL)"
    assert describe_event_transport(_T("nats")) == "nats"


@pytest.mark.parametrize("kind,text", [(k, t) for k, t in CORE["cache"]["descriptionByStore"].items() if k != "other"])
def test_the_cache_store_is_described_as_the_vectors_say(kind, text):
    assert describe_cache_store(_T(kind)) == text


def test_a_cache_store_that_does_not_word_itself_shows_its_own_name():
    assert describe_cache_store(_T("custom")) == "custom"


# ---------------------------------------------------------------------------------------- a server with defaults


def test_events_and_cache_are_ok_with_descriptions_and_there_is_no_settings_store_while_settings_stay_in_memory():
    result = create_cli_server()
    # before the server started: listed, unknown
    assert (_entry(result, "events")["name"], _entry(result, "events")["state"]) == ("Events", "unknown")
    assert (_entry(result, "cache")["name"], _entry(result, "cache")["state"]) == ("Cache", "unknown")
    with TestClient(result.app):
        events, cache = _entry(result, "events"), _entry(result, "cache")
        assert (events["name"], events["description"], events["state"]) == (CORE["events"]["name"], CORE["events"]["descriptionByTransport"]["memory"], CORE["events"]["state"])
        assert (cache["name"], cache["description"], cache["state"]) == (CORE["cache"]["name"], CORE["cache"]["descriptionByStore"]["memory"], CORE["cache"]["state"])
        assert _entry(result, "config") is None and _entry(result, "config:reload") is None
        assert [s["id"] for s in result.service_health.state()] == ["cache", "events"]


def test_the_attention_list_of_a_healthy_server_is_empty():
    result = create_cli_server()
    with TestClient(result.app):
        assert _attention(result) == V["attentionOnHealthyServer"]


def test_the_health_registry_is_a_plugin_service():
    result = create_cli_server()
    assert result.builder.plugin_services.get(HEALTH_SERVICE) is result.service_health


# ---------------------------------------------------------------------------------------- a settings store


def test_a_settings_store_is_listed_as_config_and_ok_once_read():
    result = create_cli_server(CliServerOptions(config=CliServerConfigOptions(store=InMemoryConfigStore())))
    with TestClient(result.app):
        config = _entry(result, "config")
        assert (config["name"], config["state"]) == ("Settings store", "ok")
        assert config["description"]


def test_a_settings_store_that_cannot_be_read_is_failing_and_fails_the_start():
    class Broken(InMemoryConfigStore):
        async def ready(self) -> None:
            raise RuntimeError("store unreadable")

    result = create_cli_server(CliServerOptions(config=CliServerConfigOptions(store=Broken())))
    with pytest.raises(Exception):
        with TestClient(result.app):
            pass
    assert _entry(result, "config")["state"] == "failing"
    assert "store unreadable" in _entry(result, "config")["lastError"]


# ---------------------------------------------------------------------------------------- a transport that fails


def test_a_failing_transport_turns_events_failing_and_back_to_ok():
    hosts: list = []

    class Spy(MemoryEventTransport):
        async def start(self, host):
            hosts.append(host)
            await super().start(host)

    result = create_cli_server()
    result.event_bus.use_transport(Spy())
    with TestClient(result.app):
        assert _entry(result, "events")["state"] == "ok"
        hosts[0].health_failing("the broker is down")
        events = _entry(result, "events")
        assert (events["state"], events["lastError"], events["description"]) == ("failing", "the broker is down", "memory")
        assert "service:events" in [i["id"] for i in _attention(result)]
        hosts[0].health_ok()
        assert _entry(result, "events")["state"] == "ok"
        result.attention.invalidate()
        assert _attention(result) == []


def test_a_transport_that_cannot_start_fails_events_and_the_start():
    class Refusing(MemoryEventTransport):
        async def start(self, host):
            raise RuntimeError("refused")

    result = create_cli_server()
    result.event_bus.use_transport(Refusing())
    with pytest.raises(Exception):
        with TestClient(result.app):
            pass
    events = _entry(result, "events")
    assert (events["state"], events["lastError"]) == ("failing", "refused")


def test_a_cache_store_is_described_by_the_store_in_use():
    result = create_cli_server()
    result.cache.store.name = "redis"
    with TestClient(result.app):
        assert (_entry(result, "cache")["description"], _entry(result, "cache")["state"]) == ("Redis", "ok")


# ---------------------------------------------------------------------------------------- the plugin helper


def test_register_plugin_health_lists_the_entry_unknown_then_ok_failing_and_gone():
    health = CliServiceHealth()

    class Services:
        def get(self, name):
            return health if name == HEALTH_SERVICE else None

    handle = register_plugin_health(Services(), "weather", "Weather", "Open-Meteo")
    assert [(s["id"], s["name"], s["description"], s["state"]) for s in health.state()] == [("weather", "Weather", "Open-Meteo", "unknown")]
    handle.ok()
    assert health.state()[0]["state"] == "ok"
    handle.failing("boom")
    assert (health.state()[0]["state"], health.state()[0]["lastError"]) == ("failing", "boom")
    handle.unregister()
    assert health.state() == []


def test_register_plugin_health_without_a_registry_does_nothing():
    for services in (None, type("S", (), {"get": lambda self, n: None})()):
        handle = register_plugin_health(services, "x", "X")
        handle.ok()
        handle.failing("e")
        handle.unregister()


def test_a_report_after_unregister_is_ignored_until_the_id_is_registered_again():
    """Review 8, finding 7: a request still running on a removed Docker host reported ok and put ``docker:<host>`` back, nameless, for good."""
    health = CliServiceHealth()

    class Services:
        def get(self, name):
            return health if name == HEALTH_SERVICE else None

    handle = register_plugin_health(Services(), "docker:a", "Docker a", "unix socket")
    handle.ok()
    handle.unregister()
    handle.ok()
    handle.failing("late")
    health.report_ok("docker:a")
    health.report_failure("docker:a", "late")
    assert health.state() == []
    # registered again: reports count, with the new name
    again = register_plugin_health(Services(), "docker:a", "Docker a", "tcp")
    again.failing("down")
    assert [(s["id"], s["description"], s["state"]) for s in health.state()] == [("docker:a", "tcp", "failing")]
    # the old handle stays dead for good, the new one owns the entry
    handle.ok()
    assert health.state()[0]["state"] == "failing"
    # an id that was never registered is still registered by its first report
    health.report_ok("other")
    assert [s["id"] for s in health.state()] == ["docker:a", "other"]


# ---------------------------------------------------------------------------------------- ok means it answered (contract 38)


class _RedisLike(MemoryCacheStore):
    """A shared store that connects lazily and answers a ping, or does not."""

    name = "redis"
    shared = True

    def __init__(self, down: bool = False) -> None:
        super().__init__()
        self.down = down
        self.pings = 0

    async def ping(self) -> None:
        self.pings += 1
        if self.down:
            raise ConnectionError("connection refused")


def test_a_cache_on_a_store_that_connects_lazily_is_ok_only_after_the_ping_at_start_answered():
    store = _RedisLike()
    result = create_cli_server()
    result.cache.use_store(store)
    assert _entry(result, "cache")["state"] == "unknown"
    with TestClient(result.app):
        assert store.pings == 1
        assert (_entry(result, "cache")["state"], _entry(result, "cache")["description"]) == ("ok", "Redis")


def test_a_cache_whose_ping_fails_at_start_is_failing_and_the_server_still_starts_and_it_is_ok_again_after_a_store_call_works():
    store = _RedisLike(down=True)
    result = create_cli_server()
    result.cache.use_store(store)
    with TestClient(result.app):
        cache = _entry(result, "cache")
        assert cache["state"] == "failing" and "connection refused" in cache["lastError"]
        store.down = False
        # the store works again: the next call that reaches it reports ok
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(result.cache.set("x:k", 1))
        finally:
            loop.close()
        assert _entry(result, "cache")["state"] == "ok"


async def test_the_redis_and_hybrid_stores_ping_redis():
    from qodalis_cli_cache_redis import HybridCacheStore, RedisCacheStore

    class Client:
        def __init__(self) -> None:
            self.pings = 0
            self.down = False

        async def ping(self) -> bool:
            self.pings += 1
            if self.down:
                raise ConnectionError("down")
            return True

    client = Client()
    redis = RedisCacheStore(client=client)
    hybrid = HybridCacheStore(redis, MemoryCacheStore())
    await redis.ping()
    await hybrid.ping()
    assert client.pings == 2
    client.down = True
    with pytest.raises(ConnectionError):
        await hybrid.ping()
