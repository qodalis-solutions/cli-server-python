"""The site plugin's schema as migrations (source ``qd-site``), the same tables in every dialect (the Node plugin's
``sql-store.ts``): ``QdSiteSites``, ``...Pages``, ``...Revisions``, ``...Menus``, ``...Forms``, ``...Submissions``,
``...Media``, ``...Versions``, ``...VersionFiles``, ``...Redirects``, ``...Datasets`` (step 2) and ``...Parts`` (step 4) (prefix, schema and names are options)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import QdTableNameOptions, qd_table_name
from qodalis_server_databases import QdMigration, CodeSource, code_source, quote_ident, quote_table, table_exists, column_exists
from qodalis_server_databases.connection import QdSqlSession

from .media_type import UNLINKED_MEDIA_FOLDER
from .model import SITE_MIGRATION_SOURCE

#: Base names of the tables; the full name is the prefix (default ``Qd``) + this (``QdSiteSites``, ...).
SITE_TABLES = (
    "SiteSites", "SitePages", "SiteRevisions", "SiteMenus", "SiteForms", "SiteSubmissions", "SiteMedia", "SiteVersions",
    "SiteVersionFiles", "SiteRedirects", "SiteDatasets", "SiteParts",
)

_TYPES = {
    "postgres": {"key": "varchar(32)", "ctype": "varchar(100)", "short": "varchar(200)", "slug": "varchar(200)", "title": "varchar(500)", "path": "varchar(400)", "url": "varchar(700)",
                 "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(32)", "ctype": "varchar(100)", "short": "varchar(200)", "slug": "varchar(200)", "title": "varchar(500)", "path": "varchar(400)", "url": "varchar(700)",
              "long": "longtext", "time": "varchar(30)", "int": "int"},
    # nvarchar(n) counts UTF-16 units and the validation code points: the free-text kinds are 2x the validated length (short 200 -> 400, title 500 -> 1000,
    # url 700 -> 1400); the slug is ASCII-validated and stays single width (nvarchar(200), indexed; step 3 never alters it); ids, content types, language tags and paths are ASCII-validated and keep their width (the primary key (VersionId, Path) stays under 900 bytes)
    "mssql": {"key": "nvarchar(32)", "ctype": "nvarchar(100)", "short": "nvarchar(400)", "slug": "nvarchar(200)", "title": "nvarchar(1000)", "path": "nvarchar(400)", "url": "nvarchar(1400)",
              "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "ctype": "TEXT", "short": "TEXT", "slug": "TEXT", "title": "TEXT", "path": "TEXT", "url": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}


def _case_sensitive(dialect: str, type_: str) -> str:
    """Case-sensitive comparison where the database's default is not (MySQL, SQL Server): slugs and paths differing in case
    are different."""
    if dialect == "mysql":
        return f"{type_} CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"
    if dialect == "mssql":
        return f"{type_} COLLATE Latin1_General_100_BIN2_UTF8"
    return type_


def _c(name: str, kind: str, nullable: bool = False, cs: bool = False) -> tuple[str, str, bool, bool]:
    """A column: name, kind, nullable, case sensitive."""
    return (name, kind, nullable, cs)


SPECS: dict[str, dict[str, Any]] = {
    "SiteSites": {
        "cols": [
            _c("Id", "key"), _c("Name", "short"), _c("PathPrefix", "path", False, True), _c("Hosts", "long"), _c("BaseUrl", "url"), _c("Language", "ctype"),
            _c("Title", "title"), _c("Description", "title"), _c("LogoMediaId", "key", True), _c("FaviconMediaId", "key", True),
            _c("HeaderMenuId", "key", True), _c("FooterMenuId", "key", True), _c("FooterText", "long"), _c("Indexable", "int"), _c("Theme", "long"),
            _c("HomePageId", "key"), _c("ActiveVersionId", "key", True), _c("Revision", "int"), _c("CreatedAt", "time"), _c("UpdatedAt", "time"),
        ],
        "pk": ["Id"],
    },
    "SitePages": {
        "cols": [
            _c("Id", "key"), _c("SiteId", "key"), _c("ParentId", "key"), _c("Slug", "slug", False, True), _c("Title", "short"), _c("Position", "int"),
            _c("Layout", "key"), _c("Document", "long"), _c("SeoTitle", "short"), _c("SeoDescription", "title"), _c("SeoOgImageMediaId", "key", True),
            _c("SeoCanonicalUrl", "url"), _c("SeoNoindex", "int"), _c("InSitemap", "int"), _c("Status", "key"), _c("PublishedRevision", "int", True),
            _c("PublishedAt", "time", True), _c("Revision", "int"), _c("CreatedAt", "time"), _c("UpdatedAt", "time"), _c("CreatedBy", "short", True),
            _c("UpdatedBy", "short", True),
        ],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId_ParentId_Slug", "cols": ["SiteId", "ParentId", "Slug"], "unique": True}],
    },
    "SiteRevisions": {
        "cols": [_c("PageId", "key"), _c("Revision", "int"), _c("Snapshot", "long"), _c("CreatedAt", "time"), _c("CreatedBy", "short", True)],
        "pk": ["PageId", "Revision"],
    },
    "SiteMenus": {
        "cols": [_c("Id", "key"), _c("SiteId", "key"), _c("Name", "short"), _c("Items", "long"), _c("UpdatedAt", "time")],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId", "cols": ["SiteId"]}],
    },
    "SiteForms": {
        "cols": [
            _c("Id", "key"), _c("SiteId", "key"), _c("Name", "short"), _c("Fields", "long"), _c("SubmitLabel", "short"), _c("SuccessMessage", "title"),
            _c("ErrorMessage", "title"), _c("ConsentLabel", "title", True), _c("Notify", "int"), _c("RetentionDays", "int"), _c("UpdatedAt", "time"),
        ],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId", "cols": ["SiteId"]}],
    },
    "SiteSubmissions": {
        "cols": [
            _c("Id", "key"), _c("FormId", "key"), _c("SiteId", "key"), _c("CreatedAt", "time"), _c("Data", "long"), _c("PagePath", "path"),
            _c("IpHash", "key"), _c("Status", "key"),
        ],
        "pk": ["Id"],
        "indexes": [
            {"name": "FormId_Status_CreatedAt", "cols": ["FormId", "Status", "CreatedAt"]},
            {"name": "FormId_IpHash_CreatedAt", "cols": ["FormId", "IpHash", "CreatedAt"]},
        ],
    },
    "SiteMedia": {
        "cols": [
            _c("Id", "key"), _c("SiteId", "key"), _c("FileName", "short"), _c("ContentType", "ctype"), _c("Size", "int"), _c("Width", "int", True),
            _c("Height", "int", True), _c("Alt", "title"), _c("CreatedAt", "time"), _c("CreatedBy", "short", True),
        ],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId_CreatedAt", "cols": ["SiteId", "CreatedAt"]}],
    },
    "SiteVersions": {
        "cols": [
            _c("Id", "key"), _c("SiteId", "key"), _c("Number", "int"), _c("CreatedAt", "time"), _c("CreatedBy", "short", True),
            _c("EngineVersion", "key"), _c("Routes", "long"), _c("FileCount", "int"), _c("Note", "title"),
        ],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId_Number", "cols": ["SiteId", "Number"], "unique": True}],
    },
    "SiteVersionFiles": {
        "cols": [_c("VersionId", "key"), _c("Path", "path", False, True), _c("ContentType", "ctype"), _c("Status", "int"), _c("Content", "long"), _c("ETag", "ctype")],
        "pk": ["VersionId", "Path"],
    },
    "SiteRedirects": {
        "cols": [_c("Id", "key"), _c("SiteId", "key"), _c("FromPath", "path", False, True), _c("ToPath", "url"), _c("Auto", "int"), _c("CreatedAt", "time")],
        "pk": ["Id"],
        "indexes": [{"name": "SiteId_FromPath", "cols": ["SiteId", "FromPath"], "unique": True}],
    },
    "SiteDatasets": {
        "cols": [_c("Id", "key"), _c("Name", "short"), _c("Source", "short"), _c("Query", "long"), _c("KeyField", "short", True), _c("Fields", "long"),
                 _c("CreatedAt", "time"), _c("UpdatedAt", "time")],
        "pk": ["Id"],
        "since": 2,
    },
    "SiteParts": {
        "cols": [_c("Id", "key"), _c("SiteId", "key"), _c("Kind", "key"), _c("Name", "short"), _c("Document", "long"), _c("Revision", "int"), _c("CreatedAt", "time"),
                 _c("UpdatedAt", "time"), _c("CreatedBy", "short", True), _c("UpdatedBy", "short", True)],
        "pk": ["Id"],
        "since": 4,
        "indexes": [{"name": "SiteId_Kind", "cols": ["SiteId", "Kind"]}],
    },
}

#: Columns the second migration step adds to tables of the first release (all nullable: a row of the first release reads as
#: an ordinary page, no collections, no public fields).
STEP2_COLUMNS: list[tuple[str, tuple[str, str, bool, bool]]] = [
    ("SiteSites", _c("DataCollections", "long", True)),
    ("SitePages", _c("Kind", "key", True)),
    ("SitePages", _c("ItemCollection", "short", True)),
    ("SiteForms", _c("PublicFields", "long", True)),
]

#: Columns the fourth migration step adds (Phase 4): the site's and the pages' header and footer, the warnings of a version.  All
#: nullable: a row of before reads as ``default`` / none / no warnings.
STEP4_COLUMNS: list[tuple[str, tuple[str, str, bool, bool]]] = [
    ("SiteSites", _c("Header", "key", True)),
    ("SiteSites", _c("Footer", "key", True)),
    ("SitePages", _c("Header", "key", True)),
    ("SitePages", _c("Footer", "key", True)),
    ("SiteVersions", _c("Warnings", "long", True)),
]

#: Step 5: the revision of the site a version was built from (nullable: a version made before has none).
STEP5_COLUMNS = [("SiteVersions", _c("SiteRevision", "int", True))]


#: Step 6 (media on Files): ``(table, column, default)``.  A NOT NULL column gets the default ``''`` so the rows of before can stay; step 6 then
#: gives every old media row its placeholder path.  ``MediaFolder`` is nullable.  On SQL Server a default is a named constraint
#: (``DF_<table>_<column>``), dropped before the column.
STEP6_COLUMNS = [
    ("SiteSites", _c("MediaFolder", "path", True, True), None),
    ("SiteMedia", _c("Path", "path", False, True), "''"),
    ("SiteMedia", _c("Etag", "ctype"), "''"),
]
#: ``(table, name, columns, unique)``; the database name is ``UX_``/``IX_`` + table + ``_`` + name.
STEP6_INDEXES = [
    ("SiteMedia", "SiteId_Path", ["SiteId", "Path"], True),
    ("SiteMedia", "Path", ["Path"], False),
]


async def index_exists(db: QdSqlSession, table: str, index: str, schema: Optional[str] = None) -> bool:
    d = db.dialect
    if d == "postgres":
        return bool(await db.query("SELECT 1 FROM pg_indexes WHERE tablename = ? AND indexname = ? AND schemaname = COALESCE(?, current_schema())", [table, index, schema]))
    if d == "mysql":
        return bool(await db.query("SELECT 1 FROM information_schema.statistics WHERE table_name = ? AND index_name = ? AND table_schema = DATABASE()", [table, index]))
    if d == "mssql":
        return bool(await db.query("SELECT 1 AS x FROM sys.indexes WHERE name = ? AND object_id = OBJECT_ID(?)", [index, f"{schema}.{table}" if schema else table]))
    return bool(await db.query("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = ? AND tbl_name = ?", [index, table]))


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in SITE_TABLES}


def site_migrations(names: dict[str, str], schema: Optional[str] = None) -> CodeSource:
    """The plugin's tables as migrations (source ``qd-site``)."""

    def column_sql(d: str, col: tuple[str, str, bool, bool]) -> str:
        name, kind, nullable, cs = col
        return f"{quote_ident(d, name)} {_case_sensitive(d, _TYPES[d][kind]) if cs else _TYPES[d][kind]} {'NULL' if nullable else 'NOT NULL'}"

    async def create_table(db: QdSqlSession, base: str) -> None:
        d = db.dialect

        def q(name: str) -> str:
            return quote_ident(d, name)

        table = names[base]
        spec = SPECS[base]
        qt = quote_table(d, table, schema)
        columns = [column_sql(d, col) for col in spec["cols"]]
        pk = f"CONSTRAINT {q('PK_' + table)} PRIMARY KEY ({', '.join(q(k) for k in spec['pk'])})"
        await db.exec(f"CREATE TABLE {qt} ({', '.join(columns + [pk])})")
        for index in spec.get("indexes", []):
            unique = index.get("unique", False)
            await db.exec(
                f"CREATE {'UNIQUE ' if unique else ''}INDEX {q(('UX' if unique else 'IX') + '_' + table + '_' + index['name'])} "
                f"ON {qt} ({', '.join(q(c) for c in index['cols'])})"
            )

    async def up(db: QdSqlSession) -> None:
        for base in SITE_TABLES:
            if SPECS[base].get("since"):
                continue
            if await table_exists(db, names[base], schema):
                continue
            await create_table(db, base)

    async def up2(db: QdSqlSession) -> None:
        d = db.dialect
        for base, col in STEP2_COLUMNS:
            # Safe to run again after a failure part-way (MySQL commits DDL at once): a column that is there stays
            if await column_exists(db, names[base], col[0], schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ADD {'COLUMN ' if d in ('postgres', 'mysql') else ''}{column_sql(d, col)}")
        for base in SITE_TABLES:
            if SPECS[base].get("since") == 2 and not await table_exists(db, names[base], schema):
                await create_table(db, base)

    async def up3(db: QdSqlSession) -> None:
        # Only SQL Server needs it (the other dialects count characters).  Re-runnable: altering a column to the width it has is harmless.
        d = db.dialect
        if d != "mssql":
            return
        columns = [(base, col) for base in SITE_TABLES for col in SPECS[base]["cols"]] + list(STEP2_COLUMNS)
        for base, (name, kind, nullable, cs) in columns:
            if kind not in ("short", "title", "url"):
                continue
            if not await table_exists(db, names[base], schema) or not await column_exists(db, names[base], name, schema):
                continue
            type_ = _case_sensitive(d, _TYPES[d][kind]) if cs else _TYPES[d][kind]
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ALTER COLUMN {quote_ident(d, name)} {type_} {'NULL' if nullable else 'NOT NULL'}")

    async def up4(db: QdSqlSession) -> None:
        d = db.dialect
        # Re-runnable after a failure part-way (MySQL commits DDL at once): a column or table that is there stays
        for base, col in STEP4_COLUMNS:
            if await column_exists(db, names[base], col[0], schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ADD {'COLUMN ' if d in ('postgres', 'mysql') else ''}{column_sql(d, col)}")
        for base in SITE_TABLES:
            if SPECS[base].get("since") == 4 and not await table_exists(db, names[base], schema):
                await create_table(db, base)

    async def up5(db: QdSqlSession) -> None:
        d = db.dialect
        for base, col in STEP5_COLUMNS:
            if await column_exists(db, names[base], col[0], schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ADD {'COLUMN ' if d in ('postgres', 'mysql') else ''}{column_sql(d, col)}")

    async def down5(db: QdSqlSession) -> None:
        d = db.dialect
        for base, col in reversed(STEP5_COLUMNS):
            if await column_exists(db, names[base], col[0], schema):
                await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP COLUMN {quote_ident(d, col[0])}")

    async def up6(db: QdSqlSession) -> None:
        d = db.dialect

        def q(name: str) -> str:
            return quote_ident(d, name)

        # Re-runnable after a failure part-way (MySQL commits DDL at once): a column or index that is there stays
        for base, col, default in STEP6_COLUMNS:
            if await column_exists(db, names[base], col[0], schema):
                continue
            name, kind, nullable, cs = col
            type_ = _case_sensitive(d, _TYPES[d][kind]) if cs else _TYPES[d][kind]
            constraint = "" if default is None else (f" CONSTRAINT {q('DF_' + names[base] + '_' + name)} DEFAULT {default}" if d == "mssql" else f" DEFAULT {default}")
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ADD {'COLUMN ' if d in ('postgres', 'mysql') else ''}{q(name)} {type_} {'NULL' if nullable else 'NOT NULL'}{constraint}")
        # A row of before has no file in Files: a unique placeholder path, an empty etag (the default); it reads as ``missing``
        media = quote_table(d, names["SiteMedia"], schema)
        placeholder = f"'{UNLINKED_MEDIA_FOLDER}' || {q('Id')} || '/' || {q('FileName')}" if d in ("sqlite", "postgres") else f"CONCAT('{UNLINKED_MEDIA_FOLDER}', {q('Id')}, '/', {q('FileName')})"
        await db.exec(f"UPDATE {media} SET {q('Path')} = {placeholder} WHERE {q('Path')} = ''")
        for base, name, cols, unique in STEP6_INDEXES:
            index_name = f"{'UX' if unique else 'IX'}_{names[base]}_{name}"
            if await index_exists(db, names[base], index_name, schema):
                continue
            await db.exec(f"CREATE {'UNIQUE ' if unique else ''}INDEX {q(index_name)} ON {quote_table(d, names[base], schema)} ({', '.join(q(c) for c in cols)})")

    async def down6(db: QdSqlSession) -> None:
        d = db.dialect

        def q(name: str) -> str:
            return quote_ident(d, name)

        for base, name, _cols, unique in reversed(STEP6_INDEXES):
            index_name = f"{'UX' if unique else 'IX'}_{names[base]}_{name}"
            if not await index_exists(db, names[base], index_name, schema):
                continue
            if d in ("mysql", "mssql"):
                await db.exec(f"DROP INDEX {q(index_name)} ON {quote_table(d, names[base], schema)}")
            else:
                await db.exec(f"DROP INDEX {q(schema) + '.' if d == 'postgres' and schema else ''}{q(index_name)}")
        for base, col, default in reversed(STEP6_COLUMNS):
            if not await column_exists(db, names[base], col[0], schema):
                continue
            if d == "mssql" and default is not None:
                await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP CONSTRAINT {q('DF_' + names[base] + '_' + col[0])}")
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP COLUMN {q(col[0])}")

    async def down4(db: QdSqlSession) -> None:
        d = db.dialect
        if await table_exists(db, names["SiteParts"], schema):
            await db.exec(f"DROP TABLE {quote_table(d, names['SiteParts'], schema)}")
        for base, col in reversed(STEP4_COLUMNS):
            if await column_exists(db, names[base], col[0], schema):
                await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP COLUMN {quote_ident(d, col[0])}")

    async def down3(db: QdSqlSession) -> None:
        return None

    async def down2(db: QdSqlSession) -> None:
        d = db.dialect
        if await table_exists(db, names["SiteDatasets"], schema):
            await db.exec(f"DROP TABLE {quote_table(d, names['SiteDatasets'], schema)}")
        for base, col in reversed(STEP2_COLUMNS):
            if await column_exists(db, names[base], col[0], schema):
                await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP COLUMN {quote_ident(d, col[0])}")

    async def down(db: QdSqlSession) -> None:
        for base in reversed(SITE_TABLES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    return code_source(
        SITE_MIGRATION_SOURCE,
        [QdMigration("1", "site tables", up, down),
         QdMigration("2", "site dynamic data: page kinds, collections, public fields, data sets", up2, down2),
         QdMigration("3", "sql server text columns hold the validated length in UTF-16 units", up3, down3),
         QdMigration("4", "site parts, header and footer choices, warnings of a version", up4, down4),
         QdMigration("5", "the site revision a version was built from", up5, down5),
         QdMigration("6", "media on Files: the path and etag of a link, the media folder of a site", up6, down6)],
    ).owning(names.values())
