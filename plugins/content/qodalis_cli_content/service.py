"""The content service: articles, categories, taxonomies, revisions, sources, comments and moderation settings on a
:class:`~.store.ContentStore`.  The routes, commands and MCP tools are thin layers over it; every rule of the spec lives
here."""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

from .common import (
    COMMENT_STATUSES, COMMENTS_MODES, COMMENTS_MODERATE, CONTENT_ADMIN, CONTENT_PUBLISH, CONTENT_READ, CONTENT_SOURCES,
    CONTENT_WRITE, DEFAULT_SETTINGS, KINDS, MAX_REVISIONS, MAX_SOURCE_URL, STATUSES, ContentError, bad, canonical_source_url, find_article_by_source_url, count_links, hash_ip,
    is_slug, iso, new_id, normalize_tags, not_found, parse_time, server_salt, slugify, utcnow,
)
from .store import ARTICLE_SORTS, ArticleQuery, CommentQuery, ContentStore, Record

_LANGUAGE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_TAXONOMY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_SOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")

AuditFn = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class Actor:
    """Who does something: a name and id for the audit log and ownership, and ``can`` for permissions.  Without ``can_fn``
    (an unprotected server, a command the executor already checked, the system) every permission is held."""

    name: Optional[str] = None
    user_id: Optional[str] = None
    can_fn: Optional[Callable[[str], bool]] = None
    #: The caller's address, for the guests' rate limit (comments only).
    ip: Optional[str] = None

    def can(self, permission: str) -> bool:
        return True if self.can_fn is None else bool(self.can_fn(permission))

    @property
    def label(self) -> str:
        return self.name or "system"

    @property
    def login(self) -> Optional[str]:
        """The login kept in an article's ``createdBy`` / ``updatedBy`` (cut to the column), else the user id."""
        who = self.name or self.user_id
        return who[:100] if who else None

    @property
    def who(self) -> Optional[str]:
        """The user id (else the login) kept in ``CreatedBy`` / ``UpdatedBy`` and the revisions: at most 100 characters, the column's size."""
        who = self.user_id or self.name
        return who[:100] if who else None


SYSTEM = Actor(name="system")


@dataclass(frozen=True)
class ContentCommenter:
    """Who a host's site user is for the public comment routes (the result of the ``commenter`` hook): the author id and the
    name shown with a comment (trimmed, cut to 80 characters)."""

    user_id: str
    name: str

# Fields of an article a revision keeps (and an update may change)
_SNAPSHOT_FIELDS = (
    "kind", "slug", "title", "excerpt", "body", "sourceUrl", "coverUrl", "language", "authors", "status", "publishAt",
    "metaTitle", "metaDescription", "canonicalUrl", "ogImageUrl", "commentsMode", "categories", "tags", "terms",
)
_TEXT_LIMITS = {"title": 500, "metaTitle": 500, "metaDescription": 1000, "excerpt": 2000, "coverUrl": 700, "canonicalUrl": 700, "ogImageUrl": 700}


def source_block(src: Optional[Record]) -> Optional[Record]:
    """The ``source`` block of an article (``null`` without a source or when it was deleted)."""
    if src is None:
        return None
    return {"id": src["id"], "name": src["name"], "shortName": src.get("shortName"), "color": src.get("color"), "website": src.get("website")}


def article_json(a: Record, *, summary: bool = False, sources: Optional[dict[str, Record]] = None) -> Record:
    """An article as the admin API returns it (camelCase JSON); ``sources`` (by id) adds the ``source`` block."""
    out = {
        "id": a["id"], "kind": a["kind"], "slug": a["slug"], "title": a["title"], "excerpt": a.get("excerpt"), "status": a["status"],
        "language": a.get("language"), "publishedAt": iso(a.get("publishedAt")), "publishAt": iso(a.get("publishAt")),
        "updatedAt": iso(a.get("updatedAt")), "sourceId": a.get("sourceId"), "sourceUrl": a.get("sourceUrl"),
        "coverUrl": a.get("coverUrl"), "commentCount": a.get("commentCount", 0), "categories": list(a.get("categories", [])),
        "tags": list(a.get("tags", [])), "terms": {k: list(v) for k, v in (a.get("terms") or {}).items()},
    }
    if sources is not None:
        out["source"] = source_block(sources.get(a.get("sourceId") or ""))
    if summary:
        return out
    out.update({
        "body": a.get("body"), "authors": list(a.get("authors", [])), "metaTitle": a.get("metaTitle"),
        "metaDescription": a.get("metaDescription"), "canonicalUrl": a.get("canonicalUrl"), "ogImageUrl": a.get("ogImageUrl"),
        "commentsMode": a["commentsMode"], "revision": a["revision"], "createdAt": iso(a.get("createdAt")),
        "createdBy": a.get("createdBy"), "updatedBy": a.get("updatedBy"), "oldSlugs": list(a.get("oldSlugs", [])),
    })
    return out


def snapshot_of(a: Record) -> Record:
    snap: Record = {}
    for field in _SNAPSHOT_FIELDS:
        value = a.get(field)
        if field == "publishAt":
            value = iso(value)
        snap[field] = value
    return snap


def source_json(s: Record) -> Record:
    return {
        "id": s["id"], "name": s["name"], "feedUrl": s["feedUrl"], "enabled": bool(s.get("enabled", True)),
        "requireApproval": bool(s.get("requireApproval", True)), "summaryLength": s.get("summaryLength", 300),
        "allowImages": bool(s.get("allowImages")), "language": s.get("language"), "terms": s.get("terms") or {},
        "categories": s.get("categories") or [], "intervalMinutes": s.get("intervalMinutes", 60),
        "lastFetchedAt": iso(s.get("lastFetchedAt")), "lastError": s.get("lastError"),
        "excludeUrlPatterns": list(s.get("excludeUrlPatterns") or []), "maxAgeDays": s.get("maxAgeDays"),
        "shortName": s.get("shortName"), "color": s.get("color"), "website": s.get("website"), "group": s.get("group"),
    }


def _text(value: Any, field: str, maximum: int, *, required: bool = False) -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip() and not required):
        if required:
            raise bad(f"{field} is required", field)
        return None
    if not isinstance(value, str):
        raise bad(f"{field} must be a text", field)
    value = value.replace("\x00", "")  # NUL never reaches a store
    text = value.strip() if field in ("title", "slug", "language", "name") else value
    if required and not text.strip():
        raise bad(f"{field} is required", field)
    if len(text) > maximum:
        raise bad(f"{field} is at most {maximum} characters", field)
    return text


def _url_field(value: Any, field: str) -> Optional[str]:
    text = _text(value, field, _TEXT_LIMITS.get(field, 700))
    if text is None:
        return None
    text = text.strip()
    if not (_URL.match(text) or text.startswith("/")):
        raise bad(f"{field} must be an http(s) URL", field)
    return text


