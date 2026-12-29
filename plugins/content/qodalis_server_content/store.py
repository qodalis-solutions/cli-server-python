"""The content store contract: articles with their slugs, categories, tags, terms and revisions, categories, sources,
comments with reports, and the moderation settings.  Records are plain dicts with the API's camelCase keys (times as
``datetime``); :class:`MemoryContentStore` and :class:`SqlContentStore` implement it."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

Record = dict[str, Any]

#: Sort keys of the article lists (a leading ``-`` is descending).
ARTICLE_SORTS = ("publishedAt", "-publishedAt", "updatedAt", "-updatedAt", "title", "-title")


@dataclass
class ArticleQuery:
    """Filters of an article list; every one given must match."""

    status: Optional[str] = None
    kind: Optional[str] = None
    language: Optional[str] = None
    #: A category id or slug.
    category: Optional[str] = None
    tag: Optional[str] = None
    source: Optional[str] = None
    #: Case-insensitive substring of the title, excerpt and body.
    q: Optional[str] = None
    #: ``{taxonomy: [values]}``: any of the values of a key matches (OR within a key).
    terms: dict[str, list[str]] = field(default_factory=dict)
    #: ``False``: every taxonomy key must match; ``True``: one matching key is enough (OR across keys).
    match_any: bool = False
    #: Language fallback (public API): when set, ``language`` applies to articles without a known source, and an
    #: imported article is listed only when its source id is in ``language_sources``.  ``language_known_sources`` is
    #: every source id that exists (an article of a deleted source counts as sourceless).
    language_sources: Optional[list[str]] = None
    language_known_sources: list[str] = field(default_factory=list)
    #: Only ``published`` articles with ``publishedAt <= now`` (the public API).
    published_before: Optional[datetime] = None
    published_from: Optional[datetime] = None
    published_to: Optional[datetime] = None
    page: int = 1
    size: int = 20
    sort: str = "-updatedAt"


@dataclass
class CommentQuery:
    status: Optional[str] = None
    article_id: Optional[str] = None
    page: int = 1
    size: int = 20
    #: ``newest`` (``createdAt`` descending) or ``reported`` (``reportCount`` descending, then ``createdAt`` ascending).
    sort: str = "newest"


class ContentStore(ABC):
    """Persistence of the content plugin.  Every method is async; a store may need :meth:`ready` first."""

    #: ``memory`` or ``database``.
    kind = "memory"

    async def ready(self) -> None:
        """Prepares the store (creates the schema); called once before use."""

    # -- articles ---------------------------------------------------------------------------------------------------

    @abstractmethod
    async def get_article(self, article_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def get_article_by_slug(self, slug: str) -> Optional[Record]: ...

    @abstractmethod
    async def get_article_by_source_url(self, url: str) -> Optional[Record]: ...

    @abstractmethod
    async def find_by_old_slug(self, slug: str) -> Optional[Record]:
        """The article that once had ``slug`` (for a 301)."""

    @abstractmethod
    async def slug_taken(self, slug: str, except_id: Optional[str] = None) -> bool:
        """Whether ``slug`` is an article's current or old slug (the article ``except_id`` aside)."""

    @abstractmethod
    async def save_article(self, article: Record, *, old_slug: Optional[str] = None, expected_revision: Optional[int] = None) -> None:
        """Inserts or replaces the article with its categories, tags and terms; ``old_slug`` (a slug the article
        gave up) is kept for redirects.  Raises ``ContentError`` 409 for a ``slug`` or ``sourceUrl`` already taken, and
        for a stale write: with ``expected_revision`` the stored revision must still be it (the row is locked and
        checked in the same transaction as the write)."""

    @abstractmethod
    async def set_comment_count(self, article_id: str, count: int) -> None:
        """Sets only ``CommentCount`` (never touches the rest of the article, so it cannot undo a concurrent edit)."""

    @abstractmethod
    async def delete_article(self, article_id: str) -> bool:
        """Deletes the article and its rows (slugs, categories, tags, terms, revisions, comments); False when unknown."""

    @abstractmethod
    async def query_articles(self, query: ArticleQuery) -> tuple[list[Record], int]:
        """A page of articles (hydrated) and the total."""

    @abstractmethod
    async def due_scheduled(self, now: datetime) -> list[Record]:
        """Scheduled articles whose ``publishAt`` has passed."""

    @abstractmethod
    async def all_published(self, now: datetime, limit: int, *, language: Optional[str] = None,
                            category: Optional[str] = None) -> list[Record]:
        """The newest published articles (hydrated), for feeds and the sitemap."""

    # -- revisions --------------------------------------------------------------------------------------------------

    @abstractmethod
    async def add_revision(self, article_id: str, revision: int, snapshot: Record, created_at: datetime, created_by: Optional[str]) -> None: ...

    @abstractmethod
    async def list_revisions(self, article_id: str) -> list[Record]:
        """``{revision, createdAt, createdBy}`` newest first."""

    @abstractmethod
    async def get_revision(self, article_id: str, revision: int) -> Optional[Record]:
        """``{revision, createdAt, createdBy, snapshot}``."""

    @abstractmethod
    async def prune_revisions(self, article_id: str, keep: int) -> None: ...

    # -- categories and taxonomies ----------------------------------------------------------------------------------

    @abstractmethod
    async def list_categories(self) -> list[Record]:
        """Every category with its ``articleCount`` (all statuses), by position then name."""

    @abstractmethod
    async def get_category(self, category_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def get_category_by_slug(self, slug: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_category(self, category: Record) -> None: ...

    @abstractmethod
    async def delete_category(self, category_id: str) -> bool:
        """Deletes it, unlinks it from its articles and moves its children up to its parent."""

    @abstractmethod
    async def list_taxonomies(self) -> list[Record]:
        """``{key, values: [{value, count}]}``."""

    # -- sources ----------------------------------------------------------------------------------------------------

    @abstractmethod
    async def list_sources(self) -> list[Record]: ...

    @abstractmethod
    async def get_source(self, source_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_source(self, source: Record) -> None: ...

    @abstractmethod
    async def delete_source(self, source_id: str) -> bool: ...

    # -- comments ---------------------------------------------------------------------------------------------------

    @abstractmethod
    async def save_comment(self, comment: Record) -> None: ...

    @abstractmethod
    async def get_comment(self, comment_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def query_comments(self, query: CommentQuery) -> tuple[list[Record], int]:
        """Comments by status and article; pending first, then newest (the moderation queue order)."""

    @abstractmethod
    async def article_comments(self, article_id: str, page: int, size: int, viewer_user_id: Optional[str]) -> tuple[list[Record], int]:
        """Approved comments of an article oldest first, plus the viewer's own pending ones."""

    @abstractmethod
    async def count_approved(self, article_id: str) -> int: ...

    @abstractmethod
    async def count_recent_by_ip(self, ip_hash: str, since: datetime) -> int: ...

    @abstractmethod
    async def add_report(self, report: Record) -> Optional[int]:
        """Stores a report and adds one to the comment's ``reportCount`` in the same step; returns the new count, or
        ``None`` (nothing changes) when the same reporter (``reporterUserId``, else ``reporterIp``) already reported
        the comment, also when two requests race."""

    @abstractmethod
    async def update_comment(self, comment_id: str, fields: Record) -> bool:
        """Changes only the given fields (``status``, ``body``, ``editedAt``, ``reportCount``) of a comment: a targeted
        update that never rewrites the rest of the row.  ``False`` when the comment does not exist."""

    @abstractmethod
    async def count_recent_reports_by_ip(self, ip_hash: str, since: datetime) -> int: ...

    @abstractmethod
    async def list_reports(self, comment_ids: list[str]) -> dict[str, list[Record]]:
        """Reports by comment id."""

    # -- settings and stats -----------------------------------------------------------------------------------------

    @abstractmethod
    async def get_settings(self) -> Record: ...

    @abstractmethod
    async def set_settings(self, settings: Record) -> None: ...

    @abstractmethod
    async def stats(self) -> Record:
        """``{"articles": {status: count}, "pendingComments": n, "sources": n}``."""
