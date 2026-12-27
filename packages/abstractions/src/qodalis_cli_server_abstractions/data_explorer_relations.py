"""The relations and access contract of the data explorer: the objects of a source with the foreign keys among them (for a
diagram), and who the source connects as with what that account may do.  A provider answers both from its own catalog; the
server filters, limits, masks, pages and hides what the caller may not see."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, TypeVar

from .data_explorer_scrub import scrub_secrets
from .data_explorer_types import DataExplorerObject

T = TypeVar("T")

#: The most objects one relations answer holds, and the default when a request names none.
RELATIONS_DEFAULT_LIMIT = 200
RELATIONS_MAX_LIMIT = 500

#: The most fields one object of a relations answer lists; the rest is counted in ``more_fields``.
RELATIONS_MAX_FIELDS = 60

#: The most objects the server examines for one access answer.
ACCESS_MAX_OBJECTS = 1000


@dataclass
class DataExplorerRelationsRequest:
    """What the server asks of ``list_relations_async``: the namespace and search text the answer is narrowed by."""

    #: Only objects of this schema or database.
    namespace: str | None = None
    #: Case-insensitive text the object's name contains.
    q: str | None = None


@dataclass
class DataExplorerRelationField:
    """A field of an object in a relations answer."""

    name: str
    type: str
    key: Literal["primary", "unique", "foreign"] | None = None
    nullable: bool | None = None


@dataclass
class DataExplorerRelationObject:
    """An object (a table or view) of a relations answer, named as ``/objects`` names it."""

    name: str
    type: str
    fields: list[DataExplorerRelationField] = field(default_factory=list)
    namespace: str | None = None
    #: The name to show; the server fills it in when a provider leaves it out.
    label: str | None = None
    #: How many more fields the object has than ``fields`` lists.
    more_fields: int | None = None


@dataclass
class DataExplorerRelationEnd:
    """One end of a relation: an object and its fields, in key order."""

    object: str
    fields: list[str] = field(default_factory=list)


@dataclass
class DataExplorerRelation:
    """A foreign key: ``from_`` (``from`` on the wire) references ``to``.  Composite keys keep their fields in constraint order."""

    from_: DataExplorerRelationEnd
    to: DataExplorerRelationEnd
    name: str | None = None
    #: The rule, lower case: ``no action``, ``restrict``, ``cascade``, ``set null``, ``set default``.
    on_delete: str | None = None
    on_update: str | None = None


@dataclass
class DataExplorerRelationsResult:
    """What a provider answers: its objects and every relation among them (the server filters and limits them)."""

    objects: list[DataExplorerRelationObject] = field(default_factory=list)
    relations: list[DataExplorerRelation] = field(default_factory=list)


@dataclass
class DataExplorerRelations:
    """``GET /relations``."""

    source: str
    truncated: bool
    objects: list[DataExplorerRelationObject] = field(default_factory=list)
    relations: list[DataExplorerRelation] = field(default_factory=list)
    #: The objects that matched ``allowed_objects``, ``namespace`` and ``q``, before ``limit`` cut the list.
    total: int = 0


#: How much of the objects an account may do something with.
DataExplorerAccessLevel = Literal["all", "some", "none", "unknown"]

#: Whether the account may do one thing.
DataExplorerAccessFlag = Literal["yes", "no", "unknown"]


@dataclass
class DataExplorerAccessSummary:
    """What the account may do, in four words."""

    read: DataExplorerAccessLevel = "unknown"
    write: DataExplorerAccessLevel = "unknown"
    ddl: DataExplorerAccessFlag = "unknown"
    admin: DataExplorerAccessFlag = "unknown"


@dataclass
class DataExplorerAccessObject:
    """The effective privileges of the account on one object (lower-case verbs: select, insert, update, delete, ...)."""

    object: str
    privileges: list[str] = field(default_factory=list)
    namespace: str | None = None


@dataclass
class DataExplorerAccessRequest:
    """What a provider receives for ``describe_access_async``."""

    #: The objects the source lists for the caller (after ``allowed_objects``), at most :data:`ACCESS_MAX_OBJECTS`.  A callable,
    #: so a provider that needs none (Redis, or one that reads its own catalog) does not make the server list them.
    objects: Callable[[], Awaitable[list[DataExplorerObject]]]
    #: Whether ``allowed_objects`` allows an object (an object with ``name`` and ``namespace``; always true when the source
    #: sets none), for a provider that enumerates objects itself.
    allowed: Callable[[Any], bool]


@dataclass
class DataExplorerAccessAccount:
    """Who the source connects as."""

    name: str
    host: str | None = None
    database: str | None = None
    superuser: bool | None = None


@dataclass
class DataExplorerAccessServer:
    """The server's product and version."""

    product: str
    version: str


