"""The in-memory content store (tests, demo, single process): nothing survives a restart."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Optional

from .common import ContentError, DEFAULT_SETTINGS, STATUSES, canonical_source_url, parse_time
from .store import ArticleQuery, CommentQuery, ContentStore, Record


def _dup(value: Any) -> Any:
    return copy.deepcopy(value)


def _time_key(value: Optional[datetime]) -> float:
    return parse_time(value).timestamp() if value is not None else float("-inf")


class MemoryContentStore(ContentStore):
    kind = "memory"

    def __init__(self) -> None:
        self._articles: dict[str, Record] = {}
        self._old_slugs: dict[str, str] = {}  # slug -> article id
        self._revisions: dict[str, dict[int, Record]] = {}
        self._categories: dict[str, Record] = {}
        self._sources: dict[str, Record] = {}
        self._comments: dict[str, Record] = {}
        self._reports: dict[str, list[Record]] = {}
        self._settings: Record = {}

    # -- articles ---------------------------------------------------------------------------------------------------

    def _hydrate(self, article: Record) -> Record:
        out = _dup(article)
        out["oldSlugs"] = sorted(s for s, i in self._old_slugs.items() if i == article["id"])
        return out

    async def get_article(self, article_id: str) -> Optional[Record]:
        article = self._articles.get(article_id)
        return self._hydrate(article) if article else None

    async def get_article_by_slug(self, slug: str) -> Optional[Record]:
        for article in self._articles.values():
            if article["slug"] == slug:
                return self._hydrate(article)
        return None

    async def get_article_by_source_url(self, url: str) -> Optional[Record]:
        for article in self._articles.values():
            if canonical_source_url(article.get("sourceUrl") or "") == canonical_source_url(url):
                return self._hydrate(article)
        return None

    async def find_by_old_slug(self, slug: str) -> Optional[Record]:
        article_id = self._old_slugs.get(slug)
        return await self.get_article(article_id) if article_id else None

    async def slug_taken(self, slug: str, except_id: Optional[str] = None) -> bool:
        if any(a["slug"] == slug and a["id"] != except_id for a in self._articles.values()):
            return True
        owner = self._old_slugs.get(slug)
        return owner is not None and owner != except_id

    async def save_article(self, article: Record, *, old_slug: Optional[str] = None, expected_revision: Optional[int] = None) -> None:
        current = self._articles.get(article["id"])
        if expected_revision is not None and (current is None or current["revision"] != expected_revision):
            raise ContentError(409, "the article changed since it was loaded (stale revision)", "revision")
        for other in self._articles.values():
            if other["id"] == article["id"]:
                continue
            if other["slug"] == article["slug"]:
                raise ContentError(409, "slug already taken", "slug")
            if article.get("sourceUrl") and canonical_source_url(other.get("sourceUrl") or "") == canonical_source_url(article["sourceUrl"]):
                raise ContentError(409, "sourceUrl already exists", "sourceUrl")
        owner = self._old_slugs.get(article["slug"])
        if owner is not None and owner != article["id"]:
            raise ContentError(409, "slug already taken", "slug")
        self._old_slugs.pop(article["slug"], None)
        if old_slug and old_slug != article["slug"]:
            self._old_slugs[old_slug] = article["id"]
        stored = _dup(article)
        stored.pop("oldSlugs", None)
        self._articles[article["id"]] = stored

    async def set_comment_count(self, article_id: str, count: int) -> None:
        if article_id in self._articles:
            self._articles[article_id]["commentCount"] = count

    async def delete_article(self, article_id: str) -> bool:
        if self._articles.pop(article_id, None) is None:
            return False
        for slug in [s for s, i in self._old_slugs.items() if i == article_id]:
            del self._old_slugs[slug]
        self._revisions.pop(article_id, None)
        for comment_id in [c["id"] for c in self._comments.values() if c["articleId"] == article_id]:
            del self._comments[comment_id]
            self._reports.pop(comment_id, None)
        return True

    def _matches(self, a: Record, q: ArticleQuery) -> bool:
        if q.status and a["status"] != q.status:
            return False
        if q.kind and a["kind"] != q.kind:
            return False
        if q.language:
            lang_ok = (a.get("language") or "").lower() == q.language.lower()
            if q.language_sources is None:
                if not lang_ok:
                    return False
            else:
                sid = a.get("sourceId")
                if sid is None or sid not in q.language_known_sources:
                    if not lang_ok:
                        return False
                elif sid not in q.language_sources:
                    return False
        if q.source and a.get("sourceId") != q.source:
            return False
        if q.tag and q.tag.strip().lower() not in a.get("tags", []):
            return False
        if q.category:
            cat = self._categories.get(q.category) or next((c for c in self._categories.values() if c["slug"] == q.category), None)
            if cat is None or cat["id"] not in a.get("categories", []):
                return False
        if q.terms:
            def has(taxonomy: str, values: list[str]) -> bool:
                wanted = {v.lower() for v in values}
                return any(k.lower() == taxonomy.lower() and wanted & {v.lower() for v in vs} for k, vs in (a.get("terms") or {}).items())

            checks = [has(taxonomy, values) for taxonomy, values in q.terms.items()]
            if not (any(checks) if q.match_any else all(checks)):
                return False
        if q.q:
            needle = q.q.lower()
            if not any(needle in (a.get(f) or "").lower() for f in ("title", "excerpt", "body")):
                return False
        if q.published_before is not None:
            published = a.get("publishedAt")
            if a["status"] != "published" or published is None or published > q.published_before:
                return False
        if q.published_from is not None and (a.get("publishedAt") is None or a["publishedAt"] < q.published_from):
            return False
        if q.published_to is not None and (a.get("publishedAt") is None or a["publishedAt"] > q.published_to):
            return False
        return True

    @staticmethod
    def _sort(items: list[Record], sort: str) -> list[Record]:
        descending = sort.startswith("-")
        key = sort.lstrip("-") or "updatedAt"
        if key == "title":
            return sorted(items, key=lambda a: ((a.get("title") or "").lower(), a["id"]), reverse=descending)
        field = "publishedAt" if key == "publishedAt" else "updatedAt"
        return sorted(items, key=lambda a: (_time_key(a.get(field)), a["id"]), reverse=descending)

    async def query_articles(self, query: ArticleQuery) -> tuple[list[Record], int]:
        matching = self._sort([a for a in self._articles.values() if self._matches(a, query)], query.sort)
        start = max(query.page - 1, 0) * query.size
        return [self._hydrate(a) for a in matching[start:start + query.size]], len(matching)

    async def due_scheduled(self, now: datetime) -> list[Record]:
        return [self._hydrate(a) for a in self._articles.values()
                if a["status"] == "scheduled" and a.get("publishAt") is not None and a["publishAt"] <= now]

    async def all_published(self, now: datetime, limit: int, *, language: Optional[str] = None,
                            category: Optional[str] = None) -> list[Record]:
        query = ArticleQuery(status="published", published_before=now, language=language, category=category, page=1,
                             size=limit, sort="-publishedAt")
        return (await self.query_articles(query))[0]

    # -- revisions --------------------------------------------------------------------------------------------------

    async def add_revision(self, article_id: str, revision: int, snapshot: Record, created_at: datetime, created_by: Optional[str]) -> None:
        self._revisions.setdefault(article_id, {})[revision] = {
            "revision": revision, "createdAt": created_at, "createdBy": created_by, "snapshot": _dup(snapshot),
        }

    async def list_revisions(self, article_id: str) -> list[Record]:
        revisions = self._revisions.get(article_id, {})
        return [{k: v for k, v in revisions[r].items() if k != "snapshot"} for r in sorted(revisions, reverse=True)]

    async def get_revision(self, article_id: str, revision: int) -> Optional[Record]:
        found = self._revisions.get(article_id, {}).get(revision)
        return _dup(found) if found else None

    async def prune_revisions(self, article_id: str, keep: int) -> None:
        revisions = self._revisions.get(article_id, {})
        for number in sorted(revisions, reverse=True)[keep:]:
            del revisions[number]

    # -- categories -------------------------------------------------------------------------------------------------

    async def list_categories(self) -> list[Record]:
        out = []
        for c in self._categories.values():
            item = _dup(c)
            item["articleCount"] = sum(1 for a in self._articles.values() if c["id"] in a.get("categories", []))
            out.append(item)
        return sorted(out, key=lambda c: (c.get("position", 0), c["name"].lower()))

    async def get_category(self, category_id: str) -> Optional[Record]:
        found = self._categories.get(category_id)
        return _dup(found) if found else None

    async def get_category_by_slug(self, slug: str) -> Optional[Record]:
        found = next((c for c in self._categories.values() if c["slug"] == slug), None)
        return _dup(found) if found else None

    async def save_category(self, category: Record) -> None:
        if any(c["slug"] == category["slug"] and c["id"] != category["id"] for c in self._categories.values()):
            raise ContentError(409, "slug already taken", "slug")
        self._categories[category["id"]] = {k: v for k, v in _dup(category).items() if k != "articleCount"}

    async def delete_category(self, category_id: str) -> bool:
        removed = self._categories.pop(category_id, None)
        if removed is None:
            return False
        for c in self._categories.values():
            if c.get("parentId") == category_id:
                c["parentId"] = removed.get("parentId")
        for a in self._articles.values():
            if category_id in a.get("categories", []):
                a["categories"] = [c for c in a["categories"] if c != category_id]
        return True

    async def list_taxonomies(self) -> list[Record]:
        counts: dict[str, dict[str, int]] = {}
        for a in self._articles.values():
            for taxonomy, values in (a.get("terms") or {}).items():
                for value in values:
                    counts.setdefault(taxonomy, {}).setdefault(value, 0)
                    counts[taxonomy][value] += 1
        return [{"key": k, "values": [{"value": v, "count": n} for v, n in sorted(counts[k].items())]} for k in sorted(counts)]

    # -- sources ----------------------------------------------------------------------------------------------------

    async def list_sources(self) -> list[Record]:
        return [_dup(s) for s in sorted(self._sources.values(), key=lambda s: (s["name"].lower(), s["id"]))]

    async def get_source(self, source_id: str) -> Optional[Record]:
        found = self._sources.get(source_id)
        return _dup(found) if found else None

    async def save_source(self, source: Record) -> None:
        self._sources[source["id"]] = _dup(source)

    async def delete_source(self, source_id: str) -> bool:
        return self._sources.pop(source_id, None) is not None

    # -- comments ---------------------------------------------------------------------------------------------------

    async def save_comment(self, comment: Record) -> None:
        self._comments[comment["id"]] = _dup(comment)

    async def get_comment(self, comment_id: str) -> Optional[Record]:
        found = self._comments.get(comment_id)
        return _dup(found) if found else None

    async def query_comments(self, query: CommentQuery) -> tuple[list[Record], int]:
        items = [c for c in self._comments.values()
                 if (not query.status or c["status"] == query.status) and (not query.article_id or c["articleId"] == query.article_id)]
        if query.sort == "reported":
            items.sort(key=lambda c: (-c.get("reportCount", 0), _time_key(c["createdAt"]), c["id"]))
        else:
            items.sort(key=lambda c: (-_time_key(c["createdAt"]), c["id"]), reverse=False)
        start = max(query.page - 1, 0) * query.size
        return [_dup(c) for c in items[start:start + query.size]], len(items)

    async def article_comments(self, article_id: str, page: int, size: int, viewer_user_id: Optional[str]) -> tuple[list[Record], int]:
        items = [c for c in self._comments.values() if c["articleId"] == article_id and (
            c["status"] == "approved"
            or (viewer_user_id is not None and c.get("authorUserId") == viewer_user_id and c["status"] == "pending"))]
        items.sort(key=lambda c: (_time_key(c["createdAt"]), c["id"]))
        start = max(page - 1, 0) * size
        return [_dup(c) for c in items[start:start + size]], len(items)

    async def count_approved(self, article_id: str) -> int:
        return sum(1 for c in self._comments.values() if c["articleId"] == article_id and c["status"] == "approved")

    async def count_recent_by_ip(self, ip_hash: str, since: datetime) -> int:
        return sum(1 for c in self._comments.values() if c.get("ip") == ip_hash and c["createdAt"] >= since)

    async def add_report(self, report: Record) -> Optional[int]:
        comment = self._comments.get(report["commentId"])
        if comment is None:
            return None
        for other in self._reports.get(report["commentId"], []):
            if report.get("reporterUserId") and other.get("reporterUserId") == report["reporterUserId"]:
                return None
            if not report.get("reporterUserId") and report.get("reporterIp") and other.get("reporterIp") == report["reporterIp"] \
                    and not other.get("reporterUserId"):
                return None
        self._reports.setdefault(report["commentId"], []).append(_dup(report))
        comment["reportCount"] = int(comment.get("reportCount") or 0) + 1
        return comment["reportCount"]

    async def update_comment(self, comment_id: str, fields: Record) -> bool:
        comment = self._comments.get(comment_id)
        if comment is None:
            return False
        comment.update({k: v for k, v in fields.items() if k in ("status", "body", "editedAt", "reportCount")})
        return True

    async def count_recent_reports_by_ip(self, ip_hash: str, since: datetime) -> int:
        return sum(1 for rs in self._reports.values() for r in rs if r.get("reporterIp") == ip_hash and r["createdAt"] >= since)

    async def list_reports(self, comment_ids: list[str]) -> dict[str, list[Record]]:
        return {i: [_dup(r) for r in self._reports[i]] for i in comment_ids if i in self._reports}

    # -- settings and stats -----------------------------------------------------------------------------------------

    async def get_settings(self) -> Record:
        return _dup(self._settings)

    async def set_settings(self, settings: Record) -> None:
        self._settings = _dup(settings)

    async def stats(self) -> Record:
        counts = {s: 0 for s in STATUSES}
        for a in self._articles.values():
            counts[a["status"]] = counts.get(a["status"], 0) + 1
        return {
            "articles": counts,
            "pendingComments": sum(1 for c in self._comments.values() if c["status"] == "pending"),
            "sources": len(self._sources),
        }
