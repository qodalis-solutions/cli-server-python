"""The secrets vault: records in an :class:`ICliSecretStore`, sealed with the master key, every readable value kept decrypted in memory."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_ANY_OWNER,
    CLI_SECRET_MAX_VALUE_BYTES,
    CLI_SECRET_NAME_PATTERN,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretRecord,
    CliSecretSetOptions,
    ICliSecretStore,
    SecretNoKeyError,
    SecretScopeError,
    SecretUnreadableError,
    SecretValueError,
    is_secret_reference,
    secret_reference_name,
)
from qodalis_cli_server_abstractions.paging import matches, slice_page

from .secret_crypto import open_secret, rewrap_secret, seal_secret, secret_kid, utf8
from .secret_key import CliSecretKeys

#: Values shorter than this are not passed to ``redact`` (they would mask ordinary text).
_REDACT_MIN_LENGTH = 8
_RESERVED_PREFIXES = ("config:", "connection:")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class CliSecretsStatus:
    """What the Console and ``GET /secrets/status`` show about the keys and the records."""

    key_source: str
    kid: Optional[str]
    previous_kids: list[str]
    unreadable: int
    needs_rekey: int
    writable: bool


class CliSecrets:
    """The secrets vault: records in an :class:`ICliSecretStore`, sealed with the master key (:func:`seal_secret`), every readable value kept
    decrypted in memory so settings can read it synchronously.  A record that cannot be opened (wrong or lost key, failed authentication) is
    listed as unreadable with the ``kid`` it needs and left as it is.

    ``publish(name, change)`` tells the other copies (the ``secrets:changed`` event) after every write of this service; ``refresh_ms`` is how often a
    shared store is read again for the writes of other copies (default 30000); ``redact(value)`` gets every value of 8+ characters, so the server can mask
    it in logs and output; ``generate_key()`` creates the master key on the first write of a vault that has none (file store only), its result replaces
    ``keys``."""

    def __init__(
        self,
        store: ICliSecretStore,
        keys: CliSecretKeys,
        logger: Any,
        publish: Optional[Callable[[str, str], None]] = None,
        refresh_ms: Optional[float] = None,
        redact: Optional[Callable[[str], None]] = None,
        generate_key: Optional[Callable[[], CliSecretKeys]] = None,
    ) -> None:
        self._store = store
        self._keys = keys
        self._logger = logger
        self._publish = publish
        self._refresh_ms = refresh_ms if refresh_ms is not None else 30000
        self._redact_fn = redact
        self._generate_key = generate_key
        self._records: dict[str, CliSecretRecord] = {}
        self._values: dict[str, str] = {}
        self._listeners: list[Callable[[str, str, Optional[str], bool], None]] = []
        self._task: Optional["asyncio.Task[None]"] = None
        self._lock: Optional[asyncio.Lock] = None
        self._redacted: set[str] = set()
        self._usage_providers: list[Callable[[str], list[dict[str, Any]]]] = []

    # --- keys ---------------------------------------------------------------------------------------------------------------------------------------

    @property
    def _current(self) -> Optional[bytes]:
        return self._keys.current

    @property
    def _writable(self) -> bool:
        if self._store.shared:
            return self._current is not None and self._keys.source != "generated"
        return self._current is not None or self._generate_key is not None

    # --- lifecycle ----------------------------------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads every record and decrypts the readable ones into memory; a shared store is then read again every ``refresh_ms``."""
        if self._keys.source == "generated":
            self._warn_generated()
        elif self._keys.source == "none" and self._store.shared:
            self._logger.warning("secrets: no master key (QCLI_SECRETS_KEY): the vault holds nothing and writes to it are refused")
        await self._load(False)
        self.stop()
        if self._store.shared:
            self._task = asyncio.ensure_future(self._refresh_loop())

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._refresh_ms / 1000)
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - a failed read is tried again at the next tick
                self._logger.warning(f"secrets: refresh failed: {err}")

    def _warn_generated(self) -> None:
        self._logger.warning(
            "secrets: the master key was generated and sits in the data folder, which copies sharing this settings store do not share: set QCLI_SECRETS_KEY; the vault is read-only until then"
            if self._store.shared
            else "secrets: the master key was generated and is kept in secrets.key next to the data it protects (it guards a leaked settings file, not a leaked data folder): set QCLI_SECRETS_KEY to keep it elsewhere"
        )

    async def refresh(self) -> None:
        """Reads the store again (writes of other copies) and fires ``on_change`` for what differs."""
        await self._load(True)

    def stop(self) -> None:
        """Stops the refresh timer."""
        if self._task is not None:
            self._task.cancel()
        self._task = None

    async def _load(self, notify: bool) -> None:
        stored = await self._store.list()
        records: dict[str, CliSecretRecord] = {}
        values: dict[str, str] = {}
        for record in stored:
            records[record.name] = record
            try:
                values[record.name] = open_secret(record, self._keys.keys)
            except SecretUnreadableError as err:
                previous = self._records.get(record.name)
                if previous is None or previous.version != record.version or not notify:
                    self._logger.warning(
                        f"secrets: {record.name} is unreadable: it needs the master key {err.kid} (QCLI_SECRETS_KEY or QCLI_SECRETS_KEY_PREVIOUS)"
                        if err.reason == "unknown_key"
                        else f"secrets: {record.name} is unreadable: it failed authentication"
                    )
        before = self._records
        self._records = records
        self._values = values
        for value in values.values():
            self._redact(value)
        if not notify:
            return

        def same(a: Optional[CliSecretRecord], b: Optional[CliSecretRecord]) -> bool:
            return a is not None and b is not None and (a.version, a.kid, a.value, a.wrapped_key) == (b.version, b.kid, b.value, b.wrapped_key)

        for name, record in records.items():
            if not same(before.get(name), record):
                self._emit(name, "set", record.owner, record.managed)
        for name, record in before.items():
            if name not in records:
                self._emit(name, "deleted", record.owner, record.managed)

    def _redact(self, value: str) -> None:
        if len(value) >= _REDACT_MIN_LENGTH and self._redact_fn is not None and value not in self._redacted:
            self._redacted.add(value)
            self._redact_fn(value)

    def _emit(self, name: str, change: str, owner: Optional[str], managed: bool) -> None:
        for listener in list(self._listeners):
            try:
                listener(name, change, owner, managed)
            except Exception as err:  # noqa: BLE001 - a listener never stops the vault
                self._logger.warning(f"secrets: a change listener failed: {err}")

    def _info(self, record: CliSecretRecord) -> CliSecretInfo:
        return CliSecretInfo(
            name=record.name, owner=record.owner, managed=record.managed, version=record.version, created_at=record.created_at,
            updated_at=record.updated_at, rotated_at=record.rotated_at, kid=record.kid, readable=record.name in self._values,
            description=record.description,
        )

    # --- ICliSecrets --------------------------------------------------------------------------------------------------------------------------------

    async def get(self, name: str) -> Optional[str]:
        return self.get_sync(name)

    def get_sync(self, name: str) -> Optional[str]:
        return self._values.get(name)

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        return self.resolve_sync(value_or_reference)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        return self.get_sync(secret_reference_name(value_or_reference)) if is_secret_reference(value_or_reference) else value_or_reference

    def describe_sync(self, name: str) -> Optional[CliSecretInfo]:
        """:meth:`describe` without waiting (the records are in memory)."""
        record = self._records.get(name)
        return self._info(record) if record is not None else None

    def add_usage_provider(self, provider: Callable[[str], list[dict[str, Any]]]) -> Callable[[], None]:
        """Adds a source of "who uses this secret": the settings (core) and the connections (a later task) each add theirs.  Returns a function that removes it."""
        self._usage_providers.append(provider)

        def remove() -> None:
            if provider in self._usage_providers:
                self._usage_providers.remove(provider)

        return remove

    def usages(self, name: str) -> list[dict[str, Any]]:
        """The settings and connections that refer to the secret (dicts with ``kind`` ``setting`` or ``connection``, and ``provider``/``section``/``key`` or ``connection``)."""
        return [use for provider in self._usage_providers for use in provider(name)]

    async def describe(self, name: str) -> Optional[CliSecretInfo]:
        return self.describe_sync(name)

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:
        return self._list_where(filter or CliSecretFilter(), lambda r: True)

    def _list_where(self, flt: CliSecretFilter, visible: Callable[[CliSecretRecord], bool]) -> dict[str, Any]:
        rows = [
            r for r in self._records.values()
            if visible(r) and matches(flt.q, r.name, r.description)
            and (flt.owner is CLI_SECRET_ANY_OWNER or r.owner == flt.owner)
            and (flt.managed is None or r.managed == flt.managed)
        ]
        rows.sort(key=lambda r: r.name)
        infos = [self._info(r) for r in rows]
        if flt.page is None and flt.size is None:
            return {"items": infos, "total": len(infos)}
        return slice_page(infos, flt.page if flt.page is not None else 1, flt.size if flt.size is not None else 20)

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        opts = options or CliSecretSetOptions()
        return await self._write(lambda: self._set_now(name, value, opts))

    async def delete(self, name: str) -> bool:
        return await self._write(lambda: self._delete_now(name))

    async def _write(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Writes of this service run one after the other."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            return await fn()

    async def _set_now(self, name: str, value: str, options: CliSecretSetOptions) -> CliSecretInfo:
        if not isinstance(name, str) or not CLI_SECRET_NAME_PATTERN.match(name):
            raise SecretValueError("a secret name starts with a letter or digit and holds letters, digits and _ . : - (at most 160 characters)")
        if not isinstance(value, str):
            raise SecretValueError("a secret value is a string")
        if len(utf8(value)) > CLI_SECRET_MAX_VALUE_BYTES:
            raise SecretValueError("a secret value is at most 64 KiB")
        existing = self._records.get(name)
        managed = options.managed if options.managed is not None else (existing.managed if existing is not None else False)
        if not managed and any(name.startswith(p) for p in _RESERVED_PREFIXES):
            raise SecretValueError(f"names starting with {' or '.join(_RESERVED_PREFIXES)} are reserved for managed secrets")
        if self._current is None and not self._store.shared and self._generate_key is not None:
            self._keys = self._generate_key()
            self._warn_generated()
        key = self._current
        if key is None:
            raise SecretNoKeyError()
        if not self._writable:
            raise SecretNoKeyError("the secrets vault is read-only: the master key was generated on this copy; set QCLI_SECRETS_KEY (the same on every copy)")
        now = _now()
        version = (existing.version if existing is not None else 0) + 1
        sealed = seal_secret(name, version, value, key)
        owner = options.owner if options.owner is not CLI_SECRET_ANY_OWNER else (existing.owner if existing is not None else None)
        record = CliSecretRecord(
            name=name,
            description=options.description if options.description is not None else (existing.description if existing is not None else None),
            owner=owner,
            managed=managed,
            version=version,
            created_at=existing.created_at if existing is not None else now,
            updated_at=now,
            rotated_at=existing.rotated_at if existing is not None and self._values.get(name) == value else now,
            kid=sealed.kid,
            wrapped_key=sealed.wrapped_key,
            value=sealed.value,
        )
        await self._store.put(record, existing.version if existing is not None else 0)
        self._records[name] = record
        self._values[name] = value
        self._redact(value)
        self._emit(name, "set", record.owner, record.managed)
        if self._publish is not None:
            self._publish(name, "set")
        return self._info(record)

    async def _delete_now(self, name: str) -> bool:
        existing = self._records.get(name)
        deleted = await self._store.delete(name)
        self._records.pop(name, None)
        self._values.pop(name, None)
        if deleted or existing is not None:
            self._emit(name, "deleted", existing.owner if existing is not None else None, existing.managed if existing is not None else False)
            if self._publish is not None:
                self._publish(name, "deleted")
        return deleted or existing is not None

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        wrapped = lambda name, change, owner, managed: listener(name, change)  # noqa: E731
        self._listeners.append(wrapped)
        return lambda: self._listeners.remove(wrapped) if wrapped in self._listeners else None

    # --- status, rekey ------------------------------------------------------------------------------------------------------------------------------

    def status(self) -> CliSecretsStatus:
        """What the Console and ``GET /secrets/status`` show about the keys and the records."""
        kid = secret_kid(self._current) if self._current is not None else None
        unreadable = 0
        needs_rekey = 0
        for record in self._records.values():
            if record.name not in self._values:
                unreadable += 1
            elif kid is not None and record.kid != kid:
                needs_rekey += 1
        return CliSecretsStatus(
            key_source=self._keys.source, kid=kid, previous_kids=[k for k in self._keys.keys if k != kid], unreadable=unreadable,
            needs_rekey=needs_rekey, writable=self._writable,
        )

    async def rekey(self) -> dict[str, int]:
        """Wraps the data key of every readable record that sits under a previous master key under the current one; values are not re-encrypted."""
        return await self._write(self._rekey_now)

    async def _rekey_now(self) -> dict[str, int]:
        key = self._current
        if key is None or not self._writable:
            raise SecretNoKeyError()
        kid = secret_kid(key)
        rewrapped = 0
        unreadable = 0
        for record in list(self._records.values()):
            if record.name not in self._values:
                unreadable += 1
                continue
            if record.kid == kid:
                continue
            nxt = rewrap_secret(record, self._keys.keys, key)
            await self._store.put(nxt, record.version)
            self._records[record.name] = nxt
            rewrapped += 1
        return {"rewrapped": rewrapped, "unreadable": unreadable}

    # --- scopes -------------------------------------------------------------------------------------------------------------------------------------

    def scoped(self, plugin_id: str) -> "CliScopedSecrets":
        """A view for one plugin: reads shared secrets and its own, writes and deletes its own only."""
        return CliScopedSecrets(self, plugin_id)


class CliScopedSecrets:
    """A plugin's view of the vault (``context.secrets``): shared secrets (not managed ones) and its own."""

    def __init__(self, vault: CliSecrets, plugin_id: str) -> None:
        self._vault = vault
        self._plugin_id = plugin_id

    def _mine(self, record: Optional[CliSecretRecord]) -> bool:
        return record is not None and (record.owner == self._plugin_id or (record.owner is None and not record.managed))

    def _record(self, name: str) -> Optional[CliSecretRecord]:
        return self._vault._records.get(name)

    async def get(self, name: str) -> Optional[str]:
        return self.get_sync(name)

    def get_sync(self, name: str) -> Optional[str]:
        return self._vault.get_sync(name) if self._mine(self._record(name)) else None

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        return self.resolve_sync(value_or_reference)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        if not is_secret_reference(value_or_reference):
            return value_or_reference
        return self.get_sync(secret_reference_name(value_or_reference))

    async def describe(self, name: str) -> Optional[CliSecretInfo]:
        record = self._record(name)
        return self._vault._info(record) if self._mine(record) and record is not None else None

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:
        return self._vault._list_where(filter or CliSecretFilter(), self._mine)

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        opts = options or CliSecretSetOptions()

        async def run() -> CliSecretInfo:
            existing = self._record(name)
            if existing is not None and (existing.owner != self._plugin_id or existing.managed):
                raise SecretScopeError(name)
            return await self._vault._set_now(name, value, CliSecretSetOptions(description=opts.description, owner=self._plugin_id, managed=False))

        return await self._vault._write(run)

    async def delete(self, name: str) -> bool:
        async def run() -> bool:
            existing = self._record(name)
            if existing is None:
                return False
            if existing.owner != self._plugin_id or existing.managed:
                raise SecretScopeError(name)
            return await self._vault._delete_now(name)

        return await self._vault._write(run)

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        def wrapped(name: str, change: str, owner: Optional[str], managed: bool) -> None:
            if owner == self._plugin_id or (owner is None and not managed):
                listener(name, change)

        self._vault._listeners.append(wrapped)
        return lambda: self._vault._listeners.remove(wrapped) if wrapped in self._vault._listeners else None
