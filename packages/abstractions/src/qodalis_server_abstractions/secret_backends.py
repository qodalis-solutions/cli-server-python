"""External secret backends (spec 1b.8): a vault kept somewhere else (HashiCorp Vault, AWS Secrets Manager, Azure Key Vault), attached to a folder of the
server's vault by a *mount*.  A mount record and the metadata of a mounted secret are plain dicts with the camelCase keys of the stored form (the file or
settings store is shared with the Node and .NET servers)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol, Union, runtime_checkable

#: The core service id of the mounts service.
QD_SECRET_MOUNTS_SERVICE = "secrets.mounts"

QD_SECRET_MOUNT_STATES = ("pending", "ok", "stale", "error")
QD_SECRET_MOUNT_ORIGINS = ("stored", "code", "plugin")


@dataclass
class QdSecretBackendCapabilities:
    """What a backend can do.  ``list=False``: it cannot enumerate (its mount then lists nothing)."""

    #: ``put`` and ``delete`` exist (the mount still has to be configured writable).
    write: bool = False
    #: ``versions`` and ``get_version`` exist.
    versions: bool = False
    list: bool = True

    def to_dict(self) -> dict[str, bool]:
        return {"write": self.write, "versions": self.versions, "list": self.list}


@dataclass
class QdSecretBackendItem:
    """A secret a backend holds, as ``list`` or ``get`` answers: the content as the vault holds it (``value`` for ``text``, ``fields`` for the other types)."""

    #: The backend's own name (a path with ``/``, any characters); the mount maps it to a vault name.
    name: str
    type: Optional[str] = None
    value: Optional[str] = None
    fields: Optional[dict[str, Any]] = None
    #: The backend's version of it.
    version: Optional[int] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    expires_at: Optional[str] = None
    description: Optional[str] = None


@dataclass
class QdSecretBackendVersion:
    """One version a backend keeps of a secret: never a value."""

    version: int
    created_at: Optional[str] = None
    created_by: Optional[str] = None
    current: Optional[bool] = None
    deleted: Optional[bool] = None


@dataclass
class QdSecretBackendHealth:
    """What a backend's client answers to ``health``.  A message never holds a credential."""

    ok: bool
    message: Optional[str] = None
    #: The backend's own version, when it tells.
    server_version: Optional[str] = None


@runtime_checkable
class QdSecretBackendClient(Protocol):
    """A backend connected with the settings of one mount.  Calls raise an ``Exception`` whose message holds no credential.  ``put``, ``delete``,
    ``versions`` and ``get_version`` are optional (the capabilities say), ``dispose`` releases what the client holds."""

    async def health(self) -> QdSecretBackendHealth: ...

    async def list(self, prefix: str) -> list[QdSecretBackendItem]:
        """Everything under ``prefix`` (``""``: everything), nested folders included, each with its content (the mount keeps them all in memory)."""
        ...

    async def get(self, name: str) -> Optional[QdSecretBackendItem]:
        """One secret, or ``None`` when the backend has none of that name."""
        ...


@dataclass
class QdSecretBackendContext:
    """What a mount tells a backend when it connects."""

    #: The mount's id.
    mount: str
    #: The mount may not write, whatever the backend can do.
    read_only: bool
    #: Calls longer than this fail (ms).
    timeout_ms: int
    logger: Any = None


class IQdSecretBackend:
    """A kind of external vault: a form and a way to connect with what it holds.

    ``settings``: the form of a mount of this backend (``QdConfigSettingDefinition``; a field of type ``secret`` is kept in the vault as a managed secret).
    ``connect(settings, context)`` connects with the settings (secrets resolved), does not call the backend yet and raises on settings it cannot use."""

    id: str = ""
    title: str = ""
    description: Optional[str] = None
    settings: list[Any] = []
    capabilities: QdSecretBackendCapabilities = QdSecretBackendCapabilities()

    def connect(self, settings: dict[str, Any], context: QdSecretBackendContext) -> QdSecretBackendClient:  # pragma: no cover - interface
        raise NotImplementedError


class QdSecretMountError(Exception):
    """Why a mount call failed (``code`` is what the API answers with): ``invalid``, ``exists``, ``not_found``, ``read_only_origin``, ``version_conflict``,
    ``overlaps``, ``not_empty``, ``unavailable``."""

    def __init__(self, code: str, message: str, fields: Optional[dict[str, str]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.fields = fields


class IQdSecretMountStore:
    """Where the mounts are kept: a JSON file in the data folder, or the server's shared settings store.  A value from a backend is in neither.
    ``load()`` answers ``{"items": [mount record dicts], "meta": {vault name: meta dict}}``."""

    shared: bool = False

    async def load(self) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    async def put_item(self, record: dict[str, Any], expected_version: Optional[int] = None) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    async def delete_item(self, id: str) -> bool:  # noqa: A002  # pragma: no cover - interface
        raise NotImplementedError

    async def put_meta(self, name: str, meta: Optional[dict[str, Any]]) -> None:  # pragma: no cover - interface
        raise NotImplementedError


__all__ = [
    "QD_SECRET_MOUNTS_SERVICE", "QD_SECRET_MOUNT_STATES", "QD_SECRET_MOUNT_ORIGINS", "QdSecretBackendCapabilities", "QdSecretBackendItem",
    "QdSecretBackendVersion", "QdSecretBackendHealth", "QdSecretBackendClient", "QdSecretBackendContext", "IQdSecretBackend", "QdSecretMountError",
    "IQdSecretMountStore",
]
