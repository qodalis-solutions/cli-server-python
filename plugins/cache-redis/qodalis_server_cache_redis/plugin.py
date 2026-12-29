"""The entry point of the cache-redis plugin (``qodalis_server.plugins``, ``builder.add_plugin``): Redis as the server's cache, shared by every copy.  Modes:
``hybrid`` (default: Redis with a small memory in front, other copies empty it through the event ``cache:invalidated``) and ``redis`` (Redis only).
``QD_CACHE_BACKEND=redis|hybrid`` makes the server fail the start without the plugin and sets the mode.  Standalone Redis only (no Redis Cluster).
The Redis is a connection of kind ``redis``: the one the setting ``connection`` names, else the environment variable ``QD_CACHE_REDIS_URL``, else the default
Redis connection; without any the plugin needs configuration and the cache stays in memory.  A host that loads it before the connections service exists keeps
the old setting ``url``."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.cache import MemoryCacheStore
from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation, add_config_hints
from qodalis_server_abstractions.connections import QdConnectionTesterResult, scrub_connection_message
from qodalis_server_abstractions.connection_errors import connection_target, describe_connection_error, preflight_connection

from .hybrid_store import HYBRID_FRONT_ENTRIES, HybridCacheStore
from .redis_store import DEFAULT_REDIS_CACHE_KEY_PREFIX, RedisCacheStore

plugin = QdPluginEntryInfo(id="cache-redis", package="qodalis-server-plugin-cache-redis", title="Cache on Redis", icon="🗄️")

order = 40

#: The event the hybrid mode broadcasts, ``cache:invalidated``, is declared by the core since contract 35.3 (a store that is not shared announces its deletes with it too).
CACHE_EVENTS: list[Any] = []


def _settings() -> list[QdConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        QdConfigSettingDefinition(key="connection", label="Redis", type="connection", required=True, **restart,
                                   description="The Redis connection (kind redis). Empty: the environment variable QD_CACHE_REDIS_URL, else the default Redis connection",
                                   connection=QdConfigConnectionDeclaration(kind="redis", optional=True, none_label="None (the cache stays in memory)", legacy={"from": "url", "type": "redis"})),
        QdConfigSettingDefinition(key="keyPrefix", label="Key prefix", type="string", default=DEFAULT_REDIS_CACHE_KEY_PREFIX, validation=QdConfigValidation(max=200), **restart,
                                   description="Prepended to every key: <prefix><key>. Default qd:cache:<id>: (the deployment id, QD_DEPLOYMENT_ID, is `default` when not set). "
                                               "Every deployment that shares this Redis needs its own"),
        QdConfigSettingDefinition(key="mode", label="Mode", type="enum", default="hybrid", validation=QdConfigValidation(options=["hybrid", "redis"]), **restart,
                                   description="`hybrid`: Redis with a small memory in front (other copies empty it through the event cache:invalidated); `redis`: Redis only. "
                                               "QD_CACHE_BACKEND overrides it"),
    ]


def settings() -> list[QdConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "keyPrefix": {"placeholder": "qd:cache:app:"},
    })


def legacy_settings() -> list[QdConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the Redis is a secret url."""
    restart = {"requires_restart": True}
    return [
        QdConfigSettingDefinition(key="url", label="Redis URL", type="secret", required=True, **restart,
                                   description="redis://[:password@]host:6379/0 (rediss:// for TLS); kept as a secret, never returned. Default: the environment variable QD_CACHE_REDIS_URL"),
        *settings()[1:],
    ]


def redis_connection_tester(load: Any = None) -> Any:
    """What tries a Redis connection: connects with the driver, sends PING, reads the server version, closes.  ``load(url)`` brings the client (a test's own)."""

    async def tester(resolved: Any) -> QdConnectionTesterResult:
        if not resolved.connection_string:
            return QdConnectionTesterResult(ok=False, message="this connection has no connection string to open")
        client = None
        try:
            if load is not None:
                client = load(resolved.connection_string)
            else:
                import redis.asyncio as aioredis

                client = aioredis.from_url(resolved.connection_string, socket_connect_timeout=3, socket_timeout=3)
            await client.ping()
            info = await client.info("server")
            version = info.get("redis_version") if isinstance(info, dict) else None
            return QdConnectionTesterResult(ok=True, server_version=str(version) if version else None)
        except ImportError:
            return QdConnectionTesterResult(ok=False, message="the redis package is not installed")
        except Exception as exc:  # noqa: BLE001 - a failure is a result
            return QdConnectionTesterResult(ok=False, message=scrub_connection_message(resolved, await preflight_connection(resolved) or describe_connection_error(exc, connection_target(resolved), 3)))
        finally:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:  # noqa: BLE001 - the test result is what counts
                    pass

    return tester


def cache_key_prefix(setting: str, deployment_id: str = "") -> str:
    """The key prefix: the setting when given, else ``qd:cache:<id>:`` (the deployment id is ``default`` without the option, contract 25)."""
    if setting and setting != DEFAULT_REDIS_CACHE_KEY_PREFIX:
        return setting
    return f"{DEFAULT_REDIS_CACHE_KEY_PREFIX}{deployment_id or 'default'}:"


class _StorePlugin:
    """A plugin result without routes: the server takes the store from it (``cache_store``)."""

    prefix = "/cache-redis"
    qd_routes = False

    def __init__(self, store: Any) -> None:
        self.router = APIRouter()
        self.cache_store = store
        self.events = CACHE_EVENTS


async def create_plugin(context: Any) -> Any:
    connections = getattr(context, "connections", None)
    provider = await context.settings(title="Cache on Redis", description="Redis as the server's cache", settings=settings() if connections is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    client = context.options.get("client")
    env = os.environ.get("QD_CACHE_REDIS_URL", "").strip()
    if connections is not None:
        context.builder.add_connection_tester("redis", redis_connection_tester())
        # The connection the setting names, else the environment variable, else the default Redis connection, else what an upgrade that failed left under the old key
        chosen = text("connection")
        resolved = connections.for_setting("connection") if chosen != "none" else None
        named = resolved if chosen else None
        by_default = resolved if not chosen else None
        url = (named.connection_string if named else "") or env or (by_default.connection_string if by_default else "") or str(provider.legacy_value("url") or "").strip()
    else:
        url = text("url") or env
    if client is None and not url:
        context.logger.warning("cache-redis: no Redis url (a Redis connection, the setting connection, or QD_CACHE_REDIS_URL): the cache stays in memory")
        missing = provider.missing_required()
        none = connections is not None and text("connection") == "none"
        return context.needs_configuration(["settings.connection: no connection chosen"] if none else missing or ["connection" if connections is not None else "url"])
    wanted = (getattr(context, "cache_backend", "") or os.environ.get("QD_CACHE_BACKEND", "")).strip().lower()
    mode = wanted if wanted in ("redis", "hybrid") else "redis" if text("mode") == "redis" else "hybrid"
    redis = RedisCacheStore(**({"client": client} if client is not None else {"url": url}), key_prefix=cache_key_prefix(text("keyPrefix"), getattr(context, "deployment_id", "") or ""))
    store = redis if mode == "redis" else HybridCacheStore(redis, MemoryCacheStore(max_entries=HYBRID_FRONT_ENTRIES))
    return _StorePlugin(store)
