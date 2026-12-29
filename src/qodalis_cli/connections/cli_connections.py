"""The connections service: stored records plus the ones code and plugins declare, held in memory so consumers resolve them synchronously.
Secret fields live in the vault; a record holds only references.  A shared store is read again every ``refresh_ms`` for the writes of other copies."""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Union

from qodalis_cli_server_abstractions import CliSecretSetOptions
from qodalis_cli_server_abstractions.config import (
    CLI_CONNECTION_NAME_PATTERN,
    CliConfigConnectionDeclaration,
    is_cli_config_secret_ref,
    validate_cli_config_value,
)
from qodalis_cli_server_abstractions.connections import (
    CliConnectionDocument,
    CliConnectionError,
    CliConnectionInput,
    CliConnectionRecord,
    CliConnectionTestInfo,
    CliConnectionTester,
    CliConnectionTesterResult,
    CliConnectionTestResult,
    CliConnectionTypeDescriptor,
    CliConnectionUse,
    CliResolvedConnection,
    CliStoredConnection,
    ICliConnections,
    ICliConnectionStore,
    connection_secret_name,
)
from qodalis_cli_server_abstractions.paging import matches, slice_page

from ..secrets.cli_secrets import CliSecrets
from ..secrets.secret_access import SecretPerson
from ..secrets.secret_references import ENDPOINT_CHANGED, SECRET_REFERENCE_REFUSAL, reference_problem, secrets_to_enter_again
from .connection_probe import check_reachable, scrub_message
from .connection_types import _text, builtin_connection_types, compose_connection_string, with_field_defaults

_RESERVED_NAMES = {"none", "default"}
#: The format of the ``upgraded`` record.  Its meaning changed once (2: an upgraded plugin holds an explicit value in every connection setting, never an empty
#: one): a record without this entry is read as empty, so an install that ran the first format upgrades again.
UPGRADE_FORMAT = "format:2"
#: Recorded once the defaults were chosen after the upgrade of every plugin (a start that stopped before it chooses them again).
UPGRADE_SETTLED = "settled"
#: ``era:<ISO time>``: the connections era began (the one global marker, written once).  From then on a plugin without an upgrade record is new.
UPGRADE_ERA = "era:"
_TYPE_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}\Z")


def connection_name_problem(name: Any) -> Optional[str]:
    """Why a connection name is refused, or ``None``."""
    if not isinstance(name, str) or not CLI_CONNECTION_NAME_PATTERN.match(name):
        return "a name starts with a letter or digit and holds letters, digits, _ . and - (at most 64 characters)"
    if name.lower() in _RESERVED_NAMES:
        return f"{name} is reserved"
    return None


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or (isinstance(value, list) and len(value) == 0)


class _External:
    """A connection declared in code or by a plugin: in memory only."""

    def __init__(self, name: str, type: str, kind: str, origin: str, opaque: bool, description: Optional[str], settings: dict[str, Any],  # noqa: A002
                 secrets: dict[str, Any], created_at: str) -> None:
        self.name, self.type, self.kind, self.origin, self.opaque = name, type, kind, origin, opaque
        self.description = description
        self.settings = settings
        #: Secret fields: a literal (kept in memory, never shown) or ``{"secretRef": name}``.
        self.secrets = secrets
        self.created_at = created_at
        self.last_test: Optional[CliConnectionTestInfo] = None