class ContentService:
    """See the module docstring.  ``audit`` records an entry, ``notify`` publishes a system notification (both optional)."""

    def __init__(
        self, store: ContentStore, *, audit: Optional[AuditFn] = None, notifications: Any = None,
        now: Callable[[], datetime] = utcnow, new_id_fn: Callable[[], str] = new_id, log: Optional[logging.Logger] = None,
        public_base_url: Optional[str] = None, cache_max_age: int = 60,
        public_api_base_url: Optional[str] = None, feed_title: str = "Articles", feed_description: Optional[str] = None,
        commenter: Any = None, author_avatars: Any = None,
    ) -> None:
        self.store = store
        self._audit_fn = audit
        #: ``await changed(event, properties)`` after every change (the plugin drops its cached public answers and publishes ``content:changed``).
        self.changed: Optional[Callable[[str, dict], Any]] = None
        self.notifications = notifications
        self.now = now
        self.new_id = new_id_fn
        self.log = log or logging.getLogger("qcli.content")
        self.public_base_url = (public_base_url or "").rstrip("/") or None
        self.cache_max_age = cache_max_age
        #: Where the public API is reached from outside (the feeds' self links); else taken from the request.
        self.public_api_base_url = (public_api_base_url or "").rstrip("/") or None
        self.feed_title = feed_title or "Articles"
        self.feed_description = feed_description
        #: The host's ``commenter`` hook (``Callable[[Request], ContentCommenter | None | Awaitable[...]]``); when set, the public
        #: comment routes identify the caller only through it.
        self.commenter = commenter
        #: The host's ``author_avatars`` hook (``Callable[[list[str]], Mapping[str, str | None] | Awaitable[...]]``): author user ids
        #: of one page of comments to avatar URLs, called once per list.
        self.author_avatars = author_avatars
        #: Set by the plugin: runs a source's import (importer) and keeps its job.
        self.importer: Any = None
        #: ``async def startup()``: run once after the store is ready (code sources, import jobs).
        self.startup: Optional[Callable[[], Awaitable[None]]] = None
        self._ready = False
        self._starting: Any = None

    @property
    def is_ready(self) -> bool:
        return self._ready

    async def ready(self) -> None:
        """Prepares the store and runs the startup hook, once (concurrent callers wait for the same run)."""
        if self._ready:
            return
        import asyncio

        if self._starting is None:
            async def start() -> None:
                await self.store.ready()
                if self.startup is not None:
                    await self.startup()
                self._ready = True

            self._starting = asyncio.ensure_future(start())
        try:
            await asyncio.shield(self._starting)
        except BaseException:
            self._starting = None  # a failed start is tried again by the next caller
            raise

    # -- permissions, audit -----------------------------------------------------------------------------------------

    @staticmethod
    def require(actor: Actor, permission: str) -> None:
        if not actor.can(permission):
            raise ContentError(403, f"missing permission: {permission}")

    async def audit(self, actor: Actor, event: str, target: str, details: Optional[str] = None, properties: Optional[Record] = None) -> None:
        # Every change is audited at the place it is made: the same place tells the cache and the other copies (``changed``)
        if self.changed is not None:
            try:
                await self.changed(event, properties or {})
            except Exception as exc:  # noqa: BLE001
                self.log.warning("content: change notice failed: %s", exc)
        if self._audit_fn is None:
            return
        try:
            entry: Record = {"event": event, "username": actor.label, "actor": actor.label, "target": target}
            if actor.user_id:
                entry["actor_id"] = actor.user_id
            if details:
                entry["details"] = details
            if properties:
                entry["properties"] = properties
            await self._audit_fn(entry)
        except Exception as exc:  # noqa: BLE001 - the audit log is best effort
            self.log.warning("content: audit failed: %s", exc)

    # -- settings ---------------------------------------------------------------------------------------------------

    async def get_settings(self) -> Record:
        stored = await self.store.get_settings()
        out = dict(DEFAULT_SETTINGS)
        out["wordFilter"] = []
        out.update({k: v for k, v in stored.items() if k in DEFAULT_SETTINGS})
        return out

    async def update_settings(self, patch: Any, actor: Actor) -> Record:
        if not isinstance(patch, dict):
            raise bad("settings must be an object")
        current = await self.get_settings()
        for key, value in patch.items():
            if key not in DEFAULT_SETTINGS:
                continue  # unknown fields are ignored
            default = DEFAULT_SETTINGS[key]
            if key == "wordFilter":
                if not isinstance(value, list) or not all(isinstance(w, str) for w in value) or len(value) > 500:
                    raise bad("wordFilter must be a list of words", key)
                value = [w.strip() for w in value if w.strip()]
            elif key == "defaultCommentsMode":
                if value not in COMMENTS_MODES:
                    raise bad(f"defaultCommentsMode must be one of {', '.join(COMMENTS_MODES)}", key)
            elif isinstance(default, bool):
                if not isinstance(value, bool):
                    raise bad(f"{key} must be true or false", key)
            else:
                low = 1 if key == "guestRateLimitPerHour" else 0
                if isinstance(value, bool) or not isinstance(value, int) or value < low or value > 100000:
                    raise bad(f"{key} must be a whole number of at least {low}", key)
            current[key] = value
        await self.store.set_settings(current)
        await self.audit(actor, "content.settings.update", "content:settings", ", ".join(sorted(patch)))
        return current

    # -- articles ---------------------------------------------------------------------------------------------------

    def _check_query(self, params: dict[str, Any]) -> ArticleQuery:
        query = ArticleQuery()
        for name in ("status", "kind", "language", "category", "tag", "source", "q"):
            value = params.get(name)
            if value:
                setattr(query, name, str(value))
        if query.status and query.status not in STATUSES:
            raise bad(f"status must be one of {', '.join(STATUSES)}", "status")
        if query.kind and query.kind not in KINDS:
            raise bad(f"kind must be one of {', '.join(KINDS)}", "kind")
        for key, raw in (params.get("terms") or {}).items():
            values = [v.strip() for v in (raw if isinstance(raw, list) else str(raw).split(",")) if v and v.strip()]
            if values:
                query.terms[key] = values
        match = params.get("match")
        if match not in (None, ""):
            if match not in ("any", "all"):
                raise bad("match must be any or all", "match")
            query.match_any = match == "any"
        query.page, query.size = self.page_and_size(params)
        sort = params.get("sort")
        if sort:
            if sort not in ARTICLE_SORTS:
                raise bad(f"sort must be one of {', '.join(ARTICLE_SORTS)}", "sort")
            query.sort = sort
        for name, attr in (("from", "published_from"), ("to", "published_to")):
            if params.get(name):
                value = parse_time(params[name])
                if value is None:
                    raise bad(f"{name} must be an ISO 8601 date", name)
                setattr(query, attr, value)
        return query

    @staticmethod
    def page_and_size(params: dict[str, Any]) -> tuple[int, int]:
        """``page`` (>= 1, default 1) and ``size`` (1..100, default 20) of a list request; anything else is a 400 (no clamping)."""
        def whole(v: Any, name: str, low: int, high: Optional[int], default: int) -> int:
            if v in (None, ""):
                return default
            try:
                n = int(v)
            except (TypeError, ValueError, OverflowError):
                raise bad(f"{name} must be a whole number", name) from None
            if isinstance(v, bool) or n < low or (high is not None and n > high):
                raise bad(f"{name} must be from {low}" + (f" to {high}" if high else ""), name)
            return n

        return whole(params.get("page"), "page", 1, 1_000_000, 1), whole(params.get("size"), "size", 1, 100, 20)

    @classmethod
    def paging(cls, params: dict[str, Any]) -> tuple[int, int]:
        """``(skip, take)``; the terminal commands pass ``skip`` / ``take`` themselves."""
        if params.get("take") not in (None, ""):
            return max(int(params.get("skip") or 0), 0), min(max(int(params["take"]), 1), 100)
        page, size = cls.page_and_size(params)
        return (page - 1) * size, size

    async def list_articles(self, params: dict[str, Any]) -> Record:
        items, total = await self.store.query_articles(self._check_query(params))
        sources = await self._source_map()
        return {"items": [article_json(a, summary=True, sources=sources) for a in items], "total": total}

    async def article_view(self, article: Record, *, summary: bool = False) -> Record:
        """The admin JSON of one article, with its ``source`` block."""
        return article_json(article, summary=summary, sources=await self._source_map())

    async def get_article(self, article_id: str) -> Record:
        article = await self.store.get_article(article_id)
        if article is None:
            raise not_found("article not found")
        return article

    async def find_article(self, id_or_slug: str) -> Record:
        """An article by id, or by slug (an old slug answers the article with ``redirectedFrom``)."""
        article = await self.store.get_article(id_or_slug) or await self.store.get_article_by_slug(id_or_slug)
        if article is not None:
            return article
        article = await self.store.find_by_old_slug(id_or_slug)
        if article is None:
            raise not_found("article not found")
        article["redirectedFrom"] = id_or_slug
        return article

    async def _unique_slug(self, base: str, except_id: Optional[str] = None) -> str:
        base = base or "article"
        candidate, n = base, 1
        while await self.store.slug_taken(candidate, except_id):
            n += 1
            suffix = f"-{n}"
            candidate = base[:200 - len(suffix)].rstrip("-") + suffix
        return candidate

    async def _check_categories(self, ids: Any) -> list[str]:
        if ids is None:
            return []
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise bad("categories must be a list of category ids", "categories")
        known = {c["id"] for c in await self.store.list_categories()}
        for cid in ids:
            if cid not in known:
                raise bad(f"unknown category: {cid}", "categories")
        return list(dict.fromkeys(ids))

    @staticmethod
    def _check_terms(value: Any) -> dict[str, list[str]]:
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise bad("terms must be an object of taxonomy: [values]", "terms")
        out: dict[str, list[str]] = {}
        for taxonomy, values in value.items():
            if not isinstance(taxonomy, str) or not _TAXONOMY.match(taxonomy):
                raise bad(f"invalid taxonomy: {taxonomy}", "terms")
            if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                raise bad("the values of a taxonomy must be a list of texts", "terms")
            cleaned = []
            seen: set[str] = set()
            for v in (v.strip() for v in values):
                if v and v.casefold() not in seen:  # case-insensitive, the first spelling stays
                    seen.add(v.casefold())
                    cleaned.append(v)
            if any(len(v) > 200 for v in cleaned):
                raise bad("a term is at most 200 characters", "terms")
            if cleaned:
                out[taxonomy] = cleaned
        return out

    @staticmethod
    def _check_authors(value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise bad("authors must be a list of names", "authors")
        names = [v.strip() for v in value if v.strip()]
        if len(names) > 20 or any(len(n) > 100 for n in names):
            raise bad("at most 20 authors of at most 100 characters", "authors")
        return names

    async def _normalized(self, data: Any, existing: Optional[Record]) -> Record:
        """The article's editable fields from an input (``None`` fields of an update keep the stored value, a present
        field replaces it)."""
        if not isinstance(data, dict):
            raise bad("the body must be an object")
        # Unknown fields are ignored
        out: Record = {f: (existing or {}).get(f) for f in _SNAPSHOT_FIELDS}
        if existing is None:
            out.update({"kind": "article", "authors": [], "categories": [], "tags": [], "terms": {}, "status": "draft",
                        "commentsMode": (await self.get_settings())["defaultCommentsMode"]})
        else:
            out["publishAt"] = existing.get("publishAt")

        def has(name: str) -> bool:
            return name in data

        if has("kind"):
            if data["kind"] not in KINDS:
                raise bad(f"kind must be one of {', '.join(KINDS)}", "kind")
            if existing is not None and data["kind"] != existing["kind"]:
                raise bad("the kind of an article cannot change", "kind")
            out["kind"] = data["kind"]
        if has("title") or existing is None:
            out["title"] = _text(data.get("title"), "title", 500, required=True)
        for name in ("excerpt", "body", "metaTitle", "metaDescription"):
            if has(name):
                limit = 2_000_000 if name == "body" else _TEXT_LIMITS.get(name, 2000)
                out[name] = _text(data[name], name, limit)
        for name in ("coverUrl", "canonicalUrl", "ogImageUrl"):
            if has(name):
                out[name] = _url_field(data[name], name)
        if has("sourceUrl"):
            value = _text(data["sourceUrl"], "sourceUrl", MAX_SOURCE_URL + 1)
            if value is not None:
                value = value.strip()
                if not _URL.match(value):
                    raise bad("sourceUrl must be an http(s) URL", "sourceUrl")
                if len(value) > MAX_SOURCE_URL:
                    raise bad(f"sourceUrl is at most {MAX_SOURCE_URL} characters", "sourceUrl")
                value = canonical_source_url(value)
            out["sourceUrl"] = value
        if has("language"):
            language = _text(data["language"], "language", 35)
            if language is not None and not _LANGUAGE.match(language):
                raise bad("language must be a BCP-47 tag such as en or pt-BR", "language")
            out["language"] = language
        if existing is None and not out.get("language"):
            out["language"] = "en"
        if has("authors"):
            out["authors"] = self._check_authors(data["authors"])
        if has("status"):
            if data["status"] not in STATUSES:
                raise bad(f"status must be one of {', '.join(STATUSES)}", "status")
            out["status"] = data["status"]
        if has("publishAt"):
            value = data["publishAt"]
            parsed = parse_time(value) if value not in (None, "") else None
            if value not in (None, "") and parsed is None:
                raise bad("publishAt must be an ISO 8601 date and time", "publishAt")
            out["publishAt"] = parsed
        if has("commentsMode"):
            if data["commentsMode"] not in COMMENTS_MODES:
                raise bad(f"commentsMode must be one of {', '.join(COMMENTS_MODES)}", "commentsMode")
            out["commentsMode"] = data["commentsMode"]
        if has("categories"):
            out["categories"] = await self._check_categories(data["categories"])
        if has("tags"):
            out["tags"] = normalize_tags(data["tags"])
        if has("terms"):
            out["terms"] = self._check_terms(data["terms"])
        if out["kind"] == "link":
            if not out.get("sourceUrl"):
                raise bad("a link needs a sourceUrl", "sourceUrl")
            out["body"] = None
        else:
            out["sourceUrl"] = None
        if out["status"] == "scheduled" and out.get("publishAt") is None:
            raise bad("a scheduled article needs publishAt", "publishAt")
        return out

    async def create_article(self, data: Any, actor: Actor, *, source_id: Optional[str] = None) -> Record:
        self.require(actor, CONTENT_WRITE)
        fields = await self._normalized(data, None)
        if fields["status"] in ("published", "scheduled"):
            self.require(actor, CONTENT_PUBLISH)
        explicit = isinstance(data, dict) and data.get("slug") not in (None, "")
        if explicit:
            slug = _text(data["slug"], "slug", 200) or ""
            if not is_slug(slug):
                raise bad("slug must be 1-200 characters of a-z, 0-9 and -", "slug")
            if await self.store.slug_taken(slug):
                raise ContentError(409, "slug already taken", "slug")
        else:
            slug = await self._unique_slug(slugify(fields["title"]) or fields["kind"])
        now = self.now()
        article: Record = {
            **fields, "id": self.new_id(), "slug": slug, "sourceId": source_id, "createdAt": now, "updatedAt": now,
            "createdBy": actor.login, "updatedBy": actor.login,
            "commentCount": 0, "revision": 1, "publishedAt": None,
        }
        if article["status"] == "published":
            article["publishedAt"] = now
        if article.get("sourceUrl") and await find_article_by_source_url(self.store, article["sourceUrl"]):
            raise ContentError(409, "sourceUrl already exists", "sourceUrl")
        await self._commit(article, actor, new=True)
        await self.audit(actor, "content.article.create", f"article:{article['id']}", article["title"])
        if article["status"] == "published":
            await self.audit(actor, "content.article.publish", f"article:{article['id']}", article["title"])
        return await self.get_article(article["id"])

    async def _commit(self, article: Record, actor: Actor, *, new: bool, old_slug: Optional[str] = None,
                      expected_revision: Optional[int] = None) -> None:
        await self.store.save_article(article, old_slug=old_slug, expected_revision=expected_revision)
        await self.store.add_revision(article["id"], article["revision"], snapshot_of(article), article["updatedAt"], actor.who)
        await self.store.prune_revisions(article["id"], MAX_REVISIONS)

    async def update_article(self, article_id: str, data: Any, actor: Actor, *, event: Optional[str] = None) -> Record:
        self.require(actor, CONTENT_WRITE)
        existing = await self.get_article(article_id)
        if isinstance(data, dict) and data.get("revision") is not None and data["revision"] != existing["revision"]:
            raise ContentError(409, "the article changed since it was loaded (stale revision)", "revision")
        fields = await self._normalized(data, existing)
        before = existing["status"]
        if fields["status"] != before and fields["status"] in ("published", "scheduled"):
            self.require(actor, CONTENT_PUBLISH)
        slug = existing["slug"]
        if isinstance(data, dict) and data.get("slug") not in (None, "") and data["slug"] != slug:
            slug = _text(data["slug"], "slug", 200) or ""
            if not is_slug(slug):
                raise bad("slug must be 1-200 characters of a-z, 0-9 and -", "slug")
            if await self.store.slug_taken(slug, existing["id"]):
                raise ContentError(409, "slug already taken", "slug")
        if fields.get("sourceUrl") and fields["sourceUrl"] != existing.get("sourceUrl"):
            other = await find_article_by_source_url(self.store, fields["sourceUrl"])
            if other is not None and other["id"] != existing["id"]:
                raise ContentError(409, "sourceUrl already exists", "sourceUrl")
        now = self.now()
        article = {**existing, **fields, "slug": slug, "updatedAt": now, "updatedBy": actor.login or existing.get("updatedBy"),
                   "revision": existing["revision"] + 1}
        if article["status"] == "published" and article.get("publishedAt") is None:
            article["publishedAt"] = now
        await self._commit(article, actor, new=False, old_slug=existing["slug"] if slug != existing["slug"] else None,
                           expected_revision=existing["revision"])
        target = f"article:{article['id']}"
        if event:
            await self.audit(actor, event, target, article["title"])
        elif article["status"] != before and article["status"] == "published":
            await self.audit(actor, "content.article.publish", target, article["title"])
        elif article["status"] != before and article["status"] == "hidden":
            await self.audit(actor, "content.article.hide", target, article["title"])
        else:
            await self.audit(actor, "content.article.update", target, article["title"])
        return await self.get_article(article_id)

    async def delete_article(self, article_id: str, actor: Actor) -> None:
        self.require(actor, CONTENT_ADMIN)
        article = await self.get_article(article_id)
        await self.store.delete_article(article_id)
        await self.audit(actor, "content.article.delete", f"article:{article_id}", article["title"])

    async def bulk_articles(self, ids: Any, action: Any, actor: Actor) -> Record:
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not ids or len(ids) > 500:
            raise bad("ids must be a list of 1 to 500 article ids", "ids")
        statuses = {"publish": "published", "hide": "hidden", "archive": "archived", "draft": "draft"}
        if action != "delete" and action not in statuses:
            raise bad("action must be publish, hide, archive, draft or delete", "action")
        if action == "delete":
            self.require(actor, CONTENT_ADMIN)
        elif action == "publish":
            self.require(actor, CONTENT_PUBLISH)
        else:
            self.require(actor, CONTENT_WRITE)
        updated = 0
        for article_id in dict.fromkeys(ids):
            article = await self.store.get_article(article_id)
            if article is None:
                continue
            if action == "delete":
                await self.delete_article(article_id, actor)
            elif article["status"] != statuses[action]:
                await self.update_article(article_id, {"status": statuses[action]}, actor)
            else:
                continue
            updated += 1
        return {"updated": updated}

    # -- revisions --------------------------------------------------------------------------------------------------

    async def list_revisions(self, article_id: str, params: Optional[dict[str, Any]] = None) -> Record:
        await self.get_article(article_id)
        skip, take = self.paging(params or {})
        rows = await self.store.list_revisions(article_id)
        return {"items": [{"revision": r["revision"], "createdAt": iso(r["createdAt"]), "createdBy": r.get("createdBy")}
                          for r in rows[skip:skip + take]], "total": len(rows)}

    async def get_revision(self, article_id: str, revision: int) -> Record:
        await self.get_article(article_id)
        found = await self.store.get_revision(article_id, revision)
        if found is None:
            raise not_found("revision not found")
        return {"revision": found["revision"], "createdAt": iso(found["createdAt"]), "createdBy": found.get("createdBy"),
                "snapshot": found["snapshot"]}

    async def restore_revision(self, article_id: str, revision: int, actor: Actor) -> Record:
        self.require(actor, CONTENT_PUBLISH)
        found = await self.get_revision(article_id, revision)
        # Content, categories, tags and terms come back; the article keeps its current status and schedule
        snapshot = {k: v for k, v in found["snapshot"].items() if k in _SNAPSHOT_FIELDS and k not in ("status", "publishAt")}
        # A category deleted since is dropped, the rest comes back as it was
        known = {c["id"] for c in await self.store.list_categories()}
        snapshot["categories"] = [c for c in snapshot.get("categories") or [] if c in known]
        return await self.update_article(article_id, snapshot, actor, event="content.article.restore")

    # -- scheduling -------------------------------------------------------------------------------------------------

    async def publish_due(self) -> int:
        """Moves the scheduled articles that are due to ``published`` (``PublishedAt`` = ``PublishAt``); how many."""
        await self.ready()
        count = 0
        for article in await self.store.due_scheduled(self.now()):
            now = self.now()
            article.update({"status": "published", "publishedAt": article["publishAt"], "updatedAt": now, "updatedBy": "system",
                            "revision": article["revision"] + 1})
            try:
                await self._commit(article, SYSTEM, new=False, expected_revision=article["revision"] - 1)
            except ContentError as exc:
                if exc.status == 409:  # edited meanwhile: the next run looks again
                    continue
                raise
            await self.audit(SYSTEM, "content.article.publish", f"article:{article['id']}", article["title"])
            count += 1
        return count

    # -- categories and taxonomies ----------------------------------------------------------------------------------

    async def list_categories(self, params: Optional[dict[str, Any]] = None) -> Record:
        skip, take = self.paging(params or {})
        rows = sorted(await self.store.list_categories(), key=lambda c: (c.get("position", 0), c["name"].lower(), c["id"]))
        return {"items": [{"id": c["id"], "parentId": c.get("parentId"), "slug": c["slug"], "name": c["name"],
                           "position": c.get("position", 0), "articleCount": c.get("articleCount", 0)}
                          for c in rows[skip:skip + take]], "total": len(rows)}

    async def _category_fields(self, data: Any, existing: Optional[Record]) -> Record:
        if not isinstance(data, dict):
            raise bad("the body must be an object")
        out = dict(existing or {"parentId": None, "position": 0})
        if "name" in data or existing is None:
            out["name"] = _text(data.get("name"), "name", 500, required=True)
        if "slug" in data and data["slug"] not in (None, ""):
            slug = _text(data["slug"], "slug", 200) or ""
            if not is_slug(slug):
                raise bad("slug must be 1-200 characters of a-z, 0-9 and -", "slug")
            out["slug"] = slug
        elif existing is None:
            out["slug"] = slugify(out["name"]) or "category"
            candidate, n = out["slug"], 1
            while await self.store.get_category_by_slug(candidate):
                n += 1
                candidate = f"{out['slug']}-{n}"
            out["slug"] = candidate
        if "parentId" in data:
            parent = data["parentId"]
            if parent is not None:
                if not isinstance(parent, str) or await self.store.get_category(parent) is None:
                    raise bad("unknown parent category", "parentId")
                # No cycles: walk up from the parent
                cursor: Optional[str] = parent
                while cursor:
                    if existing is not None and cursor == existing["id"]:
                        raise bad("a category cannot be its own ancestor", "parentId")
                    up = await self.store.get_category(cursor)
                    cursor = up.get("parentId") if up else None
            out["parentId"] = parent
        if "position" in data:
            if isinstance(data["position"], bool) or not isinstance(data["position"], int):
                raise bad("position must be a whole number", "position")
            out["position"] = data["position"]
        elif existing is None:  # a new category goes last
            out["position"] = max((c.get("position", 0) for c in await self.store.list_categories()), default=-1) + 1
        return out

    async def create_category(self, data: Any, actor: Actor) -> Record:
        self.require(actor, CONTENT_WRITE)
        category = await self._category_fields(data, None)
        category["id"] = self.new_id()
        if isinstance(data, dict) and data.get("slug") and await self.store.get_category_by_slug(category["slug"]):
            raise ContentError(409, "slug already taken", "slug")
        await self.store.save_category(category)
        await self.audit(actor, "content.category.create", f"category:{category['id']}", category["name"])
        return await self._category_json(category["id"])

    async def update_category(self, category_id: str, data: Any, actor: Actor) -> Record:
        self.require(actor, CONTENT_WRITE)
        existing = await self.store.get_category(category_id)
        if existing is None:
            raise not_found("category not found")
        category = await self._category_fields(data, existing)
        await self.store.save_category(category)
        await self.audit(actor, "content.category.update", f"category:{category_id}", category["name"])
        return await self._category_json(category_id)

    async def delete_category(self, category_id: str, actor: Actor) -> None:
        self.require(actor, CONTENT_WRITE)
        if not await self.store.delete_category(category_id):
            raise not_found("category not found")
        await self.audit(actor, "content.category.delete", f"category:{category_id}")

    async def _category_json(self, category_id: str) -> Record:
        for c in await self.store.list_categories():
            if c["id"] == category_id:
                return {"id": c["id"], "parentId": c.get("parentId"), "slug": c["slug"], "name": c["name"],
                        "position": c.get("position", 0), "articleCount": c.get("articleCount", 0)}
        raise not_found("category not found")

    @staticmethod
    def _search(rows: list[Record], q: Any, text: Any) -> list[Record]:
        """Case-insensitive ``q``: the rows whose text starts with it first, then those that contain it (each in the given order)."""
        needle = q.strip().lower() if isinstance(q, str) else ""
        if not needle:
            return rows
        starts = [r for r in rows if text(r).lower().startswith(needle)]
        contains = [r for r in rows if not text(r).lower().startswith(needle) and needle in text(r).lower()]
        return starts + contains

    async def list_taxonomies(self, params: Optional[dict[str, Any]] = None) -> Record:
        """A page of taxonomies (``q`` on the key); each carries its first 100 values (``values``) and the number of values
        (``valueCount``): the rest come from :meth:`list_taxonomy_values`."""
        params = params or {}
        skip, take = self.paging(params)
        rows = self._search(await self.store.list_taxonomies(), params.get("q"), lambda t: t["key"])
        return {"items": [{"key": t["key"], "valueCount": len(t["values"]), "values": t["values"][:100]} for t in rows[skip:skip + take]],
                "total": len(rows)}

    async def list_taxonomy_values(self, key: str, params: Optional[dict[str, Any]] = None) -> Record:
        params = params or {}
        skip, take = self.paging(params)
        found = next((t for t in await self.store.list_taxonomies() if t["key"] == key), None)
        if found is None:
            raise not_found("taxonomy not found")
        values = self._search(sorted(found["values"], key=lambda v: (v["value"].lower(), v["value"])), params.get("q"), lambda v: v["value"])
        return {"key": key, "items": values[skip:skip + take], "total": len(values)}

    # -- sources ----------------------------------------------------------------------------------------------------

    async def _source_fields(self, data: Any, existing: Optional[Record]) -> Record:
        if not isinstance(data, dict):
            raise bad("the body must be an object")
        out: Record = dict(existing or {
            "enabled": True, "requireApproval": True, "summaryLength": 300, "allowImages": False, "language": None,
            "terms": {}, "categories": [], "intervalMinutes": 60, "lastFetchedAt": None, "lastError": None,
            "excludeUrlPatterns": [], "maxAgeDays": None, "shortName": None, "color": None, "website": None, "group": None,
        })
        if "name" in data or existing is None:
            out["name"] = _text(data.get("name"), "name", 500, required=True)
        if "feedUrl" in data or existing is None:
            url = _text(data.get("feedUrl"), "feedUrl", 2000, required=True) or ""
            if not _URL.match(url.strip()):
                raise bad("feedUrl must be an http(s) URL", "feedUrl")
            out["feedUrl"] = url.strip()
        for name in ("enabled", "requireApproval", "allowImages"):
            if name in data:
                if not isinstance(data[name], bool):
                    raise bad(f"{name} must be true or false", name)
                out[name] = data[name]
        for name, low, high in (("summaryLength", 20, 2000), ("intervalMinutes", 1, 10080)):
            if name in data:
                value = data[name]
                if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                    raise bad(f"{name} must be a whole number from {low} to {high}", name)
                out[name] = value
        if "language" in data:
            language = _text(data["language"], "language", 35)
            if language is not None and not _LANGUAGE.match(language):
                raise bad("language must be a BCP-47 tag such as en or pt-BR", "language")
            out["language"] = language
        if "terms" in data:
            out["terms"] = self._check_terms(data["terms"])
        if "categories" in data:
            out["categories"] = await self._check_categories(data["categories"])
        if "excludeUrlPatterns" in data:
            patterns = data["excludeUrlPatterns"]
            if patterns is None:
                patterns = []
            if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
                raise bad("excludeUrlPatterns must be a list of texts", "excludeUrlPatterns")
            if len(patterns) > 20:
                raise bad("excludeUrlPatterns has at most 20 entries", "excludeUrlPatterns")
            if any(not 1 <= len(p) <= 200 for p in patterns):
                raise bad("each excludeUrlPatterns entry is 1 to 200 characters", "excludeUrlPatterns")
            out["excludeUrlPatterns"] = list(patterns)
        if "maxAgeDays" in data:
            days = data["maxAgeDays"]
            if days is not None and (isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650):
                raise bad("maxAgeDays must be a whole number from 1 to 3650, or null", "maxAgeDays")
            out["maxAgeDays"] = days
        for name, limit in (("shortName", 32), ("color", 7), ("website", 300), ("group", 64)):
            if name not in data:
                continue
            value = data[name]
            if value is None or (isinstance(value, str) and not value.strip()):
                out[name] = None
                continue
            if not isinstance(value, str):
                raise bad(f"{name} must be a text", name)
            value = value.strip()
            if len(value) > limit:
                raise bad(f"{name} is at most {limit} characters", name)
            if name == "color" and not _COLOR.match(value):
                raise bad("color must look like #rrggbb", "color")
            if name == "website" and not _URL.match(value):
                raise bad("website must be an absolute http(s) URL", "website")
            if name == "group" and not _SOURCE_ID.match(value):
                raise bad("group must be 1-64 characters of letters, digits, . _ -", "group")
            out[name] = value
        return out

    async def list_sources(self, params: Optional[dict[str, Any]] = None) -> Record:
        skip, take = self.paging(params or {})
        rows = await self.store.list_sources()
        return {"items": [source_json(s) for s in rows[skip:skip + take]], "total": len(rows)}

    async def get_source(self, source_id: str) -> Record:
        source = await self.store.get_source(source_id)
        if source is None:
            raise not_found("source not found")
        return source

    async def create_source(self, data: Any, actor: Actor) -> Record:
        self.require(actor, CONTENT_SOURCES)
        source = await self._source_fields(data, None)
        wanted = data.get("id") if isinstance(data, dict) else None
        if wanted is not None:
            if not isinstance(wanted, str) or not _SOURCE_ID.match(wanted):
                raise bad("id must be 1-64 characters of letters, digits, . _ -", "id")
            if await self.store.get_source(wanted):
                raise ContentError(409, "source id already exists", "id")
        source["id"] = wanted or self.new_id()
        await self.store.save_source(source)
        await self.audit(actor, "content.source.create", f"source:{source['id']}", source["name"])
        if self.importer is not None:
            await self.importer.sync_job(source)
        return source_json(source)

    async def update_source(self, source_id: str, data: Any, actor: Actor) -> Record:
        self.require(actor, CONTENT_SOURCES)
        existing = await self.get_source(source_id)
        source = await self._source_fields(data, existing)
        await self.store.save_source(source)
        await self.audit(actor, "content.source.update", f"source:{source_id}", source["name"])
        if self.importer is not None:
            await self.importer.sync_job(source)
        return source_json(source)

    async def delete_source(self, source_id: str, actor: Actor) -> None:
        self.require(actor, CONTENT_ADMIN)
        if not await self.store.delete_source(source_id):
            raise not_found("source not found")
        await self.audit(actor, "content.source.delete", f"source:{source_id}")
        if self.importer is not None:
            await self.importer.remove_job(source_id)

    async def fetch_source(self, source_id: str, actor: Actor) -> Record:
        self.require(actor, CONTENT_SOURCES)
        if self.importer is None:
            raise ContentError(409, "the importer is not available")
        await self.get_source(source_id)
        result = await self.importer.run(source_id, actor=actor)
        await self.audit(actor, "content.source.fetch", f"source:{source_id}", None, {k: v for k, v in result.items() if v is not None})
        return result

    # -- comments (admin) -------------------------------------------------------------------------------------------

    async def _sync_count(self, article_id: str) -> None:
        article = await self.store.get_article(article_id)
        if article is None:
            return
        count = await self.store.count_approved(article_id)
        if count != article.get("commentCount"):
            await self.store.set_comment_count(article_id, count)

    def _resolve_notification(self, comment_id: str) -> None:
        if self.notifications is not None:
            try:
                self.notifications.resolve(f"content.comment.pending:{comment_id}")
            except Exception:  # noqa: BLE001 - a notification is a courtesy
                pass

    async def list_comments(self, params: dict[str, Any]) -> Record:
        status = params.get("status") or None
        if status and status not in COMMENT_STATUSES:
            raise bad(f"status must be one of {', '.join(COMMENT_STATUSES)}", "status")
        page, size = self.page_and_size(params)
        sort = params.get("sort") or "newest"
        if sort not in ("newest", "reported"):
            raise bad("sort must be newest or reported", "sort")
        items, total = await self.store.query_comments(CommentQuery(status, params.get("articleId") or None, page, size, sort))
        reports = await self.store.list_reports([c["id"] for c in items])
        avatars = await self.avatars_of(items)
        titles: dict[str, str] = {}
        out = []
        for c in items:
            if c["articleId"] not in titles:
                article = await self.store.get_article(c["articleId"])
                titles[c["articleId"]] = article["title"] if article else ""
            out.append({
                "id": c["id"], "articleId": c["articleId"], "articleTitle": titles[c["articleId"]], "parentId": c.get("parentId"),
                "authorUserId": c.get("authorUserId"), "authorName": c["authorName"],
                "authorAvatarUrl": (avatars.get(c["authorUserId"]) if c.get("authorUserId") else None) or None, "authorEmail": c.get("authorEmail"),
                "body": c["body"], "status": c["status"], "createdAt": iso(c["createdAt"]), "editedAt": iso(c.get("editedAt")),
                "reportCount": c.get("reportCount", 0),
                "reports": [{"reason": r["reason"], "createdAt": iso(r["createdAt"])} for r in reports.get(c["id"], [])],
            })
        return {"items": out, "total": total}

    async def bulk_comments(self, ids: Any, action: Any, actor: Actor) -> Record:
        self.require(actor, COMMENTS_MODERATE)
        statuses = {"approve": "approved", "spam": "spam", "delete": "deleted", "pending": "pending"}
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not ids or len(ids) > 500:
            raise bad("ids must be a list of 1 to 500 comment ids", "ids")
        if action not in statuses:
            raise bad("action must be approve, spam, delete or pending", "action")
        updated, articles = 0, set()
        for comment_id in dict.fromkeys(ids):
            comment = await self.store.get_comment(comment_id)
            if comment is None or comment["status"] == statuses[action]:
                continue
            fields: Record = {"status": statuses[action]}
            if action == "approve":
                fields["reportCount"] = 0
            await self.store.update_comment(comment_id, fields)
            articles.add(comment["articleId"])
            updated += 1
            if action != "pending":
                self._resolve_notification(comment_id)
            await self.audit(actor, f"content.comment.{action}", f"comment:{comment_id}", comment["body"][:200])
        for article_id in articles:
            await self._sync_count(article_id)
        return {"updated": updated}

    # -- stats ------------------------------------------------------------------------------------------------------

    async def stats(self) -> Record:
        stats = await self.store.stats()
        stats["lastImport"] = None
        stamps = [s["lastFetchedAt"] for s in await self.store.list_sources() if s.get("lastFetchedAt")]
        if stamps:
            stats["lastImport"] = iso(max(stamps))
        return stats

    # -- public comments --------------------------------------------------------------------------------------------

    async def avatars_of(self, comments: list[Record]) -> dict[str, str]:
        """The pictures of these comments' authors, from one call of the ``author_avatars`` hook; empty without a hook, without
        author ids, or when the hook raises (logged: pictures are decoration, the comments must still show)."""
        found: dict[str, str] = {}
        hook = self.author_avatars
        if hook is None:
            return found
        ids = list(dict.fromkeys(c["authorUserId"] for c in comments if c.get("authorUserId")))
        if not ids:
            return found
        try:
            answer = hook(ids)
            if inspect.isawaitable(answer):
                answer = await answer
            for user_id, url in (answer or {}).items():
                if isinstance(url, str) and url.strip():
                    found[user_id] = url.strip()
        except Exception:  # noqa: BLE001 - never fail a list over a picture
            self.log.exception("content: the author_avatars hook failed")
        return found

    @staticmethod
    def comment_json(c: Record, actor: Optional[Actor] = None, edit_window_minutes: int = 0, avatars: Optional[dict[str, str]] = None) -> Record:
        """A public comment; ``mine`` and ``editableUntil`` are about ``actor`` (never the author's id), ``authorAvatarUrl`` comes
        from ``avatars`` (author id to URL)."""
        mine = bool(actor is not None and actor.user_id and c.get("authorUserId") == actor.user_id)
        until = iso(c["createdAt"] + timedelta(minutes=edit_window_minutes)) if mine and edit_window_minutes > 0 else None
        return {"id": c["id"], "parentId": c.get("parentId"), "authorName": c["authorName"],
                "authorAvatarUrl": ((avatars or {}).get(c["authorUserId"]) if c.get("authorUserId") else None) or None, "body": c["body"],
                "createdAt": iso(c["createdAt"]), "editedAt": iso(c.get("editedAt")), "status": c["status"],
                "mine": mine, "editableUntil": until}

    async def public_article(self, slug: str) -> Optional[Record]:
        article = await self.store.get_article_by_slug(slug)
        if article is None or article["status"] != "published" or article.get("publishedAt") is None or article["publishedAt"] > self.now():
            return None
        return article

    async def list_public_comments(self, slug: str, page: int, size: int, actor: Actor) -> Record:
        article = await self.public_article(slug)
        if article is None or article["commentsMode"] == "hidden":
            raise not_found("article not found", "comments_unavailable" if article is not None else "article_not_found")
        if size is None or not 1 <= size <= 100:
            raise bad("size must be from 1 to 100", "size")
        if not 1 <= page <= 1_000_000:
            raise bad("page must be from 1 to 1000000", "page")
        items, total = await self.store.article_comments(article["id"], page, size, actor.user_id)
        window = (await self.get_settings())["editWindowMinutes"]
        avatars = await self.avatars_of(items)
        return {"items": [self.comment_json(c, actor, window, avatars) for c in items], "total": total}

    async def create_comment(self, slug: str, data: Any, actor: Actor) -> Record:
        if not isinstance(data, dict):
            raise bad("the body must be an object")
        article = await self.public_article(slug)
        if article is None:
            raise not_found("article not found", "article_not_found")
        if article["commentsMode"] == "hidden":
            raise not_found("article not found", "comments_unavailable")
        if article["commentsMode"] == "closed":
            raise ContentError(403, "comments are closed for this article", code="comments_closed")
        settings = await self.get_settings()
        signed_in = actor.user_id is not None
        if not signed_in and not settings["allowGuests"]:
            raise ContentError(401, "sign in to comment", code="sign_in_required")
        body = data.get("body")
        if not isinstance(body, str) or not body.strip():
            raise bad("body is required", "body", "comment_body_invalid")
        if len(body) > 5000:
            raise bad("body is at most 5000 characters", "body", "comment_body_invalid")
        author_name, author_email = actor.name or "", None
        if not signed_in:
            author_name = data.get("authorName")
            if not isinstance(author_name, str) or not author_name.strip() or len(author_name.strip()) > 100:
                raise bad("authorName is required (at most 100 characters)", "authorName", "author_name_invalid")
            author_name = author_name.strip()
            email = data.get("authorEmail")
            if email not in (None, ""):
                if not isinstance(email, str) or len(email) > 320 or not _EMAIL.match(email.strip()):
                    raise bad("authorEmail is not a valid address", "authorEmail", "author_email_invalid")
                author_email = email.strip()
        parent_id = data.get("parentId")
        if parent_id is not None:
            parent = await self.store.get_comment(parent_id) if isinstance(parent_id, str) else None
            if parent is None or parent["articleId"] != article["id"] or parent.get("parentId") or parent["status"] != "approved":
                raise bad("parentId must be a top-level approved comment of this article", "parentId", "parent_invalid")
        now = self.now()
        ip_hash = None if signed_in else hash_ip(actor.ip, server_salt())
        if not signed_in and ip_hash:
            if await self.store.count_recent_by_ip(ip_hash, now - timedelta(hours=1)) >= settings["guestRateLimitPerHour"]:
                raise ContentError(429, "too many comments, try again later", code="comment_rate_limited")
        status = "pending"
        trusted = signed_in and (actor.can(COMMENTS_MODERATE) and actor.can_fn is not None or settings["autoApproveUsers"])
        if trusted:
            status = "approved"
        if self._screened(body, settings):
            status = "pending"
        honeypot = isinstance(data.get("website"), str) and data["website"].strip() != ""
        if honeypot:
            status = "spam"
        comment: Record = {
            "id": self.new_id(), "articleId": article["id"], "parentId": parent_id, "authorUserId": actor.user_id,
            "authorName": author_name, "authorEmail": author_email, "body": body, "status": status, "createdAt": now,
            "editedAt": None, "ip": ip_hash, "reportCount": 0,
        }
        await self.store.save_comment(comment)
        if status == "approved":
            await self._sync_count(article["id"])
        elif status == "pending":
            self._notify_pending(article, comment)
        shown = dict(comment)
        if honeypot:
            shown["status"] = "pending"
        return self.comment_json(shown, actor, settings["editWindowMinutes"], await self.avatars_of([shown]))

    def _screened(self, body: str, settings: Record) -> bool:
        """Whether the word filter or the link limit sends a body to moderation."""
        lowered = body.lower()
        return any(self._word_in(lowered, w) for w in settings["wordFilter"]) or count_links(body) > settings["maxLinks"]

    @staticmethod
    def _word_in(text: str, word: str) -> bool:
        word = word.strip().lower()
        if not word:
            return False
        if re.fullmatch(r"\w+", word):
            return re.search(rf"\b{re.escape(word)}\b", text) is not None
        return word in text

    def _notify_pending(self, article: Record, comment: Record) -> None:
        if self.notifications is None:
            return
        try:
            self.notifications.notify({
                "key": f"content.comment.pending:{comment['id']}", "kind": "content.comment.pending", "severity": "info",
                "title": "Comment awaiting moderation", "message": f"{comment['authorName']} on {article['title']}"[:2000],
                "link": "/qcli/content", "requiredPermission": COMMENTS_MODERATE,
                "data": {"commentId": comment["id"], "articleId": article["id"]},
            })
        except Exception as exc:  # noqa: BLE001 - a notification is a courtesy
            self.log.warning("content: notification failed: %s", exc)

    async def _own_comment(self, comment_id: str, actor: Actor) -> Record:
        comment = await self.store.get_comment(comment_id)
        if comment is None or comment["status"] == "deleted":
            raise not_found("comment not found", "comment_not_found")
        if actor.user_id is None:
            raise ContentError(401, "sign in to change a comment", code="sign_in_required")
        if comment.get("authorUserId") != actor.user_id:
            raise ContentError(403, "only the author can change a comment", code="not_comment_author")
        window = (await self.get_settings())["editWindowMinutes"]
        if self.now() - comment["createdAt"] > timedelta(minutes=window):
            raise ContentError(403, "the edit window is over", code="edit_window_over")
        return comment

    async def edit_comment(self, comment_id: str, data: Any, actor: Actor) -> Record:
        comment = await self._own_comment(comment_id, actor)
        body = data.get("body") if isinstance(data, dict) else None
        if not isinstance(body, str) or not body.strip():
            raise bad("body is required", "body", "comment_body_invalid")
        if len(body) > 5000:
            raise bad("body is at most 5000 characters", "body", "comment_body_invalid")
        comment["body"], comment["editedAt"] = body, self.now()
        fields: Record = {"body": body, "editedAt": comment["editedAt"]}
        back = comment["status"] == "approved" and self._screened(body, await self.get_settings())
        if back:  # an edit is screened like a new comment: the filter and the link limit apply again
            comment["status"] = fields["status"] = "pending"
        await self.store.update_comment(comment_id, fields)
        if back:
            await self._sync_count(comment["articleId"])
            article = await self.store.get_article(comment["articleId"])
            if article:
                self._notify_pending(article, comment)
        return self.comment_json(comment, actor, (await self.get_settings())["editWindowMinutes"], await self.avatars_of([comment]))

    async def delete_comment(self, comment_id: str, actor: Actor) -> None:
        comment = await self._own_comment(comment_id, actor)
        await self.store.update_comment(comment_id, {"status": "deleted"})
        self._resolve_notification(comment_id)
        await self._sync_count(comment["articleId"])
        await self.audit(actor, "content.comment.delete", f"comment:{comment_id}", "byAuthor", {"byAuthor": True})

    async def report_comment(self, comment_id: str, data: Any, actor: Actor) -> None:
        comment = await self.store.get_comment(comment_id)
        if comment is None or comment["status"] != "approved":  # only a comment the public can see is reported
            raise not_found("comment not found", "comment_not_found")
        article = await self.store.get_article(comment["articleId"])
        if article is None or article["status"] != "published" or article.get("commentsMode") == "hidden":
            raise not_found("comment not found", "comment_not_found")
        reason = data.get("reason") if isinstance(data, dict) else None
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise bad("reason is required (at most 500 characters)", "reason", "report_reason_invalid")
        now = self.now()
        ip_hash = hash_ip(actor.ip, server_salt())
        settings = await self.get_settings()
        if actor.user_id is None and not settings["allowGuests"]:
            raise ContentError(401, "sign in to report a comment", code="sign_in_required")
        if ip_hash and await self.store.count_recent_reports_by_ip(ip_hash, now - timedelta(hours=1)) >= settings["guestRateLimitPerHour"]:
            raise ContentError(429, "too many reports, try again later", code="report_rate_limited")
        count = await self.store.add_report({"id": self.new_id(), "commentId": comment_id, "reason": reason.strip(),
                                             "reporterUserId": actor.user_id, "reporterIp": None if actor.user_id else ip_hash,
                                             "createdAt": now})
        if count is None:  # the same reporter again: nothing changes
            return
        threshold = settings["reportThreshold"]
        if threshold > 0 and count >= threshold:
            await self.store.update_comment(comment_id, {"status": "pending"})
            await self._sync_count(comment["articleId"])
            comment["status"] = "pending"
            comment["reportCount"] = count
            self._notify_pending(article, comment)
            await self.audit(actor, "content.comment.reported", f"comment:{comment_id}", "back to pending")

    # -- public articles --------------------------------------------------------------------------------------------

    async def list_public_articles(self, params: dict[str, Any]) -> Record:
        query = self._check_query({**params, "status": None, "source": None, "max_size": 100})
        query.status = "published"
        query.published_before = self.now()
        if params.get("sort") is None:
            query.sort = "-publishedAt"
        fallback = params.get("languageFallback")
        if fallback and query.language:
            if not isinstance(fallback, str) or not _LANGUAGE.match(fallback):
                raise bad("languageFallback must be a BCP-47 tag such as en", "languageFallback")
            await self._apply_language_fallback(query, fallback)
        items, total = await self.store.query_articles(query)
        sources = await self._source_map()
        return {"items": [self.public_json(a, summary=True, sources=sources) for a in items], "total": total}

    async def _source_map(self) -> dict[str, Record]:
        return {s["id"]: s for s in await self.store.list_sources()}

    async def public_view(self, article: Record) -> Record:
        return self.public_json(article, sources=await self._source_map())

    async def _apply_language_fallback(self, query: ArticleQuery, fallback: str) -> None:
        """Per group of sources (a source without a group is its own group) only the sources in the requested language, else
        those in the fallback language, else the group's first source by id."""
        language = (query.language or "").lower()
        groups: dict[str, list[Record]] = {}
        sources = sorted(await self.store.list_sources(), key=lambda s: s["id"])
        for source in sources:
            groups.setdefault(source.get("group") or f"\0{source['id']}", []).append(source)
        chosen: list[str] = []
        for members in groups.values():
            picked = [m for m in members if (m.get("language") or "").lower() == language]
            if not picked:
                picked = [m for m in members if (m.get("language") or "").lower() == fallback.lower()]
            if not picked:
                picked = members[:1]
            chosen += [m["id"] for m in picked]
        query.language_sources = chosen
        query.language_known_sources = [s["id"] for s in sources]

    @staticmethod
    def public_json(a: Record, *, summary: bool = False, sources: Optional[dict[str, Record]] = None) -> Record:
        out = {
            "source": source_block((sources or {}).get(a.get("sourceId") or "")),
            "id": a["id"], "kind": a["kind"], "slug": a["slug"], "title": a["title"], "excerpt": a.get("excerpt"),
            "language": a.get("language"), "publishedAt": iso(a.get("publishedAt")), "sourceUrl": a.get("sourceUrl"),
            "coverUrl": a.get("coverUrl"), "commentCount": a.get("commentCount", 0), "categories": list(a.get("categories", [])),
            "tags": list(a.get("tags", [])), "terms": {k: list(v) for k, v in (a.get("terms") or {}).items()},
            "authors": list(a.get("authors", [])),
        }
        if not summary:
            out.update({"body": a.get("body"), "metaTitle": a.get("metaTitle"), "metaDescription": a.get("metaDescription"),
                        "canonicalUrl": a.get("canonicalUrl"), "ogImageUrl": a.get("ogImageUrl"), "commentsMode": a["commentsMode"]})
        return out

    async def public_redirect_target(self, slug: str) -> Optional[str]:
        """The current slug of a public article that once had ``slug``."""
        article = await self.store.find_by_old_slug(slug)
        if article is None or await self.public_article(article["slug"]) is None:
            return None
        return article["slug"]

    async def feed_articles(self, language: Optional[str], category: Optional[str], limit: int) -> list[Record]:
        return await self.store.all_published(self.now(), limit, language=language, category=category)
