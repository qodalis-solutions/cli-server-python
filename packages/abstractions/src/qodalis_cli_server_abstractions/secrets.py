"""The secrets vault: encrypted values that settings, connections and plugins refer to by name.

Same contract and stored bytes as the Node and .NET servers (spec 2026-12-28 connections and secrets, section 1): envelope encryption with AES-256-GCM,
``secret://<name>`` references, a service every plugin gets scoped to itself (``context.secrets``)."""

from __future__ import annotations

import abc
import re
from dataclasses import dataclass, field as _field
from typing import Any, Awaitable, Callable, Optional, Protocol, Union

#: The core service id of the vault.
CLI_SECRETS_SERVICE = "secrets"
#: A value that starts with this refers to the secret named after it (``secret://db:password``).
CLI_SECRET_REFERENCE_PREFIX = "secret://"
#: A secret's name (``:`` separates namespaces; ``config:`` and ``connection:`` are reserved for managed secrets).
CLI_SECRET_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}\Z")
#: The longest value, in UTF-8 bytes.
CLI_SECRET_MAX_VALUE_BYTES = 65536
#: The longest sealed content of a certificate or a file secret, in UTF-8 bytes.
CLI_SECRET_MAX_LARGE_BYTES = 262144
#: What a name may hold between the ``/``s of a path.
CLI_SECRET_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}\Z")
#: At most this many segments and characters in a path name.
CLI_SECRET_MAX_SEGMENTS = 8
CLI_SECRET_MAX_PATH_LENGTH = 200
#: One-segment names the vault does not create: they are routes of the API (``GET /secrets/status``).
#: What a reference to a secret that is missing, hidden, not for the caller, not shareable or an environment record (``name@env``) answers to anyone who is not an
#: administrator: one message, so a reference tells nothing.
CLI_SECRET_REFERENCE_REFUSAL = "that secret does not exist or you may not use it"
CLI_SECRET_RESERVED_NAMES: tuple[str, ...] = ("status", "folders", "overview", "generate", "migrate", "rekey", "import", "export", "restore")
#: The words of the routes of the API: no new secret's name starts with one as its first segment (``folders/x``), nor is one a name by itself.
CLI_SECRET_RESERVED_FIRST_SEGMENTS: tuple[str, ...] = ("folders", "environments", "overview", "import", "export", "restore", "generate", "-")
#: The event that tells the other copies of a server a secret changed (``{ name, change, origin }``, never a value).
CLI_SECRETS_CHANGED_EVENT = "secrets:changed"
#: What a registered value is replaced with in log output.
CLI_SECRET_MASK = "\u2022\u2022\u2022\u2022"
#: What a secret holds: one text, or fields (``login``, ``keyvalue``, ``certificate``, ``file``), or a JSON document.
CLI_SECRET_TYPES: tuple[str, ...] = ("text", "login", "keyvalue", "json", "certificate", "file")
#: Where a secret stands against its expiry and rotation dates.
CLI_SECRET_STATUSES: tuple[str, ...] = ("ok", "due_soon", "overdue", "expired")
#: What an expired secret does: ``warn`` still resolves, ``block`` leaves it unresolved.
CLI_SECRET_ON_EXPIRY: tuple[str, ...] = ("warn", "block")


def is_valid_secret_name(name: Any) -> bool:
    """Whether a value is a secret name: a first-round name (:data:`CLI_SECRET_NAME_PATTERN`, ``:`` allowed, no ``/``) or a path of 1 to 8 segments of
    ``[A-Za-z0-9._-]`` (1 to 64 characters, never ``-``, ``.`` or ``..``), at most 200 characters."""
    if not isinstance(name, str) or name == "":
        return False
    if CLI_SECRET_NAME_PATTERN.match(name):
        return True
    if len(name) > CLI_SECRET_MAX_PATH_LENGTH:
        return False
    segments = name.split("/")
    if len(segments) > CLI_SECRET_MAX_SEGMENTS:
        return False
    return all(CLI_SECRET_SEGMENT_PATTERN.match(s) and s not in ("-", ".", "..") for s in segments)


def secret_folder_of(name: str) -> str:
    """The folder of a name: everything before its last ``/``, empty for a name without one."""
    at = name.rfind("/")
    return "" if at < 0 else name[:at]


def secret_leaf_of(name: str) -> str:
    """The last segment of a name."""
    return name[name.rfind("/") + 1:]


