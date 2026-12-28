"""Registry for Data Explorer providers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, NamedTuple
from urllib.parse import quote

from qodalis_cli_server_abstractions.cache import CliCacheOptions, CliRefreshGate
from qodalis_cli_server_abstractions import (
    DataExplorerProviderOptions,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
)

from .data_explorer_capabilities import DataExplorerCapabilityExtras, capabilities_of, kind_of, terms_of
from .data_explorer_policy import MASKING_MODES, can_export, can_use_source, filter_schema, is_read_only, masking_mode
from .data_explorer_sets import row_limit_of

#: Seconds a source's schema is kept.
SCHEMA_CACHE_SECONDS = 600


class DataExplorerRegistryEntry(NamedTuple):
    """A registered provider paired with its configuration (it also unpacks as ``provider, options``)."""

    provider: IDataExplorerProvider
    options: DataExplorerProviderOptions


#: Kept for code that imported the old name.
_RegisteredProvider = DataExplorerRegistryEntry


@dataclass
class DataExplorerRegistryMeta:
    """What a registry entry says besides its provider and options."""

    #: Where the source comes from (default ``code``).
    origin: str = "code"
    #: The source type that opens it, for a stored source or one of a provider plugin.
    type: str | None = None
    #: The connection it reads, for a stored source.
    connection: str | None = None


class DataExplorerRegistry:
    """Stores :class:`IDataExplorerProvider` instances keyed by source name."""

    def __init__(self) -> None:
        self._providers: dict[str, DataExplorerRegistryEntry] = {}
        self._meta: dict[str, DataExplorerRegistryMeta] = {}
        #: The server's cache (the namespace ``data-explorer``): a source's schema is kept in it for :data:`SCHEMA_CACHE_SECONDS`.
        self.schema_cache: Any = None
        self._refresh_gate = CliRefreshGate()

    def register(
        self,
        provider: IDataExplorerProvider,
        options: DataExplorerProviderOptions,
        meta: DataExplorerRegistryMeta | None = None,
    ) -> None:
        """Register a provider under the source name defined in *options*.  A ``masking`` that is none of the three modes is a
        configuration error (it would silently run as ``strict``): ``ValueError``."""
        if options.masking is not None and options.masking not in MASKING_MODES:
            raise ValueError(
                f"Data explorer source '{options.name}': masking must be one of {', '.join(MASKING_MODES)} (got {json.dumps(options.masking)})"
            )
        self._providers[options.name] = DataExplorerRegistryEntry(provider, options)
        self._meta[options.name] = meta or DataExplorerRegistryMeta(origin=options.origin or "code")

    def add(self, provider: IDataExplorerProvider, options: DataExplorerProviderOptions, meta: DataExplorerRegistryMeta | None = None) -> None:
        """Adds a source at run time; ``ValueError`` when the name is taken."""
        if options.name in self._providers:
            raise ValueError(f"Data explorer source '{options.name}' exists already")
        self.register(provider, options, meta)

    def replace(
        self, provider: IDataExplorerProvider, options: DataExplorerProviderOptions, meta: DataExplorerRegistryMeta | None = None,
    ) -> DataExplorerRegistryEntry | None:
        """Swaps the source of that name for a new provider and options (added when absent); the old entry is returned and the schema kept for the name
        is dropped."""
        previous = self._providers.get(options.name)
        self.register(provider, options, meta)
        if previous is not None:
            self._drop_schema(options.name)
        return previous

    def remove(self, name: str) -> DataExplorerRegistryEntry | None:
        """Removes a source; returns its entry (the caller disposes the provider) or ``None``.  The schema kept for the name is dropped."""
        previous = self._providers.pop(name, None)
        if previous is None:
            return None
        self._meta.pop(name, None)
        self._drop_schema(name)
        return previous

    def set_origin(self, name: str, origin: str) -> None:
        """Says where a registered source comes from (a plugin that registered it from its own settings)."""
        meta = self._meta.get(name)
        if meta is not None:
            meta.origin = origin

    def meta_of(self, name: str) -> DataExplorerRegistryMeta:
        return self._meta.get(name) or DataExplorerRegistryMeta()

    def entries(self) -> list[DataExplorerRegistryEntry]:
        """Every entry, in registration order."""
        return list(self._providers.values())

    def _drop_schema(self, name: str) -> None:
        cache = self.schema_cache
        if cache is None:
            return
        try:
            task = asyncio.ensure_future(cache.delete_by_prefix(f"schema:{quote(name, safe='!~*' + chr(39) + '()')}:"))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        except RuntimeError:
            pass  # no running loop: nothing is cached yet

    def names(self) -> list[str]:
        """The names of every registered source."""
        return list(self._providers)

    def get(self, source: str) -> DataExplorerRegistryEntry | None:
        """Return the entry (provider and options) for *source*, or ``None``."""
        return self._providers.get(source)

    async def schema_of(self, entry: DataExplorerRegistryEntry, refresh: bool = False) -> DataExplorerSchemaResult | None:
        """The source's schema as its callers see it (allowed objects only, without dropped columns); ``None`` when the
        provider has no schema.  Errors of the provider are raised.  It is kept in the server's cache when the registry has
        one (key ``data-explorer:schema:<source>:<hash of the filters>``, 600 seconds, one introspection at a time per source);
        ``refresh`` reads the source again and replaces it, at most once every 10 seconds per source.  Without a cache each
        call introspects."""
        provider, options = entry.provider, entry.options

        async def read() -> dict[str, Any] | None:
            schema = await provider.get_schema_async(options)
            return asdict(filter_schema(schema, options)) if schema is not None else None

        cache = self.schema_cache
        if cache is None:
            schema = await provider.get_schema_async(options)
            return filter_schema(schema, options) if schema is not None else None
        # The key has a hash of what filters the schema (allowed objects, dropped columns): hiding a table changes the key,
        # so a kept schema of the old options is never served
        raw = json.dumps([getattr(options, "allowed_objects", None) or [], getattr(options, "drop_columns", None) or []], sort_keys=True, default=str)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest()).decode("ascii").rstrip("=")[:16]
        name = quote(options.name, safe="!~*'()")
        if refresh and self._refresh_gate.allow(f"schema:{options.name}"):
            await cache.delete_by_prefix(f"schema:{name}:")
        kept = await cache.get_or_create(f"schema:{name}:{digest}", read, CliCacheOptions(ttl=SCHEMA_CACHE_SECONDS))
        return _schema_from_dict(kept) if kept is not None else None

    def get_sources(self, caller: Any = None, extras: DataExplorerCapabilityExtras | None = None) -> list[dict[str, Any]]:
        """Summary information of the sources ``caller`` may use (every source without a caller), with ``read_only``,
        ``can_export``, ``kind``, ``terms``, ``capabilities`` and ``max_rows``.  The source's policy (permissions,
        objects, masking) is not listed.  ``extras``: what the server knows about saved queries (none by default)."""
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
            info["kind"] = kind_of(options)
            info["terms"] = {k: v for k, v in asdict(terms_of(options)).items() if v is not None}
            info["capabilities"] = asdict(capabilities_of(entry.provider, options, caller, extras))
            meta = self._meta.get(options.name) or DataExplorerRegistryMeta()
            if meta.type:
                info["type"] = meta.type
            info["origin"] = meta.origin
            info["max_rows"] = row_limit_of(options)
            # The mode that applies, only for a source that has rules
            if options.mask_columns or options.drop_columns:
                info["masking"] = masking_mode(options)
            sources.append(info)
        return sources

    @property
    def size(self) -> int:
        """Number of registered data sources."""
        return len(self._providers)


#: Source options that stay on the server (not listed by ``get_sources``).
_POLICY_FIELDS = frozenset({
    "required_permissions",
    "read_only",
    "allowed_objects",
    "mask_columns",
    "drop_columns",
    "masking",
    "audit",
    "rate_limit",
    "export_permissions",
    "export_max_rows",
    "origin",
})


def _schema_from_dict(data: dict[str, Any]) -> DataExplorerSchemaResult:
    """A schema kept in the cache as plain data, as the provider's types again."""
    return DataExplorerSchemaResult(
        source=data["source"],
        tables=[
            DataExplorerSchemaTable(
                name=t["name"], type=t["type"], namespace=t.get("namespace"),
                columns=[DataExplorerSchemaColumn(**c) for c in t.get("columns", [])],
            )
            for t in data.get("tables", [])
        ],
    )
