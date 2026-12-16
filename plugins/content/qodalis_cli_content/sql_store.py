"""The content store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's
connection: tables ``QcliContent*`` created by the migration source ``qcli-content``."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, Optional, Sequence

from qodalis_cli_databases import quote_ident, quote_table
from qodalis_cli_databases.connection import CliSqlConnection, CliSqlSession
from qodalis_cli_databases.dialects import TRANSACTION
from qodalis_cli_databases.runner import CliMigrationDatabaseOptions, CliMigrationRunner, CliMigrationRunOptions

from .common import ContentError, STATUSES, parse_time
from .migrations import content_migrations, table_names
from .store import ArticleQuery, CommentQuery, ContentStore, Record

_CHUNK = 200


def _dt(value: Any) -> Optional[datetime]:
    return parse_time(value)


def _like(text: str) -> str:
    """A ``LIKE`` pattern for a substring (escape character ``!``, the same in every dialect)."""
    escaped = text.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_").replace("[", "![")
    return f"%{escaped}%"


class SqlContentStore(ContentStore):
    """Needs the schema first: :meth:`ready` applies the migration source ``qcli-content`` (or let the databases plugin
    apply it: ``store.migration_source``)."""

    kind = "database"

    def __init__(self, connection: CliSqlConnection, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                 tables: Optional[dict[str, str]] = None, runner: Optional[CliMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        #: The tables' migrations, to add to the databases plugin's runner for the database.
        self.migration_source = content_migrations(self.names, schema)
        self._runner = runner
        self._own_runner = runner is None
        self._table_prefix = table_prefix
        self._ready = False
        self._lock: Optional[asyncio.Lock] = None

    async def ready(self) -> None:
        if self._ready:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._ready:
                return
            runner = self._runner
            if runner is None:
                runner = CliMigrationRunner(
                    "content", CliMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema),
                )
                runner.add_source(self.migration_source)
            else:
                # Only this plugin's schema: its source, applied by itself next to the host's migrations
                runner = CliMigrationRunner(runner.name, runner.options)
                runner.add_source(self.migration_source)
            run = await runner.up(CliMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"content schema: {getattr(run, 'error', '')}")
            self._ready = True

    # -- helpers ----------------------------------------------------------------------------------------------------

    def _t(self, d: str, base: str) -> str:
        return quote_table(d, self.names[base], self.schema)

    async def _tx(self, fn: Any) -> Any:
        """Runs ``fn`` in a transaction; a deadlock is retried once (the transaction was rolled back, nothing was committed), a
        lost race on a unique key is a 409."""
        for attempt in (1, 2):
            try:
                return await self._tx_once(fn)
            except ContentError:
                raise
            except Exception as exc:  # noqa: BLE001
                message = str(exc).lower()
                if attempt == 1 and any(w in message for w in _DEADLOCK_WORDS):
                    continue
                if any(w in message for w in _CONFLICT_WORDS):
                    raise ContentError(409, "slug or sourceUrl already taken" if not any(w in message for w in _DEADLOCK_WORDS)
                                       else "the data changed meanwhile, try again") from exc
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _tx_once(self, fn: Any) -> Any:
        async with self.connection.session() as db:
            tx = TRANSACTION[db.dialect]
            await db.exec(tx["begin"])
            try:
                result = await fn(db)
                await db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

    async def _q(self, sql: str, params: Sequence[Any] = ()) -> list[Record]:
        async with self.connection.session() as db:
            return await db.query(sql, list(params))

    @staticmethod
    def _in(values: Sequence[Any]) -> str:
        return ", ".join("?" for _ in values)

    @staticmethod
    def _chunks(values: list[Any]) -> list[list[Any]]:
        return [values[i:i + _CHUNK] for i in range(0, len(values), _CHUNK)]

    # -- articles ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _article(row: Record) -> Record:
        try:
            authors = json.loads(row.get("Authors") or "[]")
        except ValueError:
            authors = []
        return {
            "id": row["Id"], "kind": row["Kind"], "slug": row["Slug"], "title": row["Title"], "excerpt": row.get("Excerpt"),
            "body": row.get("Body"), "sourceUrl": row.get("SourceUrl"), "sourceId": row.get("SourceId"),
            "coverUrl": row.get("CoverUrl"), "language": row.get("Language"), "authors": authors if isinstance(authors, list) else [],
            "status": row["Status"], "publishAt": _dt(row.get("PublishAt")), "publishedAt": _dt(row.get("PublishedAt")),
            "createdAt": _dt(row["CreatedAt"]), "updatedAt": _dt(row["UpdatedAt"]), "createdBy": row.get("CreatedBy"),
            "updatedBy": row.get("UpdatedBy"), "metaTitle": row.get("MetaTitle"), "metaDescription": row.get("MetaDescription"),
            "canonicalUrl": row.get("CanonicalUrl"), "ogImageUrl": row.get("OgImageUrl"), "commentsMode": row["CommentsMode"],
            "commentCount": int(row.get("CommentCount") or 0), "revision": int(row.get("Revision") or 1),
            "categories": [], "tags": [], "terms": {}, "oldSlugs": [],
        }

    async def _hydrate(self, rows: list[Record]) -> list[Record]:
        articles = [self._article(r) for r in rows]
        by_id = {a["id"]: a for a in articles}
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            for chunk in self._chunks(list(by_id)):
                marks = self._in(chunk)
                for r in await db.query(f"SELECT {q('ArticleId')}, {q('CategoryId')} FROM {self._t(d, 'ContentArticleCategories')} WHERE {q('ArticleId')} IN ({marks})", chunk):
                    by_id[r["ArticleId"]]["categories"].append(r["CategoryId"])
                for r in await db.query(f"SELECT {q('ArticleId')}, {q('Tag')} FROM {self._t(d, 'ContentTags')} WHERE {q('ArticleId')} IN ({marks}) ORDER BY {q('Tag')}", chunk):
                    by_id[r["ArticleId"]]["tags"].append(r["Tag"])
                for r in await db.query(f"SELECT {q('ArticleId')}, {q('Taxonomy')}, {q('Value')} FROM {self._t(d, 'ContentTerms')} WHERE {q('ArticleId')} IN ({marks}) ORDER BY {q('Taxonomy')}, {q('Value')}", chunk):
                    by_id[r["ArticleId"]]["terms"].setdefault(r["Taxonomy"], []).append(r["Value"])
                for r in await db.query(f"SELECT {q('Slug')}, {q('ArticleId')} FROM {self._t(d, 'ContentSlugs')} WHERE {q('ArticleId')} IN ({marks}) ORDER BY {q('Slug')}", chunk):
                    by_id[r["ArticleId"]]["oldSlugs"].append(r["Slug"])
        for a in articles:
            a["categories"].sort()
        return articles

    async def _one(self, column: str, value: Any) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ContentArticles')} WHERE {quote_ident(d, column)} = ?", [value])
        return (await self._hydrate(rows[:1]))[0] if rows else None

    async def get_article(self, article_id: str) -> Optional[Record]:
        return await self._one("Id", article_id)

    async def get_article_by_slug(self, slug: str) -> Optional[Record]:
        return await self._one("Slug", slug)

    async def get_article_by_source_url(self, url: str) -> Optional[Record]:
        return await self._one("SourceUrl", url)

    async def find_by_old_slug(self, slug: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT {q('ArticleId')} FROM {self._t(d, 'ContentSlugs')} WHERE {q('Slug')} = ?", [slug])
        return await self.get_article(rows[0]["ArticleId"]) if rows else None

    async def slug_taken(self, slug: str, except_id: Optional[str] = None) -> bool:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            current = await db.query(f"SELECT {q('Id')} FROM {self._t(d, 'ContentArticles')} WHERE {q('Slug')} = ?", [slug])
            if any(r["Id"] != except_id for r in current):
                return True
            old = await db.query(f"SELECT {q('ArticleId')} FROM {self._t(d, 'ContentSlugs')} WHERE {q('Slug')} = ?", [slug])
            return any(r["ArticleId"] != except_id for r in old)

    async def save_article(self, article: Record, *, old_slug: Optional[str] = None, expected_revision: Optional[int] = None) -> None:
        async def run(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = lambda b: self._t(d, b)  # noqa: E731
            aid = article["id"]
            if expected_revision is not None:
                # The row is locked until the commit: the revision checked is the one replaced
                lock = " FOR UPDATE" if d in ("postgres", "mysql") else ""
                hint = " WITH (UPDLOCK, HOLDLOCK)" if d == "mssql" else ""
                rows = await db.query(f"SELECT {q('Revision')} FROM {t('ContentArticles')}{hint} WHERE {q('Id')} = ?{lock}", [aid])
                if not rows or int(rows[0]["Revision"]) != expected_revision:
                    raise ContentError(409, "the article changed since it was loaded (stale revision)", "revision")
            clash = await db.query(f"SELECT {q('Id')} FROM {t('ContentArticles')} WHERE {q('Slug')} = ? AND {q('Id')} <> ?", [article["slug"], aid])
            if clash:
                raise ContentError(409, "slug already taken", "slug")
            owner = await db.query(f"SELECT {q('ArticleId')} FROM {t('ContentSlugs')} WHERE {q('Slug')} = ?", [article["slug"]])
            if owner and owner[0]["ArticleId"] != aid:
                raise ContentError(409, "slug already taken", "slug")
            if article.get("sourceUrl"):
                dup = await db.query(f"SELECT {q('Id')} FROM {t('ContentArticles')} WHERE {q('SourceUrl')} = ? AND {q('Id')} <> ?", [article["sourceUrl"], aid])
                if dup:
                    raise ContentError(409, "sourceUrl already exists", "sourceUrl")
            await db.query(f"DELETE FROM {t('ContentSlugs')} WHERE {q('Slug')} = ?", [article["slug"]])
            if old_slug and old_slug != article["slug"]:
                await db.query(f"DELETE FROM {t('ContentSlugs')} WHERE {q('Slug')} = ?", [old_slug])
                await db.query(f"INSERT INTO {t('ContentSlugs')} ({q('Slug')}, {q('ArticleId')}) VALUES (?, ?)", [old_slug, aid])
            columns = ["Kind", "Slug", "Title", "Excerpt", "Body", "SourceUrl", "SourceId", "CoverUrl", "Language", "Authors", "Status",
                       "PublishAt", "PublishedAt", "CreatedAt", "UpdatedAt", "CreatedBy", "UpdatedBy", "MetaTitle", "MetaDescription",
                       "CanonicalUrl", "OgImageUrl", "CommentsMode", "CommentCount", "Revision"]
            values = [article["kind"], article["slug"], article["title"], article.get("excerpt"), article.get("body"), article.get("sourceUrl"),
                      article.get("sourceId"), article.get("coverUrl"), article.get("language"),
                      json.dumps(article.get("authors") or [], ensure_ascii=False), article["status"], article.get("publishAt"),
                      article.get("publishedAt"), article["createdAt"], article["updatedAt"], article.get("createdBy"),
                      article.get("updatedBy"), article.get("metaTitle"), article.get("metaDescription"), article.get("canonicalUrl"),
                      article.get("ogImageUrl"), article["commentsMode"], int(article.get("commentCount") or 0), int(article["revision"])]
            exists = await db.query(f"SELECT {q('Id')} FROM {t('ContentArticles')} WHERE {q('Id')} = ?", [aid])
            if exists:
                sets = ", ".join(f"{q(c)} = ?" for c in columns)
                await db.query(f"UPDATE {t('ContentArticles')} SET {sets} WHERE {q('Id')} = ?", values + [aid])
            else:
                names = ", ".join(q(c) for c in ["Id"] + columns)
                await db.query(f"INSERT INTO {t('ContentArticles')} ({names}) VALUES ({self._in(['x'] * (len(columns) + 1))})", [aid] + values)
            for base in ("ContentArticleCategories", "ContentTags", "ContentTerms"):
                await db.query(f"DELETE FROM {t(base)} WHERE {q('ArticleId')} = ?", [aid])
            for cid in dict.fromkeys(article.get("categories") or []):
                await db.query(f"INSERT INTO {t('ContentArticleCategories')} ({q('ArticleId')}, {q('CategoryId')}) VALUES (?, ?)", [aid, cid])
            for tag in dict.fromkeys(article.get("tags") or []):
                await db.query(f"INSERT INTO {t('ContentTags')} ({q('ArticleId')}, {q('Tag')}) VALUES (?, ?)", [aid, tag])
            for taxonomy, vals in (article.get("terms") or {}).items():
                for value in dict.fromkeys(vals):
                    await db.query(f"INSERT INTO {t('ContentTerms')} ({q('ArticleId')}, {q('Taxonomy')}, {q('Value')}) VALUES (?, ?, ?)", [aid, taxonomy, value])

        await self._tx(run)

    async def set_comment_count(self, article_id: str, count: int) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            await db.query(f"UPDATE {self._t(d, 'ContentArticles')} SET {q('CommentCount')} = ? WHERE {q('Id')} = ?", [count, article_id])

    async def delete_article(self, article_id: str) -> bool:
        async def run(db: CliSqlSession) -> bool:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = lambda b: self._t(d, b)  # noqa: E731
            if not await db.query(f"SELECT {q('Id')} FROM {t('ContentArticles')} WHERE {q('Id')} = ?", [article_id]):
                return False
            await db.query(f"DELETE FROM {t('ContentReports')} WHERE {q('CommentId')} IN (SELECT {q('Id')} FROM {t('ContentComments')} WHERE {q('ArticleId')} = ?)", [article_id])
            await db.query(f"DELETE FROM {t('ContentComments')} WHERE {q('ArticleId')} = ?", [article_id])
            for base in ("ContentRevisions", "ContentArticleCategories", "ContentTags", "ContentTerms", "ContentSlugs"):
                await db.query(f"DELETE FROM {t(base)} WHERE {q('ArticleId')} = ?", [article_id])
            await db.query(f"DELETE FROM {t('ContentArticles')} WHERE {q('Id')} = ?", [article_id])
            return True

        return await self._tx(run)

    def _where(self, d: str, query: ArticleQuery) -> tuple[str, list[Any]]:
        q = lambda n: quote_ident(d, n)  # noqa: E731
        t = lambda b: self._t(d, b)  # noqa: E731
        where: list[str] = []
        params: list[Any] = []

        def eq(column: str, value: Any, lower: bool = False) -> None:
            if lower:
                where.append(f"LOWER(a.{q(column)}) = ?")
                params.append(str(value).lower())
            else:
                where.append(f"a.{q(column)} = ?")
                params.append(value)

        if query.status:
            eq("Status", query.status)
        if query.kind:
            eq("Kind", query.kind)
        if query.language and query.language_sources is None:
            eq("Language", query.language, True)
        elif query.language:
            sid = f"a.{q('SourceId')}"
            chosen = list(query.language_sources or [])
            known = list(query.language_known_sources)
            plain = f"LOWER(a.{q('Language')}) = ?"
            plain_params: list[Any] = [query.language.lower()]
            unsourced = f"{sid} IS NULL"
            if known:
                unsourced = f"({sid} IS NULL OR {sid} NOT IN ({', '.join('?' for _ in known)}))"
            clause = f"({unsourced} AND {plain})"
            clause_params: list[Any] = (known if known else []) + plain_params
            if chosen:
                clause = f"({clause} OR {sid} IN ({', '.join('?' for _ in chosen)}))"
                clause_params += chosen
            where.append(clause)
            params.extend(clause_params)
        if query.source:
            eq("SourceId", query.source)
        if query.tag:
            where.append(f"EXISTS (SELECT 1 FROM {t('ContentTags')} x WHERE x.{q('ArticleId')} = a.{q('Id')} AND x.{q('Tag')} = ?)")
            params.append(query.tag.strip().lower())
        if query.category:
            where.append(
                f"EXISTS (SELECT 1 FROM {t('ContentArticleCategories')} x JOIN {t('ContentCategories')} c ON c.{q('Id')} = x.{q('CategoryId')} "
                f"WHERE x.{q('ArticleId')} = a.{q('Id')} AND (c.{q('Id')} = ? OR c.{q('Slug')} = ?))")
            params += [query.category, query.category]
        term_clauses: list[str] = []
        term_params: list[Any] = []
        for taxonomy, values in query.terms.items():
            wanted = [v.lower() for v in values]
            term_clauses.append(f"EXISTS (SELECT 1 FROM {t('ContentTerms')} x WHERE x.{q('ArticleId')} = a.{q('Id')} AND LOWER(x.{q('Taxonomy')}) = ? AND LOWER(x.{q('Value')}) IN ({', '.join('?' for _ in wanted)}))")
            term_params += [taxonomy.lower()] + wanted
        if term_clauses:
            where.append("(" + (" OR " if query.match_any else " AND ").join(term_clauses) + ")")
            params += term_params
        if query.q:
            pattern = _like(query.q)
            where.append("(" + " OR ".join(f"LOWER(a.{q(c)}) LIKE ? ESCAPE '!'" for c in ("Title", "Excerpt", "Body")) + ")")
            params += [pattern, pattern, pattern]
        if query.published_before is not None:
            where.append(f"a.{q('Status')} = 'published' AND a.{q('PublishedAt')} IS NOT NULL AND a.{q('PublishedAt')} <= ?")
            params.append(query.published_before)
        if query.published_from is not None:
            where.append(f"a.{q('PublishedAt')} >= ?")
            params.append(query.published_from)
        if query.published_to is not None:
            where.append(f"a.{q('PublishedAt')} <= ?")
            params.append(query.published_to)
        return (" WHERE " + " AND ".join(where)) if where else "", params

    @staticmethod
    def _page(d: str, order: str, page: int, size: int) -> tuple[str, list[Any]]:
        offset = max(page - 1, 0) * size
        if d == "mssql":
            return f" ORDER BY {order} OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [offset, size]
        return f" ORDER BY {order} LIMIT ? OFFSET ?", [size, offset]

    async def query_articles(self, query: ArticleQuery) -> tuple[list[Record], int]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            where, params = self._where(d, query)
            total = (await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentArticles')} a{where}", params))[0]["n"]
            descending = query.sort.startswith("-")
            key = query.sort.lstrip("-") or "updatedAt"
            direction = "DESC" if descending else "ASC"
            if key == "title":
                order = f"LOWER(a.{q('Title')}) {direction}, a.{q('Id')} {direction}"
            else:
                column = q("PublishedAt" if key == "publishedAt" else "UpdatedAt")
                nulls = f"(CASE WHEN a.{column} IS NULL THEN {1 if descending else 0} ELSE {0 if descending else 1} END) ASC, "
                order = f"{nulls}a.{column} {direction}, a.{q('Id')} {direction}"
            tail, tail_params = self._page(d, order, query.page, query.size)
            rows = await db.query(f"SELECT a.* FROM {self._t(d, 'ContentArticles')} a{where}{tail}", params + tail_params)
        return await self._hydrate(rows), int(total)

    async def due_scheduled(self, now: datetime) -> list[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(
                f"SELECT * FROM {self._t(d, 'ContentArticles')} WHERE {q('Status')} = 'scheduled' AND {q('PublishAt')} IS NOT NULL AND {q('PublishAt')} <= ?", [now])
        return await self._hydrate(rows)

    async def all_published(self, now: datetime, limit: int, *, language: Optional[str] = None,
                            category: Optional[str] = None) -> list[Record]:
        query = ArticleQuery(status="published", published_before=now, language=language, category=category, page=1, size=limit,
                             sort="-publishedAt")
        return (await self.query_articles(query))[0]

    # -- revisions --------------------------------------------------------------------------------------------------

    async def add_revision(self, article_id: str, revision: int, snapshot: Record, created_at: datetime, created_by: Optional[str]) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            try:
                await db.query(
                    f"INSERT INTO {self._t(d, 'ContentRevisions')} ({q('ArticleId')}, {q('Revision')}, {q('Snapshot')}, {q('CreatedAt')}, {q('CreatedBy')}) VALUES (?, ?, ?, ?, ?)",
                    [article_id, revision, json.dumps(snapshot, ensure_ascii=False, default=str), created_at, created_by])
            except Exception as exc:  # noqa: BLE001
                if any(w in str(exc).lower() for w in ("unique", "duplicate", "primary key")):  # a concurrent writer took the revision
                    raise ContentError(409, "the article changed since it was loaded (stale revision)", "revision") from exc
                raise

    async def list_revisions(self, article_id: str) -> list[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(
                f"SELECT {q('Revision')}, {q('CreatedAt')}, {q('CreatedBy')} FROM {self._t(d, 'ContentRevisions')} WHERE {q('ArticleId')} = ? ORDER BY {q('Revision')} DESC", [article_id])
        return [{"revision": int(r["Revision"]), "createdAt": _dt(r["CreatedAt"]), "createdBy": r.get("CreatedBy")} for r in rows]

    async def get_revision(self, article_id: str, revision: int) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(
                f"SELECT * FROM {self._t(d, 'ContentRevisions')} WHERE {q('ArticleId')} = ? AND {q('Revision')} = ?", [article_id, revision])
        if not rows:
            return None
        r = rows[0]
        return {"revision": int(r["Revision"]), "createdAt": _dt(r["CreatedAt"]), "createdBy": r.get("CreatedBy"), "snapshot": json.loads(r["Snapshot"])}

    async def prune_revisions(self, article_id: str, keep: int) -> None:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT {q('Revision')} FROM {self._t(d, 'ContentRevisions')} WHERE {q('ArticleId')} = ? ORDER BY {q('Revision')} DESC", [article_id])
            if len(rows) > keep:
                floor = int(rows[keep - 1]["Revision"])
                await db.query(f"DELETE FROM {self._t(d, 'ContentRevisions')} WHERE {q('ArticleId')} = ? AND {q('Revision')} < ?", [article_id, floor])

    # -- categories -------------------------------------------------------------------------------------------------

    @staticmethod
    def _category(row: Record) -> Record:
        return {"id": row["Id"], "parentId": row.get("ParentId"), "slug": row["Slug"], "name": row["Name"], "position": int(row.get("Position") or 0)}

    async def list_categories(self) -> list[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ContentCategories')}")
            counts = await db.query(f"SELECT {q('CategoryId')}, COUNT(*) AS n FROM {self._t(d, 'ContentArticleCategories')} GROUP BY {q('CategoryId')}")
        by_count = {r["CategoryId"]: int(r["n"]) for r in counts}
        out = [{**self._category(r), "articleCount": by_count.get(r["Id"], 0)} for r in rows]
        return sorted(out, key=lambda c: (c["position"], c["name"].lower()))

    async def get_category(self, category_id: str) -> Optional[Record]:
        return await self._category_where("Id", category_id)

    async def get_category_by_slug(self, slug: str) -> Optional[Record]:
        return await self._category_where("Slug", slug)

    async def _category_where(self, column: str, value: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ContentCategories')} WHERE {quote_ident(d, column)} = ?", [value])
        return self._category(rows[0]) if rows else None

    async def save_category(self, category: Record) -> None:
        async def run(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentCategories")
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Slug')} = ? AND {q('Id')} <> ?", [category["slug"], category["id"]]):
                raise ContentError(409, "slug already taken", "slug")
            values = [category.get("parentId"), category["slug"], category["name"], int(category.get("position") or 0)]
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [category["id"]]):
                await db.query(f"UPDATE {t} SET {q('ParentId')} = ?, {q('Slug')} = ?, {q('Name')} = ?, {q('Position')} = ? WHERE {q('Id')} = ?", values + [category["id"]])
            else:
                await db.query(f"INSERT INTO {t} ({q('Id')}, {q('ParentId')}, {q('Slug')}, {q('Name')}, {q('Position')}) VALUES (?, ?, ?, ?, ?)", [category["id"]] + values)

        await self._tx(run)

    async def delete_category(self, category_id: str) -> bool:
        async def run(db: CliSqlSession) -> bool:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentCategories")
            rows = await db.query(f"SELECT {q('ParentId')} FROM {t} WHERE {q('Id')} = ?", [category_id])
            if not rows:
                return False
            await db.query(f"UPDATE {t} SET {q('ParentId')} = ? WHERE {q('ParentId')} = ?", [rows[0].get("ParentId"), category_id])
            await db.query(f"DELETE FROM {self._t(d, 'ContentArticleCategories')} WHERE {q('CategoryId')} = ?", [category_id])
            await db.query(f"DELETE FROM {t} WHERE {q('Id')} = ?", [category_id])
            return True

        return await self._tx(run)

    async def list_taxonomies(self) -> list[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(
                f"SELECT {q('Taxonomy')}, {q('Value')}, COUNT(*) AS n FROM {self._t(d, 'ContentTerms')} GROUP BY {q('Taxonomy')}, {q('Value')} ORDER BY {q('Taxonomy')}, {q('Value')}")
        out: dict[str, list[Record]] = {}
        for r in rows:
            out.setdefault(r["Taxonomy"], []).append({"value": r["Value"], "count": int(r["n"])})
        return [{"key": k, "values": v} for k, v in out.items()]

    # -- sources ----------------------------------------------------------------------------------------------------

    @staticmethod
    def _source(row: Record) -> Record:
        def loads(text: Any, default: Any) -> Any:
            try:
                value = json.loads(text) if text else default
            except ValueError:
                return default
            return value if isinstance(value, type(default)) else default

        return {
            "id": row["Id"], "name": row["Name"], "feedUrl": row["FeedUrl"], "enabled": bool(row["Enabled"]),
            "requireApproval": bool(row["RequireApproval"]), "summaryLength": int(row["SummaryLength"]),
            "allowImages": bool(row["AllowImages"]), "language": row.get("Language"), "terms": loads(row.get("Terms"), {}),
            "categories": loads(row.get("Categories"), []), "intervalMinutes": int(row["IntervalMinutes"]),
            "lastFetchedAt": _dt(row.get("LastFetchedAt")), "lastError": row.get("LastError"),
            "excludeUrlPatterns": loads(row.get("ExcludeUrlPatterns"), []),
            "maxAgeDays": int(row["MaxAgeDays"]) if row.get("MaxAgeDays") is not None else None,
            "shortName": row.get("ShortName"), "color": row.get("Color"), "website": row.get("Website"), "group": row.get("GroupKey"),
        }

    async def list_sources(self) -> list[Record]:
        async with self.connection.session() as db:
            rows = await db.query(f"SELECT * FROM {self._t(db.dialect, 'ContentSources')}")
        return sorted((self._source(r) for r in rows), key=lambda s: (s["name"].lower(), s["id"]))

    async def get_source(self, source_id: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ContentSources')} WHERE {quote_ident(d, 'Id')} = ?", [source_id])
        return self._source(rows[0]) if rows else None

    async def save_source(self, source: Record) -> None:
        async def run(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentSources")
            columns = ["Name", "FeedUrl", "Enabled", "RequireApproval", "SummaryLength", "AllowImages", "Language", "Terms", "Categories",
                       "IntervalMinutes", "LastFetchedAt", "LastError",
                       "ExcludeUrlPatterns", "MaxAgeDays", "ShortName", "Color", "Website", "GroupKey"]
            values = [source["name"], source["feedUrl"], int(bool(source.get("enabled", True))), int(bool(source.get("requireApproval"))),
                      int(source.get("summaryLength") or 300), int(bool(source.get("allowImages"))), source.get("language"),
                      json.dumps(source.get("terms") or {}, ensure_ascii=False), json.dumps(source.get("categories") or [], ensure_ascii=False),
                      int(source.get("intervalMinutes") or 60), source.get("lastFetchedAt"), source.get("lastError"),
                      json.dumps(source.get("excludeUrlPatterns") or [], ensure_ascii=False), source.get("maxAgeDays"),
                      source.get("shortName"), source.get("color"), source.get("website"), source.get("group")]
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [source["id"]]):
                await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c in columns)} WHERE {q('Id')} = ?", values + [source["id"]])
            else:
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in ['Id'] + columns)}) VALUES ({self._in(['x'] * (len(columns) + 1))})", [source["id"]] + values)

        await self._tx(run)

    async def delete_source(self, source_id: str) -> bool:
        async with self.connection.session() as db:
            d = db.dialect
            t = self._t(d, "ContentSources")
            q = quote_ident(d, "Id")
            exists = await db.query(f"SELECT {q} FROM {t} WHERE {q} = ?", [source_id])
            if exists:
                await db.query(f"DELETE FROM {t} WHERE {q} = ?", [source_id])
            return bool(exists)

    # -- comments ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _comment(row: Record) -> Record:
        return {
            "id": row["Id"], "articleId": row["ArticleId"], "parentId": row.get("ParentId"), "authorUserId": row.get("AuthorUserId"),
            "authorName": row["AuthorName"], "authorEmail": row.get("AuthorEmail"), "body": row["Body"], "status": row["Status"],
            "createdAt": _dt(row["CreatedAt"]), "editedAt": _dt(row.get("EditedAt")), "ip": row.get("Ip"),
            "reportCount": int(row.get("ReportCount") or 0),
        }

    async def save_comment(self, comment: Record) -> None:
        async def run(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentComments")
            columns = ["ArticleId", "ParentId", "AuthorUserId", "AuthorName", "AuthorEmail", "Body", "Status", "CreatedAt", "EditedAt", "Ip", "ReportCount"]
            values = [comment["articleId"], comment.get("parentId"), comment.get("authorUserId"), comment["authorName"], comment.get("authorEmail"),
                      comment["body"], comment["status"], comment["createdAt"], comment.get("editedAt"), comment.get("ip"),
                      int(comment.get("reportCount") or 0)]
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [comment["id"]]):
                await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c in columns)} WHERE {q('Id')} = ?", values + [comment["id"]])
            else:
                await db.query(f"INSERT INTO {t} ({', '.join(q(c) for c in ['Id'] + columns)}) VALUES ({self._in(['x'] * (len(columns) + 1))})", [comment["id"]] + values)

        await self._tx(run)

    async def get_comment(self, comment_id: str) -> Optional[Record]:
        async with self.connection.session() as db:
            d = db.dialect
            rows = await db.query(f"SELECT * FROM {self._t(d, 'ContentComments')} WHERE {quote_ident(d, 'Id')} = ?", [comment_id])
        return self._comment(rows[0]) if rows else None

    async def query_comments(self, query: CommentQuery) -> tuple[list[Record], int]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            where, params = [], []
            if query.status:
                where.append(f"{q('Status')} = ?")
                params.append(query.status)
            if query.article_id:
                where.append(f"{q('ArticleId')} = ?")
                params.append(query.article_id)
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            t = self._t(d, "ContentComments")
            total = (await db.query(f"SELECT COUNT(*) AS n FROM {t}{clause}", params))[0]["n"]
            if query.sort == "reported":
                order = f"{q('ReportCount')} DESC, {q('CreatedAt')} ASC, {q('Id')} ASC"
            else:
                order = f"{q('CreatedAt')} DESC, {q('Id')} DESC"
            tail, tail_params = self._page(d, order, query.page, query.size)
            rows = await db.query(f"SELECT * FROM {t}{clause}{tail}", params + tail_params)
        return [self._comment(r) for r in rows], int(total)

    async def article_comments(self, article_id: str, page: int, size: int, viewer_user_id: Optional[str]) -> tuple[list[Record], int]:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentComments")
            clause = f" WHERE {q('ArticleId')} = ? AND ({q('Status')} = 'approved'"
            params: list[Any] = [article_id]
            if viewer_user_id is not None:
                clause += f" OR ({q('AuthorUserId')} = ? AND {q('Status')} = 'pending')"
                params.append(viewer_user_id)
            clause += ")"
            total = (await db.query(f"SELECT COUNT(*) AS n FROM {t}{clause}", params))[0]["n"]
            tail, tail_params = self._page(d, f"{q('CreatedAt')} ASC, {q('Id')} ASC", page, size)
            rows = await db.query(f"SELECT * FROM {t}{clause}{tail}", params + tail_params)
        return [self._comment(r) for r in rows], int(total)

    async def count_approved(self, article_id: str) -> int:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentComments')} WHERE {q('ArticleId')} = ? AND {q('Status')} = 'approved'", [article_id])
        return int(rows[0]["n"])

    async def count_recent_by_ip(self, ip_hash: str, since: datetime) -> int:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentComments')} WHERE {q('Ip')} = ? AND {q('CreatedAt')} >= ?", [ip_hash, since])
        return int(rows[0]["n"])

    async def add_report(self, report: Record) -> Optional[int]:
        # One report per reporter (the signed-in user, else the hashed address): a unique index on (CommentId, ReporterKey)
        # decides, also between two requests at once; the counter goes up in the same transaction.
        key = f"u:{report['reporterUserId']}" if report.get("reporterUserId") else (f"i:{report['reporterIp']}" if report.get("reporterIp") else f"r:{report['id']}")

        async def run(db: CliSqlSession) -> Optional[int]:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentReports")
            c = self._t(d, "ContentComments")
            if await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('CommentId')} = ? AND {q('ReporterKey')} = ?", [report["commentId"], key]):
                return None
            await db.query(
                f"INSERT INTO {t} ({q('Id')}, {q('CommentId')}, {q('Reason')}, {q('ReporterUserId')}, {q('ReporterIp')}, {q('ReporterKey')}, {q('CreatedAt')}) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [report["id"], report["commentId"], report["reason"], report.get("reporterUserId"), report.get("reporterIp"), key, report["createdAt"]])
            await db.query(f"UPDATE {c} SET {q('ReportCount')} = {q('ReportCount')} + 1 WHERE {q('Id')} = ?", [report["commentId"]])
            rows = await db.query(f"SELECT {q('ReportCount')} AS n FROM {c} WHERE {q('Id')} = ?", [report["commentId"]])
            return int(rows[0]["n"]) if rows else None

        try:
            return await self._tx(run)
        except ContentError as exc:
            if exc.status == 409:  # lost the race to the same reporter
                return None
            raise

    async def update_comment(self, comment_id: str, fields: Record) -> bool:
        columns = {"status": "Status", "body": "Body", "editedAt": "EditedAt", "reportCount": "ReportCount"}
        chosen = [(columns[k], v) for k, v in fields.items() if k in columns]
        if not chosen:
            return False

        async def run(db: CliSqlSession) -> bool:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentComments")
            rows = await db.query(f"SELECT {q('Id')} FROM {t} WHERE {q('Id')} = ?", [comment_id])
            if not rows:
                return False
            await db.query(f"UPDATE {t} SET {', '.join(q(c) + ' = ?' for c, _ in chosen)} WHERE {q('Id')} = ?", [v for _, v in chosen] + [comment_id])
            return True

        return await self._tx(run)

    async def count_recent_reports_by_ip(self, ip_hash: str, since: datetime) -> int:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentReports')} WHERE {q('ReporterIp')} = ? AND {q('CreatedAt')} >= ?", [ip_hash, since])
        return int(rows[0]["n"])

    async def list_reports(self, comment_ids: list[str]) -> dict[str, list[Record]]:
        out: dict[str, list[Record]] = {}
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            for chunk in self._chunks(list(comment_ids)):
                rows = await db.query(
                    f"SELECT * FROM {self._t(d, 'ContentReports')} WHERE {q('CommentId')} IN ({self._in(chunk)}) ORDER BY {q('CreatedAt')}", chunk)
                for r in rows:
                    out.setdefault(r["CommentId"], []).append({
                        "id": r["Id"], "commentId": r["CommentId"], "reason": r["Reason"], "reporterUserId": r.get("ReporterUserId"), "reporterIp": r.get("ReporterIp"),
                        "createdAt": _dt(r["CreatedAt"])})
        return out

    # -- settings and stats -----------------------------------------------------------------------------------------

    async def get_settings(self) -> Record:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            rows = await db.query(f"SELECT {q('Key')}, {q('Value')} FROM {self._t(d, 'ContentSettings')}")
        out: Record = {}
        for r in rows:
            try:
                out[r["Key"]] = json.loads(r["Value"])
            except ValueError:
                continue
        return out

    async def set_settings(self, settings: Record) -> None:
        async def run(db: CliSqlSession) -> None:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            t = self._t(d, "ContentSettings")
            await db.query(f"DELETE FROM {t}")
            for key, value in settings.items():
                await db.query(f"INSERT INTO {t} ({q('Key')}, {q('Value')}) VALUES (?, ?)", [key, json.dumps(value, ensure_ascii=False)])

        await self._tx(run)

    async def stats(self) -> Record:
        async with self.connection.session() as db:
            d = db.dialect
            q = lambda n: quote_ident(d, n)  # noqa: E731
            counts = {s: 0 for s in STATUSES}
            for r in await db.query(f"SELECT {q('Status')}, COUNT(*) AS n FROM {self._t(d, 'ContentArticles')} GROUP BY {q('Status')}"):
                counts[r["Status"]] = int(r["n"])
            pending = (await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentComments')} WHERE {q('Status')} = 'pending'"))[0]["n"]
            sources = (await db.query(f"SELECT COUNT(*) AS n FROM {self._t(d, 'ContentSources')}"))[0]["n"]
        return {"articles": counts, "pendingComments": int(pending), "sources": int(sources)}


_DEADLOCK_WORDS = ("deadlock", "could not serialize", "serialization failure", "lock wait timeout")
_CONFLICT_WORDS = ("unique", "duplicate", "primary key") + _DEADLOCK_WORDS


def _conflict_as_409(fn: Any) -> Any:
    """A race lost on a write outside a transaction (unique or primary key violation, deadlock, serialization failure) is a 409."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        for attempt in (1, 2):
            try:
                return await fn(*args, **kwargs)
            except ContentError:
                raise
            except Exception as exc:  # noqa: BLE001
                if attempt == 1 and any(w in str(exc).lower() for w in _DEADLOCK_WORDS):  # nothing was committed: once more
                    continue
                if any(w in str(exc).lower() for w in _CONFLICT_WORDS):
                    raise ContentError(409, "the data changed meanwhile, try again") from exc
                raise
        raise AssertionError("unreachable")  # pragma: no cover

    return wrapper


for _name in ("set_comment_count", "delete_source", "save_source", "add_revision", "prune_revisions", "save_comment", "update_comment",
              "set_settings", "delete_article", "save_category", "delete_category", "bulk_set_status"):
    if hasattr(SqlContentStore, _name):
        setattr(SqlContentStore, _name, _conflict_as_409(getattr(SqlContentStore, _name)))