def is_secret_reference(value: Any) -> bool:
    """True for a string that starts with ``secret://``."""
    return isinstance(value, str) and value.startswith(CLI_SECRET_REFERENCE_PREFIX)


def secret_reference_name(reference: str) -> str:
    """The name in a reference: ``secret://a:b`` gives ``a:b`` (``secret://a/b#field`` gives ``a/b``)."""
    rest = reference[len(CLI_SECRET_REFERENCE_PREFIX):]
    at = rest.find("#")
    return rest if at < 0 else rest[:at]


def parse_secret_reference(text: Any) -> Optional[dict[str, str]]:
    """A reference taken apart: the name before the first ``#`` and, when there is one, the field after it (possibly empty).  ``None`` for text that is no reference."""
    if not is_secret_reference(text):
        return None
    rest = text[len(CLI_SECRET_REFERENCE_PREFIX):]
    at = rest.find("#")
    return {"name": rest} if at < 0 else {"name": rest[:at], "field": rest[at + 1:]}


def secret_reference(name: str) -> str:
    """The reference to a secret: ``a:b`` gives ``secret://a:b``."""
    return f"{CLI_SECRET_REFERENCE_PREFIX}{name}"


#: An environment's name (spec 1b.6): lower case letters, digits and ``-``, 1 to 32 characters.
CLI_SECRET_ENVIRONMENT_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}\Z")


def is_valid_secret_environment(env: Any) -> bool:
    """Whether a value is an environment name."""
    return isinstance(env, str) and CLI_SECRET_ENVIRONMENT_PATTERN.match(env) is not None


def secret_key(name: str, environment: Optional[str] = None) -> str:
    """The key a record is stored under: the name for the base, ``<name>@<environment>`` for the value of an environment (``@`` is no character of a name, so keys never collide)."""
    return f"{name}@{environment}" if environment else name


def split_secret_key(key: str) -> dict[str, str]:
    """A key taken apart: ``{"name": ...}`` and, for an environment record, ``"environment"``."""
    at = key.rfind("@")
    return {"name": key} if at < 0 else {"name": key[:at], "environment": key[at + 1:]}


#: Who a rule is for, and what a rule can give: ``use`` (resolve at run time), ``read`` (see it listed), ``reveal``, ``write``, ``admin`` (rules and deletion).
CLI_SECRET_SUBJECT_KINDS: tuple[str, ...] = ("user", "group", "plugin", "flow", "token")
CLI_SECRET_ACTIONS: tuple[str, ...] = ("use", "read", "reveal", "write", "admin")


#: The keys of a record in the order a new record is written (an existing one keeps the order of its file; a key it did not have is appended in this order).
_RECORD_ORDER = (
    "name", "environment", "owner", "managed", "createdAt", "updatedAt", "format", "type", "description", "expiresAt", "rotateEveryDays", "onExpiry", "version", "rotatedAt",
    "kid", "wrappedKey", "value", "fields", "certificate", "file", "versionBy", "versionComment", "history", "rules", "inherit",
)
#: What the info of a secret leaves out of its record.
_NOT_IN_INFO = frozenset({"wrappedKey", "value", "history", "format", "versionBy", "versionComment", "onExpiry", "rules", "inherit"})