class _Plan:
    def __init__(self, settings: dict[str, Any], secrets: dict[str, dict[str, Any]], ops: list[tuple]) -> None:
        self.settings, self.secrets, self.ops = settings, secrets, ops


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class CliConnections(ICliConnections):
    """``publish(name, change)`` tells the other copies (the ``connections:changed`` event) after every write; ``refresh_ms`` is how often a shared store is
    read again (default 30000); ``test_timeout_ms`` the time limit of a test (default 10000); ``data_dir`` resolves a relative sqlite file under
    ``<data_dir>/connections/``."""

    def __init__(
        self,
        store: ICliConnectionStore,
        secrets: CliSecrets,
        logger: Any,
        data_dir: Optional[str] = None,
        publish: Optional[Callable[[str, str], None]] = None,
        refresh_ms: Optional[float] = None,
        test_timeout_ms: Optional[float] = None,
    ) -> None:
        self._store = store
        self._secrets = secrets
        self._logger = logger
        self._data_dir = data_dir
        self._publish = publish
        self._refresh_ms = refresh_ms if refresh_ms is not None else 30000
        self._test_timeout_ms = test_timeout_ms if test_timeout_ms is not None else 10000
        self._stored: dict[str, CliStoredConnection] = {}
        self._defaults: dict[str, str] = {}
        self._upgraded: list[str] = []
        self._settled = False
        #: Something to record is not written yet (a server with no connections creates no file): the first connection or upgraded plugin writes it.
        self._record_pending = False
        self._era_since: Optional[str] = None
        self._era_persisted = False
        self._era_decided: Optional[bool] = None
        self._externals: dict[str, _External] = {}
        self._code_defaults: dict[str, str] = {}
        self._types: dict[str, CliConnectionTypeDescriptor] = {t.id: t for t in builtin_connection_types()}
        self._testers: dict[str, CliConnectionTester] = {}
        self._usage_providers: list[Callable[[str], list[CliConnectionUse]]] = []
        self._listeners: list[Callable[[str, str], None]] = []
        self._task: Optional["asyncio.Task[None]"] = None
        self._lock: Optional[asyncio.Lock] = None
        self._last_stamp = 0

    # --- lifecycle ----------------------------------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads the store; a shared one is then read again every ``refresh_ms``."""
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
                self._logger.warning(f"connections: refresh failed: {err}")

    async def refresh(self) -> None:
        """Reads the store again (writes of other copies) and announces what differs."""
        await self._load(True)

    def stop(self) -> None:
        """Stops the refresh timer."""
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _load(self, notify: bool) -> None:
        doc: CliConnectionDocument = await self._store.load()
        before, before_defaults = self._stored, self._defaults
        self._stored = {r.name: r for r in doc.items}
        self._defaults = doc.defaults
        formatted = UPGRADE_FORMAT in doc.upgraded
        self._upgraded = [i for i in doc.upgraded if i != UPGRADE_FORMAT and i != UPGRADE_SETTLED and not i.startswith(UPGRADE_ERA)] if formatted else []
        self._settled = formatted and UPGRADE_SETTLED in doc.upgraded
        era = next((i for i in doc.upgraded if i.startswith(UPGRADE_ERA)), None) if formatted else None
        if era is not None:
            self._era_since = era[len(UPGRADE_ERA):]
            self._era_persisted = True
        if not notify:
            return
        for name, record in self._stored.items():
            old = before.get(name)
            if old is None:
                self._emit(name, "created")
            elif old.version != record.version or old.updated_at != record.updated_at:
                self._emit(name, "updated")
        for name in before:
            if name not in self._stored:
                self._emit(name, "deleted")
        for kind, name in self._defaults.items():
            if before_defaults.get(kind) != name and name in self._stored:
                self._emit(name, "default")

    def _emit(self, name: str, change: str) -> None:
        for listener in list(self._listeners):
            try:
                listener(name, change)
            except Exception as err:  # noqa: BLE001
                self._logger.warning(f"connections: a change listener failed: {err}")

    def _changed(self, name: str, change: str) -> None:
        self._emit(name, change)
        if self._publish is not None:
            self._publish(name, change)

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    async def _write(self, fn: Callable[[], Any]) -> Any:
        """Writes of this service run one after the other."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            return await fn()

    def _stamp(self) -> str:
        """A timestamp that grows with every call, so "oldest" is well defined within one copy."""
        self._last_stamp = max(int(time.time() * 1000), self._last_stamp + 1)
        return _iso(self._last_stamp)

    # --- types and testers --------------------------------------------------------------------------------------------------------------------------

    def types(self) -> list[CliConnectionTypeDescriptor]:
        return list(self._types.values())

    def add_type(self, descriptor: CliConnectionTypeDescriptor) -> None:
        """Adds a type (a plugin's: any kind).  Raises ``ValueError`` when the id is taken."""
        if descriptor is None or not isinstance(descriptor.id, str) or not _TYPE_ID.match(descriptor.id):
            raise ValueError(f"invalid connection type id: {getattr(descriptor, 'id', None)}")
        if not isinstance(descriptor.kind, str) or not descriptor.kind:
            raise ValueError(f"connection type {descriptor.id} needs a kind")
        if descriptor.id in self._types:
            raise ValueError(f"connection type already registered: {descriptor.id}")
        self._types[descriptor.id] = descriptor

    def add_tester(self, type: str, tester: CliConnectionTester) -> None:  # noqa: A002
        """Registers what tries a connection of the type (a driver plugin's).  Raises ``ValueError`` when the type already has one."""
        if type in self._testers:
            raise ValueError(f"a connection tester is already registered for {type}")
        self._testers[type] = tester

    def testable(self, type: str) -> bool:  # noqa: A002
        """True when a plugin registered a tester for the type (else a test only checks that the host answers)."""
        return type in self._testers

    def _descriptor(self, type: Any) -> Optional[CliConnectionTypeDescriptor]:  # noqa: A002
        return self._types.get(type) if isinstance(type, str) else None

    # --- reads --------------------------------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _secret_keys(descriptor: Optional[CliConnectionTypeDescriptor], fallback: Optional[list[str]] = None) -> list[str]:
        return [f.key for f in descriptor.fields if f.type == "secret"] if descriptor is not None else list(fallback or [])

    def _plain_settings(self, descriptor: Optional[CliConnectionTypeDescriptor], settings: dict[str, Any]) -> dict[str, Any]:
        if descriptor is None:
            return dict(settings)
        plain = CliConnectionTypeDescriptor(id=descriptor.id, title=descriptor.title, kind=descriptor.kind, fields=[f for f in descriptor.fields if f.type != "secret"])
        return with_field_defaults(plain, settings)

    def _record_of(self, rec: CliStoredConnection) -> CliConnectionRecord:
        d = self._descriptor(rec.type)
        secrets: dict[str, dict[str, Any]] = {}
        for key in self._secret_keys(d, list(rec.secrets)):
            own = rec.secrets.get(key)
            if own is None:
                secrets[key] = {"isSet": False}
            elif own.get("secretRef"):
                secrets[key] = {"isSet": self._secrets.describe_sync(own["secretRef"]) is not None, "secretRef": own["secretRef"]}
            else:
                secrets[key] = {"isSet": self._secrets.describe_sync(connection_secret_name(rec.name, key)) is not None}
        return CliConnectionRecord(
            name=rec.name, type=rec.type, kind=rec.kind, description=rec.description or None, settings=self._plain_settings(d, rec.settings), secrets=secrets,
            is_default=self._default_name(rec.kind) == rec.name, origin="stored", version=rec.version, created_at=rec.created_at, updated_at=rec.updated_at,
            last_test=rec.last_test,
        )

    def _external_record(self, e: _External) -> CliConnectionRecord:
        d = self._descriptor(e.type)
        secrets: dict[str, dict[str, Any]] = {}
        for key in self._secret_keys(d, list(e.secrets)):
            value = e.secrets.get(key)
            if value is None:
                secrets[key] = {"isSet": False}
            elif isinstance(value, dict):
                secrets[key] = {"isSet": self._secrets.describe_sync(value["secretRef"]) is not None, "secretRef": value["secretRef"]}
            else:
                secrets[key] = {"isSet": True}
        return CliConnectionRecord(
            name=e.name, type=e.type, kind=e.kind, description=e.description or None,
            settings=dict(e.settings) if e.opaque or d is None else self._plain_settings(d, e.settings),
            secrets={} if e.opaque else secrets, is_default=self._default_name(e.kind) == e.name, origin=e.origin, opaque=e.opaque, version=1,
            created_at=e.created_at, updated_at=e.created_at, last_test=e.last_test,
        )

    def _default_name(self, kind: str) -> Optional[str]:
        """The name of a kind's default: the one code fixed, else the stored one, if it still exists."""
        code = self._code_defaults.get(kind)
        if code and self._has(code):
            return code
        name = self._defaults.get(kind)
        return name if name and self._has(name) else None

    def default_in_code(self, kind: str) -> bool:
        """True when the default of the kind is fixed by code (``default=True`` of a code or plugin connection that exists)."""
        code = self._code_defaults.get(kind)
        return bool(code) and code in self._externals

    def _has(self, name: str) -> bool:
        return name in self._stored or name in self._externals

    def get(self, name: str) -> Optional[CliConnectionRecord]:
        rec = self._stored.get(name)
        if rec is not None:
            return self._record_of(rec)
        ext = self._externals.get(name)
        return self._external_record(ext) if ext is not None else None

    def _all(self) -> list[CliConnectionRecord]:
        rows = [self._record_of(r) for r in self._stored.values()] + [self._external_record(e) for e in self._externals.values()]
        return sorted(rows, key=lambda r: r.name)

    def list(
        self, page: Optional[int] = None, size: Optional[int] = None, q: Optional[str] = None, kind: Optional[str] = None, type: Optional[str] = None,  # noqa: A002
    ) -> dict[str, Any]:
        rows = [r for r in self._all() if (not kind or r.kind == kind) and (not type or r.type == type) and matches(q, r.name, r.description, r.type)]
        if page is None and size is None:
            return {"items": rows, "total": len(rows)}
        s = size if size is not None else 20
        return slice_page(rows, page if page is not None else 1, s)

    def default_of(self, kind: str) -> Optional[CliConnectionRecord]:
        name = self._default_name(kind)
        return self.get(name) if name else None

    def kind_of_types(self, types: Optional[list[str]]) -> Optional[str]:
        """The kind a lookup by ``types`` stands for (the first known type's)."""
        for t in types or []:
            d = self._descriptor(t)
            if d is not None:
                return d.kind
        return None

    def resolve(self, name: Optional[str] = None, kind: Optional[str] = None, types: Optional[list[str]] = None) -> Optional[CliResolvedConnection]:
        if name == "none":
            return None
        target = name
        if not target:
            wanted = kind or self.kind_of_types(types)
            if not wanted:
                return None
            target = self._default_name(wanted)
        if not target:
            return None
        rec = self.get(target)
        if rec is None:
            return None
        if kind and rec.kind != kind:
            return None
        if types and rec.type not in types:
            return None
        return self._resolve_record(target)

    def resolve_declared(self, declaration: CliConfigConnectionDeclaration, value: str) -> Optional[CliResolvedConnection]:
        """What a ``connection`` setting with this declaration and stored value stands for: ``''`` the default of its kind, ``none`` nothing."""
        if value == "none":
            return None
        kind = declaration.kind or self.kind_of_types(declaration.types)
        return self.resolve(value, kind=kind, types=declaration.types if declaration.types else None)

    def _secret_value(self, name: str, key: str) -> Optional[str]:
        """The value of a secret field of a stored or external connection: the vault's (empty when it cannot be read), a literal, or ``None`` when unset."""
        rec = self._stored.get(name)
        if rec is not None:
            own = rec.secrets.get(key)
            if own is None:
                return None
            value = self._secrets.use(f"connection:{name}").get_sync(own.get("secretRef") or connection_secret_name(name, key))
            return "" if value is None else value
        ext = self._externals.get(name)
        value = ext.secrets.get(key) if ext is not None else None
        if value is None:
            return None
        if isinstance(value, str):
            return value
        read = self._secrets.use(f"connection:{name}").get_sync(value["secretRef"])
        return "" if read is None else read

    def _resolve_record(self, name: str) -> Optional[CliResolvedConnection]:
        ext = self._externals.get(name)
        if ext is not None and ext.opaque:
            return CliResolvedConnection(name=name, type=ext.type, kind=ext.kind, settings={}, opaque=True)
        rec = ext if ext is not None else self._stored.get(name)
        if rec is None:
            return None
        d = self._descriptor(rec.type)
        values: dict[str, str] = {}
        for key in self._secret_keys(d, list(rec.secrets)):
            value = self._secret_value(name, key)
            if value is not None:
                values[key] = value
        return self._build_resolved(name, rec.type, rec.kind, rec.settings, values)

    def _build_resolved(self, name: str, type: str, kind: str, plain: dict[str, Any], secret_values: dict[str, str]) -> CliResolvedConnection:  # noqa: A002
        d = self._descriptor(type)
        settings = {**(with_field_defaults(d, plain) if d is not None else plain), **secret_values}
        connection_string = compose_connection_string(d, settings, self._data_dir) if d is not None else None
        self._ensure_folder(type, settings, connection_string)
        return CliResolvedConnection(name=name, type=type, kind=kind, settings=settings, connection_string=connection_string or None)

    def _ensure_folder(self, type: str, settings: dict[str, Any], connection_string: Optional[str]) -> None:  # noqa: A002
        """A relative sqlite file lives under ``<dataDir>/connections/``: its folder (0700) exists before anything opens the file."""
        file = settings.get("file")
        if type != "sqlite" or not connection_string or not self._data_dir or not isinstance(file, str) or not file or os.path.isabs(file):
            return
        folder = os.path.dirname(connection_string)
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
        except OSError as err:
            self._logger.warning(f"connections: could not create {folder}: {err}")

    # --- usage --------------------------------------------------------------------------------------------------------------------------------------

    def add_usage_provider(self, provider: Callable[[str], list[CliConnectionUse]]) -> Callable[[], None]:
        self._usage_providers.append(provider)

        def remove() -> None:
            if provider in self._usage_providers:
                self._usage_providers.remove(provider)

        return remove

    def used_by(self, name: str) -> list[CliConnectionUse]:
        return [use for p in self._usage_providers for use in p(name)]

    def secret_usage(self, secret_name: str) -> list[dict[str, Any]]:
        """The connections that point at a shared secret or hold the managed secret ``connection:<name>:<key>``: the vault's usage of that secret."""
        return [
            {"kind": "connection", "connection": rec.name}
            for rec in self._stored.values()
            if any((own.get("secretRef") or connection_secret_name(rec.name, key)) == secret_name for key, own in rec.secrets.items())
        ]

    # --- upgrade bookkeeping (the per-plugin step of a later task) ----------------------------------------------------------------------------------

    def upgraded(self) -> list[str]:
        return list(self._upgraded)

    async def mark_upgraded(self, id: str) -> None:  # noqa: A002
        async def run() -> None:
            if id in self._upgraded:
                return
            nxt = [*self._upgraded, id]
            await self._write_record(nxt)
            self._upgraded = nxt

        await self._write(run)

    def upgrade_settled(self) -> bool:
        """True once the upgrade of every plugin of a start has finished and the defaults were chosen (``settle_upgrade``); recorded with the upgraded plugins."""
        return self._settled

    def decide_era(self, server_existed: bool) -> bool:
        """Whether the plugins loading in this start predate connections, decided once for the whole server.  ``server_existed`` is the snapshot of the data
        folder taken before the start wrote anything.  With the era marker recorded, a plugin without an upgrade record was installed after the feature (new).
        Without it: a fresh server begins its era now (the marker goes out with the first write; every plugin is new), a server that existed before the feature
        is in its first start with the feature: every plugin of it keeps what it used, and the marker is written after ``settle_upgrade``."""
        if self._era_decided is not None:
            return self._era_decided
        if self._era_since is not None:
            self._era_decided = False
        elif not server_existed:
            self._era_since = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            self._era_decided = False
        else:
            self._era_decided = True
        return self._era_decided

    def era(self) -> Optional[dict[str, str]]:
        """The time the connections era began, once recorded or decided."""
        return None if self._era_since is None else {"since": self._era_since}

    async def settle_upgrade(self) -> None:
        """The end of the upgrade of every plugin of a start: every kind that has stored connections and no default gets the first created one as its default.
        The upgrade made its connections without promoting them (see ``create``), so no plugin that was still waiting for its upgrade could resolve to one;
        every plugin that existed holds an explicit value by now, the default only serves plugins installed later.  Recorded: it runs once.  On a server that
        existed before the feature this is also where the era marker is written."""
        async def run() -> None:
            if self._settled and self._era_persisted and not self._record_pending:
                return
            first = not self._settled
            promoted: list[str] = []
            if first and self._stored:
                nxt = dict(self._defaults)
                first_of_kind: dict[str, CliStoredConnection] = {}
                for rec in sorted(self._stored.values(), key=lambda r: (r.created_at, r.name)):
                    first_of_kind.setdefault(rec.kind, rec)
                for kind, rec in first_of_kind.items():
                    if self._default_name(kind) or kind in self._code_defaults:
                        continue
                    nxt[kind] = rec.name
                    promoted.append(rec.name)
                if promoted:
                    await self._store.put_defaults(nxt)
                    self._defaults = nxt
            self._settled = True
            if self._era_decided is True and self._era_since is None:
                self._era_since = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            # A server with nothing to record writes no file (a data folder that does not exist stays missing), unless the server existed before
            must_write = self._era_decided is True or bool(self._stored) or (
                self._era_since is not None and not self._era_persisted and bool(self._data_dir) and os.path.isdir(self._data_dir))
            if must_write:
                await self._write_record(self._upgraded)
            else:
                self._record_pending = True
            for name in promoted:
                self._changed(name, "default")

        await self._write(run)

    def _upgraded_record(self, ids: list[str]) -> list[str]:
        """What the store keeps of the upgrade: the format, the era marker, whether the defaults were chosen, the upgraded plugins."""
        return [UPGRADE_FORMAT, *([UPGRADE_ERA + self._era_since] if self._era_since is not None else []), *([UPGRADE_SETTLED] if self._settled else []), *ids]

    async def _write_record(self, ids: list[str]) -> None:
        await self._store.put_upgraded(self._upgraded_record(ids))
        self._era_persisted = self._era_since is not None
        self._record_pending = False

    # --- writes -------------------------------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _invalid(fields: dict[str, str]) -> CliConnectionError:
        message = "; ".join(f"{key} {problem}" for key, problem in fields.items())
        return CliConnectionError("invalid", message or "invalid connection", fields=fields)

    def _plan(self, d: CliConnectionTypeDescriptor, existing: Optional[Any], patch: Mapping[str, Any], caller: Optional[SecretPerson] = None) -> _Plan:
        """Applies a patch to the fields of a connection (nothing stored yet) and checks the result: the new settings, the new secret references and what to
        do in the vault."""
        errors: dict[str, str] = {}
        settings: dict[str, Any] = dict(existing.settings) if existing is not None else {}
        secrets: dict[str, dict[str, Any]] = {k: dict(v) for k, v in existing.secrets.items()} if existing is not None else {}
        ops: list[tuple] = []
        for key, raw in ((d.normalize(dict(patch or {})) if d.normalize else patch) or {}).items():
            f = next((x for x in d.fields if x.key == key), None)
            if f is None:
                errors[key] = "unknown field"
                continue
            if f.type == "secret":
                if raw is None or raw == "":
                    secrets.pop(key, None)
                    ops.append((key, "clear"))
                elif isinstance(raw, str):
                    problem = validate_cli_config_value(f, raw)
                    if problem:
                        errors[key] = problem
                    else:
                        secrets[key] = {}
                        ops.append((key, "set", raw))
                elif is_cli_config_secret_ref(raw):
                    problem = validate_cli_config_value(f, raw) or self._ref_problem(raw["secretRef"], caller)
                    if problem:
                        errors[key] = problem
                    else:
                        secrets[key] = {"secretRef": raw["secretRef"]}
                        ops.append((key, "ref", raw["secretRef"]))
                else:
                    errors[key] = 'must be text or { "secretRef": "<name>" }'
                continue
            if raw is None or raw == "":
                settings.pop(key, None)
                continue
            if is_cli_config_secret_ref(raw):
                errors[key] = "is not a secret field"
                continue
            problem = validate_cli_config_value(f, raw)
            if problem:
                errors[key] = problem
            else:
                settings[key] = raw

        def is_set(f: Any) -> bool:
            return f.key in secrets if f.type == "secret" else (not _is_empty(settings.get(f.key)) or not _is_empty(f.default))

        override = next((f for f in d.fields if f.key == "connectionString"), None)
        overridden = override is not None and not (override.validation is not None and override.validation.required) and is_set(override)
        for f in d.fields:
            if f.key in errors or not (f.validation is not None and f.validation.required):
                continue
            if overridden and f.key != "connectionString":
                continue
            if not is_set(f):
                errors[f.key] = "is required"
        # Credentials stored with a saved connection are not sent to a new address: the request enters them again
        if existing is not None and not errors:
            normalized = (d.normalize(dict(patch or {})) if d.normalize else patch) or {}
            for key in secrets_to_enter_again(d.fields, existing.settings, existing.secrets, settings, normalized):
                errors[key] = ENDPOINT_CHANGED
        if errors:
            raise self._invalid(errors)
        return _Plan(settings, secrets, ops)

    def _ref_problem(self, name: str, caller: Optional[SecretPerson] = None) -> Optional[str]:
        """Why a shared secret cannot be pointed at (it must exist, be shared and readable, and the caller may use it), or ``None``."""
        return reference_problem(self._secrets, name, caller, self._precise_ref_problem)

    def _precise_ref_problem(self, name: str) -> Optional[str]:
        info = self._secrets.describe_sync(name)
        if info is None:
            return f"there is no secret {name}"
        if info.managed:
            return f"{name} is managed by the server and cannot be used by a connection"
        if info.owner is not None:
            return f"{name} belongs to the plugin {info.owner}"
        if not info.readable:
            return f"{name} cannot be read with this server's keys (it needs {info.kid})"
        return None

    async def _apply_ops(self, name: str, ops: list[tuple]) -> Callable[[], Any]:
        """Runs the vault side of a plan; returns an undo for the writes it made."""
        vault = self._secrets
        written: list[str] = []
        try:
            for op in ops:
                secret = connection_secret_name(name, op[0])
                if op[1] == "set":
                    await vault.set(secret, op[2], CliSecretSetOptions(owner=None, managed=True, description=f"Connection {name}: {op[0]}"))
                    written.append(secret)
                elif vault.describe_sync(secret) is not None:
                    await vault.delete(secret)
        except BaseException:
            await self._undo(written)
            raise
        return lambda: self._undo(written)

    async def _undo(self, written: list[str]) -> None:
        for secret in written:
            try:
                await self._secrets.delete(secret)
            except Exception:  # noqa: BLE001 - best effort
                pass

    async def create(self, input: CliConnectionInput, promote: bool = True, caller: Optional[SecretPerson] = None) -> CliConnectionRecord:  # noqa: A002
        """``promote=False`` (the upgrade, until ``settle_upgrade`` ran): the connection does not become the default of its kind, ``settle_upgrade`` decides that
        for every plugin at once."""
        async def run() -> CliConnectionRecord:
            problem = connection_name_problem(getattr(input, "name", None))
            if problem:
                raise self._invalid({"name": problem})
            d = self._descriptor(input.type)
            if d is None:
                raise self._invalid({"type": f"unknown connection type {_text(input.type)}"})
            if self._has(input.name):
                raise CliConnectionError("exists", f"there is already a connection {input.name}")
            if input.default is True and self.default_in_code(d.kind):
                raise CliConnectionError("default_in_code", f"the default {d.kind} connection is set in code")
            plan = self._plan(d, None, input.settings or {}, caller)
            now = self._stamp()
            record = CliStoredConnection(
                name=input.name, type=d.id, kind=d.kind, description=input.description or None, settings=plan.settings, secrets=plan.secrets,
                version=1, created_at=now, updated_at=now,
            )
            undo = await self._apply_ops(input.name, plan.ops)
            try:
                await self._store.put_item(record, 0)
            except BaseException as err:
                await undo()
                if isinstance(err, CliConnectionError) and err.code == "version_conflict":
                    raise CliConnectionError("exists", f"there is already a connection {input.name}") from err
                raise
            self._stored[record.name] = record
            if self._record_pending:
                await self._write_record(self._upgraded)
            # resolving makes the folder of a relative sqlite file
            self._resolve_record(record.name)
            default_change = False if (promote is False and not self._settled) else await self._default_after_create(record, input.default is True)
            self._changed(record.name, "created")
            if default_change:
                self._changed(record.name, "default")
            return self._record_of(record)

        return await self._write(run)

    async def _default_after_create(self, record: CliStoredConnection, asked: bool) -> bool:
        """The first stored connection of a kind becomes its default (unless code fixed it); ``default=True`` moves it.  True when the default changed."""
        current = self._default_name(record.kind)
        if current == record.name:
            return False
        if not asked and current:
            return False
        if not asked and record.kind in self._code_defaults:
            return False
        nxt = {**self._defaults, record.kind: record.name}
        await self._store.put_defaults(nxt)
        self._defaults = nxt
        return True

    async def rewrite_secret_refs(self, renames: Mapping[str, str]) -> dict[str, Any]:
        """Points the connections that refer to a renamed shared secret at its new name (a folder of secrets was renamed).  Does not wait for the write queue: the
        vault holds its own while it calls this.  ``undo`` puts the records back.  Answers ``{"updated": n, "undo": fn}``."""
        changed: list[tuple[CliStoredConnection, CliStoredConnection]] = []

        async def rollback() -> None:
            for before, after in reversed(changed):
                back = CliStoredConnection(
                    name=before.name, type=before.type, kind=before.kind, description=before.description, settings=before.settings, secrets=before.secrets,
                    version=after.version + 1, created_at=before.created_at, updated_at=before.updated_at, last_test=before.last_test,
                )
                try:
                    await self._store.put_item(back, after.version)
                except Exception:  # noqa: BLE001 - an undo that fails leaves the record as it is
                    pass
                self._stored[back.name] = back
                self._resolve_record(back.name)
                self._changed(back.name, "updated")
            changed.clear()

        try:
            for rec in list(self._stored.values()):
                secrets: dict[str, dict[str, Any]] = {}
                touched = False
                for key, own in rec.secrets.items():
                    to = renames.get(own["secretRef"]) if own.get("secretRef") else None
                    secrets[key] = {"secretRef": to} if to else own
                    touched = touched or bool(to)
                if not touched:
                    continue
                after = CliStoredConnection(
                    name=rec.name, type=rec.type, kind=rec.kind, description=rec.description, settings=rec.settings, secrets=secrets, version=rec.version + 1,
                    created_at=rec.created_at, updated_at=self._stamp(), last_test=rec.last_test,
                )
                await self._store.put_item(after, rec.version)
                self._stored[rec.name] = after
                self._resolve_record(rec.name)
                self._changed(rec.name, "updated")
                changed.append((rec, after))
        except BaseException:
            await rollback()
            raise
        return {"updated": len(changed), "undo": rollback}

    async def update(
        self, name: str, settings: Optional[Mapping[str, Any]], expected_version: int, description: Optional[str] = None, caller: Optional[SecretPerson] = None,
    ) -> tuple[CliConnectionRecord, list[CliConnectionUse]]:
        async def run() -> tuple[CliConnectionRecord, list[CliConnectionUse]]:
            if name in self._externals:
                raise CliConnectionError("read_only_origin", f"{name} is declared in code or by a plugin and cannot be changed here")
            existing = self._stored.get(name)
            if existing is None:
                raise CliConnectionError("not_found", f"there is no connection {name}")
            if existing.version != expected_version:
                raise CliConnectionError("version_conflict", f"the connection {name} was changed meanwhile")
            d = self._descriptor(existing.type)
            if d is None:
                raise self._invalid({"type": f"the connection type {existing.type} is not installed"})
            patch = settings or {}
            plan = self._plan(d, existing, patch, caller)
            nxt = CliStoredConnection(
                name=existing.name, type=existing.type, kind=existing.kind, description=existing.description, settings=plan.settings, secrets=plan.secrets,
                version=existing.version + 1, created_at=existing.created_at, updated_at=self._stamp(), last_test=existing.last_test,
            )
            if description is not None:
                nxt.description = description or None
            await self._apply_ops(name, plan.ops)
            await self._store.put_item(nxt, existing.version)
            self._stored[name] = nxt
            self._resolve_record(name)
            self._changed(name, "updated")
            restart = [u for u in self.used_by(name) if u.requires_restart] if patch else []
            return self._record_of(nxt), restart

        return await self._write(run)

    async def delete(self, name: str, force: bool = False) -> bool:
        async def run() -> bool:
            if name in self._externals:
                raise CliConnectionError("read_only_origin", f"{name} is declared in code or by a plugin and cannot be deleted here")
            existing = self._stored.get(name)
            if existing is None:
                return False
            # A setting that is empty and only falls back to the default does not name the connection: deleting it leaves that setting as it was before the connection existed
            uses = [u for u in self.used_by(name) if not u.implicit]
            if uses and not force:
                raise CliConnectionError("in_use", f"{name} is used by {len(uses)} setting(s) or source(s)", used_by=uses)
            vault = self._secrets
            for key, own in existing.secrets.items():
                secret = connection_secret_name(name, key)
                if not own.get("secretRef") and vault.describe_sync(secret) is not None:
                    await vault.delete(secret)
            await self._store.delete_item(name)
            del self._stored[name]
            promoted: Optional[str] = None
            if self._defaults.get(existing.kind) == name:
                nxt = dict(self._defaults)
                same_kind = sorted((r for r in self._stored.values() if r.kind == existing.kind), key=lambda r: (r.created_at, r.name))
                if same_kind:
                    nxt[existing.kind] = same_kind[0].name
                    promoted = same_kind[0].name
                else:
                    del nxt[existing.kind]
                await self._store.put_defaults(nxt)
                self._defaults = nxt
            self._changed(name, "deleted")
            if promoted:
                self._changed(promoted, "default")
            return True

        return await self._write(run)

    async def set_default(self, name: str) -> None:
        async def run() -> None:
            rec = self.get(name)
            if rec is None:
                raise CliConnectionError("not_found", f"there is no connection {name}")
            if self.default_in_code(rec.kind):
                raise CliConnectionError("default_in_code", f"the default {rec.kind} connection is set in code")
            if self._default_name(rec.kind) == name:
                return
            nxt = {**self._defaults, rec.kind: name}
            await self._store.put_defaults(nxt)
            self._defaults = nxt
            self._changed(name, "default")

        await self._write(run)

    def register_external(
        self, name: str, type: str, kind: str, origin: str, opaque: bool = False,  # noqa: A002
        settings: Optional[Mapping[str, Any]] = None, default: bool = False, description: Optional[str] = None,
    ) -> None:
        problem = connection_name_problem(name)
        if problem:
            raise self._invalid({"name": problem})
        if name in self._stored:
            raise CliConnectionError("exists", f"there is already a connection {name}")
        d = self._descriptor(type)
        secret_keys = set(self._secret_keys(d))
        plain: dict[str, Any] = {}
        secrets: dict[str, Any] = {}
        if not opaque:
            for key, value in ((d.normalize(dict(settings or {})) if d is not None and d.normalize else settings) or {}).items():
                if value is None or value == "":
                    continue
                if key in secret_keys or is_cli_config_secret_ref(value):
                    secrets[key] = {"secretRef": value["secretRef"]} if is_cli_config_secret_ref(value) else _text(value)
                else:
                    plain[key] = value
        previous = self._externals.get(name)
        self._externals[name] = _External(
            name, type, kind, origin, opaque is True, description or None, plain, secrets, previous.created_at if previous is not None else self._stamp(),
        )
        if default is True:
            self._code_defaults[kind] = name
        self._emit(name, "updated" if previous is not None else "created")

    # --- testing ------------------------------------------------------------------------------------------------------------------------------------

    async def test(self, target: Union[str, Mapping[str, Any]], caller: Optional[SecretPerson] = None) -> CliConnectionTestResult:
        """Tries a connection: a stored or declared one by name, or an unsaved body ``{"type", "settings", "name"?}`` (a secret it leaves out is taken from the
        stored record ``name``).  A tester failure is a result, not an exception; an invalid body raises ``invalid``."""
        named = target if isinstance(target, str) else None
        if isinstance(target, str):
            if not self._has(target):
                raise CliConnectionError("not_found", f"there is no connection {target}")
            resolved = self._resolve_record(target)
        else:
            d = self._descriptor(target.get("type") if isinstance(target, Mapping) else None)
            if d is None:
                raise self._invalid({"type": f"unknown connection type {_text(target.get('type') if isinstance(target, Mapping) else None)}"})
            existing = self._stored.get(target["name"]) if target.get("name") else None
            same = existing if existing is not None and existing.type == d.id else None
            plan = self._plan(d, same, target.get("settings") or {}, caller)
            values: dict[str, str] = {}
            for key in self._secret_keys(d):
                op = next((o for o in reversed(plan.ops) if o[0] == key), None)
                if op is not None and op[1] == "set":
                    values[key] = op[2]
                elif op is not None and op[1] == "ref":
                    # The test is not a use of the secret: it is not counted, and a name that cannot be read answers like a missing one
                    text = self._secrets.use(f"connection:{target.get('name') or '(test)'}", record=False).get_sync(op[2])
                    if text is None:
                        raise self._invalid({key: SECRET_REFERENCE_REFUSAL})
                    values[key] = text
                elif (op is None or op[1] != "clear") and same is not None and key in same.secrets:
                    values[key] = self._secret_value(same.name, key) or ""
            resolved = self._build_resolved(target.get("name") or "", d.id, d.kind, plan.settings, values)
        if resolved is None:
            raise CliConnectionError("not_found", "there is no such connection")
        secret_values = self._secrets_of(resolved)
        started = time.monotonic()
        limit = self._test_timeout_ms
        tester = self._testers.get(resolved.type)
        try:
            if tester is not None:
                run: Any = self._run_tester(tester, resolved)
            elif resolved.opaque:
                run = self._answer(CliConnectionTesterResult(
                    ok=False, message="This connection was registered as a live object and cannot be tested: no installed plugin has a tester for its type"))
            else:
                run = check_reachable(resolved, self._descriptor(resolved.type), limit)
            try:
                outcome = await asyncio.wait_for(run, limit / 1000)
            except asyncio.TimeoutError:
                outcome = CliConnectionTesterResult(ok=False, message=f"timed out after {limit:g} ms")
        except Exception as err:  # noqa: BLE001
            outcome = CliConnectionTesterResult(ok=False, message=str(err) or "the test failed")
        result = CliConnectionTestResult(
            ok=outcome.ok is True, level=outcome.level or None,
            message=scrub_message(outcome.message, secret_values) if outcome.message else None,
            server_version=scrub_message(outcome.server_version, secret_values) if outcome.server_version else None,
            latency_ms=outcome.latency_ms if outcome.latency_ms is not None else round((time.monotonic() - started) * 1000),
        )
        if named:
            await self._keep_last_test(named, result)
        return result

    @staticmethod
    async def _answer(value: CliConnectionTesterResult) -> CliConnectionTesterResult:
        return value

    @staticmethod
    async def _run_tester(tester: CliConnectionTester, resolved: CliResolvedConnection) -> CliConnectionTesterResult:
        raw = tester(resolved)
        if inspect.isawaitable(raw):
            raw = await raw
        if isinstance(raw, CliConnectionTesterResult):
            return raw
        if isinstance(raw, Mapping):
            return CliConnectionTesterResult(
                ok=raw.get("ok") is True, level=raw.get("level"), message=raw.get("message"),
                server_version=raw.get("serverVersion", raw.get("server_version")), latency_ms=raw.get("latencyMs", raw.get("latency_ms")),
            )
        return CliConnectionTesterResult(ok=getattr(raw, "ok", False) is True, message=getattr(raw, "message", None))

    def _secrets_of(self, resolved: CliResolvedConnection) -> list[str]:
        """Every secret value the connection holds, for scrubbing messages."""
        d = self._descriptor(resolved.type)
        values = [_text(resolved.settings.get(k)) for k in self._secret_keys(d)]
        if resolved.connection_string:
            values.append(resolved.connection_string)
        return [v for v in values if v]

    async def _keep_last_test(self, name: str, result: CliConnectionTestResult) -> None:
        last = CliConnectionTestInfo(ok=result.ok, at=_iso(int(time.time() * 1000)), message=result.message or None)
        ext = self._externals.get(name)
        if ext is not None:
            ext.last_test = last
            return

        async def run() -> None:
            rec = self._stored.get(name)
            if rec is None:
                return
            nxt = CliStoredConnection(
                name=rec.name, type=rec.type, kind=rec.kind, description=rec.description, settings=rec.settings, secrets=rec.secrets, version=rec.version,
                created_at=rec.created_at, updated_at=rec.updated_at, last_test=last,
            )
            try:
                await self._store.put_item(nxt, rec.version)
                self._stored[name] = nxt
            except CliConnectionError:
                pass  # the record changed meanwhile: the next test keeps its result

        await self._write(run)
