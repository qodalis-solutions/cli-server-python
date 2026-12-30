"""Data for the site builder: a plugin offers rows to sites by sharing a :class:`SiteDataSource` under the service name
``site.sources:<id>`` (see :func:`site_source_service`).  The site plugin looks the sources up when it needs them, so load order does not
matter, and a plugin that offers a source depends only on this package, not on the site plugin."""

from __future__ import annotations

import re
from typing import Any, Literal, Optional, Protocol, TypedDict, Union

#: A service name starts with this: ``site.sources:<id>``.
SITE_SOURCES_PREFIX = "site.sources:"


def site_source_service(id: str) -> str:
    """The service name a source with this id is shared under."""
    return f"{SITE_SOURCES_PREFIX}{id}"


#: A source tells the site plugin its rows changed by publishing this event (``{source, collection?}``): the plugin drops its row cache.
SITE_DATA_CHANGED_EVENT = "site:data-changed"

#: The ids: a source ``[a-z][a-z0-9-]{0,31}``, a collection ``[a-z0-9][a-z0-9-]{0,63}``, a field ``[A-Za-z][A-Za-z0-9_]{0,63}``.  ASCII only,
#: matched whole (``fullmatch``: no ``$`` that accepts a trailing newline).
SITE_SOURCE_ID_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
SITE_COLLECTION_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
SITE_FIELD_NAME_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
#: What a row key may be (it is a path segment of an item page).
SITE_KEY_PATTERN = re.compile(r"[A-Za-z0-9._~-]{1,200}", re.ASCII)

SiteFieldType = Literal["text", "longtext", "markdown", "number", "boolean", "date", "url", "image", "list"]


class SiteCollectionField(TypedDict):
    name: str
    label: str
    type: SiteFieldType


class SiteCollection(TypedDict, total=False):
    id: str
    label: str
    #: The field that identifies a row; needed for item pages.  Its values match :data:`SITE_KEY_PATTERN`.
    keyField: str
    #: The fields a site may show: every other field of the source stays private.
    fields: list[SiteCollectionField]


#: A row: a value fits its field's type or is None (the site plugin treats a value that does not fit as None).
SiteRow = dict[str, Union[str, int, float, bool, list[str], None]]


class SiteDataSource(Protocol):
    """What a plugin shares as ``site.sources:<id>``."""

    #: ``[a-z][a-z0-9-]{0,31}``; the same as in the service name.
    id: str
    label: str

    async def collections(self) -> list[SiteCollection]: ...

    async def rows(self, collection: str, limit: int) -> list[SiteRow]:
        """At most ``limit`` rows, in the source's own order."""
        ...

    # Optional: ``async def get(self, collection, key) -> Optional[SiteRow]``: one row by key; without it the site plugin looks for the row
    # whose key field matches among ``rows``.


__all__ = [
    "SITE_SOURCES_PREFIX", "site_source_service", "SITE_DATA_CHANGED_EVENT", "SITE_SOURCE_ID_PATTERN", "SITE_COLLECTION_ID_PATTERN",
    "SITE_FIELD_NAME_PATTERN", "SITE_KEY_PATTERN", "SiteFieldType", "SiteCollectionField", "SiteCollection", "SiteRow", "SiteDataSource",
]
