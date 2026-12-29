"""The messaging plugin's schema as migrations (source ``qd-messaging``), the same tables in every dialect:
``QdMessages``, ``...MessageEvents``, ``...MessageRecipients``, ``...MessageTemplates``, ``...MessageSuppressions``,
``...MessageProviders``, ``...MessageCapture`` and ``...MessageAttachments`` (the content of attachments, migration 2; prefix and names are options).  Times are ISO 8601 UTC text
(``2026-12-14T10:00:00.000Z``, fixed width, so they sort and compare as text)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_databases import QdMigration, CodeSource, code_source, column_exists, quote_ident, quote_table, table_exists
from qodalis_server_databases.connection import QdSqlSession
from qodalis_server_abstractions import QdTableNameOptions, qd_table_name

from .model import MESSAGING_MIGRATION_SOURCE

TABLE_BASES = ("Messages", "MessageEvents", "MessageRecipients", "MessageTemplates", "MessageSuppressions", "MessageProviders", "MessageCapture",
               "MessageAttachments")

_TYPES = {
    "postgres": {"key": "varchar(64)", "short": "varchar(200)", "addr": "varchar(320)", "title": "varchar(500)", "long": "text", "time": "varchar(30)", "int": "integer"},
    "mysql": {"key": "varchar(64)", "short": "varchar(200)", "addr": "varchar(320)", "title": "varchar(500)", "long": "longtext", "time": "varchar(30)", "int": "int"},
    "mssql": {"key": "nvarchar(64)", "short": "nvarchar(200)", "addr": "nvarchar(320)", "title": "nvarchar(500)", "long": "nvarchar(max)", "time": "varchar(30)", "int": "int"},
    "sqlite": {"key": "TEXT", "short": "TEXT", "addr": "TEXT", "title": "TEXT", "long": "TEXT", "time": "TEXT", "int": "INTEGER"},
}


def table_names(table_prefix: Optional[str] = None, schema: Optional[str] = None, tables: Optional[dict[str, str]] = None) -> dict[str, str]:
    """``{base: table name}`` for every table of the plugin."""
    options = QdTableNameOptions(table_prefix=table_prefix, tables=dict(tables or {}), schema=schema)
    return {base: qd_table_name(base, options) for base in TABLE_BASES}


def messaging_migrations(names: dict[str, str], schema: Optional[str] = None) -> CodeSource:
    """The plugin's tables as migrations (source ``qd-messaging``)."""

    async def up(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]
        # Template keys, addresses (device tokens, chat ids) and provider message ids compare case-sensitively
        binary = {"mysql": " CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", "mssql": " COLLATE Latin1_General_100_BIN2"}.get(d, "")

        def q(name: str) -> str:
            return quote_ident(d, name)

        def tab(base: str) -> str:
            return quote_table(d, names[base], schema)

        def col(name: str, kind: str, null: bool = False, cs: bool = False) -> str:
            return f"{q(name)} {t[kind]}{binary if cs else ''} {'NULL' if null else 'NOT NULL'}"

        def index(base: str, name: str, columns: list[str], unique: bool = False, where: Optional[str] = None) -> str:
            clause = f" WHERE {where}" if where and d != "mysql" else ""  # MySQL's unique index already allows many NULLs
            return (f"CREATE {'UNIQUE ' if unique else ''}INDEX {q('IX_' + names[base] + '_' + name)} ON {tab(base)} "
                    f"({', '.join(q(c) for c in columns)}){clause}")

        async def create(base: str, columns: list[str], key: list[str], indexes: Optional[list[str]] = None) -> None:
            if await table_exists(db, names[base], schema):
                return
            pk = f"CONSTRAINT {q('PK_' + names[base])} PRIMARY KEY ({', '.join(q(k) for k in key)})"
            await db.exec(f"CREATE TABLE {tab(base)} ({', '.join(columns + [pk])})")
            for statement in indexes or []:
                await db.exec(statement)

        await create("Messages", [
            col("Id", "key"), col("Channel", "key"), col("To", "long"), col("UserId", "short", True), col("Subject", "title", True),
            col("Text", "long", True), col("Html", "long", True), col("Template", "short", True), col("Data", "long", True),
            col("Language", "key", True), col("Category", "key"), col("Tags", "long"), col("Priority", "key"),
            col("SendAt", "time", True), col("IdempotencyKey", "short", True, cs=True), col("ProviderForced", "key", True),
            col("ProviderId", "key", True), col("ProviderMessageId", "title", True, cs=True), col("Status", "key"),
            col("Attempts", "int"), col("ProviderAttempts", "int"), col("NextAttemptAt", "time", True),
            col("ClaimToken", "key", True), col("LeaseUntil", "time", True), col("Error", "title", True),
            col("CreatedAt", "time"), col("UpdatedAt", "time"), col("CreatedBy", "short", True),
        ], ["Id"], [
            index("Messages", "Status_CreatedAt", ["Status", "CreatedAt"]),
            index("Messages", "IdempotencyKey", ["IdempotencyKey"], unique=True, where=f"{q('IdempotencyKey')} IS NOT NULL"),
            index("Messages", "ProviderId_ProviderMessageId", ["ProviderId", "ProviderMessageId"]),
            index("Messages", "CreatedAt", ["CreatedAt"]),
            index("Messages", "Template", ["Template"]),
        ])
        await create("MessageEvents", [col("Id", "key"), col("MessageId", "key"), col("Status", "key"), col("At", "time"), col("Detail", "long", True)],
                     ["Id"], [index("MessageEvents", "MessageId_At", ["MessageId", "At"])])
        await create("MessageRecipients", [col("MessageId", "key"), col("Address", "addr", cs=True), col("Channel", "key"), col("CreatedAt", "time")],
                     ["MessageId", "Address"], [index("MessageRecipients", "Channel_Address_CreatedAt", ["Channel", "Address", "CreatedAt"])])
        await create("MessageTemplates", [
            col("Key", "short", cs=True), col("Channel", "key"), col("Language", "key"), col("Subject", "title", True), col("Text", "long"),
            col("Html", "long", True), col("Version", "int"), col("UpdatedAt", "time"), col("UpdatedBy", "short", True),
        ], ["Key", "Channel", "Language"])
        await create("MessageSuppressions", [col("Channel", "key"), col("Address", "addr", cs=True), col("Reason", "key"), col("CreatedAt", "time"), col("Detail", "title", True)],
                     ["Channel", "Address"])
        await create("MessageProviders", [col("Id", "key"), col("Type", "key"), col("Channels", "short"), col("Settings", "long"), col("Priority", "int"), col("Enabled", "int")], ["Id"])
        await create("MessageCapture", [
            col("Id", "key"), col("MessageId", "key"), col("Channel", "key"), col("To", "long"), col("Subject", "title", True), col("Text", "long", True),
            col("Html", "long", True), col("Data", "long", True), col("CreatedAt", "time"),
        ], ["Id"], [index("MessageCapture", "CreatedAt", ["CreatedAt"])])

    async def down(db: QdSqlSession) -> None:
        for base in reversed(TABLE_BASES[:-1]):
            if await table_exists(db, names[base], schema):
                await db.exec(f"DROP TABLE {quote_table(db.dialect, names[base], schema)}")

    async def up_attachments(db: QdSqlSession) -> None:
        d = db.dialect
        t = _TYPES[d]

        def q(name: str) -> str:
            return quote_ident(d, name)

        # The record keeps name, type and size (listed in the Console); the content is a table of its own, deleted with its owner
        for base in ("Messages", "MessageCapture"):
            if await column_exists(db, names[base], "Attachments", schema):
                continue
            await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} ADD {'' if d == 'mssql' else 'COLUMN '}{q('Attachments')} {t['long']} NULL")
        if not await table_exists(db, names["MessageAttachments"], schema):
            binary = {"mysql": " CHARACTER SET utf8mb4 COLLATE utf8mb4_bin", "mssql": " COLLATE Latin1_General_100_BIN2"}.get(d, "")
            columns = [f"{q('OwnerId')} {t['key']}{binary} NOT NULL", f"{q('Position')} {t['int']} NOT NULL", f"{q('Name')} {t['short']} NOT NULL",
                       f"{q('ContentType')} {t['short']} NOT NULL", f"{q('Size')} {t['int']} NOT NULL", f"{q('Content')} {t['long']} NOT NULL",
                       f"CONSTRAINT {q('PK_' + names['MessageAttachments'])} PRIMARY KEY ({q('OwnerId')}, {q('Position')})"]
            await db.exec(f"CREATE TABLE {quote_table(d, names['MessageAttachments'], schema)} ({', '.join(columns)})")

    async def down_attachments(db: QdSqlSession) -> None:
        d = db.dialect
        if await table_exists(db, names["MessageAttachments"], schema):
            await db.exec(f"DROP TABLE {quote_table(d, names['MessageAttachments'], schema)}")
        for base in ("Messages", "MessageCapture"):
            if await table_exists(db, names[base], schema) and await column_exists(db, names[base], "Attachments", schema):
                await db.exec(f"ALTER TABLE {quote_table(d, names[base], schema)} DROP COLUMN {quote_ident(d, 'Attachments')}")

    return code_source(MESSAGING_MIGRATION_SOURCE, [
        QdMigration("1", "messaging tables", up, down),
        QdMigration("2", "attachments", up_attachments, down_attachments),
    ]).owning(names.values())
