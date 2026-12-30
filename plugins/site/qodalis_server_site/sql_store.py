"""The site store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's
connection: tables ``QdSite*`` created by the migration source ``qd-site`` (the Node plugin's ``sql-store.ts``).  Documents
and other structures are kept as JSON text; times as ISO text."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional, Sequence

from qodalis_server_databases import quote_ident, quote_table
from qodalis_server_databases.connection import QdSqlConnection, QdSqlSession
from qodalis_server_databases.dialects import TRANSACTION
from qodalis_server_databases.runner import QdMigrationDatabaseOptions, QdMigrationRunner, QdMigrationRunOptions

from .migrations import site_migrations, table_names
from .model import Record, RevisionConflictError, StoreConflictError, to_iso
from .store import SiteStore

_CHUNK = 400
_PAGE_PUBLISH_COLUMNS = ("Status", "PublishedRevision", "PublishedAt")
_ROWS_PER_INSERT = 40
_DEADLOCK_WORDS = ("deadlock", "could not serialize", "serialization failure", "lock wait timeout")


def is_deadlock(exc: BaseException) -> bool:
    """A deadlock or serialization failure: the database rolled the transaction back and it may be run again."""
    message = str(exc).lower()
    code = str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "")
    return code in ("40P01", "40001") or any(w in message for w in _DEADLOCK_WORDS)


def is_unique_violation(exc: BaseException) -> bool:
    """True for the error a database raises when a unique or primary key is violated (PostgreSQL, MySQL, SQL Server, SQLite)."""
    message = str(exc).lower()
    code = str(getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None) or "")
    return code == "23505" or "unique" in message or "duplicate" in message or "primary key" in message


def _s(v: Any) -> Optional[str]:
    return None if v is None else str(v)


def _n(v: Any) -> int:
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _n_or_none(v: Any) -> Optional[int]:
    return None if v is None else int(v)


def _flag(v: Any) -> bool:
    return v is True or v == 1 or v == "1"


def _json(v: Any, fallback: Any) -> Any:
    if v is None:
        return fallback
    try:
        return json.loads(str(v))
    except ValueError:
        return fallback


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def _like_escape(s: str) -> str:
    return "".join("!" + c if c in "!%_" else c for c in s)


class _Ctx:
    def __init__(self, db: QdSqlSession, names: dict[str, str], schema: Optional[str]) -> None:
        self.db = db
        self._names = names
        self._schema = schema

    def t(self, base: str) -> str:
        return quote_table(self.db.dialect, self._names[base], self._schema)

    def q(self, name: str) -> str:
        return quote_ident(self.db.dialect, name)


def _page_sql(dialect: str, skip: int, take: int) -> tuple[str, list[int]]:
    if dialect == "mssql":
        return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, take]
    return " LIMIT ? OFFSET ?", [take, skip]


# -- mappers ----------------------------------------------------------------------------------------------------------

def _site_values(s: Record) -> list[tuple[str, Any]]:
    return [
        ("Name", s["name"]), ("PathPrefix", s["pathPrefix"]), ("Hosts", _dump(s["hosts"])), ("BaseUrl", s["baseUrl"]), ("Language", s["language"]),
        ("Title", s["title"]), ("Description", s["description"]), ("LogoMediaId", s["logoMediaId"]), ("FaviconMediaId", s["faviconMediaId"]),
        ("HeaderMenuId", s["headerMenuId"]), ("FooterMenuId", s["footerMenuId"]), ("FooterText", s["footerText"]),
        ("Indexable", 1 if s["indexable"] else 0), ("Theme", _dump(s["theme"])), ("HomePageId", s["homePageId"]),
        ("DataCollections", _dump(s["dataCollections"])), ("Header", s["header"]), ("Footer", s["footer"]), ("MediaFolder", s.get("mediaFolder") or None), ("ActiveVersionId", s["activeVersionId"]), ("Revision", s["revision"]), ("CreatedAt", s["createdAt"]), ("UpdatedAt", s["updatedAt"]),
    ]


def _site_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "name": str(r["Name"]), "pathPrefix": str(r["PathPrefix"]), "hosts": _json(r["Hosts"], []), "baseUrl": str(r["BaseUrl"]),
        "language": str(r["Language"]), "title": str(r["Title"]), "description": str(r["Description"]), "logoMediaId": _s(r["LogoMediaId"]),
        "faviconMediaId": _s(r["FaviconMediaId"]), "headerMenuId": _s(r["HeaderMenuId"]), "footerMenuId": _s(r["FooterMenuId"]),
        "footerText": str(r["FooterText"] or ""), "indexable": _flag(r["Indexable"]), "theme": _json(r["Theme"], {}), "homePageId": str(r["HomePageId"]),
        "dataCollections": _json(r.get("DataCollections"), []), "header": _s(r.get("Header")), "footer": _s(r.get("Footer")), "mediaFolder": str(r.get("MediaFolder") or ""), "activeVersionId": _s(r["ActiveVersionId"]), "revision": _n(r["Revision"]), "createdAt": to_iso(r["CreatedAt"]) or "",
        "updatedAt": to_iso(r["UpdatedAt"]) or "",
    }


def _page_values(p: Record) -> list[tuple[str, Any]]:
    return [
        ("SiteId", p["siteId"]), ("ParentId", p["parentId"]), ("Slug", p["slug"]), ("Title", p["title"]), ("Position", p["position"]),
        ("Layout", p["layout"]), ("Document", _dump(p["document"])), ("SeoTitle", p["seoTitle"]), ("SeoDescription", p["seoDescription"]),
        ("SeoOgImageMediaId", p["seoOgImageMediaId"]), ("SeoCanonicalUrl", p["seoCanonicalUrl"]), ("SeoNoindex", 1 if p["seoNoindex"] else 0),
        ("InSitemap", 1 if p["inSitemap"] else 0), ("Header", p["header"]), ("Footer", p["footer"]), ("Kind", p["kind"]), ("ItemCollection", p["itemCollection"]), ("Status", p["status"]), ("PublishedRevision", p["publishedRevision"]),
        ("PublishedAt", p["publishedAt"]), ("Revision", p["revision"]), ("CreatedAt", p["createdAt"]), ("UpdatedAt", p["updatedAt"]),
        ("CreatedBy", p["createdBy"]), ("UpdatedBy", p["updatedBy"]),
    ]


def _page_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "siteId": str(r["SiteId"]), "parentId": str(r["ParentId"]), "slug": str(r["Slug"]), "title": str(r["Title"]),
        "position": _n(r["Position"]), "layout": str(r["Layout"]), "document": _json(r["Document"], {"version": 1, "blocks": []}),
        "seoTitle": str(r["SeoTitle"] or ""), "seoDescription": str(r["SeoDescription"] or ""), "seoOgImageMediaId": _s(r["SeoOgImageMediaId"]),
        "seoCanonicalUrl": str(r["SeoCanonicalUrl"] or ""), "seoNoindex": _flag(r["SeoNoindex"]), "inSitemap": _flag(r["InSitemap"]),
        "header": _s(r.get("Header")) or "default", "footer": _s(r.get("Footer")) or "default",
        "kind": "item" if r.get("Kind") == "item" else "page", "itemCollection": str(r.get("ItemCollection") or ""), "status": str(r["Status"]), "publishedRevision": _n_or_none(r["PublishedRevision"]), "publishedAt": to_iso(r["PublishedAt"]),
        "revision": _n(r["Revision"]), "createdAt": to_iso(r["CreatedAt"]) or "", "updatedAt": to_iso(r["UpdatedAt"]) or "",
        "createdBy": _s(r["CreatedBy"]), "updatedBy": _s(r["UpdatedBy"]),
    }


def _revision_from(r: Record) -> Record:
    return {"pageId": str(r["PageId"]), "revision": _n(r["Revision"]), "snapshot": _json(r["Snapshot"], {}), "createdAt": to_iso(r["CreatedAt"]) or "",
            "createdBy": _s(r["CreatedBy"])}


def _menu_from(r: Record) -> Record:
    return {"id": str(r["Id"]), "siteId": str(r["SiteId"]), "name": str(r["Name"]), "items": _json(r["Items"], []), "updatedAt": to_iso(r["UpdatedAt"]) or ""}


def _part_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "siteId": str(r["SiteId"]), "kind": str(r["Kind"]), "name": str(r["Name"]), "document": _json(r["Document"], {"version": 1, "blocks": []}),
        "revision": _n(r["Revision"]), "createdAt": to_iso(r["CreatedAt"]) or "", "updatedAt": to_iso(r["UpdatedAt"]) or "",
        "createdBy": _s(r["CreatedBy"]), "updatedBy": _s(r["UpdatedBy"]),
    }


def _form_values(f: Record) -> list[tuple[str, Any]]:
    return [
        ("SiteId", f["siteId"]), ("Name", f["name"]), ("Fields", _dump(f["fields"])), ("SubmitLabel", f["submitLabel"]),
        ("SuccessMessage", f["successMessage"]), ("ErrorMessage", f["errorMessage"]), ("ConsentLabel", f["consentLabel"]),
        ("Notify", 1 if f["notify"] else 0), ("RetentionDays", f["retentionDays"]), ("PublicFields", _dump(f["publicFields"])),
        ("UpdatedAt", f["updatedAt"]),
    ]


def _form_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "siteId": str(r["SiteId"]), "name": str(r["Name"]), "fields": _json(r["Fields"], []), "submitLabel": str(r["SubmitLabel"]),
        "successMessage": str(r["SuccessMessage"]), "errorMessage": str(r["ErrorMessage"]), "consentLabel": _s(r["ConsentLabel"]),
        "notify": _flag(r["Notify"]), "retentionDays": _n(r["RetentionDays"]), "publicFields": _json(r.get("PublicFields"), []), "updatedAt": to_iso(r["UpdatedAt"]) or "",
    }


def _submission_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "formId": str(r["FormId"]), "siteId": str(r["SiteId"]), "createdAt": to_iso(r["CreatedAt"]) or "",
        "data": _json(r["Data"], {}), "pagePath": str(r["PagePath"] or ""), "ipHash": str(r["IpHash"] or ""), "status": str(r["Status"]),
    }


def _media_values(m: Record) -> list[tuple[str, Any]]:
    return [
        ("SiteId", m["siteId"]), ("Path", m["path"]), ("FileName", m["fileName"]), ("ContentType", m["contentType"]), ("Etag", m["etag"]), ("Size", m["size"]), ("Width", m["width"]),
        ("Height", m["height"]), ("Alt", m["alt"]), ("CreatedAt", m["createdAt"]), ("CreatedBy", m["createdBy"]),
    ]


def _media_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "siteId": str(r["SiteId"]), "path": str(r["Path"]), "fileName": str(r["FileName"]), "contentType": str(r["ContentType"]),
        "etag": str(r["Etag"] or ""), "size": _n(r["Size"]),
        "width": _n_or_none(r["Width"]), "height": _n_or_none(r["Height"]), "alt": str(r["Alt"] or ""), "createdAt": to_iso(r["CreatedAt"]) or "",
        "createdBy": _s(r["CreatedBy"]),
    }


def _version_from(r: Record) -> Record:
    return {
        "id": str(r["Id"]), "siteId": str(r["SiteId"]), "number": _n(r["Number"]), "createdAt": to_iso(r["CreatedAt"]) or "", "createdBy": _s(r["CreatedBy"]),
        "engineVersion": str(r["EngineVersion"]), "routes": _json(r["Routes"], []), "fileCount": _n(r["FileCount"]), "note": str(r["Note"] or ""),
        "warnings": _json(r.get("Warnings"), []),
        # A version made before step 5 has none: the key is left out, nothing is invented
        **({"siteRevision": _n(r["SiteRevision"])} if r.get("SiteRevision") is not None else {}),
    }


def _file_from(r: Record) -> Record:
    return {"path": str(r["Path"]), "contentType": str(r["ContentType"]), "status": _n(r["Status"]), "content": str(r["Content"] or ""), "etag": str(r["ETag"])}


def _redirect_values(r: Record) -> list[tuple[str, Any]]:
    return [("Id", r["id"]), ("SiteId", r["siteId"]), ("FromPath", r["fromPath"]), ("ToPath", r["toPath"]), ("Auto", 1 if r["auto"] else 0), ("CreatedAt", r["createdAt"])]


def _redirect_from(r: Record) -> Record:
    return {"id": str(r["Id"]), "siteId": str(r["SiteId"]), "fromPath": str(r["FromPath"]), "toPath": str(r["ToPath"]), "auto": _flag(r["Auto"]),
            "createdAt": to_iso(r["CreatedAt"]) or ""}


def _dataset_values(d: Record) -> list[tuple[str, Any]]:
    return [("Name", d["name"]), ("Source", d["source"]), ("Query", d["query"]), ("KeyField", d["keyField"]), ("Fields", _dump(d["fields"])),
            ("CreatedAt", d["createdAt"]), ("UpdatedAt", d["updatedAt"])]


def _dataset_from(r: Record) -> Record:
    return {"id": str(r["Id"]), "name": str(r["Name"]), "source": str(r["Source"]), "query": str(r["Query"]), "keyField": _s(r["KeyField"]),
            "fields": _json(r["Fields"], []), "createdAt": to_iso(r["CreatedAt"]) or "", "updatedAt": to_iso(r["UpdatedAt"]) or ""}


class SqlSiteStore(SiteStore):
    """Needs the schema first: :meth:`ready` applies the migration source ``qd-site`` (or let the databases plugin apply it:
    ``store.migration_source``)."""

    kind = "database"

    def __init__(self, connection: QdSqlConnection, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                 tables: Optional[dict[str, str]] = None, runner: Optional[QdMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        #: The tables' migrations, to add to the databases plugin's runner for the database.
        self.migration_source = site_migrations(self.names, schema)
        self._runner = runner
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
            if self._runner is None:
                runner = QdMigrationRunner("site", QdMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema))
            else:
                # Only this plugin's schema: its source, applied by itself next to the host's migrations
                runner = QdMigrationRunner(self._runner.name, self._runner.options)
            runner.add_source(self.migration_source)
            run = await runner.up(QdMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"site schema: {getattr(run, 'error', '')}")
            self._ready = True

    # -- helpers ----------------------------------------------------------------------------------------------------

    async def _session(self, fn: Any) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(_Ctx(db, self.names, self.schema))

    async def _tx(self, fn: Any) -> Any:
        """One transaction; a deadlock is retried once, and only then is it an error."""
        async def run(c: _Ctx) -> Any:
            tx = TRANSACTION[c.db.dialect]
            for attempt in (1, 2):
                await c.db.exec(tx["begin"])
                try:
                    result = await fn(c)
                    await c.db.exec(tx["commit"])
                    return result
                except BaseException as exc:
                    try:
                        await c.db.exec(tx["rollback"])
                    except Exception:  # noqa: BLE001 - the original error wins
                        pass
                    if attempt == 1 and isinstance(exc, Exception) and is_deadlock(exc):
                        continue
                    raise
            raise AssertionError("unreachable")  # pragma: no cover

        return await self._session(run)

    @staticmethod
    def _where(c: _Ctx, where: Sequence[tuple[str, Any]]) -> str:
        return " AND ".join(f"{c.q(n)} = ?" for n, _ in where)

    async def _insert(self, c: _Ctx, base: str, values: Sequence[tuple[str, Any]]) -> None:
        await c.db.query(f"INSERT INTO {c.t(base)} ({', '.join(c.q(n) for n, _ in values)}) VALUES ({_marks(len(values))})", [v for _, v in values])

    async def _update(self, c: _Ctx, base: str, values: Sequence[tuple[str, Any]], where: Sequence[tuple[str, Any]]) -> None:
        sets = ", ".join(f"{c.q(n)} = ?" for n, _ in values)
        await c.db.query(f"UPDATE {c.t(base)} SET {sets} WHERE {self._where(c, where)}", [v for _, v in values] + [v for _, v in where])

    async def _remove(self, c: _Ctx, base: str, where: Sequence[tuple[str, Any]]) -> None:
        await c.db.query(f"DELETE FROM {c.t(base)} WHERE {self._where(c, where)}", [v for _, v in where])

    async def _one(self, base: str, where: Sequence[tuple[str, Any]], mapper: Any) -> Optional[Record]:
        async def run(c: _Ctx) -> Optional[Record]:
            rows = await c.db.query(f"SELECT * FROM {c.t(base)} WHERE {self._where(c, where)}", [v for _, v in where])
            return mapper(rows[0]) if rows else None

        return await self._session(run)

    async def _many(self, base: str, where: Sequence[tuple[str, Any]], order: Sequence[str], mapper: Any) -> list[Record]:
        async def run(c: _Ctx) -> list[Record]:
            rows = await c.db.query(
                f"SELECT * FROM {c.t(base)} WHERE {self._where(c, where)} ORDER BY {', '.join(c.q(o) for o in order)}", [v for _, v in where])
            return [mapper(r) for r in rows]

        return await self._session(run)

    async def _paged(self, base: str, where: Any, params: list[Any], order: Any, skip: int, take: int, mapper: Any) -> dict:
        """A page of a list and its total: ``where(c)`` and ``params`` select, ``order(c)`` (quoted) sorts."""
        async def run(c: _Ctx) -> dict:
            w, o = where(c), order(c)
            total = _n((await c.db.query(f"SELECT COUNT(*) AS {c.q('N')} FROM {c.t(base)} WHERE {w}", params))[0]["N"])
            sql, extra = _page_sql(c.db.dialect, skip, take)
            rows = await c.db.query(f"SELECT * FROM {c.t(base)} WHERE {w} ORDER BY {o}{sql}", params + extra)
            return {"items": [mapper(r) for r in rows], "total": total}

        return await self._session(run)

    async def _check_revision(self, c: _Ctx, base: str, record_id: str, expected: int) -> None:
        """Locks the row (SQLite: the transaction is exclusive) and compares its revision with the expected one."""
        d = c.db.dialect
        lock = " FOR UPDATE" if d in ("postgres", "mysql") else ""
        hint = " WITH (UPDLOCK, HOLDLOCK)" if d == "mssql" else ""
        rows = await c.db.query(f"SELECT {c.q('Revision')} FROM {c.t(base)}{hint} WHERE {c.q('Id')} = ?{lock}", [record_id])
        if not rows or _n(rows[0]["Revision"]) != expected:
            raise RevisionConflictError()

    async def _create_or_update(self, base: str, record_id: str, values: Sequence[tuple[str, Any]], create: bool, what: str) -> None:
        async def run(c: _Ctx) -> None:
            if create:
                await self._insert(c, base, [("Id", record_id), *values])
            else:
                await self._update(c, base, values, [("Id", record_id)])

        try:
            await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if create and is_unique_violation(exc):
                raise StoreConflictError(what) from exc
            raise

    # -- sites ------------------------------------------------------------------------------------------------------

    async def get_site(self, site_id: str) -> Optional[Record]:
        return await self._one("SiteSites", [("Id", site_id)], _site_from)

    async def list_sites(self) -> list[Record]:
        async def run(c: _Ctx) -> list[Record]:
            return [_site_from(r) for r in await c.db.query(f"SELECT * FROM {c.t('SiteSites')} ORDER BY {c.q('CreatedAt')}, {c.q('Id')}")]

        return await self._session(run)

    async def save_site(self, site: Record, *, create: bool, expected_revision: Optional[int] = None) -> None:
        async def run(c: _Ctx) -> None:
            if create:
                await self._insert(c, "SiteSites", [("Id", site["id"]), *_site_values(site)])
                return
            if expected_revision is not None:
                await self._check_revision(c, "SiteSites", site["id"], expected_revision)
            # An ordinary save never writes the publish state (the active version): publish and activate own it
            await self._update(c, "SiteSites", [kv for kv in _site_values(site) if kv[0] != "ActiveVersionId"], [("Id", site["id"])])

        try:
            await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if create and is_unique_violation(exc):
                raise StoreConflictError("site") from exc
            raise

    async def delete_site(self, site_id: str) -> None:
        async def run(c: _Ctx) -> None:
            db, t, q = c.db, c.t, c.q
            page_ids = f"SELECT {q('Id')} FROM {t('SitePages')} WHERE {q('SiteId')} = ?"
            version_ids = f"SELECT {q('Id')} FROM {t('SiteVersions')} WHERE {q('SiteId')} = ?"
            await db.query(f"DELETE FROM {t('SiteRevisions')} WHERE {q('PageId')} IN ({page_ids})", [site_id])
            await db.query(f"DELETE FROM {t('SiteVersionFiles')} WHERE {q('VersionId')} IN ({version_ids})", [site_id])
            for base in ("SiteSubmissions", "SiteRedirects", "SiteVersions", "SiteMedia", "SiteForms", "SiteMenus", "SiteParts", "SitePages"):
                await db.query(f"DELETE FROM {t(base)} WHERE {q('SiteId')} = ?", [site_id])
            await db.query(f"DELETE FROM {t('SiteSites')} WHERE {q('Id')} = ?", [site_id])

        await self._tx(run)

    async def routing_table(self) -> list[Record]:
        async def run(c: _Ctx) -> list[Record]:
            q = c.q
            rows = await c.db.query(
                f"SELECT {q('Id')}, {q('PathPrefix')}, {q('Hosts')}, {q('ActiveVersionId')} FROM {c.t('SiteSites')} WHERE {q('ActiveVersionId')} IS NOT NULL")
            return [{"siteId": str(r["Id"]), "pathPrefix": str(r["PathPrefix"]), "hosts": _json(r["Hosts"], []), "activeVersionId": str(r["ActiveVersionId"])} for r in rows]

        return await self._session(run)

    async def count_sites(self) -> int:
        async def run(c: _Ctx) -> int:
            return _n((await c.db.query(f"SELECT COUNT(*) AS {c.q('N')} FROM {c.t('SiteSites')}"))[0]["N"])

        return await self._session(run)

    # -- pages ------------------------------------------------------------------------------------------------------

    async def get_page(self, page_id: str) -> Optional[Record]:
        return await self._one("SitePages", [("Id", page_id)], _page_from)

    async def list_pages(self, site_id: str) -> list[Record]:
        # not limited by the query: creating a page is refused at LIMITS.MAX_PAGES_PER_SITE (2000), which bounds it
        async def run(c: _Ctx) -> list[Record]:
            q = c.q
            rows = await c.db.query(
                f"SELECT * FROM {c.t('SitePages')} WHERE {q('SiteId')} = ? ORDER BY {q('ParentId')}, {q('Position')}, {q('Slug')}", [site_id])
            return [_page_from(r) for r in rows]

        return await self._session(run)

    async def count_pages(self, site_id: Optional[str] = None) -> int:
        async def run(c: _Ctx) -> int:
            where = f" WHERE {c.q('SiteId')} = ?" if site_id else ""
            return _n((await c.db.query(f"SELECT COUNT(*) AS {c.q('N')} FROM {c.t('SitePages')}{where}", [site_id] if site_id else []))[0]["N"])

        return await self._session(run)

    async def save_page(self, page: Record, *, create: bool, keep_revisions: int, revision: Optional[Record] = None,
                        expected_revision: Optional[int] = None) -> None:
        async def run(c: _Ctx) -> None:
            if create:
                await self._insert(c, "SitePages", [("Id", page["id"]), *_page_values(page)])
            else:
                if expected_revision is not None:
                    await self._check_revision(c, "SitePages", page["id"], expected_revision)
                # Likewise the page's publish state (status, published revision and time) is written only by publish and unpublish
                await self._update(c, "SitePages", [kv for kv in _page_values(page) if kv[0] not in _PAGE_PUBLISH_COLUMNS], [("Id", page["id"])])
            if revision:
                r = revision
                await self._remove(c, "SiteRevisions", [("PageId", r["pageId"]), ("Revision", r["revision"])])
                await self._insert(c, "SiteRevisions", [("PageId", r["pageId"]), ("Revision", r["revision"]), ("Snapshot", _dump(r["snapshot"])),
                                                        ("CreatedAt", r["createdAt"]), ("CreatedBy", r["createdBy"])])
                # The last ``keep_revisions`` stay, and the published one
                published = page["publishedRevision"] if create else None
                if not create:
                    rows = await c.db.query(f"SELECT {c.q('PublishedRevision')} FROM {c.t('SitePages')} WHERE {c.q('Id')} = ?", [page["id"]])
                    published = _n_or_none(rows[0]["PublishedRevision"]) if rows else None
                published = published if published is not None else -1
                await c.db.query(
                    f"DELETE FROM {c.t('SiteRevisions')} WHERE {c.q('PageId')} = ? AND {c.q('Revision')} <= ? AND {c.q('Revision')} <> ?",
                    [r["pageId"], r["revision"] - keep_revisions, published])

        try:
            await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if is_unique_violation(exc):
                # a create on a unique index: the id taken ('page') or the slug ('page slug'), told apart after the rollback
                if create and await self.get_page(page["id"]):
                    raise StoreConflictError("page") from exc
                raise StoreConflictError("page slug") from exc
            raise

    async def move_pages(self, moves: list[Record], updated_at: str, updated_by: Optional[str]) -> None:
        async def run(c: _Ctx) -> None:
            for m in moves:
                values: list[tuple[str, Any]] = [("ParentId", m["parentId"]), ("Position", m["position"])]
                if m.get("touch"):
                    values += [("UpdatedAt", updated_at), ("UpdatedBy", updated_by)]
                await self._update(c, "SitePages", values, [("Id", m["id"])])

        # a move that leaves two pages of one parent with one slug breaks the unique index (site, parent, slug): the transaction
        # is rolled back, nothing moved
        try:
            await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if is_unique_violation(exc):
                raise StoreConflictError("page slug") from exc
            raise

    async def delete_page(self, page_id: str) -> None:
        async def run(c: _Ctx) -> None:
            await self._remove(c, "SiteRevisions", [("PageId", page_id)])
            await self._remove(c, "SitePages", [("Id", page_id)])

        await self._tx(run)

    # -- revisions --------------------------------------------------------------------------------------------------

    async def list_revisions(self, page_id: str, skip: int, take: int) -> dict:
        return await self._paged(
            "SiteRevisions", lambda c: f"{c.q('PageId')} = ?", [page_id], lambda c: f"{c.q('Revision')} DESC", skip, take,
            lambda r: {"revision": _n(r["Revision"]), "createdAt": to_iso(r["CreatedAt"]) or "", "createdBy": _s(r["CreatedBy"])})

    async def get_revision(self, page_id: str, revision: int) -> Optional[Record]:
        return await self._one("SiteRevisions", [("PageId", page_id), ("Revision", revision)], _revision_from)

    async def get_revisions(self, keys: list[Record]) -> list[Record]:
        async def run(c: _Ctx) -> list[Record]:
            out: list[Record] = []
            step = _CHUNK // 2
            for i in range(0, len(keys), step):
                part = keys[i:i + step]
                where = " OR ".join(f"({c.q('PageId')} = ? AND {c.q('Revision')} = ?)" for _ in part)
                rows = await c.db.query(f"SELECT * FROM {c.t('SiteRevisions')} WHERE {where}", [v for k in part for v in (k["pageId"], k["revision"])])
                out.extend(_revision_from(r) for r in rows)
            return out

        return await self._session(run)

    # -- menus ------------------------------------------------------------------------------------------------------

    async def list_menus(self, site_id: str) -> list[Record]:
        return await self._many("SiteMenus", [("SiteId", site_id)], ["Name", "Id"], _menu_from)

    async def get_menu(self, menu_id: str) -> Optional[Record]:
        return await self._one("SiteMenus", [("Id", menu_id)], _menu_from)

    async def save_menu(self, menu: Record, *, create: bool) -> None:
        values = [("SiteId", menu["siteId"]), ("Name", menu["name"]), ("Items", _dump(menu["items"])), ("UpdatedAt", menu["updatedAt"])]
        await self._create_or_update("SiteMenus", menu["id"], values, create, "menu")

    async def delete_menu(self, menu_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteMenus", [("Id", menu_id)]))

    # -- parts ------------------------------------------------------------------------------------------------------

    async def list_parts(self, site_id: str) -> list[Record]:
        return await self._many("SiteParts", [("SiteId", site_id)], ["Kind", "Name", "Id"], _part_from)

    async def get_part(self, part_id: str) -> Optional[Record]:
        return await self._one("SiteParts", [("Id", part_id)], _part_from)

    async def save_part(self, part: Record, *, create: bool, expected_revision: Optional[int] = None) -> None:
        values = [
            ("SiteId", part["siteId"]), ("Kind", part["kind"]), ("Name", part["name"]), ("Document", _dump(part["document"])), ("Revision", part["revision"]),
            ("CreatedAt", part["createdAt"]), ("UpdatedAt", part["updatedAt"]), ("CreatedBy", part["createdBy"]), ("UpdatedBy", part["updatedBy"]),
        ]

        async def run(c: _Ctx) -> None:
            if create:
                await self._insert(c, "SiteParts", [("Id", part["id"]), *values])
                return
            if expected_revision is not None:
                await self._check_revision(c, "SiteParts", part["id"], expected_revision)
            await self._update(c, "SiteParts", values, [("Id", part["id"])])

        try:
            await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if create and is_unique_violation(exc):
                raise StoreConflictError("part") from exc
            raise

    async def delete_part(self, part_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteParts", [("Id", part_id)]))

    # -- forms and submissions --------------------------------------------------------------------------------------

    async def list_forms(self, site_id: str) -> list[Record]:
        return await self._many("SiteForms", [("SiteId", site_id)], ["Name", "Id"], _form_from)

    async def get_form(self, form_id: str) -> Optional[Record]:
        return await self._one("SiteForms", [("Id", form_id)], _form_from)

    async def save_form(self, form: Record, *, create: bool) -> None:
        await self._create_or_update("SiteForms", form["id"], _form_values(form), create, "form")

    async def delete_form(self, form_id: str) -> None:
        async def run(c: _Ctx) -> None:
            await self._remove(c, "SiteSubmissions", [("FormId", form_id)])
            await self._remove(c, "SiteForms", [("Id", form_id)])

        await self._tx(run)

    async def submission_counts(self, form_ids: list[str]) -> dict[str, Record]:
        out: dict[str, Record] = {i: {"total": 0, "new": 0} for i in form_ids}

        async def run(c: _Ctx) -> None:
            q = c.q
            for i in range(0, len(form_ids), _CHUNK):
                part = form_ids[i:i + _CHUNK]
                rows = await c.db.query(
                    f"SELECT {q('FormId')}, {q('Status')}, COUNT(*) AS {q('N')} FROM {c.t('SiteSubmissions')} "
                    f"WHERE {q('FormId')} IN ({_marks(len(part))}) GROUP BY {q('FormId')}, {q('Status')}", part)
                for r in rows:
                    counts = out.get(str(r["FormId"]))
                    if counts is None:
                        continue
                    counts["total"] += _n(r["N"])
                    if str(r["Status"]) == "new":
                        counts["new"] += _n(r["N"])

        await self._session(run)
        return out

    async def new_submission_count(self) -> int:
        async def run(c: _Ctx) -> int:
            rows = await c.db.query(f"SELECT COUNT(*) AS {c.q('N')} FROM {c.t('SiteSubmissions')} WHERE {c.q('Status')} = ?", ["new"])
            return _n(rows[0]["N"])

        return await self._session(run)

    async def get_submission(self, submission_id: str) -> Optional[Record]:
        return await self._one("SiteSubmissions", [("Id", submission_id)], _submission_from)

    async def save_submission(self, submission: Record) -> None:
        s = submission
        await self._tx(lambda c: self._insert(c, "SiteSubmissions", [
            ("Id", s["id"]), ("FormId", s["formId"]), ("SiteId", s["siteId"]), ("CreatedAt", s["createdAt"]), ("Data", _dump(s["data"])),
            ("PagePath", s["pagePath"]), ("IpHash", s["ipHash"]), ("Status", s["status"])]))

    async def set_submission_status(self, submission_id: str, status: str) -> None:
        await self._tx(lambda c: self._update(c, "SiteSubmissions", [("Status", status)], [("Id", submission_id)]))

    async def delete_submission(self, submission_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteSubmissions", [("Id", submission_id)]))

    async def list_submissions(self, form_id: str, status: Optional[str], skip: int, take: int) -> dict:
        def where(c: _Ctx) -> str:
            return f"{c.q('FormId')} = ?" + (f" AND {c.q('Status')} = ?" if status else "")

        return await self._paged("SiteSubmissions", where, [form_id, status] if status else [form_id],
                                 lambda c: f"{c.q('CreatedAt')} DESC, {c.q('Id')} DESC", skip, take, _submission_from)

    async def all_submissions(self, form_id: str) -> list[Record]:
        return await self._many("SiteSubmissions", [("FormId", form_id)], ["CreatedAt", "Id"], _submission_from)

    async def count_submissions_by_ip(self, form_id: str, ip_hash: str, since: str) -> int:
        async def run(c: _Ctx) -> int:
            q = c.q
            rows = await c.db.query(
                f"SELECT COUNT(*) AS {q('N')} FROM {c.t('SiteSubmissions')} WHERE {q('FormId')} = ? AND {q('IpHash')} = ? AND {q('CreatedAt')} >= ?",
                [form_id, ip_hash, since])
            return _n(rows[0]["N"])

        return await self._session(run)

    async def purge_submissions(self, form_id: str, before: str) -> int:
        async def run(c: _Ctx) -> int:
            q = c.q
            where = f"WHERE {q('FormId')} = ? AND {q('CreatedAt')} < ? AND {q('Status')} <> 'approved'"
            n = _n((await c.db.query(f"SELECT COUNT(*) AS {q('N')} FROM {c.t('SiteSubmissions')} {where}", [form_id, before]))[0]["N"])
            if n > 0:
                await c.db.query(f"DELETE FROM {c.t('SiteSubmissions')} {where}", [form_id, before])
            return n

        return await self._tx(run)

    # -- data sets --------------------------------------------------------------------------------------------------

    async def get_dataset(self, dataset_id: str) -> Optional[Record]:
        return await self._one("SiteDatasets", [("Id", dataset_id)], _dataset_from)

    async def list_datasets(self, skip: int, take: int) -> dict:
        return await self._paged("SiteDatasets", lambda c: "1 = 1", [], lambda c: f"{c.q('Name')}, {c.q('Id')}", skip, take, _dataset_from)

    async def all_datasets(self) -> list[Record]:
        async def run(c: _Ctx) -> list[Record]:
            return [_dataset_from(r) for r in await c.db.query(f"SELECT * FROM {c.t('SiteDatasets')} ORDER BY {c.q('Name')}, {c.q('Id')}")]

        return await self._session(run)

    async def save_dataset(self, dataset: Record, *, create: bool) -> None:
        await self._create_or_update("SiteDatasets", dataset["id"], _dataset_values(dataset), create, "dataset")

    async def delete_dataset(self, dataset_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteDatasets", [("Id", dataset_id)]))

    # -- media ------------------------------------------------------------------------------------------------------

    async def get_media(self, media_id: str) -> Optional[Record]:
        return await self._one("SiteMedia", [("Id", media_id)], _media_from)

    async def list_media(self, site_id: str, q: Optional[str], skip: int, take: int) -> dict:
        like = f"%{_like_escape(q.lower())}%" if q else None

        def where(c: _Ctx) -> str:
            sql = f"{c.q('SiteId')} = ?"
            if like:
                sql += f" AND (LOWER({c.q('FileName')}) LIKE ? ESCAPE '!' OR LOWER({c.q('Alt')}) LIKE ? ESCAPE '!')"
            return sql

        return await self._paged("SiteMedia", where, [site_id, like, like] if like else [site_id],
                                 lambda c: f"{c.q('CreatedAt')} DESC, {c.q('Id')} DESC", skip, take, _media_from)

    async def all_media(self, site_id: str) -> list[Record]:
        return await self._many("SiteMedia", [("SiteId", site_id)], ["Id"], _media_from)

    async def save_media(self, media: Record, *, create: bool) -> None:
        await self._create_or_update("SiteMedia", media["id"], _media_values(media), create, "media")

    async def delete_media(self, media_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteMedia", [("Id", media_id)]))

    async def get_media_by_path(self, site_id: str, path: str) -> Optional[Record]:
        return await self._one("SiteMedia", [("SiteId", site_id), ("Path", path)], _media_from)

    async def media_at_paths(self, paths: list[str]) -> list[Record]:
        out: list[Record] = []
        for i in range(0, len(paths), 100):
            part = paths[i:i + 100]

            async def run(c: _Ctx, part: list[str] = part) -> list[Record]:
                rows = await c.db.query(f"SELECT * FROM {c.t('SiteMedia')} WHERE {c.q('Path')} IN ({_marks(len(part))})", part)
                # The database may compare without case: only an exact path is a link to that file
                return [_media_from(r) for r in rows if str(r["Path"]) in part]

            out.extend(await self._session(run))
        return out

    async def media_under(self, folder: str) -> list[Record]:
        prefix = folder if folder.endswith("/") else folder + "/"

        async def run(c: _Ctx) -> list[Record]:
            rows = await c.db.query(
                f"SELECT * FROM {c.t('SiteMedia')} WHERE {c.q('Path')} = ? OR {c.q('Path')} LIKE ? ESCAPE '!'", [folder, _like_escape(prefix) + "%"])
            # LIKE may ignore case: the exact, case-sensitive subtree is decided here
            return [_media_from(r) for r in rows if str(r["Path"]) == folder or str(r["Path"]).startswith(prefix)]

        return await self._session(run)

    async def patch_media(self, media_id: str, patch: Record) -> None:
        columns = {"path": "Path", "fileName": "FileName", "contentType": "ContentType", "etag": "Etag", "size": "Size", "width": "Width", "height": "Height"}
        values = [(columns[k], v) for k, v in patch.items() if k in columns]
        if values:
            await self._tx(lambda c: self._update(c, "SiteMedia", values, [("Id", media_id)]))

    # -- versions ---------------------------------------------------------------------------------------------------

    async def get_version(self, version_id: str) -> Optional[Record]:
        return await self._one("SiteVersions", [("Id", version_id)], _version_from)

    async def list_versions(self, site_id: str, skip: int, take: int) -> dict:
        return await self._paged("SiteVersions", lambda c: f"{c.q('SiteId')} = ?", [site_id], lambda c: f"{c.q('Number')} DESC", skip, take, _version_from)

    async def last_version_number(self, site_id: str) -> int:
        async def run(c: _Ctx) -> int:
            rows = await c.db.query(f"SELECT MAX({c.q('Number')}) AS {c.q('N')} FROM {c.t('SiteVersions')} WHERE {c.q('SiteId')} = ?", [site_id])
            return _n(rows[0]["N"])

        return await self._session(run)

    async def get_version_file(self, version_id: str, path: str) -> Optional[Record]:
        return await self._one("SiteVersionFiles", [("VersionId", version_id), ("Path", path)], _file_from)

    async def list_version_files(self, version_id: str) -> list[Record]:
        return await self._many("SiteVersionFiles", [("VersionId", version_id)], ["Path"], _file_from)

    async def delete_version(self, version_id: str) -> None:
        async def run(c: _Ctx) -> None:
            await self._remove(c, "SiteVersionFiles", [("VersionId", version_id)])
            await self._remove(c, "SiteVersions", [("Id", version_id)])

        await self._tx(run)

    async def set_active_version(self, site_id: str, version_id: Optional[str], updated_at: str) -> None:
        await self._tx(lambda c: self._update(c, "SiteSites", [("ActiveVersionId", version_id), ("UpdatedAt", updated_at)], [("Id", site_id)]))

    async def commit_publish(self, commit: Record) -> list[str]:
        async def run(c: _Ctx) -> list[str]:
            db, t, q = c.db, c.t, c.q
            v = commit["version"]
            await self._insert(c, "SiteVersions", [
                ("Id", v["id"]), ("SiteId", v["siteId"]), ("Number", v["number"]), ("CreatedAt", v["createdAt"]), ("CreatedBy", v["createdBy"]),
                ("EngineVersion", v["engineVersion"]), ("Routes", _dump(v["routes"])), ("FileCount", v["fileCount"]), ("Note", v["note"]),
                ("Warnings", _dump(v.get("warnings") or [])), ("SiteRevision", v.get("siteRevision"))])
            files = commit["files"]
            for i in range(0, len(files), _ROWS_PER_INSERT):
                part = files[i:i + _ROWS_PER_INSERT]
                columns = ", ".join(q(n) for n in ("VersionId", "Path", "ContentType", "Status", "Content", "ETag"))
                await db.query(
                    f"INSERT INTO {t('SiteVersionFiles')} ({columns}) VALUES {', '.join(f'({_marks(6)})' for _ in part)}",
                    [x for f in part for x in (v["id"], f["path"], f["contentType"], f["status"], f["content"], f["etag"])])
            for p in commit["publish"]:
                await self._update(c, "SitePages", [("Status", "published"), ("PublishedRevision", p["revision"]), ("PublishedAt", p["at"])], [("Id", p["pageId"])])
            for page_id in commit["unpublish"]:
                await self._update(c, "SitePages", [("Status", "draft"), ("PublishedRevision", None), ("PublishedAt", None)], [("Id", page_id)])
            await self._update(c, "SiteSites", [("ActiveVersionId", v["id"]), ("UpdatedAt", v["createdAt"])], [("Id", commit["siteId"])])
            ids = commit["redirectIdsToDelete"]
            for i in range(0, len(ids), _CHUNK):
                part = ids[i:i + _CHUNK]
                await db.query(f"DELETE FROM {t('SiteRedirects')} WHERE {q('Id')} IN ({_marks(len(part))})", part)
            for r in commit["redirectsToSave"]:
                await self._remove(c, "SiteRedirects", [("SiteId", r["siteId"]), ("FromPath", r["fromPath"])])
                await self._insert(c, "SiteRedirects", _redirect_values(r))
            # Versions beyond the newest ``keepVersions`` go, never the active one (the one just made)
            sql, extra = _page_sql(db.dialect, commit["keepVersions"], 1_000_000)
            old = await db.query(f"SELECT {q('Id')} FROM {t('SiteVersions')} WHERE {q('SiteId')} = ? ORDER BY {q('Number')} DESC{sql}", [commit["siteId"], *extra])
            pruned = [str(r["Id"]) for r in old if str(r["Id"]) != v["id"]]
            for vid in pruned:
                await self._remove(c, "SiteVersionFiles", [("VersionId", vid)])
                await self._remove(c, "SiteVersions", [("Id", vid)])
            return pruned

        try:
            return await self._tx(run)
        except Exception as exc:  # noqa: BLE001
            if is_unique_violation(exc):
                taken = await self._one("SiteVersions", [("SiteId", commit["siteId"]), ("Number", commit["version"]["number"])], lambda r: r)
                raise StoreConflictError("version number" if taken else "version file") from exc
            raise

    # -- redirects --------------------------------------------------------------------------------------------------

    async def list_redirects(self, site_id: str, skip: int, take: int) -> dict:
        return await self._paged("SiteRedirects", lambda c: f"{c.q('SiteId')} = ?", [site_id], lambda c: c.q("FromPath"), skip, take, _redirect_from)

    async def all_redirects(self, site_id: str) -> list[Record]:
        return await self._many("SiteRedirects", [("SiteId", site_id)], ["FromPath"], _redirect_from)

    async def get_redirect(self, redirect_id: str) -> Optional[Record]:
        return await self._one("SiteRedirects", [("Id", redirect_id)], _redirect_from)

    async def find_redirect(self, site_id: str, from_path: str) -> Optional[Record]:
        return await self._one("SiteRedirects", [("SiteId", site_id), ("FromPath", from_path)], _redirect_from)

    async def save_redirect(self, redirect: Record) -> None:
        try:
            await self._tx(lambda c: self._insert(c, "SiteRedirects", _redirect_values(redirect)))
        except Exception as exc:  # noqa: BLE001
            if is_unique_violation(exc):
                raise StoreConflictError("redirect") from exc
            raise

    async def delete_redirect(self, redirect_id: str) -> None:
        await self._tx(lambda c: self._remove(c, "SiteRedirects", [("Id", redirect_id)]))
