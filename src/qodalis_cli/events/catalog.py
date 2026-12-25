"""The event catalog (plugin service ``events.catalog``): what the core and the plugins publish, and who may receive it."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Optional

from qodalis_cli_server_abstractions import CliEventDeclaration
from qodalis_cli_server_abstractions.events import (
    CliNormalizedDeclaration,
    normalize_event_audience,
    schema_from_sample,
    typed_schema,
)
from ..paging import matches

logger = logging.getLogger(__name__)

#: The plugin service name of the catalog (``builder.plugin_services``).
EVENTS_CATALOG_SERVICE = "events.catalog"


@dataclass(frozen=True)
class CliCatalogEntry:
    """A declaration as the catalog keeps it (the audience is always a spec, the schema is there unless the type is internal) and the source
    (a plugin id, ``core``, ``custom``) that declared it."""

    declaration: CliNormalizedDeclaration
    source: str
    custom: bool = False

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
    def audience(self) -> Any:
        return self.declaration.audience

    @property
    def permission(self) -> Optional[str]:
        a = self.declaration.audience
        return a.get("permission") if isinstance(a, dict) else None

    @property
    def publishable(self) -> bool:
        return self.declaration.publishable is True

    @property
    def schema(self) -> Optional[dict[str, Any]]:
        return self.declaration.schema

    @property
    def sample(self) -> Optional[dict[str, Any]]:
        return self.declaration.sample

    @property
    def local(self) -> bool:
        return self.declaration.local is True

    @property
    def history(self) -> bool:
        return self.declaration.history is not False

    @property
    def triggers(self) -> bool:
        t = self.declaration.triggers
        return t if t is not None else not self.local

    def to_dict(self) -> dict[str, Any]:
        """``{type, description, group, source, audience, schema?, sample?, local?, triggers?, publishable?, custom?}`` (the optional keys when set)."""
        d = self.declaration
        out: dict[str, Any] = {"type": d.type, "description": d.description, "group": d.group, "source": self.source, "audience": d.audience}
        if d.schema is not None:
            out["schema"] = d.schema
        if d.sample is not None:
            out["sample"] = d.sample
        if d.local:
            out["local"] = True
        if d.triggers is False:
            out["triggers"] = False
        if d.publishable:
            out["publishable"] = True
        if self.custom:
            out["custom"] = True
        return out


def _declaration_of(entry: Any, source: str) -> CliEventDeclaration:
    if isinstance(entry, CliEventDeclaration):
        declaration = entry
    elif isinstance(entry, dict):
        declaration = CliEventDeclaration(
            type=entry.get("type"), description=entry.get("description", ""), group=entry.get("group", ""),
            permission=entry.get("permission"), schema=entry.get("schema"), sample=entry.get("sample"), publishable=entry.get("publishable") is True,
            audience=entry.get("audience"), history=entry.get("history") is not False, local=entry.get("local"), triggers=entry.get("triggers"),
        )
    else:
        raise ValueError(f"invalid event declaration from {source}")
    if not isinstance(declaration.type, str) or not declaration.type:
        raise ValueError(f"invalid event declaration from {source}")
    return declaration


class CliEventCatalog:
    """The event types the core and the plugins publish.  A type has one source: declaring it again from the same source
    is ignored (a plugin mounted twice), from another source raises ``ValueError``."""

    def __init__(self, warn: Optional[Callable[[str], None]] = None) -> None:
        self._entries: dict[str, CliCatalogEntry] = {}
        self._warned: set[str] = set()
        self._warn = warn or (lambda message: logger.warning("%s", message))

    def remove(self, type: str) -> None:  # noqa: A002
        """Removes a type (a custom one)."""
        self._entries.pop(type, None)

    def add(self, source: str, entries: Iterable[Any], *, custom: bool = False) -> None:
        """Declares the events of ``source`` (a plugin id, ``core`` for the server itself).  Nothing is added when one entry fails."""
        fresh: list[CliCatalogEntry] = []
        for entry in entries:
            declaration = _declaration_of(entry, source)
            known = self._entries.get(declaration.type)
            if known is not None and known.source != source:
                raise ValueError(f"event type {declaration.type} is declared by both {known.source} and {source}")
            if known is not None:
                continue
            audience, deprecated = normalize_event_audience(declaration)
            if deprecated and source not in self._warned:
                self._warned.add(source)
                shown = audience if isinstance(audience, str) else json.dumps(audience)
                self._warn(
                    f"the event declarations of {source} use the old form (permission, or no audience): write audience: 'internal' | 'authenticated' | "
                    f"{{ permission }} | {{ user: true }}; {declaration.type} is {shown}"
                )
            # An internal type has no data on the wire; any other without a schema gets the fields of its sample
            if declaration.schema:
                schema = typed_schema(declaration.schema, declaration.sample)
            elif audience == "internal":
                schema = None
            else:
                schema = schema_from_sample(declaration.sample)
            if not declaration.schema and audience != "internal" and f"schema:{source}" not in self._warned:
                self._warned.add(f"schema:{source}")
                self._warn(f"{source} declares {declaration.type} without a schema: only the keys of its sample leave the server; write a schema")
            fresh.append(CliCatalogEntry(
                CliNormalizedDeclaration(
                    type=declaration.type, description=declaration.description, group=declaration.group, audience=audience,
                    history=declaration.history is not False, local=declaration.local, triggers=declaration.triggers,
                    publishable=declaration.publishable is True, schema=schema, sample=declaration.sample,
                ),
                source, custom,
            ))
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


class CliEventCatalogReader:
    """The catalog as plugins see it (the service ``events.catalog``): they read it, only the host declares and removes types (contract 23)."""

    def __init__(self, catalog: CliEventCatalog) -> None:
        self.__catalog = catalog

    def all(self) -> list[CliCatalogEntry]:
        return self.__catalog.all()

    def find(self, type: str) -> Optional[CliCatalogEntry]:  # noqa: A002
        return self.__catalog.find(type)

    def search(self, q: Any = None) -> list[CliCatalogEntry]:
        return self.__catalog.search(q)
