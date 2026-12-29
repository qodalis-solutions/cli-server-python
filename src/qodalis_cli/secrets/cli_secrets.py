"""The secrets vault: records in an :class:`ICliSecretStore`, sealed with the master key, every readable value kept decrypted in memory."""

from __future__ import annotations

import asyncio
import json
import functools
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_ANY_OWNER,
    CLI_SECRET_ON_EXPIRY,
    CLI_SECRET_RESERVED_FIRST_SEGMENTS,
    CLI_SECRET_RESERVED_NAMES,
    CLI_SECRET_UNSET,
    CLI_SECRET_SEGMENT_PATTERN,
    CLI_SECRET_TYPES,
    CliSecretError,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretPut,
    CliSecretRecord,
    CliSecretSetOptions,
    CliSecretVersionInfo,
    ICliSecretStore,
    SecretFieldsError,
    SecretForbiddenError,
    SecretNoKeyError,
    SecretNotFoundError,
    SecretScopeError,
    SecretTypeChangeError,
    SecretUnreadableError,
    SecretValueError,
    SecretVersionConflictError,
    is_valid_secret_environment,
    is_valid_secret_name,
    parse_secret_reference,
    secret_folder_of,
    secret_key,
    split_secret_key,
)
from qodalis_cli_server_abstractions.js_compat import ordered_keys
from qodalis_cli_server_abstractions.paging import matches, slice_page

from .secret_access import (
    SecretAccessDecision,
    SecretLevel,
    SecretMachine,
    SecretPerson,
    SecretSubject,
    check_secret_rules,
    effective_levels,
    evaluate_secret_access,
    subject_of_consumer,
)
from .secret_crypto import open_secret, rewrap_secret, seal_secret, secret_kid
from .secret_environments import DEFAULT_SECRET_ENVIRONMENTS, parse_known_environments
from .secret_expiry import DEFAULT_DUE_SOON_DAYS, iso_of_ms, ms_of_iso, secret_status_of
from .secret_generate import default_secret_random, generate_secret
from .secret_key import CliSecretKeys
from .secret_types import SecretContent, build_secret_content, canonical_json, fields_of_sealed, read_secret_field

#: Values shorter than this are not passed to ``redact`` (they would mask ordinary text).
_REDACT_MIN_LENGTH = 8
_RESERVED_PREFIXES = ("config:", "connection:", "mount:")


def _is_reserved_name(name: str) -> bool:
    """The words of the routes are compared in lower case, so every server accepts the same names (Express routes ignore case)."""
    return name.lower() in CLI_SECRET_RESERVED_NAMES


def _is_reserved_first_segment(segment: str) -> bool:
    return segment.lower() in CLI_SECRET_RESERVED_FIRST_SEGMENTS

_DEFAULT_KEEP_VERSIONS = 10
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?\Z")
_DATE_ZONE = re.compile(r"(Z|[+-]\d{2}:?\d{2})\Z")
#: The record that holds the rules of the root folder (everything), kept among the folder records under this internal path.
SECRET_ROOT_FOLDER = "$root"
#: The folder record that holds the journal of a folder rename that is under way.
_RENAME_JOURNAL = "$rename-journal"
#: A rename journal of another copy that has not been refreshed for this long belongs to a copy that is gone: any copy may recover it.
RENAME_JOURNAL_STALE_MS = 120_000
#: How often the copy that renames refreshes its journal while it writes.
_RENAME_HEARTBEAT_MS = 20_000
_NAME_MESSAGE = "a secret name is a path of 1 to 8 segments of letters, digits and _ . - (at most 64 characters each, 200 in all), or a first-round name with letters, digits and _ . : -"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _key_of(record: CliSecretRecord) -> str:
    """The key a record is held under."""
    return secret_key(record.name, record.environment)


def _folder_path_problem(path: Any) -> Optional[str]:
    """A folder path is 1 to 8 segments of a name."""
    message = "a folder is a path of 1 to 8 segments of letters, digits and _ . - (at most 64 characters each, 200 in all)"
    if not isinstance(path, str) or path == "":
        return "a folder is a path of 1 to 8 segments of letters, digits and _ . -"
    parts = path.split("/")
    if len(parts) > 8 or len(path) > 200 or not all(CLI_SECRET_SEGMENT_PATTERN.match(p) and p not in ("-", ".", "..") for p in parts):
        return message
    return None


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


def _entry_record(record: CliSecretRecord, entry: dict[str, Any]) -> CliSecretRecord:
    """A history entry as a record the envelope functions can open (its name, environment and version are the AAD)."""
    return CliSecretRecord(
        name=record.name, environment=record.environment, owner=None, managed=False, version=int(entry.get("version", 0)), created_at="", updated_at="", rotated_at="", kid=str(entry.get("kid", "")),
        wrapped_key=str(entry.get("wrappedKey", "")), value=str(entry.get("value", "")),
    )


@dataclass
class SecretMountedEntry:
    """A secret of a mount handed to the vault by ``SecretMounts``: what the backend holds (in memory only) and what the server keeps beside it."""

    name: str
    type: str
    #: What is sealed for the type (the text, or the canonical JSON of the fields); ``None`` for a secret the backend no longer has.
    sealed: Optional[str] = None
    field_names: list[str] = field(default_factory=list)
    certificate: Optional[dict[str, Any]] = None
    file: Optional[dict[str, Any]] = None
    version: int = 1
    created_at: str = ""
    updated_at: str = ""
    rotated_at: str = ""
    backend_expires_at: Optional[str] = None
    backend_description: Optional[str] = None
    #: The dates and description kept here (they win over the backend's).
    meta: dict[str, Any] = field(default_factory=dict)
    missing: bool = False