@dataclass
class CliSecretInfo:
    """What is known of a secret without its value."""

    name: str
    #: ``None``: shared, anything may reference it; else the id of the plugin that owns it.
    owner: Optional[str]
    #: Created by the server for a setting or a connection field; removed with its owner record.
    managed: bool
    #: Grows with every change of the value.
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
    #: What it holds (first-round records are ``text``).
    type: str = "text"
    #: The names of its fields (a ``json`` secret: the top-level keys of an object); ``text`` has none.
    fields: list[str] = _field(default_factory=list)
    #: A certificate's public part, parsed when it was stored.
    certificate: Optional[dict[str, Any]] = None
    #: A file's name, type and size in bytes.
    file: Optional[dict[str, Any]] = None
    #: When the secret expires (a certificate's ``notAfter`` when it has none of its own is used for the status).
    expires_at: Optional[str] = None
    #: The secret is meant to change at least this often (1 to 3650 days).
    rotate_every_days: Optional[int] = None
    #: ``rotated_at`` plus ``rotate_every_days``.
    rotation_due_at: Optional[str] = None
    #: What an expired secret does: ``warn`` still resolves, ``block`` leaves it unresolved.
    on_expiry: str = "warn"
    #: Where it stands against its dates (``ok``, ``due_soon``, ``overdue``, ``expired``).
    status: str = "ok"
    #: The last time anything used it (from the usage counters, 90 days back).
    last_used_at: Optional[str] = None
    #: The environments that have a value of their own besides the base (a base record only).
    environments: Optional[list[str]] = None
    #: The environment this record is the value of (an environment record only; ``name`` is the secret's name).
    environment: Optional[str] = None
    #: True in a list of what an environment resolves: this row is the base value, the environment has none of its own.
    fallback: bool = False
    #: The id of the mount this secret comes from (an external backend, spec 1b.8); its value lives in memory only.
    mount: Optional[str] = None
    #: A mounted secret the server may not change in the backend (read-only mount or backend).
    mount_read_only: bool = False
    #: A mounted secret whose last refresh failed: the value shown is the last one read.
    stale: bool = False
    #: A mounted secret the backend no longer has (its local metadata is kept until removed).
    missing: bool = False
    #: The keys of the record this describes, in its order (the API answers in it).
    order: list[str] = _field(default_factory=list, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        """The API form: camelCase keys in the order of the record (``description``, ``certificate`` and ``file`` only when set)."""
        values: dict[str, Any] = {
            "name": self.name, "owner": self.owner, "managed": self.managed, "createdAt": self.created_at, "updatedAt": self.updated_at, "type": self.type,
            "version": self.version, "rotatedAt": self.rotated_at, "kid": self.kid, "fields": list(self.fields), "readable": self.readable,
        }
        if self.description is not None:
            values["description"] = self.description
        if self.certificate is not None:
            values["certificate"] = self.certificate
        if self.file is not None:
            values["file"] = self.file
        if self.rotate_every_days is not None:
            values["rotateEveryDays"] = self.rotate_every_days
        if self.environment is not None:
            values["environment"] = self.environment
        if self.mount is not None:
            values["mount"] = self.mount
            if self.missing:
                values["missing"] = True
            # A mounted secret's own dates are in its record: they keep the record's place
            if self.expires_at is not None and "expiresAt" in self.order:
                values["expiresAt"] = self.expires_at
        out: dict[str, Any] = {}
        for key in self.order or _RECORD_ORDER:
            if key in values and key not in _NOT_IN_INFO:
                out[key] = values[key]
        # An environment value shares the description of its secret: it follows the keys of its own record
        if "description" in values and "description" not in out:
            out["description"] = values["description"]
        for key in ("type", "fields", "readable"):
            if key not in out:
                out[key] = values[key]
        if self.mount is not None:
            if self.stale:
                out["stale"] = True
            if self.mount_read_only:
                out["mountReadOnly"] = True
        if self.environments is not None and self.environment is None:
            out["environments"] = list(self.environments)
        # After these: the dates the info derives, in the order the other servers append them
        if self.expires_at is not None:
            values["expiresAt"] = self.expires_at
        values["onExpiry"] = self.on_expiry
        values["status"] = self.status
        if self.rotation_due_at is not None:
            values["rotationDueAt"] = self.rotation_due_at
        if self.last_used_at is not None:
            values["lastUsedAt"] = self.last_used_at
        for key in values:
            if key not in out:
                out[key] = values[key]
        if self.fallback:
            out["fallback"] = True
        return out


@dataclass
class CliSecretRecord:
    """A secret as stored: the envelope, never the plain value.  A record of the first round has none of the optional members."""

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
    #: 2 once the record was written by the second round.
    format: Optional[int] = None
    type: Optional[str] = None
    fields: Optional[list[str]] = None
    certificate: Optional[dict[str, Any]] = None
    file: Optional[dict[str, Any]] = None
    #: Who made the current version, and the comment they gave.
    version_by: Optional[str] = None
    version_comment: Optional[str] = None
    #: The replaced versions, newest first: ``{ version, kid, wrappedKey, value, createdAt, createdBy?, comment?, fields }``.
    history: Optional[list[dict[str, Any]]] = None
    expires_at: Optional[str] = None
    rotate_every_days: Optional[int] = None
    #: ``block`` (``warn``, the default, is not stored).
    on_expiry: Optional[str] = None
    #: The environment this record is the value of (the base record has none); its key is ``<name>@<environment>``.
    environment: Optional[str] = None
    #: The access rules of the secret (a base record only; managed secrets take none): ``[{"subject": {"kind", "id"}, "actions": [...]}]``.
    rules: Optional[list[dict[str, Any]]] = None
    #: False: the rules of the folders above are ignored for this secret.
    inherit: Optional[bool] = None
    #: In memory only (never stored): the id of the mount a secret comes from, and whether the backend no longer has it.
    mount: Optional[str] = None
    missing: bool = False
    #: The keys of the stored record in their order, and the ones this version does not know (kept as they are).
    order: list[str] = _field(default_factory=list, repr=False, compare=False)
    extra: dict[str, Any] = _field(default_factory=dict, repr=False, compare=False)

    def to_json(self) -> dict[str, Any]:
        """The stored form: the keys of the other servers' records, in the order of the file the record was read from (new keys appended in the order a new record has)."""
        values: dict[str, Any] = {
            "name": self.name, "owner": self.owner, "managed": self.managed, "createdAt": self.created_at, "updatedAt": self.updated_at, "version": self.version,
            "rotatedAt": self.rotated_at, "kid": self.kid, "wrappedKey": self.wrapped_key, "value": self.value,
        }
        optional = {
            "format": self.format, "type": self.type, "description": self.description, "fields": self.fields, "certificate": self.certificate, "file": self.file,
            "expiresAt": self.expires_at, "rotateEveryDays": self.rotate_every_days, "onExpiry": self.on_expiry, "versionBy": self.version_by, "versionComment": self.version_comment, "history": self.history,
            "environment": self.environment, "rules": self.rules, "inherit": self.inherit,
        }
        values.update({k: v for k, v in optional.items() if v is not None})
        values.update(self.extra)
        out: dict[str, Any] = {}
        for key in self.order:
            if key in values:
                out[key] = values[key]
        for key in _RECORD_ORDER:
            if key in values and key not in out:
                out[key] = values[key]
        for key in values:
            if key not in out:
                out[key] = values[key]
        return out

    @staticmethod
    def from_json(data: Any) -> Optional["CliSecretRecord"]:
        """A record from its stored form; ``None`` when it is not one (no name)."""
        if not isinstance(data, dict) or not isinstance(data.get("name"), str):
            return None

        def text(key: str) -> Optional[str]:
            v = data.get(key)
            return v if isinstance(v, str) else None

        def obj(key: str) -> Optional[dict[str, Any]]:
            v = data.get(key)
            return dict(v) if isinstance(v, dict) else None

        fields = data.get("fields")
        history = data.get("history")
        known = {"name", "owner", "managed", "version", "createdAt", "updatedAt", "rotatedAt", "kid", "wrappedKey", "value", "description", "format", "type", "fields",
                 "certificate", "file", "versionBy", "versionComment", "history", "expiresAt", "rotateEveryDays", "onExpiry", "environment", "rules", "inherit"}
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
            description=text("description"),
            format=data["format"] if isinstance(data.get("format"), int) and not isinstance(data.get("format"), bool) else None,
            type=text("type"),
            fields=[f for f in fields if isinstance(f, str)] if isinstance(fields, list) else None,
            certificate=obj("certificate"),
            file=obj("file"),
            expires_at=text("expiresAt"),
            rotate_every_days=data["rotateEveryDays"] if isinstance(data.get("rotateEveryDays"), int) and not isinstance(data.get("rotateEveryDays"), bool) else None,
            on_expiry=text("onExpiry"),
            version_by=text("versionBy"),
            version_comment=text("versionComment"),
            environment=text("environment"),
            rules=[dict(r) for r in data["rules"] if isinstance(r, dict)] if isinstance(data.get("rules"), list) else None,
            inherit=data["inherit"] if isinstance(data.get("inherit"), bool) else None,
            history=[dict(h) for h in history if isinstance(h, dict)] if isinstance(history, list) else None,
            order=list(data.keys()),
            extra={k: v for k, v in data.items() if k not in known},
        )


