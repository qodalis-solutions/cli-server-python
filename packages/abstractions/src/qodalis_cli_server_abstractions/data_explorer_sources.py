"""Data explorer sources managed at run time: a source type (what a provider plugin brings), a source record (what a person or the upgrade step stores)
and where the records are kept.

Ported from cli-server-node ``packages/abstractions/src/data-explorer-sources.ts``.  Records travel as JSON with Node's camelCase keys in Node's order
(``to_json`` / ``from_json``): a data folder moves between servers."""

from __future__ import annotations

import abc
import asyncio
import inspect
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal, Optional

from .config import CliConfigSettingDefinition
from .connection_errors import connection_target, describe_connection_error, preflight_connection
from .connections import CliConnectionTesterResult, CliResolvedConnection
from .data_explorer_provider import IDataExplorerProvider
from .data_explorer_types import (
    DataExplorerDialect,
    DataExplorerKind,
    DataExplorerLanguage,
    DataExplorerMaskingMode,
    DataExplorerOutputFormat,
    DataExplorerTemplate,
    DataExplorerTerms,
)

#: The core service id under which the stored sources are shared (the upgrade step of a provider plugin converts its old source through it).
DATA_EXPLORER_SOURCES_SERVICE = "data-explorer.sources"

#: Where a source comes from: made in the Console or the ``data`` command, declared in code, or registered by a plugin from its own settings.
DataExplorerSourceOrigin = Literal["stored", "code", "plugin"]


@dataclass
class DataExplorerSourceType:
    """What a provider plugin registers: a way to open a source on a connection of one of ``connection_types``."""

    #: The id (``postgres``, ``mongodb``).
    type: str
    title: str
    #: The connection types this type can open.
    connection_types: list[str]
    language: DataExplorerLanguage
    default_output_format: DataExplorerOutputFormat
    #: Builds the provider for a source on its connection (it opens nothing until it is used): ``create(connection, source)``.
    create: Callable[[CliResolvedConnection, "DataExplorerSourceRecord"], IDataExplorerProvider]
    dialect: Optional[DataExplorerDialect] = None
    kind: Optional[DataExplorerKind] = None
    terms: Optional[DataExplorerTerms] = None
    templates: Optional[list[DataExplorerTemplate]] = None
    #: The type's own settings for the source form (the same definitions plugin settings use).
    settings: Optional[list[CliConfigSettingDefinition]] = None
    #: The provider's cheapest check that the source answers (it may tell the server's version: ``{"serverVersion": ...}``); without it the provider's
    #: objects are read.  Raises when it fails.
    check: Optional[Callable[[IDataExplorerProvider], Any]] = None


_RECORD_ORDER = (
    "name", "description", "type", "connection", "readOnly", "timeoutMs", "maxRows", "masking", "maskColumns", "dropColumns", "allowedObjects",
    "requiredPermissions", "exportPermissions", "audit", "origin", "version", "createdAt", "updatedAt",
)


