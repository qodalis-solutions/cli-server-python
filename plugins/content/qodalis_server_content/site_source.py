"""The data source ``content`` for the site plugin, shared as the service ``site.sources:content``: one collection, ``articles``, the public
articles newest first (key ``slug``).  The shapes are the ones of ``SiteDataSource`` of ``qodalis_server_abstractions``, written here as plain
dicts so this plugin does not depend on the site plugin."""

from __future__ import annotations

from typing import Any, Optional

from .common import ContentError, iso

Record = dict[str, Any]

#: The event the site plugin listens to (the name is ``SITE_DATA_CHANGED_EVENT`` of the abstractions; written out so this plugin needs nothing from the site plugin).
SITE_DATA_CHANGED = "site:data-changed"
#: The service name the source is shared under.
CONTENT_SITE_SOURCE_SERVICE = "site.sources:content"

_FIELDS = [
    ("title", "Title", "text"),
    ("slug", "Slug", "text"),
    ("excerpt", "Excerpt", "longtext"),
    ("body", "Body", "markdown"),
    ("coverUrl", "Cover image", "image"),
    ("publishedAt", "Published", "date"),
    ("authors", "Authors", "list"),
    ("categories", "Categories", "list"),
    ("tags", "Tags", "list"),
    ("language", "Language", "text"),
    ("sourceUrl", "Source address", "url"),
]


def _row(a: Record, category_names: dict[str, str]) -> Record:
    """The row of an article: category names, not ids."""
    return {
        "title": a.get("title"),
        "slug": a.get("slug"),
        "excerpt": a.get("excerpt"),
        "body": a.get("body"),
        "coverUrl": a.get("coverUrl"),
        "publishedAt": iso(a.get("publishedAt")),
        "authors": list(a.get("authors") or []),
        "categories": [category_names[i] for i in (a.get("categories") or []) if category_names.get(i)],
        "tags": list(a.get("tags") or []),
        "language": a.get("language"),
        "sourceUrl": a.get("sourceUrl"),
    }


class ContentSiteSource:
    id = "content"
    label = "Content"

    def __init__(self, service: Any) -> None:
        self._service = service

    async def _category_names(self) -> dict[str, str]:
        return {c["id"]: c["name"] for c in await self._service.store.list_categories()}

    async def collections(self) -> list[Record]:
        return [{"id": "articles", "label": "Articles", "keyField": "slug", "fields": [{"name": n, "label": l, "type": t} for n, l, t in _FIELDS]}]

    async def rows(self, collection: str, limit: int) -> list[Record]:
        if collection != "articles":
            return []
        items = await self._service.feed_articles(None, None, max(1, limit))
        names = await self._category_names()
        return [_row(a, names) for a in items]

    async def get(self, collection: str, key: str) -> Optional[Record]:
        if collection != "articles":
            return None
        try:
            # An old slug is not the article: it answers no row (404).  The site serves a redirect from its own list first (a manual redirect from the old
            # address works); nothing creates one automatically
            article = await self._service.public_article(key)
            if article is None:
                return None
            return _row(article, await self._category_names())
        except ContentError as err:
            # Only "not found" is a missing row; any other failure (the database is down) propagates, so the site answers 503 and never caches a 404 for it
            if err.status == 404:
                return None
            raise


def create_content_site_source(service: Any) -> ContentSiteSource:
    return ContentSiteSource(service)
