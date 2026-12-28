"""The secrets vault: encrypted values that settings, connections and plugins refer to by name.

Same contract and stored bytes as the Node and .NET servers (spec 2026-12-28 connections and secrets, section 1): envelope encryption with AES-256-GCM,
``secret://<name>`` references, a service every plugin gets scoped to itself (``context.secrets``)."""

from __future__ import annotations

import abc
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Protocol, Union

#: The core service id of the vault.
CLI_SECRETS_SERVICE = "secrets"
#: A value that starts with this refers to the secret named after it (``secret://db:password``).
CLI_SECRET_REFERENCE_PREFIX = "secret://"
#: A secret's name (``:`` separates namespaces; ``config:`` and ``connection:`` are reserved for managed secrets).
CLI_SECRET_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")
#: The longest value, in UTF-8 bytes.
CLI_SECRET_MAX_VALUE_BYTES = 65536
#: The event that tells the other copies of a server a secret changed (``{ name, change, origin }``, never a value).
CLI_SECRETS_CHANGED_EVENT = "secrets:changed"
#: What a registered value is replaced with in log output.
CLI_SECRET_MASK = "\u2022\u2022\u2022\u2022"


def is_secret_reference(value: Any) -> bool:
    """True for a string that starts with ``secret://``."""
    return isinstance(value, str) and value.startswith(CLI_SECRET_REFERENCE_PREFIX)


def secret_reference_name(reference: str) -> str:
    """The name in a reference: ``secret://a:b`` gives ``a:b``."""
    return reference[len(CLI_SECRET_REFERENCE_PREFIX):]


def secret_reference(name: str) -> str:
    """The reference to a secret: ``a:b`` gives ``secret://a:b``."""
    return f"{CLI_SECRET_REFERENCE_PREFIX}{name}"


@dataclass
class CliSecretInfo:
    """What is known of a secret without its value."""

    name: str
    #: ``None``: shared, anything may reference it; else the id of the plugin that owns it.
    owner: Optional[str]
    #: Created by the server for a setting or a connection field; removed with its owner record.
    managed: bool
    #: Grows with every change.
    version: int
    created_at: str
    updated_at: str
    #: When the value last changed.
    rotated_at: str
    #: The master key the record is wrapped under.
    kid: str
    #: False when the record cannot be opened (its key is unknown or it failed authentication).
    readable: bool
    description: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """The API form (camelCase keys, ``description`` only when set)."""
        out: dict[str, Any] = {"name": self.name}
        if self.description is not None:
            out["description"] = self.description
        out.update({
            "owner": self.owner, "managed": self.managed, "version": self.version, "createdAt": self.created_at,
            "updatedAt": self.updated_at, "rotatedAt": self.rotated_at, "kid": self.kid, "readable": self.readable,
        })
        return out


@dataclass
class CliSecretRecord:
    """A secret as stored: the envelope, never the plain value."""

    name: str
    owner: Optional[str]
    managed: bool
    version: int
    created_at: str
    updated_at: str
    rotated_at: str
    #: The master key the record is wrapped under.
    kid: str
    #: ``base64(iv12 | ciphertext | tag16)`` of the data key under the master key.
    wrapped_key: str
    #: ``base64(iv12 | ciphertext | tag16)`` of the value under the data key.
    value: str
    description: Optional[str] = None

    def to_json(self) -> dict[str, Any]:
        """The stored form: the keys and their order of the other servers' records (``description`` only when set)."""
        out: dict[str, Any] = {"name": self.name}
        if self.description is not None:
            out["description"] = self.description
        out.update({
            "owner": self.owner, "managed": self.managed, "version": self.version, "createdAt": self.created_at,
            "updatedAt": self.updated_at, "rotatedAt": self.rotated_at, "kid": self.kid, "wrappedKey": self.wrapped_key, "value": self.value,
        })
        return out

    @staticmethod
    def from_json(data: Any) -> Optional["CliSecretRecord"]:
        """A record from its stored form; ``None`` when it is not one (no name)."""
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return None
        description = data.get("description")
        return CliSecretRecord(
            name=data["name"],
            owner=data.get("owner") if isinstance(data.get("owner"), str) else None,
            managed=data.get("managed") is True,
            version=data["version"] if isinstance(data.get("version"), int) and not isinstance(data.get("version"), bool) else 0,
            created_at=str(data.get("createdAt", "")),
            updated_at=str(data.get("updatedAt", "")),
            rotated_at=str(data.get("rotatedAt", "")),
            kid=str(data.get("kid", "")),
            wrapped_key=str(data.get("wrappedKey", "")),
            value=str(data.get("value", "")),
            description=description if isinstance(description, str) else None,
        )


#: ``CliSecretFilter.owner`` when the owner does not matter (``None`` means: shared secrets only).
CLI_SECRET_ANY_OWNER: Any = object()


@dataclass
class CliSecretFilter:
    page: Optional[int] = None
    size: Optional[int] = None
    #: Case-insensitive text in the name or description.
    q: Optional[str] = None
    #: ``None``: shared secrets only; a plugin id: that plugin's; :data:`CLI_SECRET_ANY_OWNER` (default): any.
    owner: Any = CLI_SECRET_ANY_OWNER
    managed: Optional[bool] = None