@dataclass
class CliSecretVersionInfo:
    """One entry of a secret's version list: never a value."""

    version: int
    created_at: str
    current: bool
    fields: list[str]
    #: The names of the fields whose value differs from the version before it.
    changed_fields: list[str]
    readable: bool
    created_by: Optional[str] = None
    comment: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"version": self.version, "createdAt": self.created_at}
        if self.created_by:
            out["createdBy"] = self.created_by
        if self.comment:
            out["comment"] = self.comment
        out.update({"current": self.current, "fields": list(self.fields), "changedFields": list(self.changed_fields), "readable": self.readable})
        return out


#: ``CliSecretFilter.owner`` when the owner does not matter (``None`` means: shared secrets only).
CLI_SECRET_ANY_OWNER: Any = object()

#: A date setting of :class:`CliSecretSetOptions` that was not given (keep what the secret has); ``None`` removes it.
CLI_SECRET_UNSET: Any = object()


@dataclass
class CliSecretFilter:
    page: Optional[int] = None
    size: Optional[int] = None
    #: Case-insensitive text in the name or description.
    q: Optional[str] = None
    #: ``None``: shared secrets only; a plugin id: that plugin's; :data:`CLI_SECRET_ANY_OWNER` (default): any.
    owner: Any = CLI_SECRET_ANY_OWNER
    managed: Optional[bool] = None
    #: The folder and everything below it (a path as ``GET /secrets/folders`` gives it; ``""`` is the root; ``$settings`` and ``$connections`` the managed ones).
    folder: Optional[str] = None
    #: With ``folder``: only the secrets directly in it.
    direct: bool = False
    type: Optional[str] = None
    #: Only the secrets that cannot be read (``False``) or that can (``True``).
    readable: Optional[bool] = None
    #: Only the secrets in this state (see :data:`CLI_SECRET_STATUSES`).
    status: Optional[str] = None
    #: Only the secrets nothing used in the last 90 days.
    never_used: bool = False
    #: Lists the values of this environment (each with its own state) instead of the base values.
    environment: Optional[str] = None
    #: With ``environment``: every secret once, as this environment resolves it (its own value, else the base one marked ``fallback``).
    resolved: bool = False
    #: ``name`` (default), ``updatedAt``, ``lastUsedAt`` or ``expiresAt``.
    sort: Optional[str] = None
    #: ``asc`` (default) or ``desc``.
    dir: Optional[str] = None


