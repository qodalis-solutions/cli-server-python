"""The entry point of the cache-redis plugin (``qodalis_cli.plugins``, ``builder.add_plugin``): Redis as the server's cache, shared by every copy.  Modes:
``hybrid`` (default: Redis with a small memory in front, other copies empty it through the event ``cache:invalidated``) and ``redis`` (Redis only).
``QCLI_CACHE_BACKEND=redis|hybrid`` makes the server fail the start without the plugin and sets the mode.  Standalone Redis only (no Redis Cluster)."""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter

from qodalis_cli_server_abstractions import CliEventDeclaration, CliPluginEntryInfo, event_fields
from qodalis_cli_server_abstractions.cache import CACHE_INVALIDATED_EVENT, MemoryCacheStore
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

from .hybrid_store import HYBRID_FRONT_ENTRIES, HybridCacheStore
from .redis_store import DEFAULT_REDIS_CACHE_KEY_PREFIX, RedisCacheStore

plugin = CliPluginEntryInfo(id="cache-redis", package="qodalis-cli-server-plugin-cache-redis", title="Cache on Redis", icon="🗄️")

order = 40

#: The event the hybrid mode broadcasts (declared here: the server's catalog gets it when the plugin is mounted).
CACHE_EVENTS = [CliEventDeclaration(
    type=CACHE_INVALIDATED_EVENT, description="Entries of the cache were deleted or replaced: the other copies drop them from their memory", group="Cache",
    # The other copies' memory is all it is for: no socket, no flow, and not in the history ring (every write of a busy server is one)
    audience="internal", triggers=False, history=False, sample={"origin": "instance-1", "keys": ["users:principal:abc"]},
    schema=event_fields({"origin": "string", "keys": "array", "tags": "array", "prefixes": "array"}),
)]


def settings() -> list[CliConfigSettingDefinition]:
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="url", label="Redis URL", type="secret", required=True, **restart,
                                   description="redis://[:password@]host:6379/0 (rediss:// for TLS); kept as a secret, never returned. Default: the environment variable QCLI_CACHE_REDIS_URL"),
        CliConfigSettingDefinition(key="keyPrefix", label="Key prefix", type="string", default=DEFAULT_REDIS_CACHE_KEY_PREFIX, validation=CliConfigValidation(max=200), **restart,
                                   description="Prepended to every key: <prefix><key>. Default qcli:cache:, or qcli:cache:<id>: with a deployment id (QCLI_DEPLOYMENT_ID). "
                                               "Every deployment that shares this Redis needs its own"),
        CliConfigSettingDefinition(key="mode", label="Mode", type="enum", default="hybrid", validation=CliConfigValidation(options=["hybrid", "redis"]), **restart,
                                   description="`hybrid`: Redis with a small memory in front (other copies empty it through the event cache:invalidated); `redis`: Redis only. "
                                               "QCLI_CACHE_BACKEND overrides it"),
    ]


def cache_key_prefix(setting: str, deployment_id: str = "") -> str:
    """The key prefix: the setting when given, else ``qcli:cache:`` with the deployment id (``qcli:cache:<id>:``) when there is one."""
    if setting and setting != DEFAULT_REDIS_CACHE_KEY_PREFIX:
        return setting
    return f"{DEFAULT_REDIS_CACHE_KEY_PREFIX}{deployment_id}:" if deployment_id else DEFAULT_REDIS_CACHE_KEY_PREFIX


class _StorePlugin:
    """A plugin result without routes: the server takes the store from it (``cache_store``)."""

    prefix = "/cache-redis"
    cli_routes = False

    def __init__(self, store: Any) -> None:
        self.router = APIRouter()
        self.cache_store = store
        self.events = CACHE_EVENTS


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Cache on Redis", description="Redis as the server's cache", settings=settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    client = context.options.get("client")
    url = text("url") or os.environ.get("QCLI_CACHE_REDIS_URL", "").strip()
    if client is None and not url:
        context.logger.warning("cache-redis: no Redis url (setting url or QCLI_CACHE_REDIS_URL): the cache stays in memory")
        missing = provider.missing_required()
        return context.needs_configuration(missing or ["url"])
    wanted = (getattr(context, "cache_backend", "") or os.environ.get("QCLI_CACHE_BACKEND", "")).strip().lower()
    mode = wanted if wanted in ("redis", "hybrid") else "redis" if text("mode") == "redis" else "hybrid"
    redis = RedisCacheStore(**({"client": client} if client is not None else {"url": url}), key_prefix=cache_key_prefix(text("keyPrefix"), getattr(context, "deployment_id", "") or ""))
    store = redis if mode == "redis" else HybridCacheStore(redis, MemoryCacheStore(max_entries=HYBRID_FRONT_ENTRIES))
    return _StorePlugin(store)
