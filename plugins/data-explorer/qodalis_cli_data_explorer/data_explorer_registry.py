"""Registry for Data Explorer providers."""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import asdict
from typing import Any
from urllib.parse import quote

from .data_explorer_policy import can_export, can_use_source, filter_schema, is_read_only

from qodalis_cli_server_abstractions.cache import CliCacheOptions, CliRefreshGate
from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    IDataExplorerProvider,
)


#: Seconds a source's schema is kept.
SCHEMA_CACHE_SECONDS = 600


class _RegisteredProvider:
    """Internal wrapper that pairs a provider with its options."""

    __slots__ = ("provider", "options")

    def __init__(
        self,
        provider: IDataExplorerProvider,
        options: DataExplorerProviderOptions,
    ) -> None:
        self.provider = provider
        self.options = options


class DataExplorerRegistry:
    """Stores :class:`IDataExplorerProvider` instances keyed by source name."""

    def __init__(self) -> None:
        self._providers: dict[str, _RegisteredProvider] = {}
        #: The server's cache (the namespace ``data-explorer``): a source's schema is kept in it for :data:`SCHEMA_CACHE_SECONDS`.
        self.schema_cache: Any = None
        self._refresh_gate = CliRefreshGate()

    async def schema_of(self, provider: Any, options: Any, refresh: bool = False) -> dict[str, Any] | None:
        """The schema of a source as its callers see it (allowed tables, without dropped columns) as a dict, from the cache when it holds one (key
        ``data-explorer:schema:<source>:<hash of the filters>``, 600 seconds; one introspection at a time per source); ``refresh`` reads the source again and
        replaces it, at most once every 10 seconds per source.  ``None`` when the provider cannot give a schema.  Without a cache each call introspects."""
        async def read() -> dict[str, Any] | None:
            schema = await provider.get_schema_async(options)
            return asdict(filter_schema(schema, options)) if schema is not None else None

        cache = self.schema_cache
        if cache is None:
            return await read()
        # The key has a hash of what filters the schema (allowed objects, dropped columns): hiding a table changes the key, so a kept schema of the old
        # options is never served
        raw = json.dumps([getattr(options, "allowed_objects", None) or [], getattr(options, "drop_columns", None) or []], sort_keys=True, default=str)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest()).decode("ascii").rstrip("=")[:16]
        name = quote(options.name, safe="!~*'()")
        if refresh and self._refresh_gate.allow(f"schema:{options.name}"):
            await cache.delete_by_prefix(f"schema:{name}:")
        return await cache.get_or_create(f"schema:{name}:{digest}", read, CliCacheOptions(ttl=SCHEMA_CACHE_SECONDS))

    def register(
        self,
        provider: IDataExplorerProvider,
        options: DataExplorerProviderOptions,
    ) -> None:
        """Register a provider under the source name defined in *options*."""
        self._providers[options.name] = _RegisteredProvider(provider, options)

    def get(self, source: str) -> tuple[IDataExplorerProvider, DataExplorerProviderOptions] | None:
        """Return the provider and its options for *source*, or ``None``."""
        entry = self._providers.get(source)
        if entry is None:
            return None
        return entry.provider, entry.options

    def get_sources(self, caller: Any = None) -> list[dict[str, Any]]:
        """Summary information of the sources ``caller`` may use (every source
        without a caller), with ``read_only`` and ``can_export``.  The
        source's policy (permissions, objects, masking) is not listed."""
        sources: list[dict[str, Any]] = []
        for entry in self._providers.values():
            options = entry.options
            if not can_use_source(options, caller):
                continue
            info = {k: v for k, v in asdict(options).items() if k not in _POLICY_FIELDS}
            if info.get("dialect") is None:
                info.pop("dialect", None)
            info["read_only"] = is_read_only(options)
            info["can_export"] = can_export(options, caller)
            sources.append(info)
        return sources


#: Source options that stay on the server (not listed by ``get_sources``).
_POLICY_FIELDS = frozenset({
    "required_permissions",
    "read_only",
    "allowed_objects",
    "mask_columns",
    "drop_columns",
    "audit",
    "rate_limit",
    "export_permissions",
})
