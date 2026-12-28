"""The config providers of a server and the stores of their writable settings."""

from __future__ import annotations

import logging
from typing import Any, Optional

from qodalis_cli_server_abstractions.config import (
    CLI_CONFIG_PROVIDER_ID,
    ICliConfigStore,
    InMemoryConfigStore,
    cli_config_store_ready,
)

logger = logging.getLogger("qodalis_cli.config")

#: Default ``order`` of a provider that sets none.
DEFAULT_CONFIG_PROVIDER_ORDER = 100


def _order(provider: Any) -> int:
    order = getattr(provider, "order", None)
    return order if isinstance(order, int) and not isinstance(order, bool) else DEFAULT_CONFIG_PROVIDER_ORDER


def _is_secret_resolvable(provider: Any) -> bool:
    """A provider that keeps its ``secret`` settings in the vault (a ``CliStoredConfigProvider``; duck-typed, a plugin may hold its own copy of the class)."""
    return callable(getattr(provider, "set_secret_resolver", None))


def _is_store_attachable(provider: Any) -> bool:
    """A provider that keeps its settings in a config store (e.g. a ``CliStoredConfigProvider``), maybe its own."""
    return callable(getattr(provider, "attach_store", None))


def _aliases(provider: Any) -> tuple[str, ...]:
    """A provider's other ids (``aliases``, e.g. its old id after a rename)."""
    aliases = getattr(provider, "aliases", None) or ()
    return tuple(a for a in aliases if isinstance(a, str))


def _is_config_store(store: Any) -> bool:
    return store is not None and callable(getattr(store, "read", None)) and callable(getattr(store, "write", None))


