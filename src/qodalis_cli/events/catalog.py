"""The event catalog (plugin service ``events.catalog``): what the core and the plugins publish."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from qodalis_cli_server_abstractions import CliEventDeclaration
from ..paging import matches

#: The plugin service name of the catalog (``builder.plugin_services``).
EVENTS_CATALOG_SERVICE = "events.catalog"


@dataclass(frozen=True)
class CliCatalogEntry:
    """A declaration and the source (a plugin id, ``core``) that declared it."""

    declaration: CliEventDeclaration
    source: str

    @property
    def type(self) -> str:
        return self.declaration.type

    @property
    def description(self) -> str:
        return self.declaration.description

    @property
    def group(self) -> str:
        return self.declaration.group

    @property
    def permission(self) -> Optional[str]:
        return self.declaration.permission

    @property
    def publishable(self) -> bool:
        return self.declaration.publishable is True

    @property
    def schema(self) -> Optional[dict[str, Any]]:
        return self.declaration.schema

    @property
    def sample(self) -> Optional[dict[str, Any]]:
        return self.declaration.sample

    def to_dict(self) -> dict[str, Any]:
        """``{type, description, group, source, permission?, schema?, sample?}`` (the optional keys when set)."""
        out: dict[str, Any] = {
            "type": self.type, "description": self.description, "group": self.group, "source": self.source,
        }
        for key in ("permission", "schema", "sample"):
            value = getattr(self.declaration, key)
            if value is not None:
                out[key] = value
        return out


def _declaration_of(entry: Any, source: str) -> CliEventDeclaration:
    if isinstance(entry, CliEventDeclaration):
        declaration = entry
    elif isinstance(entry, dict):
        declaration = CliEventDeclaration(
            type=entry.get("type"), description=entry.get("description", ""), group=entry.get("group", ""),
            permission=entry.get("permission"), schema=entry.get("schema"), sample=entry.get("sample"), publishable=entry.get("publishable") is True,
        )
    else:
        raise ValueError(f"invalid event declaration from {source}")
    if not isinstance(declaration.type, str) or not declaration.type:
        raise ValueError(f"invalid event declaration from {source}")
    return declaration


class CliEventCatalog:
    """The event types the core and the plugins publish.  A type has one source: declaring it again from the same source
    is ignored (a plugin mounted twice), from another source raises ``ValueError``."""

    def __init__(self) -> None:
        self._entries: dict[str, CliCatalogEntry] = {}

    def add(self, source: str, entries: Iterable[Any]) -> None:
        """Declares the events of ``source`` (a plugin id, ``core`` for the server itself).  Nothing is added when one entry fails."""
        fresh: list[CliCatalogEntry] = []
        for entry in entries:
            declaration = _declaration_of(entry, source)
            known = self._entries.get(declaration.type)
            if known is not None and known.source != source:
                raise ValueError(f"event type {declaration.type} is declared by both {known.source} and {source}")
            if known is None:
                fresh.append(CliCatalogEntry(declaration, source))
        for entry in fresh:
            self._entries[entry.type] = entry

    def all(self) -> list[CliCatalogEntry]:
        """Every declaration, sorted by type."""
        return sorted(self._entries.values(), key=lambda e: e.type)

    def find(self, type: str) -> Optional[CliCatalogEntry]:  # noqa: A002 - the spec's name
        return self._entries.get(type)

    def search(self, q: Any = None) -> list[CliCatalogEntry]:
        """The declarations whose type or description contains ``q`` (case-insensitive), sorted by type."""
        text = q if isinstance(q, str) else None
        return [e for e in self.all() if matches(text, e.type, e.description)]