#: The keys of a mounted secret's info, in the order Node's ``info()`` gives them.
_MOUNTED_ORDER = ["name", "owner", "managed", "version", "createdAt", "updatedAt", "rotatedAt", "kid", "type", "fields", "mount", "description", "certificate", "file", "expiresAt", "rotateEveryDays", "missing"]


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
        environment: Optional[str] = None,
        environments: Optional[Callable[[], list[str]]] = None,
        instance_id: Optional[str] = None,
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
        #: The server's environment (spec 1b.6): ``secret://name`` resolves to the value of this environment when it has one, else the base.
        self.environment = environment
        self._environments = environments
        self._records: dict[str, CliSecretRecord] = {}
        self._values: dict[str, str] = {}
        self._listeners: list[Callable[[str, str, Optional[str], bool], None]] = []
        self._task: Optional["asyncio.Task[None]"] = None
        self._lock: Optional[asyncio.Lock] = None
        self._redacted: set[str] = set()
        self._usage_providers: list[Callable[[str], list[dict[str, Any]]]] = []
        self._field_cache: dict[str, tuple[str, Optional[dict[str, Any]]]] = {}
        #: Base name to the environments that have a record of their own.
        self._env_index: dict[str, list[str]] = {}
        self._folder_recs: dict[str, dict[str, Any]] = {}
        #: True while any folder or secret has rules or does not inherit: without it nothing is checked (a server with no rules is as before).
        self._ruled = False
        self._rename_rewriters: list[Callable[[dict[str, str]], Awaitable[dict[str, Any]]]] = []
        #: This copy of the server, in the journal of a rename (the copies of one shared store must differ).
        self._instance = instance_id or str(uuid.uuid4())
        #: True while this copy renames a folder (its own journal is then not for recovery).
        self._renaming = False
        #: The names a rename that was completed by a restart moved: the rewriters registered next rewrite their references too.
        self._pending_renames: Optional[dict[str, str]] = None
        self._replays: set["asyncio.Task[None]"] = set()
        self._reference_scanners: list[Callable[[list[str]], Awaitable[list[dict[str, Any]]]]] = []
        #: What the last write of :meth:`put_with_change` did (writes run one after the other).
        self._last_change = "none"
        #: The mounts service (``attach_mounts``) and what each mount handed over: its records and their sealed texts, put back after the store is read again.
        self._mount_host: Any = None
        self._mounted: dict[str, list[tuple[CliSecretRecord, Optional[str]]]] = {}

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
        await self._recover_rename()
        await self._load(False)
        self.stop()
        if self._store.shared:
            self._task = asyncio.ensure_future(self._refresh_loop())

    async def _recover_rename(self) -> None:
        """A folder rename writes its journal first (a folder record at :data:`_RENAME_JOURNAL`): while it says ``writing`` the new names are not all there and the
        old ones are untouched, so a restart removes the new ones; once it says ``deleting`` the new names are complete and a restart removes the old ones.
        Either way the folder ends under one name only."""
        store = self._store
        if not store.folders_supported:
            return
        entry = next((f for f in await store.list_folders() if f["path"] == _RENAME_JOURNAL), None)
        if entry is None:
            return
        try:
            data = json.loads(entry.get("description") or "{}")
        except ValueError:
            data = {}  # an unreadable journal says nothing to undo
        if not isinstance(data, dict):
            data = {}
        # Several copies share a shared store: a journal that another copy keeps fresh is that copy's rename in progress and is left alone.  Only the journal of this
        # copy, or one nobody has refreshed for a while (its copy is gone), is recovered.  A store of one copy has nobody else.
        beat = data.get("heartbeat")
        if (
            store.shared and data.get("instance") != self._instance and isinstance(beat, (int, float)) and not isinstance(beat, bool)
            and self._now_ms() - beat <= RENAME_JOURNAL_STALE_MS
        ):
            return
        forward = data.get("phase") == "deleting"
        keys = data.get("olds" if forward else "news") or []
        folders = data.get("oldFolders" if forward else "newFolders") or []
        if data.get("phase") == "writing" or forward:
            for key in keys:
                try:
                    await store.delete(key)
                except Exception as err:  # noqa: BLE001
                    self._logger.warning(f"secrets: could not clean up {key} after an interrupted rename: {err}")
            for path in folders:
                try:
                    await store.delete_folder(path)
                except Exception:  # noqa: BLE001
                    pass
            self._logger.warning(f"secrets: a folder rename was interrupted and has been {'completed' if forward else 'undone'}")
            # Completed: the references name the new folder now, as the rename would have left them
            renames = data.get("renames")
            if forward and renames:
                self._pending_renames = {str(k): str(v) for k, v in renames}
                try:
                    asyncio.get_running_loop().call_later(60, lambda: setattr(self, "_pending_renames", None))
                except RuntimeError:
                    pass
        await store.delete_folder(_RENAME_JOURNAL)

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
        # The journal of a rename whose copy is gone is recovered by whichever copy sees it first (not while this copy renames)
        if self._store.shared and not self._renaming:
            try:
                await self._recover_rename()
            except Exception as err:  # noqa: BLE001
                self._logger.warning(f"secrets: could not recover an interrupted rename: {err}")
        await self._load(True)

    def stop(self) -> None:
        """Stops the refresh timer."""
        if self._task is not None:
            self._task.cancel()
        self._task = None

    async def _load(self, notify: bool) -> None:
        stored = await self._store.list()
        folders = {f["path"]: f for f in (await self._store.list_folders() if self._store.folders_supported else []) if f["path"] != _RENAME_JOURNAL}
        records: dict[str, CliSecretRecord] = {}
        values: dict[str, str] = {}
        for record in stored:
            key = _key_of(record)
            records[key] = record
            try:
                values[key] = open_secret(record, self._keys.keys)
            except SecretUnreadableError as err:
                previous = self._records.get(key)
                if previous is None or previous.version != record.version or not notify:
                    self._logger.warning(
                        f"secrets: {key} is unreadable: it needs the master key {err.kid} (QCLI_SECRETS_KEY or QCLI_SECRETS_KEY_PREVIOUS)"
                        if err.reason == "unknown_key"
                        else f"secrets: {key} is unreadable: it failed authentication"
                    )
        for held in self._mounted.values():
            for record, sealed in held:
                records[record.name] = record
                if sealed is not None:
                    values[record.name] = sealed
        before = self._records
        self._records = records
        self._values = values
        self._folder_recs = folders
        self._reindex()
        self._field_cache.clear()
        for key, value in values.items():
            self._redact_sealed(records[key].type or "text", value)
        if not notify:
            return

        def same(a: Optional[CliSecretRecord], b: Optional[CliSecretRecord]) -> bool:
            return a is not None and b is not None and (a.version, a.kid, a.value, a.wrapped_key, a.updated_at) == (b.version, b.kid, b.value, b.wrapped_key, b.updated_at)

        for key, record in records.items():
            if not same(before.get(key), record):
                self._emit(record.name, "set", record.owner, record.managed)
        for key, record in before.items():
            if key not in records:
                self._emit(record.name, "deleted", record.owner, record.managed)

    def _reindex(self) -> None:
        """Rebuilds what is derived from the records: the environments of each secret and whether any rule exists."""
        index: dict[str, list[str]] = {}
        ruled = False
        for record in self._records.values():
            if record.environment:
                index.setdefault(record.name, []).append(record.environment)
            if (record.rules and len(record.rules) > 0) or record.inherit is False:
                ruled = True
        for environments in index.values():
            environments.sort()
        for folder in self._folder_recs.values():
            if len(folder.get("rules", [])) > 0 or folder.get("inherit") is False:
                ruled = True
        self._env_index = index
        self._ruled = ruled

    def known_environments(self) -> list[str]:
        """The environments the server knows: the setting plus its own."""
        listed = self._environments() if self._environments is not None else parse_known_environments(DEFAULT_SECRET_ENVIRONMENTS)
        out = [e for e in listed if is_valid_secret_environment(e)]
        if self.environment and self.environment not in out:
            out.append(self.environment)
        return out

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
        # An environment value shares the description and the owner of its secret
        shared = self._records.get(record.name) if record.environment else None
        return CliSecretInfo(
            name=record.name, owner=shared.owner if shared is not None else record.owner, managed=record.managed, version=record.version, created_at=record.created_at,
            updated_at=record.updated_at, rotated_at=record.rotated_at, kid=record.kid, readable=self._served(_key_of(record)),
            description=(shared.description or None) if shared is not None else record.description, type=record.type or "text", fields=list(record.fields or []),
            certificate=record.certificate, file=record.file, expires_at=self._expires_of(record), rotate_every_days=record.rotate_every_days,
            rotation_due_at=dated.get("rotationDueAt"), on_expiry=record.on_expiry or "warn", status=dated["status"], last_used_at=self._last_used(record.name),
            environments=None if record.environment else list(self._env_index.get(record.name, [])), environment=record.environment,
            order=list(_MOUNTED_ORDER) if record.mount else list(record.to_json().keys()),
            **(self._mount_flags(record) if record.mount else {}),
        )

    def _served(self, key: str) -> bool:
        """Whether the value of a record can be read: it is held, and a mounted one is still within its age."""
        if key not in self._values:
            return False
        record = self._records.get(key)
        mount = record.mount if record is not None else None
        if not mount:
            return True
        status = self._mount_host.status(mount) if self._mount_host is not None else None
        return status is not None and status["serving"] is True

    def _mount_flags(self, record: CliSecretRecord) -> dict[str, Any]:
        status = self._mount_host.status(record.mount) if self._mount_host is not None else None
        return {
            "mount": record.mount, "missing": record.missing, "stale": bool(status and status["stale"]),
            "mount_read_only": bool(status and not status["writable"]),
        }

    # --- mounts (spec 1b.8) -------------------------------------------------------------------------------------------------------------------------

    def attach_mounts(self, host: Any) -> None:
        """The mounts service attaches itself; without one nothing here is used."""
        self._mount_host = host

    def keys_sync(self) -> list[str]:
        """Every record key (``name`` or ``name@environment``)."""
        return list(self._records.keys())

    @staticmethod
    def _mounted_record(mount: str, e: SecretMountedEntry) -> CliSecretRecord:
        meta = e.meta
        expires_at = meta.get("expiresAt") or e.backend_expires_at
        description = meta.get("description") or e.backend_description
        return CliSecretRecord(
            name=e.name, owner=None, managed=False, version=e.version, created_at=e.created_at, updated_at=e.updated_at, rotated_at=meta.get("rotatedAt") or e.rotated_at, kid="",
            wrapped_key="", value="", format=2, type=e.type, fields=list(e.field_names), mount=mount, description=description or None, certificate=e.certificate, file=e.file,
            expires_at=expires_at or None, rotate_every_days=meta.get("rotateEveryDays") or None, on_expiry=meta.get("onExpiry") or None, missing=e.missing is True,
        )

    def set_mounted(self, mount: str, entries: list[SecretMountedEntry]) -> None:
        """Replaces what a mount holds with ``entries`` (the backend's secrets, in memory only; nothing here reaches the store).  A secret that is new, changed or
        gone fires the change listeners, as a write would."""
        old = self._mounted.get(mount, [])
        for record, _ in old:
            self._records.pop(record.name, None)
            self._values.pop(record.name, None)
            self._field_cache.pop(record.name, None)
        held: list[tuple[CliSecretRecord, Optional[str]]] = []
        for e in entries:
            other = self._records.get(e.name)
            if other is not None and not other.mount:
                continue
            record = self._mounted_record(mount, e)
            self._records[e.name] = record
            if e.sealed is not None:
                self._values[e.name] = e.sealed
                self._redact_sealed(e.type, e.sealed)
            held.append((record, e.sealed))
        self._mounted[mount] = held
        self._reindex()
        before = {r.name: (r, sealed) for r, sealed in old}
        now = {r.name: (r, sealed) for r, sealed in held}

        def same(a: tuple[CliSecretRecord, Optional[str]], b: tuple[CliSecretRecord, Optional[str]]) -> bool:
            (ra, sa), (rb, sb) = a, b
            return (
                sa == sb and ra.version == rb.version and ra.updated_at == rb.updated_at and ra.expires_at == rb.expires_at and ra.description == rb.description
                and ra.on_expiry == rb.on_expiry and ra.rotate_every_days == rb.rotate_every_days and ra.missing == rb.missing
            )

        for name, h in now.items():
            if name not in before or not same(before[name], h):
                self._emit(name, "set", None, False)
        for name in before:
            if name not in now:
                self._emit(name, "deleted", None, False)

    def clear_mounted(self, mount: str) -> None:
        """Takes a mount's secrets out of the vault (the mount was removed)."""
        self.set_mounted(mount, [])
        self._mounted.pop(mount, None)

    @staticmethod
    def _mounted_gate(name: str, mount: str, what: str) -> Any:
        raise CliSecretError("mounted", f"{name} is in the mount {mount}: {what}")

    async def _put_mounted(self, mount: str, key: str, put: CliSecretPut, dry: bool = False) -> Any:
        host = self._mount_host
        parts = split_secret_key(key)
        name, environment = parts["name"], parts.get("environment")
        if environment is not None:
            self._mounted_gate(name, mount, "a mounted secret has no environment values")
        if put.value is not None and not isinstance(put.value, str):
            raise SecretValueError("a secret value is a string")
        if put.fields is not None and not isinstance(put.fields, dict):
            raise SecretFieldsError({"fields": "must be an object"})
        if put.type is not None and put.type not in CLI_SECRET_TYPES:
            raise SecretFieldsError({"type": f"must be one of {', '.join(CLI_SECRET_TYPES)}"})
        existing = self._records.get(name)
        live = existing if existing is not None and not existing.missing else None
        existing_type = (live.type or "text") if live is not None else None
        type_ = put.type or existing_type or "text"
        writes_content = put.value is not None or put.fields is not None
        if live is not None and existing_type != type_:
            raise SecretTypeChangeError(name, str(existing_type), type_)
        if live is not None and put.value is not None and type_ != "text":
            raise SecretTypeChangeError(name, type_, "text")
        if put.expected_version is not None and put.expected_version != (live.version if live is not None else 0):
            raise SecretVersionConflictError(name, put.expected_version, live.version if live is not None else 0)
        if live is None and not writes_content:
            raise SecretValueError("value is required to create a secret")
        if live is None and put.type is not None and put.type != "text" and put.fields is None:
            raise SecretFieldsError({"fields": "fields are required to create a secret of this type"})
        if type_ == "text" and put.fields is not None:
            raise SecretFieldsError({"fields": "a text secret takes a value, not fields"})
        if type_ != "text" and put.value is not None:
            raise SecretFieldsError({"value": f"a {type_} secret takes fields, not a value"})
        content: Optional[SecretContent] = None
        if writes_content:
            current: Optional[dict[str, Any]] = None
            if type_ != "text" and live is not None:
                sealed = self._values.get(name)
                if sealed is None:
                    raise SecretUnreadableError("unknown_key", "")
                current = self._fields_of(name, type_, sealed)
            content = build_secret_content(type_, {"value": put.value} if type_ == "text" else put.fields, current)
        changed = content is not None and (live is None or self._values.get(name) != content.sealed)
        local = host.meta_of(name) or {}
        from types import SimpleNamespace

        dates = self._dates_of(put, SimpleNamespace(expires_at=local.get("expiresAt"), rotate_every_days=local.get("rotateEveryDays"), on_expiry=local.get("onExpiry")))  # type: ignore[arg-type]
        description = (put.description or None) if put.description is not None else local.get("description")
        meta: dict[str, Any] = {}
        if description:
            meta["description"] = description
        if dates["expires_at"]:
            meta["expiresAt"] = dates["expires_at"]
        if dates["rotate_every_days"]:
            meta["rotateEveryDays"] = dates["rotate_every_days"]
        if dates["on_expiry"]:
            meta["onExpiry"] = dates["on_expiry"]
        if local.get("rotatedAt"):
            meta["rotatedAt"] = local["rotatedAt"]
        meta_changed = meta != local
        if dry:
            if changed and not (host.status(mount) or {}).get("writable"):
                self._mounted_gate(name, mount, "it is read-only here: change it in the backend" if host.status(mount) else "the mount is gone")
            return {
                "action": "create" if live is None else ("update" if changed or meta_changed else "same"), "type": type_,
                "fields": list(content.field_names) if content is not None else list(live.fields or []) if live is not None else [],
            }
        change = "none"
        if changed:
            assert content is not None
            await host.put_secret(mount, name, {"type": type_, **({"value": content.sealed} if type_ == "text" else {"fields": content.fields})})
            change = "created" if live is None else "value"
        if meta_changed:
            await host.set_meta(name, meta)
            if change == "none":
                change = "metadata"
            elif change == "value":
                change = "both"
            if self._publish is not None:
                self._publish(name, "set", "mount")
        record = self._records.get(name)
        if record is None:
            raise CliSecretError("backend", f"{name} was not found in the backend after it was written")
        self._last_change = change
        return self._info(record)

    def _mounted_gate_record(self, record: CliSecretRecord, what: str) -> tuple[str, dict[str, Any]]:
        status = self._mount_host.status(record.mount) if self._mount_host is not None else None
        if status is None:
            self._mounted_gate(record.name, record.mount or "", "the mount is gone")
        if not status["versions"]:
            self._mounted_gate(record.name, record.mount or "", f"its backend keeps no versions, so there is nothing to {what}")
        return record.mount or "", status

    async def _mounted_versions(self, record: CliSecretRecord, page: Optional[int], size: Optional[int]) -> dict[str, Any]:
        mount, _ = self._mounted_gate_record(record, "list")
        found = await self._mount_host.versions_of(mount, record.name)
        everything = [
            CliSecretVersionInfo(
                version=v.version, created_at=v.created_at or record.updated_at, created_by=v.created_by or None,
                current=v.current if v.current is not None else v.version == record.version, fields=[], changed_fields=[], readable=False,
            )
            for v in sorted(found, key=lambda v: -v.version)
        ]
        if page is None and size is None:
            return {"items": everything, "total": len(everything)}
        n = size if size is not None else len(everything)
        return slice_page(everything, page if page is not None else 1, n)

    async def _mounted_version_item(self, record: CliSecretRecord, version: int) -> tuple[str, SecretContent]:
        mount, _ = self._mounted_gate_record(record, "reveal or restore")
        item = await self._mount_host.version_content(mount, record.name, version)
        if item is None:
            raise SecretNotFoundError(f"{record.name} has no version {version}")
        type_ = item.type or record.type or "text"
        return type_, build_secret_content(type_, {"value": item.value or ""} if type_ == "text" else (item.fields or {}))

    async def _reveal_mounted_version(self, record: CliSecretRecord, version: int, field: Optional[str]) -> str:
        type_, content = await self._mounted_version_item(record, version)
        value = (content.sealed if field is None else None) if type_ == "text" else read_secret_field(type_, content.sealed, field)
        if value is None:
            raise SecretNotFoundError(f"{record.name} has no field {field}")
        return value

    async def _restore_mounted(self, record: CliSecretRecord, version: int, options: CliSecretSetOptions) -> CliSecretInfo:
        type_, content = await self._mounted_version_item(record, version)
        now = self._values.get(record.name)
        if now == content.sealed:
            return self._info(record)
        if type_ == "text":
            return await self._put_mounted(record.mount or "", record.name, self._put_of(options, value=content.sealed))
        # Fields the old version lacks are removed
        old = content.fields
        current = {} if now is None else (self._fields_of(record.name, type_, now) or {})
        patch: dict[str, Any] = dict(old)
        if type_ != "json":
            for k in current:
                if k not in old:
                    patch[k] = None
        return await self._put_mounted(record.mount or "", record.name, self._put_of(options, fields=patch))

    # --- ICliSecrets --------------------------------------------------------------------------------------------------------------------------------

    async def get(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self.get_sync(name, field)

    def get_sync(self, name: str, field: Optional[str] = None, exact: bool = False) -> Optional[str]:
        # A reference never names an environment record (``name@env``): only an exact read (the person's own reveal) may
        if "@" in name and not exact:
            return None
        key = name if exact else self._resolve_key(name)
        sealed = self._values.get(key)
        if sealed is None or self._blocked(key) or not self._served(key):
            return None
        record = self._records.get(key)
        type_ = (record.type if record is not None else None) or "text"
        if type_ == "text":
            return sealed if field is None else None
        return read_secret_field(type_, sealed, field)

    def _resolve_key(self, name: str) -> str:
        """The record a name resolves to on this server: the value of its environment when it has one (even one that cannot be opened: no silent
        fallback to the base), else the base.  A key that names an environment (``name@env``) is itself."""
        if self.environment and "@" not in name:
            own = secret_key(name, self.environment)
            if own in self._records:
                return own
        return name

    # --- access rules (spec 1b.4) -------------------------------------------------------------------------------------------------------------------

    def _levels_of(self, name: str) -> list[SecretLevel]:
        """The chain of levels a secret's rules come from: the secret itself, then the explicit folders above it, deepest first."""
        record = self._records.get(name)
        levels = [SecretLevel(name, (record.rules or []) if record is not None else [], not (record is not None and record.inherit is False))]
        parts = [p for p in secret_folder_of(name).split("/") if p]
        for i in range(len(parts), 0, -1):
            path = "/".join(parts[:i])
            folder = self._folder_recs.get(path)
            if folder is not None:
                levels.append(SecretLevel(path, folder.get("rules", []), folder.get("inherit") is not False))
        root = self._folder_recs.get(SECRET_ROOT_FOLDER)
        if root is not None:
            levels.append(SecretLevel(SECRET_ROOT_FOLDER, root.get("rules", []), root.get("inherit") is not False))
        return levels

    def _folder_levels(self, path: str, as_new: bool = False) -> list[SecretLevel]:
        """The levels of a folder: itself and the folders above it."""
        levels: list[SecretLevel] = []
        parts = [p for p in path.split("/") if p]
        for i in range(len(parts), 0, -1):
            p = "/".join(parts[:i])
            # ``as_new``: the folder itself as if it had no record (only the folders above it speak)
            folder = None if as_new and i == len(parts) else self._folder_recs.get(p)
            levels.append(SecretLevel(p, folder.get("rules", []) if folder is not None else [], not (folder is not None and folder.get("inherit") is False)))
        root = self._folder_recs.get(SECRET_ROOT_FOLDER)
        if root is not None and path != SECRET_ROOT_FOLDER:
            levels.append(SecretLevel(SECRET_ROOT_FOLDER, root.get("rules", []), root.get("inherit") is not False))
        return levels

    @staticmethod
    def _free(subject: SecretSubject) -> SecretAccessDecision:
        return SecretAccessDecision(True, "no_person_rules" if subject.kind == "person" else "baseline", [])

    def permit(self, name: str, subject: SecretSubject, action: str) -> SecretAccessDecision:
        """The one decision (spec 1b.4): may the subject do the action on the secret (an environment key counts as its secret).  A name that does not
        exist is judged by the folders above it (for creating).  A server with no rules allows everything."""
        base = split_secret_key(name)["name"]
        if not self._ruled and not (isinstance(subject, SecretPerson) and subject.admin):
            return self._free(subject)
        record = self._records.get(base)
        levels = self._levels_of(base)
        if record is None:
            levels = levels[1:]
        return evaluate_secret_access(levels, subject, action, record.owner if record is not None else None, record is not None and record.managed is True)

    def permit_new(self, name: str, subject: SecretSubject, action: str) -> SecretAccessDecision:
        """The decision for a name as if it were not there yet: only the folders above it speak (what a person may create, whether or not a hidden secret has the name)."""
        base = split_secret_key(name)["name"]
        if not self._ruled and not (isinstance(subject, SecretPerson) and subject.admin):
            return self._free(subject)
        return evaluate_secret_access(self._levels_of(base)[1:], subject, action)

    def permit_folder(self, path: str, subject: SecretSubject, action: str, as_new: bool = False) -> SecretAccessDecision:
        """The same decision for a folder (rules of the folder and the ones above it)."""
        if not self._ruled and not (isinstance(subject, SecretPerson) and subject.admin):
            return self._free(subject)
        return evaluate_secret_access(self._folder_levels(path, as_new), subject, action)

    def explicitly_granted(self, path: str, person: SecretPerson, action: str, is_folder: bool, as_new: bool = False) -> bool:
        """True when a rule of this chain names the person and gives the action (the fallback of "no rule for people here" does not count): who may edit rules."""
        if person.admin:
            return True
        levels = self._folder_levels(path, as_new) if is_folder else self._levels_of(split_secret_key(path)["name"])
        return evaluate_secret_access(levels, replace(person, admin=False), action).reason == "rule"

    def inherited_rules(self, path: str) -> list[dict[str, Any]]:
        """The effective rules a folder gets from the folders above it (and the root), nearest first, each with where it comes from."""
        levels = self._folder_levels(SECRET_ROOT_FOLDER if path == "" else path)
        above = [] if path in ("", SECRET_ROOT_FOLDER) else effective_levels(levels)[1:]
        return [
            {"subject": dict(r["subject"]), "actions": list(r["actions"]), "origin": {"kind": "folder", "path": "" if level.path == SECRET_ROOT_FOLDER else level.path}}
            for level in above for r in level.rules
        ]

    def explain_access(self, name: str) -> dict[str, Any]:
        """The rules that apply to a secret and where each comes from."""
        base = split_secret_key(name)["name"]
        levels = self._levels_of(base)
        effective = effective_levels(levels)
        cut = next((level for level in effective if level.inherit is False), None)
        record = self._records.get(base)
        out: dict[str, Any] = {
            "inherit": not (record is not None and record.inherit is False),
            "rules": [
                {"subject": dict(r["subject"]), "actions": list(r["actions"]),
                 "origin": {"kind": "secret" if level.path == base else "folder", "path": "" if level.path == SECRET_ROOT_FOLDER else level.path}}
                for level in effective for r in level.rules
            ],
            "effective": [level.path for level in effective],
        }
        if cut is not None:
            out["cutAt"] = cut.path
        return out

    def check_subject(self, name: str, subject: str, action: str) -> dict[str, Any]:
        """The decision for a subject written as ``kind:id`` (``user:ann``, ``group:dev``, ``plugin:weather``, ``flow:f-1``, ``token:t``): the "who can use this" view."""
        colon = subject.find(":")
        kind = "" if colon < 0 else subject[:colon]
        id_ = "" if colon < 0 else subject[colon + 1:]
        if kind not in ("user", "group", "plugin", "flow", "token") or id_ == "":
            raise SecretFieldsError({"subject": "is kind:id with kind one of user, group, plugin, flow, token"})
        if kind in ("plugin", "flow"):
            who: SecretSubject = SecretMachine(kind, id_)
        elif kind == "user":
            who = SecretPerson(admin=False, user_id=id_, user_name=id_)
        elif kind == "group":
            who = SecretPerson(admin=False, groups=[id_])
        else:
            who = SecretPerson(admin=False, token_id=id_)
        d = self.permit(name, who, action)
        return {"allowed": d.allowed, "reason": d.reason, "effective": d.effective, "subject": {"kind": kind, "id": id_}}

    def for_caller(self, person: SecretPerson) -> Any:
        """A view for one caller (a person): every read and write goes through the rules of the vault."""
        from .secrets_view import CliSecretsView

        return CliSecretsView(self, person)

    def use(self, consumer: str, record: bool = True) -> "CliConsumerSecrets":
        """A view for one consumer (``flow:<name>``, ``setting:...``, ``connection:<name>``, ``plugin:<id>``): reads like the service and counts each use
        (``record=False``: a read that is not a use, such as a test of an unsaved connection, is not counted)."""
        return CliConsumerSecrets(self, consumer, record)

    def _counted(self, name: str, field: Optional[str], consumer: str, subject: Optional[SecretSubject] = None, record: bool = True) -> Optional[str]:
        """A read for a consumer: refused where the rules do not let the subject use the secret; counted (under the secret's name) when it succeeds."""
        if subject is not None and not self.permit(name, subject, "use").allowed:
            return None
        value = self.get_sync(name, field)
        if value is not None and record and self._usage is not None:
            self._usage.record(split_secret_key(name)["name"], consumer)
        return value

    def usage_of(self, name: str) -> list[dict[str, Any]]:
        """The consumers that used the secret in the last 90 days, the most recent first."""
        return self._usage.consumers(name) if self._usage is not None else []

    def list_sync(self) -> list[CliSecretInfo]:
        """Every record as the list shows it (unpaged; the expiry check reads this)."""
        return [self._info(r) for r in self._records.values()]

    def overview(self, visible: Optional[Callable[[CliSecretRecord], bool]] = None) -> dict[str, Any]:
        """The counts of the page header (managed secrets are not counted: they belong to settings and connections)."""
        by_type = {t: 0 for t in CLI_SECRET_TYPES}
        by_status = {"ok": 0, "due_soon": 0, "overdue": 0, "expired": 0}
        total = unreadable = never_used = 0
        for record in self._records.values():
            if record.managed or record.environment or (visible is not None and not visible(record)):
                continue
            total += 1
            by_type[record.type or "text"] += 1
            by_status[self._status_of(record)] += 1
            if not self._served(record.name):
                unreadable += 1
            if self._last_used(record.name) is None:
                never_used += 1
        status = self.status(visible)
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
        """:meth:`describe` without waiting (the records are in memory); ``name`` is a key (``name@environment`` for an environment value)."""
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

    def list_visible(self, filter: CliSecretFilter, visible: Callable[[CliSecretRecord], bool]) -> dict[str, Any]:
        """:meth:`list` for the records the predicate lets through (a caller's view: a secret it may not read is not listed and not counted)."""
        return self._list_where(filter, visible)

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
        resolved = flt.resolved is True and flt.environment is not None
        if resolved:
            source = [self._records.get(secret_key(r.name, flt.environment), r) for r in self._records.values() if not r.environment]
        else:
            source = [r for r in self._records.values() if (not r.environment if flt.environment is None else r.environment == flt.environment)]
        rows = [
            r for r in source
            if visible(r) and matches(flt.q, r.name, r.description)
            and (flt.owner is CLI_SECRET_ANY_OWNER or r.owner == flt.owner)
            and (flt.managed is None or r.managed == flt.managed)
            and (flt.type is None or (r.type or "text") == flt.type)
            and (flt.readable is None or self._served(_key_of(r)) == flt.readable)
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
        infos = [replace(self._info(r), fallback=True) if resolved and not r.environment else self._info(r) for r in rows]
        if flt.page is None and flt.size is None:
            return {"items": infos, "total": len(infos)}
        return slice_page(infos, flt.page if flt.page is not None else 1, flt.size if flt.size is not None else 20)

    def folders(self, visible: Optional[Callable[[CliSecretRecord], bool]] = None, folder_visible: Optional[Callable[[str], bool]] = None) -> list[dict[str, Any]]:
        """The folders: every prefix of a secret's path (with how many secrets are below it) and every folder with a record of its own, even an empty one, with
        its description.  Managed secrets are not counted.  ``visible`` leaves out what a caller may not read, and a folder it would then show empty."""
        counts: dict[str, int] = {}
        for record in self._records.values():
            if record.managed or record.environment or (visible is not None and not visible(record)):
                continue
            parts = [p for p in secret_folder_of(record.name).split("/") if p]
            for i in range(1, len(parts) + 1):
                path = "/".join(parts[:i])
                counts[path] = counts.get(path, 0) + 1
        out: dict[str, dict[str, Any]] = {path: {"path": path, "count": count} for path, count in counts.items()}
        # A mount's folder is there even when the backend holds nothing
        for m in (self._mount_host.paths() if self._mount_host is not None else []):
            if counts.get(m["path"], 0) == 0 and folder_visible is not None and not folder_visible(m["path"]):
                continue
            parts = m["path"].split("/")
            for i in range(1, len(parts)):
                above = "/".join(parts[:i])
                if above not in out:
                    out[above] = {"path": above, "count": 0}
            out[m["path"]] = {"path": m["path"], "count": counts.get(m["path"], 0), "mount": m["id"]}
        for folder in self._folder_recs.values():
            path = folder["path"]
            if path == SECRET_ROOT_FOLDER:
                continue
            if counts.get(path, 0) == 0 and folder_visible is not None and not folder_visible(path):
                continue
            parts = path.split("/")
            for i in range(1, len(parts)):
                above = "/".join(parts[:i])
                if above not in out:
                    out[above] = {"path": above, "count": 0}
            entry: dict[str, Any] = {"path": path, "count": counts.get(path, 0)}
            if folder.get("description"):
                entry["description"] = folder["description"]
            entry["explicit"] = True
            if out.get(path, {}).get("mount"):
                entry["mount"] = out[path]["mount"]
            out[path] = entry
        return sorted(out.values(), key=lambda f: f["path"])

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

    async def preview_put(self, key: str, put: CliSecretPut) -> dict[str, Any]:
        """What a put would do, without doing it: ``{"action": create|update|same, "type", "fields"}`` (field names, never a value); raises what the put would raise."""
        return await self._write(lambda: self._put_now(key, put, True))

    async def put_many(self, items: list[tuple[str, CliSecretPut]]) -> list[CliSecretInfo]:
        """Several puts as one: in order (a base before the environment values that need it); when one fails, the ones before it are put back as they were
        (records, values and the store) and the error is raised."""

        async def run() -> list[CliSecretInfo]:
            # An import never writes to a mount: the backend cannot be put back as it was when a later row fails
            for key, _ in items:
                name = split_secret_key(key)["name"]
                mount_id = self._mount_host.mount_at(name) if self._mount_host is not None else None
                if mount_id:
                    raise CliSecretError("mounted", f"{name} is in the mount {mount_id}: import into a folder of the vault, or change it in the backend")
            done: list[tuple[str, Optional[CliSecretRecord], Optional[str]]] = []
            out: list[CliSecretInfo] = []
            try:
                for key, put in items:
                    before = self._records.get(key)
                    before_value = self._values.get(key)
                    out.append(await self._put_now(key, put))
                    done.append((key, before, before_value))
            except BaseException:
                for key, before, before_value in reversed(done):
                    try:
                        await self._undo_put(key, before, before_value)
                    except Exception as err:  # noqa: BLE001
                        self._logger.warning(f"secrets: could not undo the write of {key}: {err}")
                raise
            return out

        return await self._write(run)

    async def _undo_put(self, key: str, before: Optional[CliSecretRecord], before_value: Optional[str]) -> None:
        """Puts a record back as it was before a write that is being undone (a new one is deleted)."""
        name = split_secret_key(key)["name"]
        now = self._records.get(key)
        if before is None:
            await self._store.delete(key)
            self._records.pop(key, None)
            self._values.pop(key, None)
        else:
            await self._store.put(before, now.version if now is not None else 0)
            self._records[key] = before
            if before_value is not None:
                self._values[key] = before_value
        self._field_cache.pop(key, None)
        self._reindex()
        owner = before.owner if before is not None else (now.owner if now is not None else None)
        managed = before.managed if before is not None else (now.managed if now is not None else False)
        self._emit(name, "set" if before is not None else "deleted", owner, managed)
        if self._publish is not None:
            self._publish(name, "set" if before is not None else "deleted")

    def export_items(self, paths: Optional[list[str]] = None, history: bool = False, visible: Optional[Callable[[CliSecretRecord], bool]] = None) -> dict[str, Any]:
        """The records an export holds, with their values (the caller seals them at once and keeps nothing): managed secrets are left out, ``paths`` keep a
        secret that is one of them or below one, ``visible`` the ones a caller may read; a record this server cannot open is counted in ``skipped``.
        ``{"items": [...], "skipped": n}``; the items are plain dicts in the order of Node's export items."""
        wanted_paths = [p for p in (re.sub(r"^/+|/+$", "", p) for p in (paths or [])) if p]

        def wanted(name: str) -> bool:
            return not wanted_paths or any(name == p or name.startswith(p + "/") for p in wanted_paths)

        items: list[dict[str, Any]] = []
        skipped = 0
        records = [r for r in self._records.values() if not r.managed and not r.mount and wanted(r.name) and (visible(r) if visible is not None else True)]
        records.sort(key=lambda r: (r.name, r.environment or ""))
        for record in records:
            sealed = self._values.get(_key_of(record))
            type_ = record.type or "text"
            fields = fields_of_sealed(type_, sealed) if sealed is not None else None
            if fields is None:
                skipped += 1
                continue
            item: dict[str, Any] = {"name": record.name}
            if record.environment:
                item["environment"] = record.environment
            item["type"] = type_
            item["fields"] = fields
            if record.description:
                item["description"] = record.description
            item["owner"] = record.owner
            if record.expires_at:
                item["expiresAt"] = record.expires_at
            if record.rotate_every_days:
                item["rotateEveryDays"] = record.rotate_every_days
            if record.on_expiry:
                item["onExpiry"] = record.on_expiry
            item.update({"version": record.version, "createdAt": record.created_at, "updatedAt": record.updated_at, "rotatedAt": record.rotated_at})
            if history and record.history:
                hist: list[dict[str, Any]] = []
                for h in record.history:
                    old = self._try_open(record, h)
                    old_fields = fields_of_sealed(type_, old) if old is not None else None
                    if old_fields is not None:
                        entry: dict[str, Any] = {"version": h["version"], "fields": old_fields, "createdAt": h["createdAt"]}
                        if h.get("createdBy"):
                            entry["createdBy"] = h["createdBy"]
                        if h.get("comment"):
                            entry["comment"] = h["comment"]
                        hist.append(entry)
                if hist:
                    item["history"] = hist
            items.append(item)
        return {"items": items, "skipped": skipped}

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

    async def _put_now(self, key: str, put: CliSecretPut, dry: bool = False) -> Any:
        parts = split_secret_key(key)
        name, environment = parts["name"], parts.get("environment")
        if not is_valid_secret_name(name):
            raise SecretValueError(_NAME_MESSAGE)
        mount_id = self._mount_host.mount_at(name) if self._mount_host is not None else None
        if mount_id:
            return await self._put_mounted(mount_id, key, put, dry)
        base_record: Optional[CliSecretRecord] = None
        if environment is not None:
            if not is_valid_secret_environment(environment):
                raise SecretFieldsError({"env": "an environment is lower case letters, digits and - (1 to 32 characters)"})
            if environment not in self.known_environments():
                raise SecretFieldsError({"env": f"unknown environment {environment}: the known ones are {', '.join(self.known_environments()) or '(none)'} (setting secrets.environments)"})
            base_record = self._records.get(name)
            if base_record is None:
                raise CliSecretError("no_base", f"there is no secret {name}: create it before giving it a value for {environment}")
            if base_record.managed:
                raise SecretValueError(f"{name} is managed by the server and has no environment values", "managed")
        existing = self._records.get(key)
        managed = False if environment is not None else (put.managed if put.managed is not None else (existing.managed if existing is not None else False))
        if not managed and environment is None and any(name.startswith(p) for p in _RESERVED_PREFIXES):
            raise SecretValueError(f"names starting with {' or '.join(_RESERVED_PREFIXES)} are reserved for managed secrets")
        if existing is None and environment is None and _is_reserved_name(name):
            raise SecretValueError(f"{name} is the name of a route of the API: choose another name")
        if existing is None and environment is None and _is_reserved_first_segment(name.split("/")[0]):
            raise SecretValueError(f"{name.split('/')[0]} is the name of a route of the API: a secret's name cannot start with it, choose another name")
        if put.value is not None and not isinstance(put.value, str):
            raise SecretValueError("a secret value is a string")
        if put.fields is not None and not isinstance(put.fields, dict):
            raise SecretFieldsError({"fields": "must be an object"})
        if put.type is not None and put.type not in CLI_SECRET_TYPES:
            raise SecretFieldsError({"type": f"must be one of {', '.join(CLI_SECRET_TYPES)}"})
        existing_type = (existing.type or "text") if existing is not None else None
        writes_content = put.value is not None or put.fields is not None
        # An environment value has the type of its secret
        type_ = (base_record.type or "text") if base_record is not None else (put.type or existing_type or "text")
        if base_record is not None and put.type is not None and put.type != type_:
            raise SecretTypeChangeError(name, type_, put.type)
        if existing is None and base_record is None and put.type is None and put.fields is not None and put.value is None:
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
                sealed = self._values.get(key)
                if sealed is None:
                    raise SecretUnreadableError("unknown_key", existing.kid)
                current = self._fields_of(key, type_, sealed)
            content = build_secret_content(type_, {"value": put.value} if type_ == "text" else put.fields, current)
        changed = content is not None and (existing is None or self._values.get(key) != content.sealed)
        if dry:
            if existing is not None and existing.managed:
                raise SecretValueError(f"{name} is managed by the server", "managed")
            dates = self._dates_of(put, existing)
            meta_same = existing is not None and (
                base_record is not None or put.description is None or put.description == (existing.description or "")
            ) and dates["expires_at"] == existing.expires_at and dates["rotate_every_days"] == existing.rotate_every_days and dates["on_expiry"] == existing.on_expiry
            return {
                "action": "create" if existing is None else ("update" if changed or not meta_same else "same"), "type": type_,
                "fields": list(content.field_names) if content is not None else list(existing.fields or []) if existing is not None else [],
            }
        return await self._commit(key, existing, type_, managed, put, content if changed else None, base_record)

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
        self, key: str, existing: Optional[CliSecretRecord], type_: str, managed: bool, options: CliSecretSetOptions, content: Optional[SecretContent],
        base_record: Optional[CliSecretRecord] = None,
    ) -> CliSecretInfo:
        """Stores the record: a new version when ``content`` is given (the replaced envelope goes to the history), else only its metadata, and only when that changed."""
        parts = split_secret_key(key)
        name, environment = parts["name"], parts.get("environment")
        # What an environment value shares with its secret: description and owner
        if base_record is not None:
            description = None
            owner = base_record.owner
        else:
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
        seal_key = self._sealing_key()
        now = iso_of_ms(self._now_ms())
        if existing is not None:
            base = replace(existing, name=name, owner=owner, managed=managed, updated_at=now, format=2, type=type_, description=description, **dates)
        else:
            base = CliSecretRecord(
                name=name, environment=environment, owner=owner, managed=managed, version=0, created_at=now, updated_at=now, rotated_at="", kid="", wrapped_key="", value="",
                format=2, type=type_, description=description, **dates,
            )
        if content is not None:
            version = (existing.version if existing is not None else 0) + 1
            sealed = seal_secret(key, version, content.sealed, seal_key)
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
        self._records[key] = record
        if environment and existing is None:
            self._reindex()
        if content is not None:
            self._values[key] = content.sealed
            self._field_cache.pop(key, None)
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

    async def _delete_now(self, key: str) -> bool:
        parts = split_secret_key(key)
        name, environment = parts["name"], parts.get("environment")
        mount_id = self._mount_host.mount_at(name) if self._mount_host is not None else None
        if mount_id:
            if environment is not None or name not in self._records:
                return False
            done = await self._mount_host.remove_secret(mount_id, name)
            if done and self._usage is not None:
                self._usage.forget(name)
            return done
        existing = self._records.get(key)
        # The base takes its environment values with it
        if environment is None:
            for env in list(self._env_index.get(name, [])):
                env_key = secret_key(name, env)
                await self._store.delete(env_key)
                self._records.pop(env_key, None)
                self._values.pop(env_key, None)
                self._field_cache.pop(env_key, None)
        deleted = await self._store.delete(key)
        self._records.pop(key, None)
        self._values.pop(key, None)
        self._field_cache.pop(key, None)
        self._reindex()
        if self._usage is not None and environment is None:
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
        return record, open_secret(_entry_record(record, entry), self._keys.keys)

    def _try_open(self, record: CliSecretRecord, entry: dict[str, Any]) -> Optional[str]:
        try:
            return open_secret(_entry_record(record, entry), self._keys.keys)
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
        if record.mount:
            return await self._mounted_versions(record, page, size)
        type_ = record.type or "text"
        chain: list[tuple[dict[str, Any], Optional[str], bool]] = [(self._history_entry_of(record), self._values.get(name), True)]
        chain.extend((entry, self._try_open(record, entry), False) for entry in (record.history or []))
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
        mounted = self._records.get(name)
        if mounted is not None and mounted.mount:
            return await self._reveal_mounted_version(mounted, version, field)
        record, sealed = self._open_version(name, version)
        type_ = record.type or "text"
        value = (sealed if field is None else None) if type_ == "text" else read_secret_field(type_, sealed, field)
        if value is None:
            raise SecretNotFoundError(f"{name} has no field {field}")
        return value

    async def restore(self, name: str, version: int, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        opts = options or CliSecretSetOptions()
        mounted = self._records.get(name)
        if mounted is not None and mounted.mount:
            return await self._write(lambda: self._restore_mounted(mounted, version, opts))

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
            if record.mount:
                raise CliSecretError("mounted", f"{name} is in the mount {record.mount}: versions are deleted in the backend")
            if version == record.version:
                raise SecretValueError("the current version cannot be deleted")
            history = [h for h in (record.history or []) if h.get("version") != version]
            if len(history) == len(record.history or []):
                raise SecretNotFoundError(f"{name} has no version {version}")
            nxt = self._settled(replace(record, format=2, history=history or None))
            await self._store.put(nxt, record.version)
            self._records[name] = nxt
            self._emit(name, "set", nxt.owner, nxt.managed)
            if self._publish is not None:
                self._publish(name, "set", "metadata")

        await self._write(run)

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        wrapped = lambda name, change, owner, managed: listener(name, change)  # noqa: E731
        self._listeners.append(wrapped)
        return lambda: self._listeners.remove(wrapped) if wrapped in self._listeners else None

    # --- status, rekey ------------------------------------------------------------------------------------------------------------------------------

    def status(self, visible: Optional[Callable[[CliSecretRecord], bool]] = None) -> CliSecretsStatus:
        """What the Console and ``GET /secrets/status`` show about the keys and the records."""
        kid = secret_kid(self._current) if self._current is not None else None
        unreadable = 0
        needs_rekey = 0
        for record in self._records.values():
            if visible is not None and not visible(record):
                continue
            if record.mount:
                if not self._served(_key_of(record)):
                    unreadable += 1
                continue
            if _key_of(record) not in self._values:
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
            if record.mount:
                continue
            if _key_of(record) not in self._values:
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
                    wrapped = rewrap_secret(_entry_record(record, h), self._keys.keys, key)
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
            self._records[_key_of(record)] = nxt
            rewrapped += 1
        return {"rewrapped": rewrapped, "unreadable": unreadable}

    # --- folders and rules (spec 1b.4) --------------------------------------------------------------------------------------------------------------

    def folder_records(self) -> list[dict[str, Any]]:
        """The folders with a record of their own, by path."""
        out = [{**f, "rules": [{"subject": dict(r["subject"]), "actions": list(r["actions"])} for r in f.get("rules", [])]} for f in self._folder_recs.values()]
        return sorted(out, key=lambda f: f["path"])

    def _need_folder_store(self) -> None:
        if not self._store.folders_supported:
            raise CliSecretError("no_folder_store", "this secrets store cannot keep folders")

    async def put_folder(self, path: str, input: dict[str, Any]) -> dict[str, Any]:  # noqa: A002
        """Makes or changes a folder record: a description, the rules of everything below it, whether the rules above still count.  Keys left out of ``input`` stay;
        ``description`` ``None`` removes it.  Returns ``{"folder": record, "created": bool}``."""

        async def run() -> dict[str, Any]:
            problem = None if path == SECRET_ROOT_FOLDER else _folder_path_problem(path)
            if problem:
                raise SecretValueError(problem)
            problems: dict[str, str] = {}
            rules: Optional[list[dict[str, Any]]] = None
            if input.get("rules") is not None:
                checked = check_secret_rules(input["rules"])
                if "problem" in checked:
                    problems["rules"] = checked["problem"]
                else:
                    rules = checked["rules"]
            description = input.get("description", CLI_SECRET_UNSET)
            if description is not CLI_SECRET_UNSET and description is not None and (not isinstance(description, str) or len(description) > 500):
                problems["description"] = "must be text of at most 500 characters"
            if input.get("inherit") is not None and not isinstance(input["inherit"], bool):
                problems["inherit"] = "must be true or false"
            if problems:
                raise SecretFieldsError(problems)
            self._need_folder_store()
            existing = self._folder_recs.get(path)
            if existing is None and path != SECRET_ROOT_FOLDER and _is_reserved_first_segment(path.split("/")[0]):
                raise SecretValueError(f"{path.split('/')[0]} is the name of a route of the API: a folder's path cannot start with it")
            now = iso_of_ms(self._now_ms())
            folder: dict[str, Any] = {"path": path}
            if description is None:
                pass
            elif description is not CLI_SECRET_UNSET:
                if description:
                    folder["description"] = description
            elif existing is not None and existing.get("description"):
                folder["description"] = existing["description"]
            folder["rules"] = rules if rules is not None else (existing["rules"] if existing is not None else [])
            folder["inherit"] = input["inherit"] if input.get("inherit") is not None else (existing["inherit"] if existing is not None and "inherit" in existing else True)
            folder["createdAt"] = existing["createdAt"] if existing is not None and "createdAt" in existing else now
            folder["updatedAt"] = now
            await self._store.put_folder(folder)
            self._folder_recs[path] = folder
            self._reindex()
            if self._publish is not None:
                self._publish(path, "set")
            return {"folder": folder, "created": existing is None}

        return await self._write(run)

    async def delete_folder(self, path: str) -> bool:
        """Deletes a folder record: only an empty one (no secret below it, no folder below it).  ``False`` when there is none."""

        async def run() -> bool:
            if path not in self._folder_recs:
                return False
            for r in self._records.values():
                own = secret_folder_of(r.name)
                if not r.managed and (own == path or own.startswith(f"{path}/")):
                    raise CliSecretError("not_empty", f"the folder {path} still holds secrets")
            if any(p.startswith(f"{path}/") for p in self._folder_recs):
                raise CliSecretError("not_empty", f"the folder {path} still holds folders")
            self._need_folder_store()
            await self._store.delete_folder(path)
            self._folder_recs.pop(path, None)
            self._reindex()
            if self._publish is not None:
                self._publish(path, "deleted")
            return True

        return await self._write(run)

    async def set_rules(self, name: str, rules: list[dict[str, Any]], inherit: Optional[bool] = None) -> CliSecretInfo:
        """Sets the rules of a secret (and whether the rules above still count).  A metadata change: no version."""

        async def run() -> CliSecretInfo:
            existing = self._records.get(name)
            if existing is None or existing.environment:
                raise SecretNotFoundError(f"no secret {name}")
            if existing.managed:
                raise SecretValueError(f"{name} is managed by the server and takes no rules", "managed")
            if existing.mount:
                raise CliSecretError("mounted", f"{name} is in the mount {existing.mount}: put the rule on its folder (a folder rule covers everything in the mount)")
            checked = check_secret_rules(rules)
            if "problem" in checked:
                raise SecretFieldsError({"rules": checked["problem"]})
            if inherit is not None and not isinstance(inherit, bool):
                raise SecretFieldsError({"inherit": "must be true or false"})
            nxt = replace(existing, format=2, updated_at=iso_of_ms(self._now_ms()))
            nxt.rules = checked["rules"] or None
            keep = inherit if inherit is not None else existing.inherit is not False
            nxt.inherit = None if keep else False
            self._settled(nxt)
            await self._store.put(nxt, existing.version)
            self._records[name] = nxt
            self._reindex()
            self._emit(name, "set", nxt.owner, nxt.managed)
            if self._publish is not None:
                self._publish(name, "set")
            return self._info(nxt)

        return await self._write(run)

    def add_rename_rewriter(self, rewriter: Callable[[dict[str, str]], Awaitable[dict[str, Any]]]) -> Callable[[], None]:
        """Adds a rewriter of the references to renamed secrets (settings, connections): it gets ``{old: new}`` and answers ``{"updated": n, "kind"?: "settings" | "connections", "undo"?: async fn}``."""
        self._rename_rewriters.append(rewriter)
        if self._pending_renames:
            pending = self._pending_renames

            async def replay() -> None:
                try:
                    await rewriter(pending)
                except Exception as err:  # noqa: BLE001
                    self._logger.warning(f"secrets: could not rewrite the references after a completed rename: {err}")

            try:
                self._replays.add(task := asyncio.get_running_loop().create_task(replay()))
                task.add_done_callback(self._replays.discard)
            except RuntimeError:
                pass
        return lambda: self._rename_rewriters.remove(rewriter) if rewriter in self._rename_rewriters else None

    def add_reference_scanner(self, scanner: Callable[[list[str]], Awaitable[list[dict[str, Any]]]]) -> Callable[[], None]:
        """Adds a scan for what still refers to a renamed secret and cannot be rewritten (flow definitions): ``[{"kind", "name", "id"?}]``."""
        self._reference_scanners.append(scanner)
        return lambda: self._reference_scanners.remove(scanner) if scanner in self._reference_scanners else None

    async def rename_folder(self, from_: str, to: str) -> dict[str, Any]:
        """Renames a folder (spec 1b.4): every secret below it (versions and environment values too) is sealed again under its new name, since the name is part
        of what the envelope authenticates; folder records move; the references in settings and connections are rewritten; what still mentions an old name (flow
        definitions) is reported.  All or nothing: a failure puts everything back."""
        return await self._write(lambda: self._rename_folder_now(from_, to))

    async def _rename_folder_now(self, from_: str, to: str) -> dict[str, Any]:
        for p in (from_, to):
            problem = _folder_path_problem(p)
            if problem:
                raise SecretValueError(problem)
        if to == from_ or to.startswith(f"{from_}/"):
            raise SecretValueError("the new path cannot be the folder itself or inside it")
        if _is_reserved_first_segment(to.split("/")[0]):
            raise SecretValueError(f"{to.split('/')[0]} is the name of a route of the API: a folder cannot be moved to a path that starts with it")
        if self._mount_host is not None:
            crossing = [*self._mount_host.overlapping(from_), *self._mount_host.overlapping(to)]
            if crossing:
                raise CliSecretError("mounted", f"the folder {from_} or {to} holds or is inside the mount {crossing[0]}: a mount's folder cannot be renamed or moved")

        def inside(name: str) -> bool:
            return name.startswith(f"{from_}/")

        def renamed(name: str) -> str:
            return f"{to}{name[len(from_):]}"

        moving = [r for r in self._records.values() if not r.managed and inside(r.name)]
        moving_folders = [f for f in self._folder_recs.values() if f["path"] == from_ or inside(f["path"])]
        if not moving and not moving_folders:
            raise SecretNotFoundError(f"no folder {from_}")
        for r in moving:
            if not is_valid_secret_name(renamed(r.name)):
                raise SecretValueError(f"{renamed(r.name)} would not be a valid secret name")
            if not r.environment and renamed(r.name) in self._records:
                raise CliSecretError("exists", f"there is already a secret {renamed(r.name)}")
        for f in moving_folders:
            target = renamed(f["path"])
            if target in self._folder_recs and not any(m["path"] == target for m in moving_folders):
                raise CliSecretError("exists", f"there is already a folder {target}")
        seal_key = self._sealing_key()
        if moving_folders:
            self._need_folder_store()
        # Open everything first: a record that cannot be opened cannot be moved
        plans: list[tuple[CliSecretRecord, CliSecretRecord]] = []
        for record in moving:
            plain = self._values.get(_key_of(record))
            if plain is None:
                raise CliSecretError("unreadable", f"{_key_of(record)} cannot be read with this server's keys, so it cannot be renamed")
            new_name = renamed(record.name)
            new_key = secret_key(new_name, record.environment)
            history: list[dict[str, Any]] = []
            for h in record.history or []:
                old = self._try_open(record, h)
                if old is None:
                    raise CliSecretError("unreadable", f"version {h.get('version')} of {_key_of(record)} cannot be read with this server's keys, so it cannot be renamed")
                sealed_h = seal_secret(new_key, int(h["version"]), old, seal_key)
                history.append({**h, "kid": sealed_h.kid, "wrappedKey": sealed_h.wrapped_key, "value": sealed_h.value})
            sealed = seal_secret(new_key, record.version, plain, seal_key)
            nxt = replace(record, name=new_name, kid=sealed.kid, wrapped_key=sealed.wrapped_key, value=sealed.value)
            if history:
                nxt = replace(nxt, history=history)
            plans.append((record, nxt))
        renames = {r.name: renamed(r.name) for r in moving if not r.environment}
        done: list[CliSecretRecord] = []
        done_folders: list[str] = []
        undos: list[Callable[[], Awaitable[None]]] = []
        journaled = self._store.folders_supported
        last_beat = 0

        async def write_journal(phase: str) -> None:
            nonlocal last_beat
            if not journaled:
                return
            last_beat = int(self._now_ms())
            await self._store.put_folder({
                "path": _RENAME_JOURNAL, "rules": [], "inherit": True,
                "description": json.dumps({
                    "phase": phase, "instance": self._instance, "heartbeat": last_beat, "olds": [_key_of(p[0]) for p in plans], "news": [_key_of(p[1]) for p in plans],
                    "oldFolders": [f["path"] for f in moving_folders], "newFolders": [renamed(f["path"]) for f in moving_folders], "renames": [[k, v] for k, v in renames.items()],
                }, separators=(",", ":")),
            })

        async def journal_is_mine(phase: str) -> bool:
            """The journal is this copy's own (no other copy recovered the rename while it wrote) and in the phase it should be in."""
            entry = next((f for f in await self._store.list_folders() if f["path"] == _RENAME_JOURNAL), None)
            if entry is None:
                return False
            try:
                data = json.loads(entry.get("description") or "{}")
            except ValueError:
                return False
            return isinstance(data, dict) and data.get("instance") == self._instance and data.get("phase") == phase

        async def journal_is_mine_safe(phase: str) -> bool:
            try:
                return await journal_is_mine(phase)
            except Exception:  # noqa: BLE001
                return False

        async def beat() -> None:
            """Tells the other copies this rename is alive (between writes, not more often than the heartbeat)."""
            if journaled and self._now_ms() - last_beat >= _RENAME_HEARTBEAT_MS:
                await write_journal("writing")

        async def rollback() -> None:
            for undo in reversed(undos):
                try:
                    await undo()
                except Exception:  # noqa: BLE001 - a failed undo must not hide the first error
                    pass
            for n in done:
                self._records.pop(_key_of(n), None)
                self._values.pop(_key_of(n), None)
                try:
                    await self._store.delete(_key_of(n))
                except Exception:  # noqa: BLE001
                    pass
            self._reindex()
            for path in done_folders:
                try:
                    await self._store.delete_folder(path)
                except Exception:  # noqa: BLE001
                    pass
            # The journal of another copy (it took the rename over) is not ours to remove
            if journaled:
                try:
                    mine = await journal_is_mine("writing")
                except Exception:  # noqa: BLE001
                    mine = True
                if mine:
                    try:
                        await self._store.delete_folder(_RENAME_JOURNAL)
                    except Exception:  # noqa: BLE001
                        pass

        references: dict[str, Any] = {"updated": 0}
        self._renaming = True
        # Released on every way out, an unexpected throw included: a stale journal is recovered by ``refresh()`` only while no rename of this copy is under way
        try:
            try:
                # First on record: a restart that finds this knows what a half-done rename has to undo
                await write_journal("writing")
                for _, nxt in plans:
                    await self._store.put(nxt, 0)
                    done.append(nxt)
                    await beat()
                for f in moving_folders:
                    moved = {**f, "path": renamed(f["path"])}
                    await self._store.put_folder(moved)
                    done_folders.append(moved["path"])
                    await beat()
                # The new names are in memory beside the old ones while the references are rewritten (they are checked against the vault)
                for record, nxt in plans:
                    self._records[_key_of(nxt)] = nxt
                    self._values[_key_of(nxt)] = self._values.get(_key_of(record), "")
                self._reindex()
                # Another copy may have taken the journal for a dead one and undone the rename: then the new names are gone and the old ones must stay
                if journaled and not await journal_is_mine("writing"):
                    raise CliSecretError("conflict", "the folder rename was interrupted by another copy of the server: nothing was changed")
                # From here on the new names are complete: a restart finishes by removing the old ones (and the references follow them)
                await write_journal("deleting")
                # A copy that took this rename for a dead one may have undone it between the check and the write above: the old names go only when every new one is still there
                try:
                    present = {f["path"] for f in await self._store.list_folders()} if journaled else set()
                except Exception:  # noqa: BLE001
                    present = set()
                intact = all(p in present for p in done_folders)
                for _, nxt in plans:
                    intact = intact and await self._store.get(_key_of(nxt)) is not None
                if not intact:
                    raise CliSecretError("conflict", "the folder rename was interrupted by another copy of the server: nothing was changed")
                # The references follow the names only now that a restart would complete the rename (and rewrite them: see ``_pending_renames``), so no rollback or
                # restart leaves a reference on a name that is gone.  A rewrite that fails undoes the others and the rename
                for rewriter in self._rename_rewriters:
                    result = await rewriter(renames)
                    if result.get("undo"):
                        undos.append(result["undo"])
                    references["updated"] = references["updated"] + result["updated"]
                    if result.get("kind"):
                        references[result["kind"]] = references.get(result["kind"], 0) + result["updated"]
            except BaseException:
                # The journal is no longer this copy's (another copy took the rename over): it decides what the store ends as, so this copy touches neither the
                # journal nor the keys and only undoes its own reference rewrites and forgets the new names in its memory
                if journaled and not await journal_is_mine_safe("writing") and not await journal_is_mine_safe("deleting"):
                    for undo in reversed(undos):
                        try:
                            await undo()
                        except Exception:  # noqa: BLE001
                            pass
                    for n in done:
                        self._records.pop(_key_of(n), None)
                        self._values.pop(_key_of(n), None)
                    self._reindex()
                    raise
                # Back to "undo" before the new names go: a restart in the middle of this must not complete a rename that is being given up
                try:
                    if journaled and await journal_is_mine("deleting"):
                        await write_journal("writing")
                except Exception:  # noqa: BLE001
                    pass
                await rollback()
                raise
            # Everything new is in place: the old names go
            for record, _ in plans:
                try:
                    await self._store.delete(_key_of(record))
                except Exception as err:  # noqa: BLE001
                    self._logger.warning(f"secrets: could not remove {_key_of(record)} after the rename: {err}")
            for f in moving_folders:
                try:
                    await self._store.delete_folder(f["path"])
                except Exception as err:  # noqa: BLE001
                    self._logger.warning(f"secrets: could not remove the folder {f['path']} after the rename: {err}")
            if journaled:
                try:
                    await self._store.delete_folder(_RENAME_JOURNAL)
                except Exception:  # noqa: BLE001
                    pass
            for record, nxt in plans:
                self._records.pop(_key_of(record), None)
                self._values.pop(_key_of(record), None)
                self._field_cache.pop(_key_of(record), None)
                if not record.environment and self._usage is not None:
                    self._usage.rename(record.name, nxt.name)
            for f in moving_folders:
                self._folder_recs.pop(f["path"], None)
                self._folder_recs[renamed(f["path"])] = {**f, "path": renamed(f["path"])}
            self._reindex()
            for record, nxt in plans:
                self._emit(record.name, "deleted", record.owner, record.managed)
                self._emit(nxt.name, "set", nxt.owner, nxt.managed)
                if not record.environment and self._publish is not None:
                    self._publish(record.name, "deleted")
                    self._publish(nxt.name, "set")
            unrewritten: list[dict[str, Any]] = []
            for scanner in self._reference_scanners:
                try:
                    unrewritten.extend(await scanner(list(renames.keys())))
                except Exception:  # noqa: BLE001 - a failed scan only reports less
                    pass
            return {"renamed": len(plans), "from": from_, "to": to, "references": references, "unrewritten": unrewritten}
        finally:
            self._renaming = False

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
        # A plugin sees what it owns and what is shared, unless a rule cuts it off (spec 1b.4)
        return (
            record is not None and (record.owner == self._plugin_id or (record.owner is None and not record.managed))
            and self._vault.permit(record.name, SecretMachine("plugin", self._plugin_id), "use").allowed
        )

    def _record(self, name: str) -> Optional[CliSecretRecord]:
        return self._vault._records.get(name)

    def _own(self, name: str) -> Optional[CliSecretRecord]:
        if "@" in name:
            return None
        record = self._record(name)
        return record if self._mine(record) else None

    def _must_own(self, key: str) -> None:
        name = split_secret_key(key)["name"]
        existing = self._record(name)
        if existing is not None and (existing.owner != self._plugin_id or existing.managed):
            raise SecretScopeError(name)
        if existing is None:
            # A name the plugin creates: not inside a mount, and where the rules let this plugin write
            vault = self._vault
            if vault._mount_host is not None and vault._mount_host.mount_at(name) is not None:
                raise SecretScopeError(name)
            if not vault.permit(name, SecretMachine("plugin", self._plugin_id), "write").allowed:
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

    def __init__(self, vault: CliSecrets, consumer: str, record: bool = True) -> None:
        self._vault = vault
        self._consumer = consumer
        self._record = record
        self._subject = subject_of_consumer(consumer)

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]:
        return self._vault._counted(name, field, self._consumer, self._subject, self._record)

    def resolve_sync(self, value_or_reference: str) -> Optional[str]:
        ref = parse_secret_reference(value_or_reference)
        return self._vault._counted(ref["name"], ref.get("field"), self._consumer, self._subject, self._record) if ref is not None else value_or_reference