@dataclass
class CliSecretSetOptions:
    description: Optional[str] = None
    #: ``None`` (default) keeps the owner of an existing secret, else shared; a scoped view forces its plugin's id.
    owner: Any = CLI_SECRET_ANY_OWNER
    managed: Optional[bool] = None
    #: Who makes the change and why: kept with the version.
    by: Optional[str] = None
    comment: Optional[str] = None
    #: When it expires; ``None`` removes the date, ``CLI_SECRET_UNSET`` (default) keeps it.
    expires_at: Any = CLI_SECRET_UNSET
    #: 1 to 3650; ``None`` removes it, ``CLI_SECRET_UNSET`` (default) keeps it.
    rotate_every_days: Any = CLI_SECRET_UNSET
    #: ``warn`` or ``block``; ``None`` keeps what the secret has.
    on_expiry: Optional[str] = None


@dataclass
class CliSecretPut(CliSecretSetOptions):
    """A write of a secret of any type: the value of a ``text`` secret, or the fields of the others (an update names the fields it changes, ``None`` removes one)."""

    type: Optional[str] = None
    value: Optional[str] = None
    fields: Optional[dict[str, Any]] = None
    #: The version the writer saw; another one is a :class:`SecretVersionConflictError`.
    expected_version: Optional[int] = None