@dataclass
class DataExplorerAccessResult:
    """What a provider answers; the server filters, pages and hides what the caller may not see."""

    account: DataExplorerAccessAccount
    server: DataExplorerAccessServer
    summary: DataExplorerAccessSummary
    objects: list[DataExplorerAccessObject] = field(default_factory=list)
    roles: list[str] | None = None
    #: The engine's own statements or documents, verbatim.
    grants: list[str] | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class DataExplorerAccessObjects:
    """The paged per-object list of ``GET /access``."""

    items: list[DataExplorerAccessObject] = field(default_factory=list)
    total: int = 0


@dataclass
class DataExplorerAccess:
    """``GET /access``."""

    source: str
    account: DataExplorerAccessAccount
    server: DataExplorerAccessServer
    #: The source's own ``read_only``, repeated so a page can show both layers.
    read_only_source: bool
    summary: DataExplorerAccessSummary
    objects: DataExplorerAccessObjects
    roles: list[str] | None = None
    grants: list[str] | None = None
    notes: list[str] = field(default_factory=list)
    #: ``True`` when roles or grants exist but were left out because the caller lacks ``data:manage``; ``None`` otherwise.
    grants_hidden: bool | None = None


def referential_rule_of(rule: Any) -> str | None:
    """A foreign key rule as text, lower case with spaces: ``SET_NULL`` and ``SET NULL`` become ``set null``."""
    if rule is None:
        return None
    text = str(rule).strip().lower().replace("_", " ")
    return text or None


_WRITE_VERBS = ("insert", "update", "delete")


def _level_of(count: int, total: int, empty: str) -> str:
    if total == 0:
        return empty
    if count == total:
        return "all"
    return "some" if count > 0 else "none"


def access_levels_of(
    objects: list[DataExplorerAccessObject],
    empty: dict[str, str] | None = None,
) -> dict[str, str]:
    """The read and write words of a summary from the per-object privileges: ``read`` is ``all`` when every object has
    ``select``, ``some`` when some has, ``none`` when none has; ``write`` is ``all`` when every object has ``insert``,
    ``update`` and ``delete``, ``some`` when some object has at least one of them.  Without objects the answer is ``empty``
    (``unknown`` unless the provider knows better, for example a superuser)."""
    fallback = empty or {"read": "unknown", "write": "unknown"}
    total = len(objects)
    reads = sum(1 for o in objects if "select" in o.privileges)
    some_writes = sum(1 for o in objects if any(v in o.privileges for v in _WRITE_VERBS))
    all_writes = sum(1 for o in objects if all(v in o.privileges for v in _WRITE_VERBS))
    if total == 0:
        write = fallback["write"]
    elif all_writes == total:
        write = "all"
    else:
        write = "some" if some_writes > 0 else "none"
    return {"read": _level_of(reads, total, fallback["read"]), "write": write}


async def attempt_access(notes: list[str], what: str, signal: Any, call: Callable[[], Awaitable[T]]) -> T | None:
    """Runs one catalog call of an access report.  A failure becomes a note and ``None`` (the report then says ``unknown`` for
    what the call would have told), except when the operation was cancelled or timed out: that is raised again, so the server
    answers ``cancelled`` or ``timeout``."""
    try:
        return await call()
    except Exception as error:  # noqa: BLE001 - becomes a note
        if signal is not None and signal.is_set():
            raise
        notes.append(f"Could not read {what}: {scrub_secrets(str(error) or type(error).__name__)}")
        return None