@dataclass
class DataExplorerSourceRecord:
    """A stored source: it points at a connection by name and never holds a credential."""

    name: str
    type: str
    connection: str
    read_only: bool = True
    timeout_ms: int = 30000
    max_rows: int = 1000
    description: Optional[str] = None
    masking: Optional[DataExplorerMaskingMode] = None
    mask_columns: Optional[list[str]] = None
    drop_columns: Optional[list[str]] = None
    allowed_objects: Optional[list[str]] = None
    required_permissions: Optional[list[str]] = None
    export_permissions: Optional[list[str]] = None
    audit: Optional[bool] = None
    origin: DataExplorerSourceOrigin = "stored"
    version: int = 1
    created_at: str = ""
    updated_at: str = ""

    def to_json(self) -> dict[str, Any]:
        """The record as Node writes it (key order included; unset optional members left out)."""
        values: dict[str, Any] = {
            "name": self.name, "description": self.description or None, "type": self.type, "connection": self.connection, "readOnly": self.read_only,
            "timeoutMs": self.timeout_ms, "maxRows": self.max_rows, "masking": self.masking or None, "maskColumns": self.mask_columns or None,
            "dropColumns": self.drop_columns or None, "allowedObjects": self.allowed_objects or None, "requiredPermissions": self.required_permissions or None,
            "exportPermissions": self.export_permissions or None, "audit": self.audit, "origin": self.origin, "version": self.version,
            "createdAt": self.created_at, "updatedAt": self.updated_at,
        }
        return {key: values[key] for key in _RECORD_ORDER if values[key] is not None}

    @staticmethod
    def from_json(value: Any) -> Optional["DataExplorerSourceRecord"]:
        """A record read back from a file or the settings store, or ``None`` when it is not one (a damaged entry is dropped)."""
        if not isinstance(value, dict):
            return None
        if not all(isinstance(value.get(k), str) for k in ("name", "type", "connection", "createdAt", "updatedAt")):
            return None
        version = value.get("version")
        if isinstance(version, bool) or not isinstance(version, (int, float)):
            return None

        def number(key: str, default: int) -> int:
            n = value.get(key)
            return int(n) if isinstance(n, (int, float)) and not isinstance(n, bool) else default

        def texts(key: str) -> Optional[list[str]]:
            items = value.get(key)
            return [x for x in items if isinstance(x, str)] if isinstance(items, list) else None

        return DataExplorerSourceRecord(
            name=value["name"], type=value["type"], connection=value["connection"], read_only=value.get("readOnly") is not False,
            timeout_ms=number("timeoutMs", 30000), max_rows=number("maxRows", 1000),
            description=value["description"] if isinstance(value.get("description"), str) else None,
            masking=value["masking"] if isinstance(value.get("masking"), str) else None,
            mask_columns=texts("maskColumns"), drop_columns=texts("dropColumns"), allowed_objects=texts("allowedObjects"),
            required_permissions=texts("requiredPermissions"), export_permissions=texts("exportPermissions"),
            audit=value["audit"] if isinstance(value.get("audit"), bool) else None,
            origin="stored", version=int(version), created_at=value["createdAt"], updated_at=value["updatedAt"],
        )


@dataclass
class DataExplorerSourceState(DataExplorerSourceRecord):
    """A source as the admin API lists it: the record, whether it is open and why not."""

    state: Literal["ready", "error"] = "ready"
    #: Why the source is not ready (never a connection string or a password).
    message: Optional[str] = None

    @staticmethod
    def of(record: DataExplorerSourceRecord, state: str, message: Optional[str] = None) -> "DataExplorerSourceState":
        return DataExplorerSourceState(**{**record.__dict__, "state": state, "message": message or None})  # type: ignore[arg-type]

    def to_json(self) -> dict[str, Any]:
        out = DataExplorerSourceRecord.to_json(self)
        out["state"] = self.state
        if self.message:
            out["message"] = self.message
        return out


class DataExplorerSourceStore(abc.ABC):
    """Where the source records are kept (a JSON file, or the server's shared settings store)."""

    #: True when several copies of a server see the same records.
    shared: bool = False

    @abc.abstractmethod
    async def list(self) -> list[DataExplorerSourceRecord]: ...

    @abc.abstractmethod
    async def get(self, name: str) -> Optional[DataExplorerSourceRecord]: ...

    @abc.abstractmethod
    async def put(self, record: DataExplorerSourceRecord, expected_version: Optional[int] = None) -> None:
        """``expected_version``: the version the stored record must have now (0: it must not exist), else a ``version_conflict``
        :class:`DataExplorerSourceError`."""

    @abc.abstractmethod
    async def delete(self, name: str) -> bool: ...