class ICliSecrets(Protocol):
    """The vault.  The ``*_sync`` members read the in-memory map the vault keeps current."""

    async def get(self, name: str, field: Optional[str] = None) -> Optional[str]:
        """The value; ``field`` reads one field of a typed secret (without it: the text, a login's password, else the JSON text)."""
        ...

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]: ...

    async def resolve(self, value_or_reference: str) -> Optional[str]:
        """``secret://name`` (or ``secret://name#field``) gives the value, anything else gives itself."""
        ...

    def resolve_sync(self, value_or_reference: str) -> Optional[str]: ...

    async def describe(self, name: str) -> Optional[CliSecretInfo]: ...

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:
        """``{"items": [CliSecretInfo], "total": n}``."""
        ...

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo: ...

    async def put(self, name: str, put: CliSecretPut) -> CliSecretInfo:
        """Creates or changes a secret of any type; a metadata-only write (no value, no fields) makes no version."""
        ...

    async def delete(self, name: str) -> bool: ...

    async def versions(self, name: str, page: Optional[int] = None, size: Optional[int] = None) -> dict[str, Any]:
        """The versions, newest first (the current one first), paged: ``{"items": [CliSecretVersionInfo], "total": n}``."""
        ...

    async def reveal_version(self, name: str, version: int, field: Optional[str] = None) -> str:
        """The value (or one field) of a version."""
        ...

    async def restore(self, name: str, version: int, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        """Makes a new version with the value of an old one."""
        ...

    async def delete_version(self, name: str, version: int) -> None:
        """Removes a version from the history (not the current one)."""
        ...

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
    async def delete(self, name: str) -> bool:
        """By key: the name for a base record, ``<name>@<environment>`` for an environment one (see :func:`secret_key`)."""

    #: True when the store keeps folder records (rules and descriptions): :meth:`list_folders`, :meth:`put_folder`, :meth:`delete_folder`.
    folders_supported: bool = False

    async def list_folders(self) -> list[dict[str, Any]]:
        """The folder records ``{"path", "description"?, "rules", "inherit", "createdAt", "updatedAt"}``."""
        return []

    async def put_folder(self, folder: dict[str, Any]) -> None:
        raise NotImplementedError("this secrets store cannot keep folders")

    async def delete_folder(self, path: str) -> bool:
        raise NotImplementedError("this secrets store cannot keep folders")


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

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(code, message)


class SecretFieldsError(SecretValueError):
    """Fields the vault refuses, by field name (``fields`` never holds a value; the key ``fields`` is the set as a whole, ``$`` a json document)."""

    def __init__(self, fields: dict[str, str]) -> None:
        super().__init__("; ".join(f"{k}: {v}" for k, v in fields.items()) or "the fields are not valid")
        self.fields = fields


class SecretTooLargeError(SecretValueError):
    """The content is over the limit of its type (code ``too_large``)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, "too_large")


class SecretTypeChangeError(CliSecretError):
    """A secret's type cannot change (code ``type_change``)."""

    def __init__(self, name: str, from_type: str, to_type: str) -> None:
        super().__init__("type_change", f"the secret {name} is a {from_type} secret and cannot become a {to_type} secret")


class SecretVersionConflictError(CliSecretError):
    """The writer saw another version than the current one (code ``version_conflict``)."""

    def __init__(self, name: str, expected: int, actual: int) -> None:
        super().__init__("version_conflict", f"the secret {name} is at version {actual}, not {expected}")


class SecretForbiddenError(CliSecretError):
    """The rules give the caller no right to do this (code ``forbidden``; a secret the caller may not read answers ``not_found``)."""

    def __init__(self, message: str) -> None:
        super().__init__("forbidden", message)


class SecretNotFoundError(CliSecretError):
    """A secret, a version or a field that does not exist (code ``not_found``)."""

    def __init__(self, message: str) -> None:
        super().__init__("not_found", message)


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
    "CLI_SECRETS_SERVICE", "CLI_SECRET_REFERENCE_PREFIX", "CLI_SECRET_NAME_PATTERN", "CLI_SECRET_MAX_VALUE_BYTES", "CLI_SECRET_MAX_LARGE_BYTES",
    "CLI_SECRET_ENVIRONMENT_PATTERN", "CLI_SECRET_SUBJECT_KINDS", "CLI_SECRET_ACTIONS", "is_valid_secret_environment", "secret_key", "split_secret_key",
    "SecretForbiddenError", "CLI_SECRET_SEGMENT_PATTERN", "CLI_SECRET_MAX_SEGMENTS", "CLI_SECRET_MAX_PATH_LENGTH", "CLI_SECRET_RESERVED_NAMES", "CLI_SECRET_RESERVED_FIRST_SEGMENTS", "CLI_SECRET_REFERENCE_REFUSAL", "CLI_SECRET_TYPES", "CLI_SECRET_STATUSES",
    "CLI_SECRETS_CHANGED_EVENT", "CLI_SECRET_MASK", "CLI_SECRET_ANY_OWNER", "CLI_SECRET_UNSET", "CLI_SECRET_ON_EXPIRY", "is_valid_secret_name", "secret_folder_of", "secret_leaf_of", "is_secret_reference",
    "secret_reference_name", "parse_secret_reference", "secret_reference", "CliSecretInfo", "CliSecretRecord", "CliSecretVersionInfo", "CliSecretFilter",
    "CliSecretSetOptions", "CliSecretPut", "ICliSecrets", "ICliSecretStore", "CliSecretError", "SecretUnreadableError", "SecretScopeError", "SecretNoKeyError",
    "SecretConflictError", "SecretValueError", "SecretFieldsError", "SecretTooLargeError", "SecretTypeChangeError", "SecretVersionConflictError",
    "SecretNotFoundError", "register_secret_redaction", "redact_secret_values", "has_secret_redactions",
]