@dataclass
class CliSecretSetOptions:
    description: Optional[str] = None
    #: ``None`` (default) keeps the owner of an existing secret, else shared; a scoped view forces its plugin's id.
    owner: Any = CLI_SECRET_ANY_OWNER
    managed: Optional[bool] = None


class ICliSecrets(Protocol):
    """The vault.  The ``*_sync`` members read the in-memory map the vault keeps current."""

    async def get(self, name: str) -> Optional[str]: ...

    def get_sync(self, name: str) -> Optional[str]: ...

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        """``secret://name`` gives the value, anything else gives itself."""
        ...

    def resolve_sync(self, value_or_reference: str) -> Optional[str]: ...

    async def describe(self, name: str) -> Optional[CliSecretInfo]: ...

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:
        """``{"items": [CliSecretInfo], "total": n}``."""
        ...

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo: ...

    async def delete(self, name: str) -> bool: ...

    def on_change(self, listener: Callable[[str, str], None]) -> Callable[[], None]:
        """``listener(name, change)`` with ``change`` ``set`` or ``deleted``; returns the function that removes it."""
        ...


class ICliSecretStore(abc.ABC):
    """Where the records are kept."""

    #: True when several copies of a server see the same records.
    shared: bool = False

    @abc.abstractmethod
    async def list(self) -> list[CliSecretRecord]: ...

    @abc.abstractmethod
    async def get(self, name: str) -> Optional[CliSecretRecord]: ...

    @abc.abstractmethod
    async def put(self, record: CliSecretRecord, expected_version: Optional[int] = None) -> None:
        """``expected_version``: the version the stored record must have now (0: it must not exist); else :class:`SecretConflictError`."""

    @abc.abstractmethod
    async def delete(self, name: str) -> bool: ...


class CliSecretError(Exception):
    """Why a vault call failed (``code`` is what the API answers with)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class SecretUnreadableError(CliSecretError):
    """A record that cannot be opened: its key is not known (``unknown_key``, ``kid`` says which) or it failed authentication (``tampered``)."""

    def __init__(self, reason: str, kid: str) -> None:
        super().__init__(
            reason,
            f"the secret needs the master key {kid}, which is not known" if reason == "unknown_key" else "the secret failed authentication",
        )
        self.reason = reason
        self.kid = kid


class SecretScopeError(CliSecretError):
    """A plugin's view of the vault wrote or deleted a secret that is not its own."""

    def __init__(self, name: str) -> None:
        super().__init__("scope", f"the secret {name} belongs to another plugin or is shared")


class SecretNoKeyError(CliSecretError):
    """The vault has no master key it may use: nothing can be written (code ``no_key``)."""

    def __init__(self, message: str = "the secrets vault has no master key: set QCLI_SECRETS_KEY") -> None:
        super().__init__("no_key", message)


class SecretConflictError(CliSecretError):
    """The stored record changed since it was read."""

    def __init__(self, name: str) -> None:
        super().__init__("conflict", f"the secret {name} was changed meanwhile")


class SecretValueError(CliSecretError):
    """A name or value the vault refuses (code ``invalid``)."""

    def __init__(self, message: str) -> None:
        super().__init__("invalid", message)


# --- redaction: values the server must never print ---------------------------------------------------------------------------------------------------

#: Values shorter than this are not registered (they would mask ordinary text).
_REDACT_MIN_LENGTH = 8
_redactions: dict[str, Any] = {"values": set(), "ordered": None}


def register_secret_redaction(value: Any) -> None:
    """Registers a value the server must never print (log lines, errors); values shorter than 8 characters are ignored."""
    if not isinstance(value, str) or len(value) < _REDACT_MIN_LENGTH:
        return
    if value in _redactions["values"]:
        return
    _redactions["values"].add(value)
    _redactions["ordered"] = None


def redact_secret_values(text: Any) -> Any:
    """``text`` with every registered value replaced by :data:`CLI_SECRET_MASK` (longest first); anything but text is returned as it is."""
    values = _redactions["values"]
    if not values or not isinstance(text, str) or text == "":
        return text
    ordered = _redactions["ordered"]
    if ordered is None:
        ordered = _redactions["ordered"] = sorted(values, key=len, reverse=True)
    out = text
    for value in ordered:
        if value in out:
            out = out.replace(value, CLI_SECRET_MASK)
    return out


def has_secret_redactions() -> bool:
    """Whether any value is registered (the logger skips its work when none is)."""
    return bool(_redactions["values"])


__all__ = [
    "CLI_SECRETS_SERVICE", "CLI_SECRET_REFERENCE_PREFIX", "CLI_SECRET_NAME_PATTERN", "CLI_SECRET_MAX_VALUE_BYTES", "CLI_SECRETS_CHANGED_EVENT", "CLI_SECRET_MASK",
    "CLI_SECRET_ANY_OWNER", "is_secret_reference", "secret_reference_name", "secret_reference", "CliSecretInfo", "CliSecretRecord", "CliSecretFilter",
    "CliSecretSetOptions", "ICliSecrets", "ICliSecretStore", "CliSecretError", "SecretUnreadableError", "SecretScopeError", "SecretNoKeyError",
    "SecretConflictError", "SecretValueError", "register_secret_redaction", "redact_secret_values", "has_secret_redactions",
]
