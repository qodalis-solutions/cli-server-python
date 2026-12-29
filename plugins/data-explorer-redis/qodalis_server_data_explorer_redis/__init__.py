"""Qodalis CLI Data Explorer Redis plugin: Redis provider."""

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🔴"

from .redis_provider import RedisDataExplorerProvider

__all__ = ["RedisDataExplorerProvider"]
