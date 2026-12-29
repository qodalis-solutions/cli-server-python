"""The secrets vault: records in an :class:`ICliSecretStore`, sealed with the master key, every readable value kept decrypted in memory."""

from __future__ import annotations

import asyncio
import functools
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_ANY_OWNER,
    CLI_SECRET_ON_EXPIRY,
    CLI_SECRET_RESERVED_NAMES,
    CLI_SECRET_UNSET,
    CLI_SECRET_TYPES,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretPut,
    CliSecretRecord,
    CliSecretSetOptions,
    CliSecretVersionInfo,
    ICliSecretStore,
    SecretFieldsError,
    SecretNoKeyError,
    SecretNotFoundError,
    SecretScopeError,
    SecretTypeChangeError,
    SecretUnreadableError,
    SecretValueError,
    SecretVersionConflictError,
    is_valid_secret_name,
    parse_secret_reference,
    secret_folder_of,
)
from qodalis_cli_server_abstractions.js_compat import ordered_keys
from qodalis_cli_server_abstractions.paging import matches, slice_page

from .secret_crypto import open_secret, rewrap_secret, seal_secret, secret_kid
from .secret_expiry import DEFAULT_DUE_SOON_DAYS, iso_of_ms, ms_of_iso, secret_status_of
from .secret_generate import default_secret_random, generate_secret
from .secret_key import CliSecretKeys
from .secret_types import SecretContent, build_secret_content, canonical_json, fields_of_sealed, read_secret_field

#: Values shorter than this are not passed to ``redact`` (they would mask ordinary text).
_REDACT_MIN_LENGTH = 8
_RESERVED_PREFIXES = ("config:", "connection:")
_DEFAULT_KEEP_VERSIONS = 10
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?\Z")
_DATE_ZONE = re.compile(r"(Z|[+-]\d{2}:?\d{2})\Z")
_NAME_MESSAGE = "a secret name is a path of 1 to 8 segments of letters, digits and _ . - (at most 64 characters each, 200 in all), or a first-round name with letters, digits and _ . : -"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _no_value_marker(value: Any) -> bool:
    return value is CLI_SECRET_UNSET


@dataclass
class CliSecretsStatus:
    """What the Console and ``GET /secrets/status`` show about the keys and the records."""

    key_source: str
    kid: Optional[str]
    previous_kids: list[str]
    unreadable: int
    needs_rekey: int
    writable: bool


def _is_js_falsy(v: Any) -> bool:
    return v is None or v is False or v == "" or (isinstance(v, (int, float)) and not isinstance(v, bool) and v == 0)


def _entry_record(name: str, entry: dict[str, Any]) -> CliSecretRecord:
    """A history entry as a record the envelope functions can open (its name and version are the AAD)."""
    return CliSecretRecord(
        name=name, owner=None, managed=False, version=int(entry.get("version", 0)), created_at="", updated_at="", rotated_at="", kid=str(entry.get("kid", "")),
        wrapped_key=str(entry.get("wrappedKey", "")), value=str(entry.get("value", "")),
    )


