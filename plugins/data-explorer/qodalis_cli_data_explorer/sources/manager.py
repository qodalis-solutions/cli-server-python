"""The manager of the data explorer's stored sources: it keeps the records in a store, opens each one on the connection it names through the source type of
its provider plugin, and keeps the live registry in step: a source created, changed or deleted, or a connection that changed, applies at once.  A source
that cannot be opened stays in the list with ``state: "error"`` and a message that holds no credential.

Ported from cli-server-node ``plugins/data-explorer/sources/manager.ts``.  The input of a write is a dict with the wire's camelCase keys (what a person
sends); the answers are :class:`DataExplorerSourceState` objects."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import DataExplorerProviderOptions, IDataExplorerProvider, scrub_secrets
from qodalis_cli_server_abstractions.connections import CliConnectionTestResult, CliConnectionUse, CliResolvedConnection
from qodalis_cli_server_abstractions.data_explorer_sources import (
    DataExplorerSourceError,
    DataExplorerSourceRecord,
    DataExplorerSourceState,
    DataExplorerSourceStore,
    DataExplorerSourceType,
    dispose_provider,
    probe_data_explorer_objects,
)

from ..data_explorer_policy import MASKING_MODES
from ..data_explorer_registry import DataExplorerRegistry, DataExplorerRegistryMeta

#: The name pattern of a source (the one saved queries and permissions refer to).
DATA_EXPLORER_SOURCE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SOURCE_DEFAULTS = {"readOnly": True, "timeoutMs": 30000, "maxRows": 1000}
MAX_LIST_ITEMS = 200
MAX_LIST_ITEM_LENGTH = 200
_NAME_MESSAGE = "a name is letters, digits, _, . and -, at most 64, starting with a letter or digit"
_LIST_KEYS = ("maskColumns", "dropColumns", "allowedObjects", "requiredPermissions", "exportPermissions")
_ATTR_OF = {"maskColumns": "mask_columns", "dropColumns": "drop_columns", "allowedObjects": "allowed_objects", "requiredPermissions": "required_permissions", "exportPermissions": "export_permissions"}
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S*", re.IGNORECASE)

#: What :meth:`DataExplorerSourceManager.test` and a source's own state call "now".
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclasses.dataclass
class _Slot:
    record: DataExplorerSourceRecord
    state: str = "error"
    message: Optional[str] = None
    provider: Optional[IDataExplorerProvider] = None


@dataclasses.dataclass
class _Problem:
    message: str = ""
    resolved: Optional[CliResolvedConnection] = None
    type: Optional[DataExplorerSourceType] = None


class DataExplorerSourceManager:
    """See the module's doc.  ``registry`` is a callable (the registry is made when it is first needed), ``types`` the installed source types,
    ``policy`` the data explorer's rules (a dict ``{force_read_only, max_rows, rate_limit}`` or ``None``), ``cancel_running(source)`` stops the running
    requests of a source that is changed or removed."""

    def __init__(
        self, *, registry: Callable[[], DataExplorerRegistry], store: DataExplorerSourceStore, connections: Any,
        types: Callable[[], list[DataExplorerSourceType]], policy: Callable[[], Any] = lambda: None,
        cancel_running: Callable[[str], Any] = lambda source: None, logger: Optional[logging.Logger] = None,
    ) -> None:
        self._registry = registry
        self._store = store
        self._connections = connections
        self._types = types
        self._policy = policy
        self._cancel_running = cancel_running
        self._logger = logger or logging.getLogger("qcli.data-explorer")
        self._slots: dict[str, _Slot] = {}
        self._loaded = False
        self._started = False
        self._since = _now()
        self._stop_listening: Optional[Callable[[], None]] = None
        self._timer: Optional[asyncio.Task[None]] = None
        #: Writes of this manager run one after the other.
        self._lock = asyncio.Lock()
        connections.add_usage_provider(self._usage_of)

    @property
    def registry(self) -> DataExplorerRegistry:
        return self._registry()

    # Start

    async def _load(self) -> None:
        if self._loaded:
            return
        records = await self._store.list()
        for record in records:
            if record.name not in self._slots:
                self._slots[record.name] = _Slot(record, "error", "not opened yet")
        self._loaded = True

    async def start(self) -> None:
        """Opens every stored source (once the source types are registered); called again after plugins were loaded later, it retries the sources that were
        in error.  Never raises: a source that cannot be opened is listed with its reason."""
        await self._load()
        if not self._started:
            self._started = True
            self._stop_listening = self._connections.on_change(lambda name, change=None: self._connection_changed(name))
            # Copies of a server sharing the store see each other's sources within 30 seconds
            if self._store.shared:
                self._timer = asyncio.ensure_future(self._refresh_loop())
        for slot in list(self._slots.values()):
            if slot.state == "error" or slot.provider is None:
                self._open(slot)

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._logger.warning(f"data sources: the store could not be read: {err}")

    def stop(self) -> None:
        """Stops listening to the connections."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._stop_listening is not None:
            self._stop_listening()
            self._stop_listening = None
        self._started = False
        # The providers close what they hold (a worker thread, a client); the records stay
        for slot in list(self._slots.values()):
            provider, slot.provider = slot.provider, None
            if provider is not None:
                self._dispose(slot.record.name, provider)

    @property
    def has_stored(self) -> bool:
        """True when there is a stored source (the data explorer's routes are mounted for it)."""
        return bool(self._slots)

    async def refresh(self) -> None:
        """Reads the store again (another copy changed a record)."""
        records = await self._store.list()
        names = {r.name for r in records}
        for record in records:
            slot = self._slots.get(record.name)
            if slot is None:
                added = _Slot(record, "error", "not opened yet")
                self._slots[record.name] = added
                if self._started:
                    self._open(added)
            elif slot.record.version != record.version:
                slot.record = record
                if self._started:
                    self._open(slot)
        for name, slot in list(self._slots.items()):
            if name not in names:
                self._close(slot)
                del self._slots[name]

    # Opening

    def _types_for(self, connection_type: str) -> list[DataExplorerSourceType]:
        return [t for t in self._types() if connection_type in t.connection_types]

    def _scrub(self, message: Any, resolved: Optional[CliResolvedConnection] = None) -> str:
        """Makes ``message`` safe to show: no secret of the connection, no URL with a credential."""
        out = "" if message is None else str(message)
        secrets: set[str] = set()
        if resolved is not None:
            if resolved.connection_string:
                secrets.add(resolved.connection_string)
            descriptor = next((t for t in self._connections.types() if t.id == resolved.type), None)
            for f in getattr(descriptor, "fields", None) or []:
                value = resolved.settings.get(f.key)
                if f.type == "secret" and isinstance(value, str) and value:
                    secrets.add(value)
        from urllib.parse import quote

        for secret in sorted(secrets, key=len, reverse=True):
            for form in {secret, quote(secret, safe="-_.!~*'()")}:
                out = out.replace(form, "***")
        return _URL.sub("[address]", scrub_secrets(out))

    def _provider_options(self, record: DataExplorerSourceRecord, type_: DataExplorerSourceType) -> DataExplorerProviderOptions:
        policy = self._policy()
        options = DataExplorerProviderOptions(
            name=record.name, description=record.description if record.description is not None else type_.title, language=type_.language,
            dialect=type_.dialect, default_output_format=type_.default_output_format, kind=type_.kind, terms=type_.terms,
            templates=list(type_.templates or []), timeout=record.timeout_ms, max_rows=record.max_rows, read_only=record.read_only,
            masking=record.masking, mask_columns=record.mask_columns or None, drop_columns=record.drop_columns or None,
            allowed_objects=record.allowed_objects or None, required_permissions=record.required_permissions or None,
            export_permissions=record.export_permissions or None, audit=record.audit,
        )
        if isinstance(policy, dict):
            changes: dict[str, Any] = {}
            if policy.get("force_read_only"):
                changes["read_only"] = True
            cap = policy.get("max_rows")
            if _is_int(cap) and cap > 0:
                changes["max_rows"] = min(options.max_rows or cap, cap)
            if policy.get("rate_limit") is not None:
                changes["rate_limit"] = policy["rate_limit"]
            if changes:
                options = dataclasses.replace(options, **changes)
        return options

    def _problem(self, record: DataExplorerSourceRecord) -> _Problem:
        connections = self._connections
        known = connections.get(record.connection)
        if known is None:
            return _Problem(f"the connection {record.connection} does not exist")
        type_ = next((t for t in self._types() if t.type == record.type), None)
        if type_ is None:
            return _Problem(f"the source type {record.type} is not installed (install its provider plugin)")
        if known.type not in type_.connection_types:
            return _Problem(f"the source type {record.type} cannot open {known.type} connections")
        resolved = connections.resolve(record.connection)
        if resolved is None:
            return _Problem(f"the connection {record.connection} cannot be opened")
        for key, info in known.secrets.items():
            if info.get("isSet") and not resolved.settings.get(key):
                return _Problem(f"a secret of the connection {record.connection} cannot be read with this server's keys", resolved)
        return _Problem("", resolved, type_)

    def _open(self, slot: _Slot) -> None:
        """(Re)opens a slot: builds its provider and puts it in the registry, or records why not."""
        record = slot.record
        old = slot.provider
        registry = self.registry
        found: Optional[_Problem] = None
        try:
            found = self._problem(record)
            if found.message or found.type is None or found.resolved is None:
                raise RuntimeError(found.message)
            provider = found.type.create(found.resolved, record)
            registry.replace(provider, self._provider_options(record, found.type), DataExplorerRegistryMeta("stored", record.type, record.connection))
            slot.provider = provider
            slot.state = "ready"
            slot.message = None
        except Exception as err:  # noqa: BLE001
            # A source that cannot be opened is not offered for queries
            current = registry.get(record.name)
            if old is not None and current is not None and current.provider is old:
                registry.remove(record.name)
            slot.provider = None
            slot.state = "error"
            slot.message = self._scrub(str(err) or "the source could not be opened", found.resolved if found else None)
            self._logger.warning(f"data source {record.name} is not ready: {slot.message}")
        if old is not None and old is not slot.provider:
            self._dispose(record.name, old)

    def _dispose(self, name: str, provider: IDataExplorerProvider) -> None:
        self._cancel_running(name)
        try:
            asyncio.ensure_future(dispose_provider(provider))
        except RuntimeError:
            pass  # no running loop: nothing to close

    def _close(self, slot: _Slot) -> None:
        if slot.provider is not None:
            self.registry.remove(slot.record.name)
            self._dispose(slot.record.name, slot.provider)
        slot.provider = None

    def _connection_changed(self, name: str) -> None:
        for slot in list(self._slots.values()):
            if slot.record.connection != name:
                continue
            self._cancel_running(slot.record.name)
            self._open(slot)

    def _usage_of(self, connection: str) -> list[CliConnectionUse]:
        return [CliConnectionUse(kind="source", source=s.record.name) for s in self._slots.values() if s.record.connection == connection]

    # Reads

    @staticmethod
    def _state_of(slot: _Slot) -> DataExplorerSourceState:
        return DataExplorerSourceState.of(dataclasses.replace(slot.record), slot.state, slot.message)

    def _foreign(self) -> list[DataExplorerSourceState]:
        """The sources of the registry that are not stored (declared in code or by a plugin), as the list shows them."""
        registry = self.registry
        states: list[DataExplorerSourceState] = []
        for entry in registry.entries():
            o = entry.options
            meta = registry.meta_of(o.name)
            if meta.origin == "stored":
                continue
            states.append(DataExplorerSourceState(
                name=o.name, description=o.description or None, type=meta.type or o.dialect or str(o.language), connection="", read_only=o.read_only is not False,
                timeout_ms=o.timeout or SOURCE_DEFAULTS["timeoutMs"], max_rows=o.max_rows or SOURCE_DEFAULTS["maxRows"], masking=o.masking,
                mask_columns=list(o.mask_columns) if o.mask_columns else None, drop_columns=list(o.drop_columns) if o.drop_columns else None,
                allowed_objects=list(o.allowed_objects) if o.allowed_objects else None,
                required_permissions=list(o.required_permissions) if o.required_permissions else None,
                export_permissions=list(o.export_permissions) if o.export_permissions else None, audit=o.audit,
                origin=meta.origin, version=1, created_at=self._since, updated_at=self._since, state="ready",  # type: ignore[arg-type]
            ))
        return states

    def _all(self) -> list[DataExplorerSourceState]:
        return sorted([*(self._state_of(s) for s in self._slots.values()), *self._foreign()], key=lambda s: s.name.lower())

    def list(self, page: Optional[int] = None, size: Optional[int] = None, q: Optional[str] = None) -> dict[str, Any]:
        needle = _text(q).lower()
        matching = [s for s in self._all() if not needle or any(isinstance(v, str) and needle in v.lower() for v in (s.name, s.description, s.type, s.connection))]
        per = size if size and size > 0 else (len(matching) or 1)
        skip = ((page if page and page > 0 else 1) - 1) * per
        return {"items": matching[skip:skip + per], "total": len(matching)}

    def get(self, name: str) -> Optional[DataExplorerSourceState]:
        slot = self._slots.get(name)
        if slot is not None:
            return self._state_of(slot)
        return next((s for s in self._foreign() if s.name == name), None)

    # Writes

    def _build(self, data: dict[str, Any], name: str, existing: Optional[DataExplorerSourceRecord] = None) -> DataExplorerSourceRecord:
        """The record the input describes (validated), over ``existing`` for a change; raises ``invalid`` with a message per field."""
        fields: dict[str, str] = {}
        connection = _text(data["connection"]) if "connection" in data and data["connection"] is not None else (existing.connection if existing else "")
        connection_type: Optional[str] = None
        if not connection:
            fields["connection"] = "a source names the connection it reads"
        elif connection in ("default", "none"):
            fields["connection"] = f"a source names its connection: {connection} is not a connection"
        else:
            known = self._connections.get(connection)
            if known is None:
                fields["connection"] = f"the connection {connection} does not exist"
            else:
                connection_type = known.type
        type_ = _text(data["type"]) if "type" in data and data["type"] is not None else (existing.type if existing else "")
        if connection_type:
            fitting = self._types_for(connection_type)
            if type_:
                named = next((t for t in self._types() if t.type == type_), None)
                if named is None:
                    fields["type"] = f"the source type {type_} is not installed"
                elif connection_type not in named.connection_types:
                    fields["type"] = f"the source type {type_} cannot open {connection_type} connections"
            elif len(fitting) == 1:
                type_ = fitting[0].type
            elif not fitting:
                fields["type"] = f"no installed source type opens {connection_type} connections"
            else:
                fields["type"] = f"several source types open {connection_type} connections ({', '.join(t.type for t in fitting)}): choose one"

        def number(key: str, low: int, high: int) -> int:
            fallback = getattr(existing, "timeout_ms" if key == "timeoutMs" else "max_rows") if existing else SOURCE_DEFAULTS[key]
            value = data[key] if key in data and data[key] is not None else fallback
            if not _is_int(value) or value < low or value > high:
                fields[key] = f"{key} is a whole number from {low} to {high}"
                return SOURCE_DEFAULTS[key]  # type: ignore[return-value]
            return value

        timeout_ms = number("timeoutMs", 1, 3_600_000)
        max_rows = number("maxRows", 1, 1_000_000)
        read_only = data["readOnly"] if "readOnly" in data and data["readOnly"] is not None else (existing.read_only if existing else SOURCE_DEFAULTS["readOnly"])
        if not isinstance(read_only, bool):
            fields["readOnly"] = "readOnly is true or false"
        # A key that is absent keeps what the source has, ``None`` clears it
        masking = data["masking"] if "masking" in data else (existing.masking if existing else None)
        if masking is not None and masking not in MASKING_MODES:
            fields["masking"] = f"masking is one of {', '.join(MASKING_MODES)}"

        def listed(key: str) -> Optional[list[str]]:
            value = data[key] if key in data else getattr(existing, _ATTR_OF[key], None) if existing else None
            if value is None:
                return None
            if (not isinstance(value, list) or len(value) > MAX_LIST_ITEMS
                    or any(not isinstance(v, str) or not v.strip() or len(v) > MAX_LIST_ITEM_LENGTH for v in value)):
                fields[key] = f"{key} is a list of at most {MAX_LIST_ITEMS} texts"
                return None
            return [v.strip() for v in value]

        lists = {key: listed(key) for key in _LIST_KEYS}
        audit = data["audit"] if "audit" in data else (existing.audit if existing else None)
        if audit is not None and not isinstance(audit, bool):
            fields["audit"] = "audit is true or false"
        if "description" in data and data["description"] is None:
            description = ""
        elif "description" in data:
            description = _text(data["description"])
        else:
            description = (existing.description or "") if existing else ""
        if len(description) > 500:
            fields["description"] = "the description is at most 500 characters"
        if fields:
            raise DataExplorerSourceError("invalid", "the source is not valid", fields)
        now = _now()
        return DataExplorerSourceRecord(
            name=name, description=description or None, type=type_, connection=connection, read_only=read_only, timeout_ms=timeout_ms, max_rows=max_rows,
            masking=masking or None, mask_columns=lists["maskColumns"] or None, drop_columns=lists["dropColumns"] or None,
            allowed_objects=lists["allowedObjects"] or None, required_permissions=lists["requiredPermissions"] or None,
            export_permissions=lists["exportPermissions"] or None, audit=audit, origin="stored", version=(existing.version if existing else 0) + 1,
            created_at=existing.created_at if existing else now, updated_at=now,
        )

    def _taken(self, name: str) -> bool:
        return name in self._slots or self.registry.get(name) is not None

    async def create(self, data: dict[str, Any]) -> DataExplorerSourceState:
        async with self._lock:
            await self._load()
            name = _text(data.get("name"))
            if not DATA_EXPLORER_SOURCE_NAME.match(name):
                # Checked with the other fields, so the person sees every problem at once
                try:
                    self._build(data, name or "x")
                except DataExplorerSourceError as err:
                    raise DataExplorerSourceError("invalid", str(err), {"name": _NAME_MESSAGE, **(err.fields or {})}) from None
                raise DataExplorerSourceError("invalid", "the source is not valid", {"name": _NAME_MESSAGE})
            record = self._build(data, name)
            if self._taken(name):
                raise DataExplorerSourceError("exists", f"a data source named {name} exists already")
            await self._store.put(record, 0)
            slot = _Slot(record, "error", "not opened yet")
            self._slots[name] = slot
            self._open(slot)
            return self._state_of(slot)

    async def update(self, name: str, data: dict[str, Any], expected_version: int) -> DataExplorerSourceState:
        async with self._lock:
            await self._load()
            slot = self._slots.get(name)
            if slot is None:
                if self.registry.get(name) is not None:
                    raise DataExplorerSourceError("read_only_origin", f"{name} is declared in code or by a plugin and cannot be changed here")
                raise DataExplorerSourceError("not_found", f"no data source named {name}")
            if slot.record.version != expected_version:
                raise DataExplorerSourceError("version_conflict", f"the source {name} was changed meanwhile")
            record = self._build(data, name, slot.record)
            await self._store.put(record, expected_version)
            slot.record = record
            self._cancel_running(name)
            self._open(slot)
            return self._state_of(slot)

    async def delete(self, name: str) -> bool:
        async with self._lock:
            await self._load()
            slot = self._slots.get(name)
            if slot is None:
                if self.registry.get(name) is not None:
                    raise DataExplorerSourceError("read_only_origin", f"{name} is declared in code or by a plugin and cannot be deleted here")
                return False
            await self._store.delete(name)
            del self._slots[name]
            self._close(slot)
            return True

    async def create_stored(self, record: dict[str, Any]) -> None:
        """Stores a source the upgrade step made from a provider plugin's old settings (the source keeps its name, so saved queries and permissions that name
        it keep working).  The type is the one installed for the connection, else the connection's own type.  A name that exists already is left as is."""
        async with self._lock:
            await self._load()
            name = record["name"]
            if name in self._slots:
                return
            connection = record.get("connection")
            known = self._connections.get(connection) if connection else None
            fitting = self._types_for(known.type) if known else []
            type_ = (fitting[0].type if fitting else None) or (known.type if known else "")
            s = record.get("settings") or {}
            data: dict[str, Any] = {"name": name}
            if record.get("description"):
                data["description"] = record["description"]
            if connection:
                data["connection"] = connection
            if type_:
                data["type"] = type_
            if isinstance(s.get("readOnly"), bool):
                data["readOnly"] = s["readOnly"]
            if _is_int(s.get("timeoutMs")) or isinstance(s.get("timeoutMs"), float):
                data["timeoutMs"] = s["timeoutMs"]
            if _is_int(s.get("maxRows")) or isinstance(s.get("maxRows"), float):
                data["maxRows"] = s["maxRows"]
            built = self._build(data, name)
            await self._store.put(built, 0)
            slot = _Slot(built, "error", "not opened yet")
            self._slots[name] = slot
            if self._started:
                self._open(slot)

    async def delete_stored(self, name: str) -> bool:
        """Undoes :meth:`create_stored` when a later write of the upgrade fails."""
        if name not in self._slots:
            return False
        return await self.delete(name)

    async def test(self, data: dict[str, Any]) -> CliConnectionTestResult:
        """Opens a provider on the connection and runs the type's cheapest check, before anything is saved.  Never raises."""
        began = time.monotonic()

        def done(ok: bool, message: Optional[str] = None, server_version: Optional[str] = None) -> CliConnectionTestResult:
            return CliConnectionTestResult(ok=ok, message=message, server_version=server_version, latency_ms=round((time.monotonic() - began) * 1000))

        resolved: Optional[CliResolvedConnection] = None
        provider: Optional[IDataExplorerProvider] = None
        try:
            name = _text(data.get("connection"))
            known = self._connections.get(name) if name else None
            if known is None:
                return done(False, f"the connection {name or '(none)'} does not exist")
            fitting = self._types_for(known.type)
            wanted = data.get("type")
            type_ = next((t for t in self._types() if t.type == wanted), None) if wanted else (fitting[0] if len(fitting) == 1 else None)
            if type_ is None:
                if wanted:
                    return done(False, f"the source type {wanted} is not installed")
                return done(False, f"several source types open {known.type} connections: send the type" if fitting else f"no installed source type opens {known.type} connections")
            if known.type not in type_.connection_types:
                return done(False, f"the source type {type_.type} cannot open {known.type} connections")
            resolved = self._connections.resolve(name)
            if resolved is None:
                return done(False, f"the connection {name} cannot be opened")
            now = _now()
            probe = DataExplorerSourceRecord(name="test", type=type_.type, connection=name, created_at=now, updated_at=now)
            provider = type_.create(resolved, probe)
            if type_.check is not None:
                checked = type_.check(provider)
                if asyncio.iscoroutine(checked) or isinstance(checked, asyncio.Future):
                    checked = await checked
                version = checked.get("serverVersion") if isinstance(checked, dict) else None
            else:
                await probe_data_explorer_objects(provider, type_)
                version = None
            return done(True, None, self._scrub(version, resolved) if version else None)
        except Exception as err:  # noqa: BLE001
            return done(False, self._scrub(str(err) or "the source could not be opened", resolved))
        finally:
            await dispose_provider(provider)

    def type_infos(self) -> list[dict[str, Any]]:
        """The installed source types as ``GET /source-types`` shows them."""
        out: list[dict[str, Any]] = []
        for t in self._types():
            info: dict[str, Any] = {"type": t.type, "title": t.title, "connectionTypes": list(t.connection_types), "language": t.language}
            if t.dialect:
                info["dialect"] = t.dialect
            if t.kind:
                info["kind"] = t.kind
            out.append(info)
        return out
