"""Qodalis CLI cache-redis plugin: Redis as the server's cache."""

#: The package's icon on the Qodalis Console's plugins page.
__plugin_icon__ = "🗄️"

from .hybrid_store import HYBRID_FRONT_ENTRIES, HYBRID_FRONT_SECONDS, HybridCacheStore
from .plugin import CACHE_EVENTS, cache_key_prefix
from .redis_store import DEFAULT_REDIS_CACHE_KEY_PREFIX, RedisCacheStore

__all__ = ["CACHE_EVENTS", "DEFAULT_REDIS_CACHE_KEY_PREFIX", "HYBRID_FRONT_ENTRIES", "HYBRID_FRONT_SECONDS", "HybridCacheStore", "RedisCacheStore", "cache_key_prefix"]
