"""The server's cache: the core class over a store (memory by default; ``cache-redis`` replaces it)."""

from .qd_cache import QdCache, QdCachePluginService, QdCacheView, RESERVED_NAMESPACES, is_private_cache_key  # noqa: F401
