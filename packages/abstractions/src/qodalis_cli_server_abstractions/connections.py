"""Connections: named, typed ways to reach an outside system (a database, Redis, a broker), kept once and picked by name.

Same contract, JSON and stored bytes as the Node and .NET servers (spec 2026-12-28 connections and secrets, section 2)."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Mapping, Optional, Union

#: The core service id of the connections service.
CLI_CONNECTIONS_SERVICE = "connections"
#: The event that tells the other copies of a server a connection changed (``{name, change, origin}``, never a value).
CLI_CONNECTIONS_CHANGED_EVENT = "connections:changed"


def connection_secret_name(connection: str, key: str) -> str:
    """The managed secret that holds a secret field of a connection: ``connection:<name>:<key>``."""
    return f"connection:{connection}:{key}"


CliConnectionOrigin = Literal["stored", "code", "plugin"]
CliConnectionChange = Literal["created", "updated", "deleted", "default"]

#: A type's ``compose(settings, data_dir)``: the connection string the server's own drivers take, from the settings with defaults and secrets
#: resolved; ``None``: none can be composed.
CliConnectionComposer = Callable[[dict[str, Any], Optional[str]], Optional[str]]


@dataclass
class CliConnectionTypeDescriptor:
    """A type: a form (its fields), the kind of system it reaches and a way to build the driver's connection string."""

    id: str
    title: str
    #: ``sql``, ``redis``, ``mongodb``, ... (a new string for a new kind).  One default per kind.
    kind: str
    #: The form (``CliConfigSettingDefinition`` items); a field of type ``secret`` is kept in the vault.
    fields: list[Any] = field(default_factory=list)
    #: For ``sql``: the dialect the ``databases`` plugin opens it with.
    dialect: Optional[str] = None
    compose: Optional[CliConnectionComposer] = None
    default_port: Optional[int] = None
    #: Rewrites the fields a person or an old setting submits before they are checked and stored (a patch: only the keys sent).  A URL field that holds
    #: ``user:password@`` gets them moved to the type's own fields, so a credential is never kept in a plain field.
    normalize: Optional[Callable[[dict[str, Any]], dict[str, Any]]] = None

    def to_json(self) -> dict[str, Any]:
        """The API form of ``GET /connections/types``: no functions."""
        from .config.stored_config_provider import cli_config_setting_data

        out: dict[str, Any] = {"id": self.id, "title": self.title, "kind": self.kind}
        if self.dialect is not None:
            out["dialect"] = self.dialect
        out["fields"] = [cli_config_setting_data(f) for f in self.fields]
        if self.default_port is not None:
            out["defaultPort"] = self.default_port
        return out


@dataclass
class CliConnectionTestInfo:
    """The last test of a connection."""

    ok: bool
    at: str
    message: Optional[str] = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok, "at": self.at}
        if self.message:
            out["message"] = self.message
        return out

    @staticmethod
    def from_json(data: Any) -> Optional["CliConnectionTestInfo"]:
        if not isinstance(data, Mapping) or not isinstance(data.get("ok"), bool):
            return None
        return CliConnectionTestInfo(ok=data["ok"], at=str(data.get("at", "")), message=data.get("message") if isinstance(data.get("message"), str) else None)


@dataclass
class CliConnectionRecord:
    """A connection as the API shows it: never a secret value."""

    name: str
    type: str
    kind: str
    #: The plain fields, with the type's defaults filled in.
    settings: dict[str, Any]
    #: Every secret field of the type: ``{"isSet": bool, "secretRef"?: name}``.
    secrets: dict[str, dict[str, Any]]
    is_default: bool
    origin: str
    version: int
    created_at: str
    updated_at: str
    description: Optional[str] = None
    #: Registered as a live object (no fields, no connection string).
    opaque: bool = False
    last_test: Optional[CliConnectionTestInfo] = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "type": self.type, "kind": self.kind}
        if self.description:
            out["description"] = self.description
        out.update({"settings": dict(self.settings), "secrets": {k: dict(v) for k, v in self.secrets.items()}, "isDefault": self.is_default, "origin": self.origin})
        if self.opaque:
            out["opaque"] = True
        out.update({"version": self.version, "createdAt": self.created_at, "updatedAt": self.updated_at})
        if self.last_test is not None:
            out["lastTest"] = self.last_test.to_json()
        return out