class CliConfigRegistry:
    """The config providers of a server (``builder.config_providers``) and the
    stores their writable settings are kept in.  Every provider that keeps
    settings in a store (``attach_store``, e.g. a ``CliStoredConfigProvider``)
    gets one, resolved in this order: the host's store for its id
    (``builder.set_config_store(store, id)``, ``config stores={...}``), the
    provider's own (``own_store``), the default store
    (``builder.set_config_store(store)``, ``config store=...``), else in
    memory.  A store may serve several providers.  Started by
    ``create_cli_server``: from then on every provider gets its store (those
    registered later when added) and the stored values are applied, at the
    app's startup or on the first config request, whichever comes first."""

    def __init__(self) -> None:
        self._providers: list[Any] = []
        self._default_store: Optional[ICliConfigStore] = None
        self._memory_store: ICliConfigStore = InMemoryConfigStore()
        self._stores: dict[str, ICliConfigStore] = {}
        self._attached: dict[str, ICliConfigStore] = {}
        self._started = False
        self._pending: list[Any] = []
        self._error: Optional[BaseException] = None
        self._secret_resolver: Any = None

    def add(self, provider: Any) -> None:
        """Registers a provider.  Raises ``ValueError``: ``invalid config
        provider: <id>`` or ``config provider already registered: <id>``."""
        provider_id = getattr(provider, "id", None)
        if (
            not isinstance(provider_id, str)
            or not CLI_CONFIG_PROVIDER_ID.match(provider_id)
            or not callable(getattr(provider, "get_sections", None))
        ):
            raise ValueError(f"invalid config provider: {provider_id}")
        title = getattr(provider, "title", None)
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"invalid config provider: {provider_id} needs a title")
        for taken in (provider_id, *_aliases(provider)):
            if self.has(taken):
                raise ValueError(f"config provider already registered: {taken}")
        self._providers.append(provider)
        if self._started and _is_store_attachable(provider):
            self._resolve_now(provider)

    def has(self, provider_id: str) -> bool:
        """True when a provider with this id (or alias) is registered."""
        return self.find(provider_id) is not None

    def find(self, provider_id: str) -> Any:
        """The provider with this id, else the one with this alias (an old id, ``ICliConfigProvider.aliases``)."""
        found = next((p for p in self._providers if p.id == provider_id), None)
        if found is None:
            found = next((p for p in self._providers if provider_id in _aliases(p)), None)
        return found

    @property
    def providers(self) -> list[Any]:
        """The providers sorted by ``order`` (default 100), then id."""
        return sorted(self._providers, key=lambda p: (_order(p), p.id))

    @property
    def default_store(self) -> ICliConfigStore:
        """The store providers use unless the host set one for their id or they have their own (in memory unless set)."""
        return self._default_store if self._default_store is not None else self._memory_store

    def replace_default_store(self, store: ICliConfigStore) -> None:
        """Replaces the default store once the server started (a config store plugin, ``CLI_PLUGIN_LOAD_ORDER
        .CONFIG_STORE``): the providers using the default store move to the new one, their values read from it by the
        next :meth:`ready`; those registered later start there."""
        if not _is_config_store(store):
            raise ValueError("invalid config store: it needs read and write")
        previous = self.default_store
        self._default_store = store
        for provider in self._providers:
            if self._attached.get(provider.id) is previous:
                self._attached[provider.id] = store
                if provider not in self._pending:
                    self._pending.append(provider)

    def move_provider(self, provider_id: str, store: ICliConfigStore) -> None:
        """Moves a registered provider to ``store`` (as the host's store for its id); its values are loaded from there
        by the next :meth:`ready`.  The plugins' loader parks the settings of plugins loaded before a config store
        plugin and moves them once it knows the store."""
        provider = self.find(provider_id)
        if provider is None or not _is_store_attachable(provider):
            return
        self._stores[provider.id] = store
        if self._started:
            self._attached[provider.id] = store
            if provider not in self._pending:
                self._pending.append(provider)

    @property
    def has_default_store(self) -> bool:
        """True when the host (or a config store plugin) set the default store."""
        return self._default_store is not None

    @property
    def provider_stores(self) -> dict[str, ICliConfigStore]:
        """The stores the host set per provider id (``set_store(store, id)``)."""
        return dict(self._stores)

    def set_store(self, store: ICliConfigStore, provider_id: Optional[str] = None) -> None:
        """Keeps writable settings in ``store``: of every provider without a
        store of its own (the default store), or, with ``provider_id``, of
        that provider (whatever its own store).  The default store before the
        server starts the registry; a provider's before it is registered."""
        if not _is_config_store(store):
            raise ValueError("invalid config store: it needs read and write")
        if provider_id is None:
            if self._started:
                raise RuntimeError("the config store must be set before the server is created")
            self._default_store = store
            return
        if not isinstance(provider_id, str) or not CLI_CONFIG_PROVIDER_ID.match(provider_id):
            raise ValueError(f"invalid config provider id: {provider_id}")
        if provider_id in self._attached:
            raise RuntimeError(f"the config store of {provider_id} must be set before the provider is registered")
        self._stores[provider_id] = store

    def store_of(self, provider: Any) -> Optional[ICliConfigStore]:
        """The store a provider's settings are kept in: the one it was given
        when registered, else the one it would get now; ``None`` for a
        provider that keeps none (read-only, or saving itself)."""
        p = self.find(provider) if isinstance(provider, str) else provider
        if p is None or not _is_store_attachable(p):
            return None
        attached = self._attached.get(p.id)
        return attached if attached is not None else self._resolve(p)

    def _resolve(self, provider: Any) -> ICliConfigStore:
        """The resolution order: the host's store for the id (else for an alias), the provider's own, the default
        store, memory."""
        for provider_id in (provider.id, *_aliases(provider)):
            host = self._stores.get(provider_id)
            if host is not None:
                return host
        own = getattr(provider, "own_store", None)
        return own if _is_config_store(own) else self.default_store

    def _resolve_now(self, provider: Any) -> None:
        """Gives a provider its store (attached by :meth:`ready`); from then on its store is fixed."""
        # Before the stored values are applied, so a reference is resolved the first time
        if self._secret_resolver is not None and _is_secret_resolvable(provider):
            provider.set_secret_resolver(self._secret_resolver)
        self._attached[provider.id] = self._resolve(provider)
        self._pending.append(provider)

    @property
    def stores(self) -> list[ICliConfigStore]:
        """Every store in use (each once), the default first."""
        result: list[ICliConfigStore] = [self.default_store]
        for provider in self._providers:
            store = self.store_of(provider)
            if store is not None and not any(s is store for s in result):
                result.append(store)
        return result

    def start(self) -> None:
        """Gives the providers their store (once, attached by :meth:`ready`);
        providers added later get theirs when added."""
        if self._started:
            return
        self._started = True
        for provider in self._providers:
            if _is_store_attachable(provider):
                self._resolve_now(provider)

    @property
    def started(self) -> bool:
        return self._started

    @property
    def secret_resolver(self) -> Any:
        """The resolver that keeps the ``secret`` settings in the vault (``None`` before the vault exists)."""
        return self._secret_resolver

    def set_secret_resolver(self, resolver: Any) -> None:
        """Gives every stored provider the resolver of the secrets vault: those registered so far now (they re-apply the references they
        hold), those registered later when they are added."""
        self._secret_resolver = resolver
        for provider in self._providers:
            if _is_secret_resolvable(provider):
                provider.set_secret_resolver(resolver)

    async def ready(self) -> None:
        """Waits for every store's own ``ready`` and attaches their store to the
        providers not attached yet, which load and apply their stored
        settings.  Raises the first failure (again on every call: a config
        store that cannot be read fails every config request)."""
        for store in self.stores:
            try:
                await cli_config_store_ready(store)
            except Exception as exc:
                logger.error("A config store is not ready: %s", exc)
                if self._error is None:
                    self._error = exc
        while self._pending:
            provider = self._pending.pop(0)
            try:
                await provider.attach_store(self._attached[provider.id])
            except Exception as exc:
                logger.error("Loading the settings of config provider '%s' failed: %s", provider.id, exc)
                if self._error is None:
                    self._error = exc
        if self._error is not None:
            raise self._error
