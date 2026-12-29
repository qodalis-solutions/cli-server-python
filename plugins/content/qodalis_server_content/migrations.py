"""The content plugin's schema as migrations (source ``qd-content``), the same tables in every dialect:
``QdContentArticles``, ``...Slugs``, ``...Categories``, ``...ArticleCategories``, ``...Tags``, ``...Terms``,
``...Revisions``, ``...Sources``, ``...Comments``, ``...Reports`` and ``...Settings`` (prefix and names are options)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_databases import QdMigration, CodeSource, code_source, column_exists, quote_ident, quote_table, table_exists
from qodalis_server_databases.connection import QdSqlSession
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name

from .common import CONTENT_MIGRATION_SOURCE

#: The base name of every table (``Qd`` + base is the default name).
TABLE_BASES = (
    "ContentArticles", "ContentSlugs", "ContentCategories", "ContentArticleCategories", "ContentTags", "ContentTerms",
    "ContentRevisions", "ContentSources", "ContentComments", "ContentReports", "ContentSettings",
)

_TYPES = {
    "postgres": {"id": "varchar(40)", "s": "varchar(100)", "title": "varchar(500)", "slug": "varchar(200)", "url": "varchar(700)", "u700": "varchar(700)", "id64": "varchar(64)",
                 "link": "varchar(1000)", "url2": "varchar(2000)", "email": "varchar(320)", "long": "text", "time": "timestamptz", "int": "integer"},
    "mysql": {"id": "varchar(40)", "s": "varchar(100)", "title": "varchar(500)", "slug": "varchar(200)", "url": "varchar(700)", "u700": "varchar(700)", "id64": "varchar(64)",
              "link": "varchar(1000)", "url2": "varchar(2000)", "email": "varchar(320)", "long": "longtext", "time": "datetime(3)", "int": "int"},
    "mssql": {"id": "nvarchar(40)", "s": "nvarchar(100)", "title": "nvarchar(500)", "slug": "nvarchar(200)", "url": "nvarchar(700)", "u700": "nvarchar(700)", "id64": "nvarchar(64)",
              "link": "nvarchar(1000)", "url2": "nvarchar(2000)", "email": "nvarchar(320)", "long": "nvarchar(max)", "time": "datetime2", "int": "int"},
    "sqlite": {"id": "TEXT", "s": "TEXT", "title": "TEXT", "slug": "TEXT", "url": "TEXT", "u700": "TEXT", "id64": "TEXT", "link": "TEXT", "url2": "TEXT", "email": "TEXT", "long": "TEXT",
               "time": "TEXT", "int": "INTEGER"},
}


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in TABLE_BASES}


def content_migrations(names: dict[str, str], schema: Optional[str] = None) -> CodeSource:
    """The plugin's tables as migrations (source ``qd-content``)."""

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        def tab(base: str) -> str:
            return quote_table(d, names[base], schema)

        async def create(base: str, columns: list[str], key: list[str]) -> None:
            if await table_exists(db, names[base], schema):
                return
            pk = f"CONSTRAINT {q('PK_' + names[base])} PRIMARY KEY ({', '.join(q(k) for k in key)})"
            await db.exec(f"CREATE TABLE {tab(base)} ({', '.join(columns + [pk])})")

        async def index(base: str, name: str, columns: str, unique: bool = False, where: Optional[str] = None) -> None:
            clause = f" WHERE {where}" if where and d != "mysql" else ""
            await db.exec(f"CREATE {'UNIQUE ' if unique else ''}INDEX {q(name + '_' + names[base])} ON {tab(base)} ({columns}){clause}")

        # Slugs and source URLs compare case-sensitively: a binary collation on MySQL and SQL Server (PostgreSQL and
        # SQLite compare bytes already): utf8mb4_bin, Latin1_General_100_BIN2
        binary = {"mysql": " COLLATE utf8mb4_bin", "mssql": " COLLATE Latin1_General_100_BIN2"}.get(d, "")

        def col(name: str, kind: str, null: bool = False, cs: bool = False) -> str:
            return f"{q(name)} {t[kind]}{binary if cs else ''} {'NULL' if null else 'NOT NULL'}"

        await create("ContentArticles", [
            col("Id", "id"), col("Kind", "s"), col("Slug", "slug", cs=True), col("Title", "title"), col("Excerpt", "long", True),
            col("Body", "long", True), col("SourceUrl", "url", True, cs=True), col("SourceId", "id64", True), col("CoverUrl", "u700", True),
            col("Language", "s", True), col("Authors", "long"), col("Status", "s"), col("PublishAt", "time", True),
            col("PublishedAt", "time", True), col("CreatedAt", "time"), col("UpdatedAt", "time"), col("CreatedBy", "s", True),
            col("UpdatedBy", "s", True), col("MetaTitle", "title", True), col("MetaDescription", "link", True),
            col("CanonicalUrl", "u700", True), col("OgImageUrl", "u700", True), col("CommentsMode", "s"),
            col("CommentCount", "int"), col("Revision", "int"),
        ], ["Id"])
        await index("ContentArticles", "UX_Slug", q("Slug"), unique=True)
        await index("ContentArticles", "UX_SourceUrl", q("SourceUrl"), unique=True, where=f"{q('SourceUrl')} IS NOT NULL")
        await index("ContentArticles", "IX_Status_PublishedAt", f"{q('Status')}, {q('PublishedAt')} DESC")
        await index("ContentArticles", "IX_Language", q("Language"))
        await index("ContentArticles", "IX_SourceId", q("SourceId"))
        await create("ContentSlugs", [col("Slug", "slug", cs=True), col("ArticleId", "id")], ["Slug"])
        await create("ContentCategories", [
            col("Id", "id"), col("ParentId", "id", True), col("Slug", "slug", cs=True), col("Name", "title"), col("Position", "int"),
        ], ["Id"])
        await index("ContentCategories", "UX_Slug", q("Slug"), unique=True)
        await create("ContentArticleCategories", [col("ArticleId", "id"), col("CategoryId", "id")], ["ArticleId", "CategoryId"])
        await create("ContentTags", [col("ArticleId", "id"), col("Tag", "s", cs=True)], ["ArticleId", "Tag"])
        await index("ContentTags", "IX_Tag", q("Tag"))
        await create("ContentTerms", [col("ArticleId", "id"), col("Taxonomy", "s", cs=True), col("Value", "slug", cs=True)], ["ArticleId", "Taxonomy", "Value"])
        await index("ContentTerms", "IX_Taxonomy_Value", f"{q('Taxonomy')}, {q('Value')}")
        await create("ContentRevisions", [
            col("ArticleId", "id"), col("Revision", "int"), col("Snapshot", "long"), col("CreatedAt", "time"), col("CreatedBy", "s", True),
        ], ["ArticleId", "Revision"])
        await create("ContentSources", [
            col("Id", "id64"), col("Name", "title"), col("FeedUrl", "url2"), col("Enabled", "int"), col("RequireApproval", "int"),
            col("SummaryLength", "int"), col("AllowImages", "int"), col("Language", "s", True), col("Terms", "long"),
            col("Categories", "long"), col("IntervalMinutes", "int"), col("LastFetchedAt", "time", True), col("LastError", "long", True),
        ], ["Id"])
        await create("ContentComments", [
            col("Id", "id"), col("ArticleId", "id"), col("ParentId", "id", True), col("AuthorUserId", "s", True),
            col("AuthorName", "title"), col("AuthorEmail", "email", True), col("Body", "long"), col("Status", "s"),
            col("CreatedAt", "time"), col("EditedAt", "time", True), col("Ip", "s", True), col("ReportCount", "int"),
        ], ["Id"])
        await index("ContentComments", "IX_ArticleId_Status_CreatedAt", f"{q('ArticleId')}, {q('Status')}, {q('CreatedAt')}")
        await index("ContentComments", "IX_Status_CreatedAt", f"{q('Status')}, {q('CreatedAt')}")
        await create("ContentReports", [
            col("Id", "id"), col("CommentId", "id"), col("Reason", "link"), col("ReporterUserId", "s", True), col("ReporterIp", "s", True),
            col("ReporterKey", "s"), col("CreatedAt", "time"),
        ], ["Id"])
        await index("ContentReports", "IX_CommentId", q("CommentId"))
        await index("ContentReports", "UX_Comment_Reporter", f"{q('CommentId')}, {q('ReporterKey')}", unique=True)
        await create("ContentSettings", [col("Key", "s"), col("Value", "long")], ["Key"])

    async def down(db: QdSqlSession) -> None:
        for base in reversed(TABLE_BASES):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    async def up_import_options(db: QdSqlSession) -> None:
        """Version 2: the import options and display fields of a source (all nullable: existing rows read as defaults)."""
        d = db.dialect
        t = _TYPES[d]
        keyword = "ADD" if d == "mssql" else "ADD COLUMN"
        for column, kind in (("ExcludeUrlPatterns", "long"), ("MaxAgeDays", "int"), ("ShortName", "s"), ("Color", "s"),
                             ("Website", "u700"), ("GroupKey", "id64")):
            # Each column is checked first: a run cut short on a dialect without transactional DDL (MySQL) can run again
            if await column_exists(db, names["ContentSources"], column, schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names['ContentSources'], schema)} {keyword} {quote_ident(d, column)} {t[kind]} NULL")

    async def down_import_options(db: QdSqlSession) -> None:
        return None  # the columns stay (dropping them is not portable); version 1's down drops the table

    return code_source(CONTENT_MIGRATION_SOURCE, [
        QdMigration("1", "content tables", up, down),
        QdMigration("2", "source import options", up_import_options, down_import_options),
    ]).owning(names.values())