@dataclass
class CliResolvedConnection:
    """What a consumer opens: secrets resolved, the connection string composed."""

    name: str
    type: str
    kind: str
    settings: dict[str, Any]
    connection_string: Optional[str] = None
    opaque: bool = False


@dataclass
class CliConnectionTestResult:
    ok: bool
    latency_ms: float = 0
    #: ``reachable``: only the host answered (no tester for the type).
    level: Optional[str] = None
    message: Optional[str] = None
    server_version: Optional[str] = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": self.ok}
        if self.level:
            out["level"] = self.level
        if self.message:
            out["message"] = self.message
        if self.server_version:
            out["serverVersion"] = self.server_version
        out["latencyMs"] = self.latency_ms
        return out


@dataclass
class CliConnectionTesterResult:
    """What a tester answers; the core adds ``latency_ms`` when the tester leaves it out."""

    ok: bool
    level: Optional[str] = None
    message: Optional[str] = None
    server_version: Optional[str] = None
    latency_ms: Optional[float] = None


#: Tries a connection with the driver (sync or async); returns a :class:`CliConnectionTesterResult` or a mapping with ``ok``, ``message``, ``serverVersion``,
#: ``latencyMs``, ``level``.
CliConnectionTester = Callable[[CliResolvedConnection], Union[Any, Awaitable[Any]]]


@dataclass
class CliConnectionInput:
    name: str
    type: str
    #: A secret field takes text, ``{"secretRef": name}`` (a shared secret) or ``None`` (cleared).
    settings: dict[str, Any] = field(default_factory=dict)
    description: Optional[str] = None
    default: bool = False


@dataclass
class CliConnectionUse:
    """Where a connection is used."""

    kind: str
    provider: Optional[str] = None
    section: Optional[str] = None
    key: Optional[str] = None
    source: Optional[str] = None
    plugin: Optional[str] = None
    requires_restart: bool = False
    #: The setting is empty and only falls back to this connection as the default of its kind: it does not name it, so it never blocks deleting the connection.
    implicit: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind}
        for name in ("provider", "section", "key", "source", "plugin"):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        if self.requires_restart:
            out["requiresRestart"] = True
        if self.implicit:
            out["implicit"] = True
        return out


class ICliConnections(abc.ABC):
    """The connections service (``builder.connections``); reads are synchronous and come from memory, writes run one after the other."""

    @abc.abstractmethod
    def types(self) -> list[CliConnectionTypeDescriptor]: ...

    @abc.abstractmethod
    def list(
        self, page: Optional[int] = None, size: Optional[int] = None, q: Optional[str] = None, kind: Optional[str] = None, type: Optional[str] = None,  # noqa: A002
    ) -> dict[str, Any]:
        """``{"items": [CliConnectionRecord], "total": n}`` (everything when neither ``page`` nor ``size`` is given)."""

    @abc.abstractmethod
    def get(self, name: str) -> Optional[CliConnectionRecord]: ...

    @abc.abstractmethod
    def default_of(self, kind: str) -> Optional[CliConnectionRecord]: ...

    @abc.abstractmethod
    def resolve(self, name: Optional[str] = None, kind: Optional[str] = None, types: Optional[list[str]] = None) -> Optional[CliResolvedConnection]:
        """Synchronous.  ``''`` or ``None``: the default of the kind; ``none``: nothing."""

    @abc.abstractmethod
    async def create(self, input: CliConnectionInput) -> CliConnectionRecord: ...  # noqa: A002

    @abc.abstractmethod
    async def update(self, name: str, settings: Mapping[str, Any], expected_version: int, description: Optional[str] = None) -> tuple[CliConnectionRecord, list[CliConnectionUse]]:
        """The new record and the users that need a restart."""

    @abc.abstractmethod
    async def delete(self, name: str, force: bool = False) -> bool: ...

    @abc.abstractmethod
    async def set_default(self, name: str) -> None: ...

    @abc.abstractmethod
    async def test(self, target: Union[str, Mapping[str, Any]]) -> CliConnectionTestResult: ...

    @abc.abstractmethod
    def used_by(self, name: str) -> list[CliConnectionUse]: ...

    @abc.abstractmethod
    def add_usage_provider(self, provider: Callable[[str], list[CliConnectionUse]]) -> Callable[[], None]: ...

    @abc.abstractmethod
    def register_external(
        self, name: str, type: str, kind: str, origin: str, opaque: bool = False,  # noqa: A002
        settings: Optional[Mapping[str, Any]] = None, default: bool = False, description: Optional[str] = None,
    ) -> None:
        """A connection a host or plugin declares in code: kept in memory only, never written to the store."""

    @abc.abstractmethod
    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        """``listener(name, change)`` with ``change`` ``created``, ``updated``, ``deleted`` or ``default``; returns the function that removes it."""


