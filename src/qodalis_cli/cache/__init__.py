"""The server's cache: the core class over a store (memory by default; ``cache-redis`` replaces it)."""

from .cli_cache import LOCAL_SUFFIX, CliCache, CliCachePluginService, CliCacheView, RESERVED_NAMESPACES, is_private_cache_key  # noqa: F401