class CliSecrets:
    """The secrets vault: records in an :class:`ICliSecretStore`, sealed with the master key (:func:`seal_secret`), every readable value kept
    decrypted in memory so settings can read it synchronously.  A record that cannot be opened (wrong or lost key, failed authentication) is
    listed as unreadable with the ``kid`` it needs and left as it is.

    ``publish(name, change)`` tells the other copies (the ``secrets:changed`` event) after every write of this service; ``refresh_ms`` is how often a
    shared store is read again for the writes of other copies (default 30000); ``redact(value)`` gets every value of 8+ characters, so the server can mask
    it in logs and output; ``generate_key()`` creates the master key on the first write of a vault that has none (file store only), its result replaces
    ``keys``; ``keep_versions()`` is how many replaced versions a secret keeps (the setting ``secrets.keepVersions``; default 10, clamped to 0 to 50); ``due_soon_days()`` is the window of ``due_soon`` (the setting ``secrets.dueSoonDays``;
    default 14); ``now()`` is the clock in ms (tests move it); ``usage`` counts the run-time use (:meth:`use`); ``random`` is the generator's source of randomness."""

    def __init__(
        self,
        store: ICliSecretStore,
        keys: CliSecretKeys,
        logger: Any,
        publish: Optional[Callable[[str, str], None]] = None,
        refresh_ms: Optional[float] = None,
        redact: Optional[Callable[[str], None]] = None,
        generate_key: Optional[Callable[[], CliSecretKeys]] = None,
        keep_versions: Optional[Callable[[], Any]] = None,
        due_soon_days: Optional[Callable[[], Any]] = None,
        now: Optional[Callable[[], float]] = None,
        usage: Any = None,
        random: Any = None,
    ) -> None:
        self._store = store
        self._keys = keys
        self._logger = logger
        self._publish = publish
        self._refresh_ms = refresh_ms if refresh_ms is not None else 30000
        self._redact_fn = redact
        self._generate_key = generate_key
        self._keep_versions = keep_versions
        self._due_soon_days = due_soon_days
        self._clock = now
        self._usage = usage
        self._random = random
        self._records: dict[str, CliSecretRecord] = {}
        self._values: dict[str, str] = {}
        self._listeners: list[Callable[[str, str, Optional[str], bool], None]] = []
        self._task: Optional["asyncio.Task[None]"] = None
        self._lock: Optional[asyncio.Lock] = None
        self._redacted: set[str] = set()
        self._usage_providers: list[Callable[[str], list[dict[str, Any]]]] = []
        self._field_cache: dict[str, tuple[str, Optional[dict[str, Any]]]] = {}
        #: What the last write of :meth:`put_with_change` did (writes run one after the other).
        self._last_change = "none"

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
        self._field_cache.clear()
        for name, value in values.items():
            self._redact_sealed(records[name].type or "text", value)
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

    def _redact_sealed(self, type_: str, sealed: str) -> None:
        """The values a record's text holds that must never be printed: the text, or every string inside the fields."""
        if type_ == "text":
            self._redact(sealed)
            return
        fields = fields_of_sealed(type_, sealed)

        def walk(v: Any) -> None:
            if isinstance(v, str):
                self._redact(v)
            elif isinstance(v, list):
                for item in v:
                    walk(item)
            elif isinstance(v, dict):
                for item in v.values():
                    walk(item)

        walk(None if fields is None else (fields.get("$") if type_ == "json" else fields))

    def _emit(self, name: str, change: str, owner: Optional[str], managed: bool) -> None:
        for listener in list(self._listeners):
            try:
                listener(name, change, owner, managed)
            except Exception as err:  # noqa: BLE001 - a listener never stops the vault
                self._logger.warning(f"secrets: a change listener failed: {err}")

    def _now_ms(self) -> float:
        return self._clock() if self._clock is not None else time.time() * 1000

    def _due_soon(self) -> float:
        try:
            n = float(self._due_soon_days()) if self._due_soon_days is not None else DEFAULT_DUE_SOON_DAYS
        except (TypeError, ValueError):
            return DEFAULT_DUE_SOON_DAYS
        return n if n == n and n >= 0 and n != float("inf") else DEFAULT_DUE_SOON_DAYS

    @staticmethod
    def _expires_of(record: CliSecretRecord) -> Optional[str]:
        """The expiry date that counts: the secret's own, else a certificate's ``notAfter``."""
        if record.expires_at:
            return record.expires_at
        return (record.certificate or {}).get("notAfter") or None

    def _dated(self, record: CliSecretRecord) -> dict[str, Any]:
        return secret_status_of(
            now=self._now_ms(), rotated_at=record.rotated_at, expires_at=self._expires_of(record), rotate_every_days=record.rotate_every_days,
            due_soon_days=self._due_soon(),
        )

    def _status_of(self, record: CliSecretRecord) -> str:
        return self._dated(record)["status"]

    def _blocked(self, name: str) -> bool:
        """True when the secret expired and is set to ``block``: it is then unresolved."""
        record = self._records.get(name)
        return record is not None and record.on_expiry == "block" and self._status_of(record) == "expired"

    def _info(self, record: CliSecretRecord) -> CliSecretInfo:
        dated = self._dated(record)
        return CliSecretInfo(
            name=record.name, owner=record.owner, managed=record.managed, version=record.version, created_at=record.created_at,
            updated_at=record.updated_at, rotated_at=record.rotated_at, kid=record.kid, readable=record.name in self._values,
            description=record.description, type=record.type or "text", fields=list(record.fields or []), certificate=record.certificate, file=record.file,
            expires_at=self._expires_of(record), rotate_every_days=record.rotate_every_days, rotation_due_at=dated.get("rotationDueAt"),
            on_expiry=record.on_expiry or "warn", status=dated["status"], last_used_at=self._last_used(record.name),
            order=list(record.to_json().keys()),
        )

    # --- ICliSecrets --------------------------------------------------------------------------------------------------------------------------------

    async def get(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self.get_sync(name, field)

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]:
        sealed = self._values.get(name)
        if sealed is None or self._blocked(name):
            return None
        record = self._records.get(name)
        type_ = (record.type if record is not None else None) or "text"
        if type_ == "text":
            return sealed if field is None else None
        return read_secret_field(type_, sealed, field)

    def use(self, consumer: str) -> "CliConsumerSecrets":
        """A view for one consumer (``flow:<name>``, ``setting:...``, ``connection:<name>``, ``plugin:<id>``): reads like the service and counts each use."""
        return CliConsumerSecrets(self, consumer)

    def _counted(self, name: str, field: Optional[str], consumer: str) -> Optional[str]:
        value = self.get_sync(name, field)
        if value is not None and self._usage is not None:
            self._usage.record(name, consumer)
        return value

    def usage_of(self, name: str) -> list[dict[str, Any]]:
        """The consumers that used the secret in the last 90 days, the most recent first."""
        return self._usage.consumers(name) if self._usage is not None else []

    def list_sync(self) -> list[CliSecretInfo]:
        """Every record as the list shows it (unpaged; the expiry check reads this)."""
        return [self._info(r) for r in self._records.values()]

    def overview(self) -> dict[str, Any]:
        """The counts of the page header (managed secrets are not counted: they belong to settings and connections)."""
        by_type = {t: 0 for t in CLI_SECRET_TYPES}
        by_status = {"ok": 0, "due_soon": 0, "overdue": 0, "expired": 0}
        total = unreadable = never_used = 0
        for record in self._records.values():
            if record.managed:
                continue
            total += 1
            by_type[record.type or "text"] += 1
            by_status[self._status_of(record)] += 1
            if record.name not in self._values:
                unreadable += 1
            if self._last_used(record.name) is None:
                never_used += 1
        status = self.status()
        key: dict[str, Any] = {"keySource": status.key_source}
        if status.kid:
            key["kid"] = status.kid
        key["needsRekey"] = status.needs_rekey
        return {"total": total, "byType": by_type, "byStatus": by_status, "unreadable": unreadable, "neverUsed": never_used, "key": key}

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        return self.resolve_sync(value_or_reference)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        ref = parse_secret_reference(value_or_reference)
        return self.get_sync(ref["name"], ref.get("field")) if ref is not None else value_or_reference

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

    def _sort_key(self, record: CliSecretRecord, key: str) -> Optional[str]:
        """The key a list is sorted on (a text, so dates sort as they read); ``None`` sorts last."""
        if key == "updatedAt":
            return record.updated_at
        if key == "name":
            return record.name
        if key == "expiresAt":
            return self._expires_of(record)
        return self._last_used(record.name)

    def _last_used(self, name: str) -> Optional[str]:
        """When the secret was last used (the usage counters, 90 days back)."""
        return self._usage.last_used_at(name) if self._usage is not None else None

    def _passes(self, record: CliSecretRecord, flt: CliSecretFilter) -> bool:
        if flt.status is not None and self._status_of(record) != flt.status:
            return False
        if flt.never_used and self._last_used(record.name) is not None:
            return False
        return True

    @staticmethod
    def _in_folder(record: CliSecretRecord, folder: str, direct: bool) -> bool:
        if folder.startswith("$"):
            prefix = "config:" if folder == "$settings" else "connection:" if folder == "$connections" else None
            return prefix is not None and record.name.startswith(prefix)
        own = secret_folder_of(record.name)
        if direct:
            return own == folder
        return folder == "" or own == folder or own.startswith(f"{folder}/")

    def _list_where(self, flt: CliSecretFilter, visible: Callable[[CliSecretRecord], bool]) -> dict[str, Any]:
        sort = flt.sort or "name"
        sign = -1 if flt.dir == "desc" else 1
        rows = [
            r for r in self._records.values()
            if visible(r) and matches(flt.q, r.name, r.description)
            and (flt.owner is CLI_SECRET_ANY_OWNER or r.owner == flt.owner)
            and (flt.managed is None or r.managed == flt.managed)
            and (flt.type is None or (r.type or "text") == flt.type)
            and (flt.readable is None or (r.name in self._values) == flt.readable)
            and (flt.folder is None or self._in_folder(r, flt.folder, flt.direct is True))
            and self._passes(r, flt)
        ]

        def compare(a: CliSecretRecord, b: CliSecretRecord) -> int:
            ka, kb = self._sort_key(a, sort), self._sort_key(b, sort)
            # What has no value sorts last, whichever way; ties by name
            if ka is None and kb is not None:
                return 1
            if ka is not None and kb is None:
                return -1
            if ka is not None and kb is not None and ka != kb:
                return (-1 if ka < kb else 1) * sign
            return (-1 if a.name < b.name else 1 if a.name > b.name else 0) * (sign if sort == "name" else 1)

        rows.sort(key=functools.cmp_to_key(compare))
        infos = [self._info(r) for r in rows]
        if flt.page is None and flt.size is None:
            return {"items": infos, "total": len(infos)}
        return slice_page(infos, flt.page if flt.page is not None else 1, flt.size if flt.size is not None else 20)

    def folders(self) -> list[dict[str, Any]]:
        """The folders the secrets live in (every prefix of a name, with how many secrets are below it), the managed ones left out."""
        counts: dict[str, int] = {}
        for record in self._records.values():
            if record.managed:
                continue
            parts = [p for p in secret_folder_of(record.name).split("/") if p]
            for i in range(1, len(parts) + 1):
                path = "/".join(parts[:i])
                counts[path] = counts.get(path, 0) + 1
        return [{"path": path, "count": count} for path, count in sorted(counts.items(), key=lambda kv: kv[0])]

    def managed_counts(self) -> dict[str, int]:
        """How many managed secrets the two built-in folders hold."""
        settings = sum(1 for r in self._records.values() if r.name.startswith("config:"))
        connections = sum(1 for r in self._records.values() if r.name.startswith("connection:"))
        return {"settings": settings, "connections": connections}

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        if not isinstance(value, str):
            raise SecretValueError("a secret value is a string")
        return await self.put(name, self._put_of(options, value=value))

    @staticmethod
    def _put_of(options: Optional[CliSecretSetOptions], **more: Any) -> CliSecretPut:
        o = options or CliSecretSetOptions()
        return CliSecretPut(
            description=o.description, owner=o.owner, managed=o.managed, by=o.by, comment=o.comment, expires_at=o.expires_at, rotate_every_days=o.rotate_every_days,
            on_expiry=o.on_expiry, **more,
        )

    async def put(self, name: str, put: CliSecretPut) -> CliSecretInfo:
        return await self._write(lambda: self._put_now(name, put))

    async def put_with_change(self, name: str, put: CliSecretPut) -> tuple[CliSecretInfo, str]:
        """:meth:`put`, and what it did: ``created``, ``value`` (a new version), ``metadata``, ``both``, or ``none`` (nothing differed).  A caller decides what to
        audit from this and never from timestamps (two writes can share a millisecond)."""

        async def run() -> tuple[CliSecretInfo, str]:
            info = await self._put_now(name, put)
            return info, self._last_change

        return await self._write(run)

    async def delete(self, name: str) -> bool:
        return await self._write(lambda: self._delete_now(name))

    async def _write(self, fn: Callable[[], Awaitable[Any]]) -> Any:
        """Writes of this service run one after the other."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            return await fn()

    def _keep(self) -> int:
        try:
            raw = self._keep_versions() if self._keep_versions is not None else _DEFAULT_KEEP_VERSIONS
            n = int(float(raw))
        except (TypeError, ValueError, OverflowError):
            return _DEFAULT_KEEP_VERSIONS
        return min(50, max(0, n))

    def _sealing_key(self) -> bytes:
        """A write needs the master key (made now for a file store that has none) and a vault that may write."""
        if self._current is None and not self._store.shared and self._generate_key is not None:
            self._keys = self._generate_key()
            self._warn_generated()
        key = self._current
        if key is None:
            raise SecretNoKeyError()
        if not self._writable:
            raise SecretNoKeyError("the secrets vault is read-only: the master key was generated on this copy; set QCLI_SECRETS_KEY (the same on every copy)")
        return key

    async def _put_now(self, name: str, put: CliSecretPut) -> CliSecretInfo:
        if not is_valid_secret_name(name):
            raise SecretValueError(_NAME_MESSAGE)
        existing = self._records.get(name)
        managed = put.managed if put.managed is not None else (existing.managed if existing is not None else False)
        if not managed and any(name.startswith(p) for p in _RESERVED_PREFIXES):
            raise SecretValueError(f"names starting with {' or '.join(_RESERVED_PREFIXES)} are reserved for managed secrets")
        if existing is None and name in CLI_SECRET_RESERVED_NAMES:
            raise SecretValueError(f"{name} is the name of a route of the API: choose another name")
        if put.value is not None and not isinstance(put.value, str):
            raise SecretValueError("a secret value is a string")
        if put.fields is not None and not isinstance(put.fields, dict):
            raise SecretFieldsError({"fields": "must be an object"})
        if put.type is not None and put.type not in CLI_SECRET_TYPES:
            raise SecretFieldsError({"type": f"must be one of {', '.join(CLI_SECRET_TYPES)}"})
        existing_type = (existing.type or "text") if existing is not None else None
        writes_content = put.value is not None or put.fields is not None
        type_ = put.type or existing_type or "text"
        if existing is None and put.type is None and put.fields is not None and put.value is None:
            raise SecretFieldsError({"type": "a type is required to create a secret from fields"})
        if existing is not None and existing_type != type_:
            raise SecretTypeChangeError(name, str(existing_type), type_)
        if existing is not None and put.value is not None and type_ != "text":
            raise SecretTypeChangeError(name, type_, "text")
        if put.expected_version is not None and put.expected_version != (existing.version if existing is not None else 0):
            raise SecretVersionConflictError(name, put.expected_version, existing.version if existing is not None else 0)
        if existing is None and not writes_content:
            raise SecretValueError("value is required to create a secret")
        if existing is None and put.type is not None and put.type != "text" and put.fields is None:
            raise SecretFieldsError({"fields": "fields are required to create a secret of this type"})
        if type_ == "text" and put.fields is not None:
            raise SecretFieldsError({"fields": "a text secret takes a value, not fields"})
        if type_ != "text" and put.value is not None:
            raise SecretFieldsError({"value": f"a {type_} secret takes fields, not a value"})

        content: Optional[SecretContent] = None
        if writes_content:
            current: Optional[dict[str, Any]] = None
            if type_ != "text" and existing is not None:
                sealed = self._values.get(name)
                if sealed is None:
                    raise SecretUnreadableError("unknown_key", existing.kid)
                current = self._fields_of(name, type_, sealed)
            content = build_secret_content(type_, {"value": put.value} if type_ == "text" else put.fields, current)
        changed = content is not None and (existing is None or self._values.get(name) != content.sealed)
        return await self._commit(name, existing, type_, managed, put, content if changed else None)

    def _fields_of(self, name: str, type_: str, sealed: str) -> Optional[dict[str, Any]]:
        """The fields of a record's sealed text, parsed once."""
        hit = self._field_cache.get(name)
        if hit is not None and hit[0] == sealed:
            return hit[1]
        fields = fields_of_sealed(type_, sealed)
        self._field_cache[name] = (sealed, fields)
        return fields

    @staticmethod
    def _history_entry_of(record: CliSecretRecord) -> dict[str, Any]:
        """The envelope of the current version as a history entry."""
        entry: dict[str, Any] = {"version": record.version, "kid": record.kid, "wrappedKey": record.wrapped_key, "value": record.value, "createdAt": record.rotated_at}
        if record.version_by:
            entry["createdBy"] = record.version_by
        if record.version_comment:
            entry["comment"] = record.version_comment
        entry["fields"] = list(record.fields or [])
        return entry

    @staticmethod
    def _settled(record: CliSecretRecord) -> CliSecretRecord:
        """The record with its key order as it is written (a key that was dropped and comes back goes to the end, as in a JavaScript object)."""
        record.order = list(record.to_json().keys())
        return record

    async def _commit(
        self, name: str, existing: Optional[CliSecretRecord], type_: str, managed: bool, options: CliSecretSetOptions, content: Optional[SecretContent]
    ) -> CliSecretInfo:
        """Stores the record: a new version when ``content`` is given (the replaced envelope goes to the history), else only its metadata, and only when that changed."""
        description = (options.description or None) if options.description is not None else (existing.description if existing is not None else None)
        owner = options.owner if options.owner is not CLI_SECRET_ANY_OWNER else (existing.owner if existing is not None else None)
        dates = self._dates_of(options, existing)
        if (
            existing is not None and content is None and description == existing.description and owner == existing.owner and managed == existing.managed
            and dates["expires_at"] == existing.expires_at and dates["rotate_every_days"] == existing.rotate_every_days and dates["on_expiry"] == existing.on_expiry
        ):
            self._last_change = "none"
            return self._info(existing)
        metadata_changed = existing is not None and (
            description != existing.description or owner != existing.owner or managed != existing.managed or dates["expires_at"] != existing.expires_at
            or dates["rotate_every_days"] != existing.rotate_every_days or dates["on_expiry"] != existing.on_expiry
        )
        key = self._sealing_key()
        now = iso_of_ms(self._now_ms())
        if existing is not None:
            base = replace(existing, name=name, owner=owner, managed=managed, updated_at=now, format=2, type=type_, description=description, **dates)
        else:
            base = CliSecretRecord(
                name=name, owner=owner, managed=managed, version=0, created_at=now, updated_at=now, rotated_at="", kid="", wrapped_key="", value="",
                format=2, type=type_, description=description, **dates,
            )
        if content is not None:
            version = (existing.version if existing is not None else 0) + 1
            sealed = seal_secret(name, version, content.sealed, key)
            keep = self._keep()
            history = ([self._history_entry_of(existing)] + list(existing.history or []))[:keep] if existing is not None else []
            record = replace(
                base, version=version, rotated_at=now, kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value, fields=list(content.field_names),
                certificate=content.certificate, file=content.file, version_by=options.by or None, version_comment=options.comment or None,
                history=history or None,
            )
        else:
            assert existing is not None
            record = replace(base, version=existing.version, rotated_at=existing.rotated_at, fields=list(existing.fields or []))
        self._settled(record)
        await self._store.put(record, existing.version if existing is not None else 0)
        self._records[name] = record
        if content is not None:
            self._values[name] = content.sealed
            self._field_cache.pop(name, None)
            self._redact_sealed(type_, content.sealed)
        self._emit(name, "set", record.owner, record.managed)
        if self._publish is not None:
            self._publish(name, "set")
        self._last_change = "created" if existing is None else (("both" if metadata_changed else "value") if content is not None else "metadata")
        return self._info(record)

    def _dates_of(self, options: CliSecretSetOptions, existing: Optional[CliSecretRecord]) -> dict[str, Any]:
        """The dates of a write: what it gives, else what the record had; ``None`` removes one.  Raises :class:`SecretFieldsError` for a bad one."""
        problems: dict[str, str] = {}
        expires_at = existing.expires_at if existing is not None else None
        given = options.expires_at
        if given is None:
            expires_at = None
        elif not _no_value_marker(given):
            ms = None
            if isinstance(given, str) and _DATE_PATTERN.match(given):
                text = given if _DATE_ZONE.search(given) or len(given) <= 10 else f"{given}Z"
                ms = ms_of_iso(text)
            if ms is None:
                problems["expiresAt"] = "must be a date in ISO 8601 form (2027-01-31 or 2027-01-31T12:00:00Z)"
            else:
                expires_at = iso_of_ms(ms)
        rotate = existing.rotate_every_days if existing is not None else None
        given_days = options.rotate_every_days
        if given_days is None:
            rotate = None
        elif not _no_value_marker(given_days):
            whole = (isinstance(given_days, int) and not isinstance(given_days, bool)) or (isinstance(given_days, float) and given_days.is_integer())
            if not whole or given_days < 1 or given_days > 3650:
                problems["rotateEveryDays"] = "must be a whole number of days from 1 to 3650"
            else:
                rotate = int(given_days)
        on_expiry = existing.on_expiry if existing is not None else None
        if options.on_expiry is not None:
            if options.on_expiry not in CLI_SECRET_ON_EXPIRY:
                problems["onExpiry"] = f"must be one of {', '.join(CLI_SECRET_ON_EXPIRY)}"
            else:
                on_expiry = None if options.on_expiry == "warn" else options.on_expiry
        if problems:
            raise SecretFieldsError(problems)
        return {"expires_at": expires_at, "rotate_every_days": rotate, "on_expiry": on_expiry}

    async def rotate(self, name: str, input: dict[str, Any]) -> CliSecretInfo:  # noqa: A002
        """A new version with a value made here (``generate``) or given (``value``); the value is not returned.  ``input``: ``generate`` (the options of a generated
        value) or ``value``, ``field`` (a login's default is ``password``), ``comment`` and ``by``."""
        record = self._records.get(name)
        if record is None:
            raise SecretNotFoundError(f"no secret {name}")

        def bad(fields: dict[str, str]) -> Any:
            raise SecretFieldsError(fields)

        generate, value = input.get("generate"), input.get("value")
        if (generate is None) == (value is None):
            bad({"generate": "give either generate (the options of a generated value) or value"})
        if value is not None and (not isinstance(value, str) or value == ""):
            bad({"value": "must be a text"})
        type_ = record.type or "text"
        text = value if value is not None else generate_secret(generate, self._random or default_secret_random)["value"]
        by, comment = input.get("by"), input.get("comment") or "rotated"
        field = input.get("field")
        if type_ == "text":
            if field is not None:
                bad({"field": "a text secret has no fields"})
            return await self.put(name, CliSecretPut(value=text, by=by, comment=comment))
        if type_ in ("login", "keyvalue"):
            target = field if field is not None else ("password" if type_ == "login" else None)
            if not target:
                bad({"field": "name the field to rotate"})
            return await self.put(name, CliSecretPut(fields={target: text}, by=by, comment=comment))
        return bad({"field": f"a {type_} secret cannot be rotated here: replace its content"})

    async def _delete_now(self, name: str) -> bool:
        existing = self._records.get(name)
        deleted = await self._store.delete(name)
        self._records.pop(name, None)
        self._values.pop(name, None)
        self._field_cache.pop(name, None)
        if self._usage is not None:
            self._usage.forget(name)
        if deleted or existing is not None:
            self._emit(name, "deleted", existing.owner if existing is not None else None, existing.managed if existing is not None else False)
            if self._publish is not None:
                self._publish(name, "deleted")
        return deleted or existing is not None

    # --- versions -----------------------------------------------------------------------------------------------------------------------------------

    def _open_version(self, name: str, version: int) -> tuple[CliSecretRecord, str]:
        """The sealed text of a version (the current one from memory, an old one opened from the history); raises :class:`SecretNotFoundError` or :class:`SecretUnreadableError`."""
        record = self._records.get(name)
        if record is None:
            raise SecretNotFoundError(f"no secret {name}")
        if version == record.version:
            sealed = self._values.get(name)
            if sealed is None:
                raise SecretUnreadableError("unknown_key", record.kid)
            return record, sealed
        entry = next((h for h in (record.history or []) if h.get("version") == version), None)
        if entry is None:
            raise SecretNotFoundError(f"{name} has no version {version}")
        return record, open_secret(_entry_record(name, entry), self._keys.keys)

    def _try_open(self, name: str, entry: dict[str, Any]) -> Optional[str]:
        try:
            return open_secret(_entry_record(name, entry), self._keys.keys)
        except SecretUnreadableError:
            return None

    def _changed_between(self, type_: str, newer: str, older: str) -> list[str]:
        """The fields whose value differs between two sealed texts of a type, in the order of the newer one, the removed ones last."""
        if newer == older:
            return []
        if type_ == "text":
            return ["value"]
        a = fields_of_sealed(type_, newer)
        b = fields_of_sealed(type_, older)
        if a is None or b is None:
            return []
        if type_ == "json":
            if _is_js_falsy(a["$"]) or _is_js_falsy(b["$"]) or not isinstance(a["$"], dict) or not isinstance(b["$"], dict):
                return ["$"]
            return self._changed_between("keyvalue", canonical_json(a["$"]), canonical_json(b["$"]))
        out: list[str] = []
        for key in ordered_keys(a):
            if key not in b or canonical_json(a[key]) != canonical_json(b[key]):
                out.append(key)
        for key in ordered_keys(b):
            if key not in a:
                out.append(key)
        return out

    async def versions(self, name: str, page: Optional[int] = None, size: Optional[int] = None) -> dict[str, Any]:
        record = self._records.get(name)
        if record is None:
            raise SecretNotFoundError(f"no secret {name}")
        type_ = record.type or "text"
        chain: list[tuple[dict[str, Any], Optional[str], bool]] = [(self._history_entry_of(record), self._values.get(name), True)]
        chain.extend((entry, self._try_open(name, entry), False) for entry in (record.history or []))
        everything: list[CliSecretVersionInfo] = []
        for i, (entry, sealed, current) in enumerate(chain):
            before = chain[i + 1] if i + 1 < len(chain) else None
            changed: list[str] = []
            if sealed is not None and before is not None and before[1] is not None:
                changed = self._changed_between(type_, sealed, before[1])
            elif before is None and entry["version"] == 1:
                changed = ["value"] if type_ == "text" else list(entry.get("fields", []))
            everything.append(CliSecretVersionInfo(
                version=entry["version"], created_at=entry.get("createdAt", ""), created_by=entry.get("createdBy") or None, comment=entry.get("comment") or None,
                current=current, fields=list(entry.get("fields", [])), changed_fields=changed, readable=sealed is not None,
            ))
        if page is None and size is None:
            return {"items": everything, "total": len(everything)}
        return slice_page(everything, page if page is not None else 1, size if size is not None else len(everything))

    async def reveal_version(self, name: str, version: int, field: Optional[str] = None) -> str:
        record, sealed = self._open_version(name, version)
        type_ = record.type or "text"
        value = (sealed if field is None else None) if type_ == "text" else read_secret_field(type_, sealed, field)
        if value is None:
            raise SecretNotFoundError(f"{name} has no field {field}")
        return value

    async def restore(self, name: str, version: int, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        opts = options or CliSecretSetOptions()

        async def run() -> CliSecretInfo:
            record, sealed = self._open_version(name, version)
            type_ = record.type or "text"
            fields = fields_of_sealed(type_, sealed)
            if fields is None:
                raise SecretValueError(f"version {version} of {name} cannot be read as a {type_} secret")
            content = build_secret_content(type_, fields)
            if self._values.get(name) == content.sealed:
                return self._info(record)
            given = replace(opts, comment=opts.comment if opts.comment is not None else f"restored from v{version}")
            return await self._commit(name, record, type_, record.managed, given, content)

        return await self._write(run)

    async def delete_version(self, name: str, version: int) -> None:
        async def run() -> None:
            record = self._records.get(name)
            if record is None:
                raise SecretNotFoundError(f"no secret {name}")
            if version == record.version:
                raise SecretValueError("the current version cannot be deleted")
            history = [h for h in (record.history or []) if h.get("version") != version]
            if len(history) == len(record.history or []):
                raise SecretNotFoundError(f"{name} has no version {version}")
            nxt = self._settled(replace(record, format=2, history=history or None))
            await self._store.put(nxt, record.version)
            self._records[name] = nxt

        await self._write(run)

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
            elif kid is not None and (record.kid != kid or any(h.get("kid") != kid and h.get("kid") in self._keys.keys for h in (record.history or []))):
                needs_rekey += 1
        return CliSecretsStatus(
            key_source=self._keys.source, kid=kid, previous_kids=[k for k in self._keys.keys if k != kid], unreadable=unreadable,
            needs_rekey=needs_rekey, writable=self._writable,
        )

    async def rekey(self) -> dict[str, int]:
        """Wraps the data key of every readable record (and of each version in its history) that sits under a previous master key under the current one; values are not re-encrypted."""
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
            nxt = record
            if record.kid != kid:
                wrapped = rewrap_secret(record, self._keys.keys, key)
                nxt = replace(record, kid=wrapped.kid, wrapped_key=wrapped.wrapped_key)
            history: list[dict[str, Any]] = []
            history_changed = False
            for h in record.history or []:
                if h.get("kid") == kid or h.get("kid") not in self._keys.keys:
                    history.append(h)
                    continue
                try:
                    wrapped = rewrap_secret(_entry_record(record.name, h), self._keys.keys, key)
                    history.append({**h, "kid": wrapped.kid, "wrappedKey": wrapped.wrapped_key})
                    history_changed = True
                except SecretUnreadableError:
                    history.append(h)
            if nxt is record and not history_changed:
                continue
            if history_changed:
                nxt = replace(nxt, history=history)
            self._settled(nxt)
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

    def _own(self, name: str) -> Optional[CliSecretRecord]:
        record = self._record(name)
        return record if self._mine(record) else None

    def _must_own(self, name: str) -> None:
        existing = self._record(name)
        if existing is not None and (existing.owner != self._plugin_id or existing.managed):
            raise SecretScopeError(name)

    def _visible(self, name: str) -> None:
        if self._own(name) is None:
            raise SecretNotFoundError(f"no secret {name}")

    async def get(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self.get_sync(name, field)

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self._vault._counted(name, field, f"plugin:{self._plugin_id}") if self._own(name) is not None else None

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        return self.resolve_sync(value_or_reference)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        ref = parse_secret_reference(value_or_reference)
        if ref is None:
            return value_or_reference
        return self.get_sync(ref["name"], ref.get("field"))

    async def describe(self, name: str) -> Optional[CliSecretInfo]:
        record = self._own(name)
        return self._vault._info(record) if record is not None else None

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:
        return self._vault._list_where(filter or CliSecretFilter(), self._mine)

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        return await self.put(name, CliSecrets._put_of(options, value=value))

    async def put(self, name: str, put: CliSecretPut) -> CliSecretInfo:
        async def run() -> CliSecretInfo:
            self._must_own(name)
            return await self._vault._put_now(name, replace(put, owner=self._plugin_id, managed=False))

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

    async def versions(self, name: str, page: Optional[int] = None, size: Optional[int] = None) -> dict[str, Any]:
        self._visible(name)
        return await self._vault.versions(name, page, size)

    async def reveal_version(self, name: str, version: int, field: Optional[str] = None) -> str:
        self._visible(name)
        return await self._vault.reveal_version(name, version, field)

    async def restore(self, name: str, version: int, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        self._visible(name)
        self._must_own(name)
        return await self._vault.restore(name, version, options)

    async def delete_version(self, name: str, version: int) -> None:
        self._visible(name)
        self._must_own(name)
        await self._vault.delete_version(name, version)

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        def wrapped(name: str, change: str, owner: Optional[str], managed: bool) -> None:
            if owner == self._plugin_id or (owner is None and not managed):
                listener(name, change)

        self._vault._listeners.append(wrapped)
        return lambda: self._vault._listeners.remove(wrapped) if wrapped in self._vault._listeners else None



class CliConsumerSecrets:
    """The view of :meth:`CliSecrets.use`: reads like the service and counts each successful read as the use of one consumer."""

    def __init__(self, vault: CliSecrets, consumer: str) -> None:
        self._vault = vault
        self._consumer = consumer

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self._vault._counted(name, field, self._consumer)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        ref = parse_secret_reference(value_or_reference)
        return self._vault._counted(ref["name"], ref.get("field"), self._consumer) if ref is not None else value_or_reference