class CliPluginConnections:
    """What a plugin gets: reads of the connections, and its own ``connection`` settings resolved."""

    def __init__(self, connections: Any, settings_of: Callable[[], list[Any]]) -> None:
        self._connections = connections
        self._providers = settings_of

    def resolve(self, name: Optional[str] = None, kind: Optional[str] = None, types: Optional[list[str]] = None) -> Optional[CliResolvedConnection]:
        return self._connections.resolve(name, kind=kind, types=types)

    def get(self, name: str) -> Optional[CliConnectionRecord]:
        return self._connections.get(name)

    def default_of(self, kind: str) -> Optional[CliConnectionRecord]:
        return self._connections.default_of(kind)

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        return self._connections.on_change(listener)

    def list(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """The connections (``kind``, ``type``, ``q``, ``page``, ``size`` as the service takes them): ``{"items", "total"}``."""
        return self._connections.list(*args, **kwargs)

    def register_external(self, *args: Any, **kwargs: Any) -> None:
        """Lists a connection a plugin brings (``origin="plugin"``) or a database added in code (``origin="code"``, ``opaque=True``)."""
        return self._connections.register_external(*args, **kwargs)

    def for_setting(self, key: str, section: Optional[str] = None) -> Optional[CliResolvedConnection]:
        """The connection the plugin's ``connection`` setting names (the default of its kind when empty); ``None`` for none or an unknown setting."""
        for provider in self._providers():
            for s in provider.connection_settings():
                if s["key"] == key and (section is None or s["section"] == section):
                    return self._connections.resolve_declared(s["connection"], s["value"])
        return None


@dataclass
class CliStoredConnection:
    """A connection as the store keeps it: the plain fields and, per secret field, whether it points at a shared secret (else it is the managed
    ``connection:<name>:<key>``)."""

    name: str
    type: str
    kind: str
    settings: dict[str, Any]
    secrets: dict[str, dict[str, Any]]
    version: int
    created_at: str
    updated_at: str
    description: Optional[str] = None
    last_test: Optional[CliConnectionTestInfo] = None

    def to_json(self) -> dict[str, Any]:
        """The stored form: Node's keys and order (``description`` and ``lastTest`` only when set)."""
        out: dict[str, Any] = {"name": self.name, "type": self.type, "kind": self.kind}
        if self.description:
            out["description"] = self.description
        out.update({
            "settings": dict(self.settings), "secrets": {k: dict(v) for k, v in self.secrets.items()},
            "version": self.version, "createdAt": self.created_at, "updatedAt": self.updated_at,
        })
        if self.last_test is not None:
            out["lastTest"] = self.last_test.to_json()
        return out

    @staticmethod
    def from_json(data: Any) -> Optional["CliStoredConnection"]:
        """A record from its stored form; ``None`` when it is not one (no name)."""
        if not isinstance(data, Mapping) or not isinstance(data.get("name"), str):
            return None
        version = data.get("version")
        secrets = data.get("secrets")
        return CliStoredConnection(
            name=data["name"], type=str(data.get("type", "")), kind=str(data.get("kind", "")),
            description=data.get("description") if isinstance(data.get("description"), str) else None,
            settings=dict(data["settings"]) if isinstance(data.get("settings"), Mapping) else {},
            secrets={k: dict(v) if isinstance(v, Mapping) else {} for k, v in secrets.items()} if isinstance(secrets, Mapping) else {},
            version=version if isinstance(version, int) and not isinstance(version, bool) else 1,
            created_at=str(data.get("createdAt", "")), updated_at=str(data.get("updatedAt", "")),
            last_test=CliConnectionTestInfo.from_json(data.get("lastTest")),
        )


@dataclass
class CliConnectionDocument:
    """Everything the store holds."""

    items: list[CliStoredConnection] = field(default_factory=list)
    #: Kind to the name of its default stored connection.
    defaults: dict[str, str] = field(default_factory=dict)
    #: Ids of the plugins whose settings were converted to connections.
    upgraded: list[str] = field(default_factory=list)


class ICliConnectionStore(abc.ABC):
    """Where the records are kept (a JSON file, or the server's shared settings store)."""

    #: True when several copies of a server see the same records.
    shared: bool = False

    @abc.abstractmethod
    async def load(self) -> CliConnectionDocument: ...

    @abc.abstractmethod
    async def put_item(self, record: CliStoredConnection, expected_version: Optional[int] = None) -> None:
        """``expected_version``: the version the stored record must have now (0: it must not exist); else :class:`CliConnectionError` ``version_conflict``."""

    @abc.abstractmethod
    async def delete_item(self, name: str) -> bool: ...

    @abc.abstractmethod
    async def put_defaults(self, defaults: dict[str, str]) -> None: ...

    @abc.abstractmethod
    async def put_upgraded(self, upgraded: list[str]) -> None: ...


class CliConnectionError(Exception):
    """Why a connections call failed (``code`` is what the API answers with): ``invalid`` (``fields``), ``exists``, ``not_found``, ``in_use``
    (``used_by``), ``read_only_origin``, ``default_in_code``, ``version_conflict``."""

    def __init__(self, code: str, message: str, fields: Optional[dict[str, str]] = None, used_by: Optional[list[CliConnectionUse]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.fields = fields
        self.used_by = used_by


__all__ = [
    "chosen_sql_name",
    "scrub_connection_message",
    "CLI_CONNECTIONS_SERVICE",
    "CLI_CONNECTIONS_CHANGED_EVENT",
    "connection_secret_name",
    "CliConnectionOrigin",
    "CliConnectionChange",
    "CliConnectionComposer",
    "CliConnectionTypeDescriptor",
    "CliConnectionTestInfo",
    "CliConnectionRecord",
    "CliResolvedConnection",
    "CliConnectionTestResult",
    "CliConnectionTesterResult",
    "CliConnectionTester",
    "CliConnectionInput",
    "CliConnectionUse",
    "ICliConnections",
    "CliPluginConnections",
    "CliStoredConnection",
    "CliConnectionDocument",
    "ICliConnectionStore",
    "CliConnectionError",
]


def chosen_sql_name(connections: Any, named: str, key: str = "database") -> str:
    """What a SQL consumer reads from its ``database`` setting: ``none`` is no database, a name or an empty setting is the connection the connections service
    resolves for the setting (the default SQL connection when empty); a server without the service reads the old name."""
    if named == "none":
        return ""
    found = connections.for_setting(key) if connections is not None else None
    return found.name if found is not None else named


def scrub_connection_message(resolved: Any, message: str) -> str:
    """What a connection test can leak: the connection string, a password-like setting, and any ``user:password@`` of an address in the message."""
    import re

    secrets = [v for v in (resolved.connection_string, *(v for k, v in resolved.settings.items() if isinstance(v, str) and len(v) >= 4 and re.search(r"pass|key|secret|token|connectionstring", k, re.I))) if v]
    for secret in sorted(secrets, key=len, reverse=True):
        message = message.replace(secret, "••••")
    return re.sub(r"(://[^\s:@/]*):[^\s@/]*@", r"\1:••••@", message)
