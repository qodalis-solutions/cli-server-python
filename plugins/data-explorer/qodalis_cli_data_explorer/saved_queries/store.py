"""The saved queries of the data explorer and the store that keeps them.  The store holds records; the service
(``service.py``) decides who may see and change what.  A store gets the caller's precomputed visibility with every list,
so a database store can filter and page in SQL."""

from __future__ import annotations

import abc
import copy
from dataclasses import dataclass, field
from typing import Any, Literal, Optional


@dataclass
class SavedQuery:
    """A saved query as the API answers it."""

    id: str
    name: str
    description: str
    #: The source it is for, or ``None`` for any source of its ``language``.
    source: Optional[str]
    language: str
    query: str
    shared: bool
    owner_id: str
    owner_name: str
    #: ISO 8601.
    created_at: str
    #: ISO 8601.
    updated_at: str
    #: Starts at 1 and grows by 1 with every update.
    version: int
    parameters: Optional[dict[str, Any]] = None

    def to_wire(self) -> dict[str, Any]:
        """The record as the API sends it (camelCase; ``parameters`` only when the query has any)."""
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "language": self.language,
            "query": self.query,
        }
        if self.parameters:
            out["parameters"] = self.parameters
        out.update({
            "shared": self.shared,
            "ownerId": self.owner_id,
            "ownerName": self.owner_name,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "version": self.version,
        })
        return out


@dataclass
class SavedQueryInput:
    """What a person writes: the fields of a saved query they can change."""

    name: str
    description: str
    source: Optional[str]
    language: str
    query: str
    shared: bool
    parameters: Optional[dict[str, Any]] = None


@dataclass
class SavedQueryOwner:
    """Who owns a query."""

    id: str
    name: str


@dataclass
class SavedQueryVisibility:
    """Which queries a caller may see (computed by the service from the caller's permissions and the sources)."""

    #: The caller; their own queries are always visible.
    user_id: str
    #: The caller holds ``data:manage`` (or the server is open).
    manage: bool
    #: Names of the sources the caller may use.
    sources: list[str] = field(default_factory=list)
    #: Names of every registered source (a shared query of another source is an orphan).
    known_sources: list[str] = field(default_factory=list)
    #: Languages of the sources the caller may use.
    languages: list[str] = field(default_factory=list)


SavedQueryScope = Literal["mine", "shared", "all"]


@dataclass
class SavedQueryFilter(SavedQueryVisibility):
    """A list request: the visibility plus the client's narrowing and paging."""

    #: Only queries for this source plus the any-source ones of ``source_language``.
    source: Optional[str] = None
    source_language: Optional[str] = None
    #: Case-insensitive substring of the name or description.
    q: Optional[str] = None
    scope: str = "all"
    #: 1-based.
    page: int = 1
    size: int = 20


@dataclass
class SavedQueryUpdate:
    """The outcome of an update: ``ok`` with the stored ``query``, or ``reason`` ``missing`` or ``conflict`` (with the
    ``current`` record)."""

    ok: bool
    query: Optional[SavedQuery] = None
    reason: Optional[str] = None
    current: Optional[SavedQuery] = None


class DataExplorerSavedQueryStore(abc.ABC):
    """Where saved queries are kept: memory, a JSON file or a database."""

    #: ``memory``, ``json`` or ``database``.
    kind: str = "memory"

    async def ready(self) -> None:
        """Resolves once the store is usable (the file is read, the table exists)."""
        return None

    @abc.abstractmethod
    async def list(self, filter: SavedQueryFilter) -> tuple[list[SavedQuery], int]:
        """The queries the filter lets through, ordered by name (case-insensitive), then ``updated_at`` descending, one
        page, and the total."""

    @abc.abstractmethod
    async def get(self, id: str) -> Optional[SavedQuery]:
        """The stored record, whoever may see it (the service decides)."""

    @abc.abstractmethod
    async def create(self, input: SavedQueryInput, owner: SavedQueryOwner) -> SavedQuery:
        """Stores a new query: a new id, version 1, both times now."""

    @abc.abstractmethod
    async def update(self, id: str, input: SavedQueryInput, expected_version: int) -> SavedQueryUpdate:
        """Replaces the input's fields when the stored version is ``expected_version`` (atomic: of two updates with the
        same version exactly one wins).  The owner and creation time stay; the version grows by 1."""

    @abc.abstractmethod
    async def delete(self, id: str) -> bool:
        """``True`` when the query existed."""

    @abc.abstractmethod
    async def count_by_owner(self, owner_id: str) -> int:
        """How many queries the owner has."""


def shared_visible(record: Any, v: SavedQueryVisibility) -> bool:
    """Whether a shared query is visible to the caller by its source or language."""
    if not record.shared:
        return False
    if record.source is None:
        return record.language in v.languages
    return record.source in v.sources or (v.manage and record.source not in v.known_sources)


def visible_to(record: SavedQuery, v: SavedQueryVisibility) -> bool:
    """Whether the caller may see the query at all."""
    return record.owner_id == v.user_id or shared_visible(record, v)


def matches_filter(record: SavedQuery, f: SavedQueryFilter) -> bool:
    """Whether a record passes a list filter (the rule the database store writes in SQL)."""
    own = record.owner_id == f.user_id
    if f.scope == "mine":
        if not own:
            return False
    elif f.scope == "shared":
        if not (record.shared and (own or shared_visible(record, f))):
            return False
    elif not (own or shared_visible(record, f)):
        return False
    if f.source is not None and not (
        record.source == f.source or (record.source is None and f.source_language is not None and record.language == f.source_language)
    ):
        return False
    if f.q:
        needle = f.q.lower()
        if needle not in record.name.lower() and needle not in record.description.lower():
            return False
    return True


def compare_key(record: SavedQuery) -> tuple[Any, ...]:
    """The list order: name (case-insensitive), then the last change first, then the id (a stable tie break)."""
    return (record.name.lower(), _Reversed(record.updated_at), record.id)


class _Reversed:
    """Sorts in the opposite order of its value (for ``updated_at`` descending inside one sort key)."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __lt__(self, other: "_Reversed") -> bool:
        return self.value > other.value

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Reversed) and self.value == other.value


def copy_query(q: SavedQuery) -> SavedQuery:
    """A copy a caller may keep (stores never hand out their own objects)."""
    return SavedQuery(**{**q.__dict__, "parameters": copy.deepcopy(q.parameters) if q.parameters else None})