class DataExplorerSourceError(Exception):
    """Why a sources call failed (``code`` is what the admin API answers with)."""

    def __init__(self, code: str, message: str, fields: Optional[dict[str, str]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.fields = fields


def _first_cell(result: Any) -> Optional[str]:
    rows = getattr(result, "rows", None) or []
    if not rows:
        return None
    first = rows[0]
    cell = first[0] if isinstance(first, (list, tuple)) and first else next(iter(first.values()), None) if isinstance(first, dict) else None
    return None if cell is None else str(cell).split("\n")[0].strip()[:200]


def _probe_options(type_: Any) -> Any:
    from .data_explorer_types import DataExplorerProviderOptions

    return DataExplorerProviderOptions(
        name="probe", description="probe", language=type_.language, default_output_format=type_.default_output_format, read_only=True, timeout=10_000, max_rows=1,
    )


async def probe_data_explorer_provider(provider: IDataExplorerProvider, type_: Any, query: str) -> Optional[str]:
    """Runs one read-only query on a provider and returns the first cell as text (the version a check reads); raises the provider's own error.  For a source
    type's ``check``: ``SELECT version()`` for a SQL provider."""
    from .data_explorer_types import DataExplorerExecutionContext

    signal = asyncio.Event()
    options = _probe_options(type_)
    timer = asyncio.get_running_loop().call_later(10, signal.set)
    try:
        result = await provider.execute_async(DataExplorerExecutionContext(query=query, parameters={}, options=options, signal=signal, max_rows=1))
        if not result.success:
            raise RuntimeError(result.error or "the query failed")
        return _first_cell(result)
    finally:
        timer.cancel()


async def probe_data_explorer_objects(provider: IDataExplorerProvider, type_: Any) -> None:
    """Reads the first page of the provider's objects (one is enough): the cheapest check for a provider without a query language to ping with."""
    from .data_explorer_provider import provider_implements
    from .data_explorer_types import DataExplorerObjectsRequest, DataExplorerOperationContext

    signal = asyncio.Event()
    options = _probe_options(type_)
    timer = asyncio.get_running_loop().call_later(10, signal.set)
    try:
        if provider_implements(provider, "list_objects_async"):
            await provider.list_objects_async(DataExplorerObjectsRequest(page=1, size=1), DataExplorerOperationContext(options=options, max_rows=1, signal=signal))
        else:
            await provider.get_schema_async(options)
    finally:
        timer.cancel()


def data_explorer_connection_tester(type_: DataExplorerSourceType) -> Callable[[CliResolvedConnection], Awaitable[CliConnectionTesterResult]]:
    """What tries a connection of a source type's connection types: opens the type's provider on it, runs its check and closes it."""

    async def tester(connection: CliResolvedConnection) -> CliConnectionTesterResult:
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        probe = DataExplorerSourceRecord(
            name="test", type=type_.type, connection=connection.name, timeout_ms=10_000, max_rows=1, created_at=now, updated_at=now,
        )
        provider: Optional[IDataExplorerProvider] = None
        try:
            provider = type_.create(connection, probe)
            checked = type_.check(provider) if type_.check else probe_data_explorer_objects(provider, type_)
            if inspect.isawaitable(checked):
                checked = await checked
            version = checked.get("serverVersion") if isinstance(checked, dict) else None
            return CliConnectionTesterResult(ok=True, server_version=version or None)
        except Exception as err:  # noqa: BLE001
            # The provider's own error can be empty (a refused connection to localhost): when the host does not answer, say that
            return CliConnectionTesterResult(ok=False, message=await preflight_connection(connection) or describe_connection_error(err, connection_target(connection), 10))
        finally:
            await dispose_provider(provider)

    return tester


async def dispose_provider(provider: Any) -> None:
    """Closes what a provider holds (``dispose_async``); the result is what counts, so a failure is dropped."""
    close = getattr(provider, "dispose_async", None)
    if close is None:
        return
    try:
        result = close()
        if inspect.isawaitable(result):
            await result
    except Exception:  # noqa: BLE001
        pass


def register_code_options_source(context: Any, type_: DataExplorerSourceType, name: str, description: str) -> Optional[str]:
    """Serves the one source an older version of a provider plugin described by code options (``builder.add_plugin(entry, {"connectionString": ...,
    "name": ..., "readOnly": ...})``): the upgrade step made the connection string a connection of origin ``code``, and this registers the source on it under
    its old name, as the plugin did before (listed read-only, with a deprecation warning from the step).  Does nothing without such options.  Returns the
    source's name."""
    from .data_explorer_types import DataExplorerProviderOptions

    connections = context.connections
    if connections is None:
        return None
    # The description the upgrade step gives the code connection it makes from these options
    marker = f"From the {context.plugin_id} plugin's code options"
    found = next(
        (c for t in type_.connection_types for c in connections.list(type=t)["items"] if c.origin == "code" and c.description == marker), None,
    )
    resolved = connections.resolve(found.name) if found is not None else None
    if found is None or resolved is None:
        return None
    o = context.options

    def text(value: Any) -> str:
        return value.strip() if isinstance(value, str) else ""

    chosen = text(o.get("name")) or name
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    timeout_ms = _positive(o.get("timeoutMs"), 30000)
    max_rows = _positive(o.get("maxRows"), 1000)
    read_only = o.get("readOnly") is not False
    record = DataExplorerSourceRecord(
        name=chosen, type=type_.type, connection=found.name, read_only=read_only, timeout_ms=timeout_ms, max_rows=max_rows, origin="code", created_at=now, updated_at=now,
    )
    context.builder.add_data_explorer_provider(type_.create(resolved, record), DataExplorerProviderOptions(
        name=chosen, origin="code", description=text(o.get("description")) or description, language=type_.language, dialect=type_.dialect,
        default_output_format=type_.default_output_format, kind=type_.kind, read_only=read_only, timeout=timeout_ms, max_rows=max_rows,
    ))
    return chosen


def connection_string_of(connection: CliResolvedConnection, *fallback_keys: str) -> str:
    """The connection string of a connection, or an error that says what is missing (a live object has none).  ``fallback_keys``: settings that hold it
    when the connection type composes none (a MongoDB connection's own ``connectionString``)."""
    found = connection.connection_string or next((str(connection.settings[k]) for k in fallback_keys if connection.settings.get(k)), "")
    if not found:
        raise ValueError(f"the connection {connection.name} has no connection string to open")
    return found


async def create_source_type_plugin(
    context: Any, type_: DataExplorerSourceType, *, title: str, legacy_entry: Any, legacy_source: dict[str, Any], default_name: str, default_description: str,
) -> Any:
    """The entry of a data explorer provider plugin: registers its source type and a tester for the connection types (the sources themselves are made in the
    Console or with ``data sources add``, each on a connection by name), and converts the settings it had (one source) into a connection and a stored source
    of the same name, once.  A server without connections (or older than source types) serves the one source of the old settings, as before."""
    builder = context.builder
    if getattr(context, "connections", None) is None or not hasattr(builder, "add_data_explorer_source_type"):
        from .data_explorer_source_entry import create_data_explorer_source

        return await create_data_explorer_source(context, legacy_entry)
    builder.add_data_explorer_source_type(type_)
    for connection_type in type_.connection_types:
        try:
            builder.add_connection_tester(connection_type, data_explorer_connection_tester(type_))
        except ValueError:
            pass  # another plugin already tests this type (cache-redis tests Redis): its tester stays
    await context.settings(title=title, description=f"A source type of the data explorer: {type_.title}", settings=[], legacy_source=legacy_source)
    # Options in code under the old keys: the step made their connection string a code connection; the source they described is served as before
    register_code_options_source(context, type_, default_name, default_description)
    return None


def _positive(value: Any, default: int) -> int:
    try:
        number = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return number or default


__all__ = [
    "DATA_EXPLORER_SOURCES_SERVICE",
    "DataExplorerSourceError",
    "DataExplorerSourceOrigin",
    "DataExplorerSourceRecord",
    "DataExplorerSourceState",
    "DataExplorerSourceStore",
    "DataExplorerSourceType",
    "connection_string_of",
    "create_source_type_plugin",
    "data_explorer_connection_tester",
    "dispose_provider",
    "probe_data_explorer_objects",
    "probe_data_explorer_provider",
    "register_code_options_source",
]
