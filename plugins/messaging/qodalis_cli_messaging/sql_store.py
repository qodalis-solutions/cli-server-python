"""The messaging store on a relational database (PostgreSQL, MySQL, SQL Server, SQLite) through the databases plugin's
connection: tables ``QcliMessage*`` created by the migration source ``qcli-messaging``.  Times are ISO 8601 UTC text."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from typing import Any, Optional, Sequence

from qodalis_cli_databases import quote_ident, quote_table
from qodalis_cli_databases.connection import CliSqlConnection, CliSqlSession
from qodalis_cli_databases.dialects import TRANSACTION
from qodalis_cli_databases.runner import CliMigrationDatabaseOptions, CliMigrationRunner, CliMigrationRunOptions

from .migrations import messaging_migrations, table_names
from .model import iso, new_id, parse_time
from .store import DuplicateIdempotencyKey, NOT_COUNTED, MessageQuery, MessagingStore, Record

__all__ = ["SqlMessagingStore", "messaging_migrations", "table_names"]

_CHUNK = 400


def _dt(value: Any) -> Optional[datetime]:
    return parse_time(value)


def _s(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def _json(value: Any, fallback: Any) -> Any:
    try:
        return fallback if value is None else json.loads(str(value))
    except ValueError:
        return fallback


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _like(text: str, lower: bool = True) -> str:
    """A ``LIKE`` pattern for a substring (escape character ``!``, the same in every dialect)."""
    text = text.lower() if lower else text
    return "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_").replace("[", "![") + "%"


def _marks(n: int) -> str:
    return ", ".join("?" for _ in range(n))


class SqlMessagingStore(MessagingStore):
    """:meth:`ready` applies the migration source ``qcli-messaging`` (or let the databases plugin apply it:
    ``store.migration_source``)."""

    kind = "database"

    def __init__(self, connection: CliSqlConnection, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                 tables: Optional[dict[str, str]] = None, runner: Optional[CliMigrationRunner] = None) -> None:
        self.connection = connection
        self.schema = schema
        self.names = table_names(table_prefix, schema, tables)
        self.migration_source = messaging_migrations(self.names, schema)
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
                runner = CliMigrationRunner("messaging", CliMigrationDatabaseOptions(self.connection, table_prefix=self._table_prefix, schema=self.schema))
            else:
                runner = CliMigrationRunner(self._runner.name, self._runner.options)
            runner.add_source(self.migration_source)
            run = await runner.up(CliMigrationRunOptions(trigger="startup", wait=True))
            if getattr(run, "status", None) == "failed":
                raise RuntimeError(f"messaging schema: {getattr(run, 'error', '')}")
            self._ready = True

    # -- helpers ------------------------------------------------------------------------------------------------

    def _t(self, d: str, base: str) -> str:
        return quote_table(d, self.names[base], self.schema)

    async def _run(self, fn: Any) -> Any:
        await self.ready()
        async with self.connection.session() as db:
            return await fn(db, lambda b, d=db.dialect: self._t(d, b), lambda n, d=db.dialect: quote_ident(d, n))

    async def _tx(self, fn: Any) -> Any:
        async def inner(db: CliSqlSession, t: Any, q: Any) -> Any:
            tx = TRANSACTION[db.dialect]
            await db.exec(tx["begin"])
            try:
                result = await fn(db, t, q)
                await db.exec(tx["commit"])
                return result
            except BaseException:
                try:
                    await db.exec(tx["rollback"])
                except Exception:  # noqa: BLE001 - the original error wins
                    pass
                raise

        return await self._run(inner)

    @staticmethod
    def _page(dialect: str, skip: int, take: int) -> tuple[str, list[int]]:
        if dialect == "mssql":
            return " OFFSET ? ROWS FETCH NEXT ? ROWS ONLY", [skip, take]
        return " LIMIT ? OFFSET ?", [take, skip]

    # -- messages -----------------------------------------------------------------------------------------------

    @staticmethod
    def _fields(m: Record) -> list[tuple[str, Any]]:
        error = m.get("error")
        return [
            ("Channel", m["channel"]), ("To", _dump(m.get("to") or [])), ("UserId", m.get("userId")), ("Subject", m.get("subject")),
            ("Text", m.get("text")), ("Html", m.get("html")), ("Template", m.get("template")),
            ("Data", _dump(m["data"]) if m.get("data") is not None else None), ("Language", m.get("language")),
            ("Category", m.get("category") or "transactional"), ("Tags", _dump(m.get("tags") or [])), ("Priority", m.get("priority") or "normal"),
            ("SendAt", iso(m.get("sendAt"))), ("IdempotencyKey", m.get("idempotencyKey")), ("ProviderForced", m.get("providerForced")),
            ("ProviderId", m.get("provider")), ("ProviderMessageId", m.get("providerMessageId")), ("Status", m["status"]),
            ("Attempts", int(m.get("attempts") or 0)), ("ProviderAttempts", int(m.get("providerAttempts") or 0)),
            ("NextAttemptAt", iso(m.get("nextAttemptAt"))), ("ClaimToken", m.get("claimToken")), ("LeaseUntil", iso(m.get("leaseUntil"))), ("Error", str(error)[:500] if error else None),
            ("Attachments", _dump(m["attachments"]) if m.get("attachments") else None),
            ("CreatedAt", iso(m["createdAt"])), ("UpdatedAt", iso(m["updatedAt"])), ("CreatedBy", m.get("createdBy")),
        ]

    @staticmethod
    def _message(r: Record) -> Record:
        return {
            "id": str(r["Id"]), "channel": str(r["Channel"]), "to": _json(r.get("To"), []), "userId": _s(r.get("UserId")),
            "subject": _s(r.get("Subject")), "text": _s(r.get("Text")), "html": _s(r.get("Html")), "template": _s(r.get("Template")),
            "data": _json(r.get("Data"), None), "language": _s(r.get("Language")), "category": str(r["Category"]),
            "tags": sorted(_json(r.get("Tags"), [])), "priority": str(r["Priority"]), "sendAt": _dt(r.get("SendAt")),
            "idempotencyKey": _s(r.get("IdempotencyKey")), "providerForced": _s(r.get("ProviderForced")),
            "provider": _s(r.get("ProviderId")), "providerMessageId": _s(r.get("ProviderMessageId")), "status": str(r["Status"]),
            "attempts": int(r.get("Attempts") or 0), "providerAttempts": int(r.get("ProviderAttempts") or 0),
            "nextAttemptAt": _dt(r.get("NextAttemptAt")), "claimToken": _s(r.get("ClaimToken")), "leaseUntil": _dt(r.get("LeaseUntil")), "error": _s(r.get("Error")),
            "attachments": _json(r.get("Attachments"), []), "createdAt": _dt(r["CreatedAt"]),
            "updatedAt": _dt(r["UpdatedAt"]), "createdBy": _s(r.get("CreatedBy")),
        }

    @staticmethod
    async def _event(db: CliSqlSession, t: Any, q: Any, e: Record) -> None:
        await db.query(
            f"INSERT INTO {t('MessageEvents')} ({q('Id')}, {q('MessageId')}, {q('Status')}, {q('At')}, {q('Detail')}) VALUES (?, ?, ?, ?, ?)",
            [new_id(), e["messageId"], e["status"], iso(e["at"]), e.get("detail")],
        )

    async def release_idempotency_keys(self, key: str, before: datetime) -> int:
        async def run(db: CliSqlSession, t: Any, q: Any) -> int:
            like = key.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "#%"
            rows = await db.query(
                f"SELECT {q('Id')}, {q('IdempotencyKey')} FROM {t('Messages')} WHERE ({q('IdempotencyKey')} = ? OR {q('IdempotencyKey')} LIKE ? ESCAPE '!') "
                f"AND {q('CreatedAt')} < ?", [key, like, iso(before)])
            n = 0
            for r in rows:
                k = str(r["IdempotencyKey"])
                if k == key or (k.startswith(key + "#") and k[len(key) + 1:].isdigit()):  # the LIKE may be case-insensitive: exact check
                    await db.query(f"UPDATE {t('Messages')} SET {q('IdempotencyKey')} = NULL WHERE {q('Id')} = ?", [r["Id"]])
                    n += 1
            return n

        return await self._tx(run)

    async def insert_message(self, message: Record, event: Record, attachments: Optional[list[Record]] = None) -> None:
        await self.insert_messages([(message, event, attachments)])

    @staticmethod
    async def _put_attachments(db: CliSqlSession, t: Any, q: Any, owner_id: str, attachments: Optional[list[Record]]) -> None:
        for position, a in enumerate(attachments or []):
            await db.query(
                f"INSERT INTO {t('MessageAttachments')} ({q('OwnerId')}, {q('Position')}, {q('Name')}, {q('ContentType')}, {q('Size')}, {q('Content')}) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [owner_id, position, a["name"], a["contentType"], int(a["size"]), a["content"]],
            )

    async def get_attachments(self, owner_id: str) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageAttachments')} WHERE {q('OwnerId')} = ? ORDER BY {q('Position')}", [owner_id])
            return [{"name": str(r["Name"]), "contentType": str(r["ContentType"]), "content": str(r["Content"]), "size": int(r["Size"])} for r in rows]

        return await self._run(run)

    async def insert_messages(self, items: list[tuple]) -> None:
        async def run(db: CliSqlSession, t: Any, q: Any) -> None:
            for message, event, *rest in items:
                fields = self._fields(message)
                await db.query(
                    f"INSERT INTO {t('Messages')} ({q('Id')}, {', '.join(q(n) for n, _ in fields)}) VALUES (?, {_marks(len(fields))})",
                    [message["id"], *[v for _, v in fields]],
                )
                for address in dict.fromkeys(a.lower() for a in message.get("to") or []):
                    await db.query(
                        f"INSERT INTO {t('MessageRecipients')} ({q('MessageId')}, {q('Address')}, {q('Channel')}, {q('CreatedAt')}) VALUES (?, ?, ?, ?)",
                        [message["id"], address, message["channel"], iso(message["createdAt"])],
                    )
                await self._put_attachments(db, t, q, message["id"], rest[0] if rest else None)
                await self._event(db, t, q, event)

        keyed = next((item[0]["idempotencyKey"] for item in items if item[0].get("idempotencyKey")), None)
        try:
            await self._tx(run)
        except DuplicateIdempotencyKey:
            raise
        except Exception as exc:  # noqa: BLE001
            text = str(exc).lower()
            if keyed and any(w in text for w in ("unique", "duplicate")):
                raise DuplicateIdempotencyKey(keyed) from exc
            raise

    async def get_message(self, message_id: str) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('Messages')} WHERE {q('Id')} = ?", [message_id])
            return self._message(rows[0]) if rows else None

        return await self._run(run)

    async def find_by_idempotency_key(self, key: str, since: datetime) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(
                f"SELECT * FROM {t('Messages')} WHERE {q('IdempotencyKey')} = ? AND {q('CreatedAt')} >= ? ORDER BY {q('CreatedAt')}, {q('Id')}",
                [key, iso(since)],
            )
            return self._message(rows[0]) if rows else None

        return await self._run(run)

    async def list_due(self, now: datetime, limit: int) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            sql, extra = self._page(db.dialect, 0, limit)
            rows = await db.query(
                f"SELECT * FROM {t('Messages')} WHERE {q('Status')} = 'queued' AND ({q('SendAt')} IS NULL OR {q('SendAt')} <= ?) "
                f"AND ({q('NextAttemptAt')} IS NULL OR {q('NextAttemptAt')} <= ?) ORDER BY {q('CreatedAt')}, {q('Id')}{sql}",
                [iso(now), iso(now), *extra],
            )
            return [self._message(r) for r in rows]

        return await self._run(run)

    async def claim(self, message_id: str, now: datetime, ignore_due: bool = False, token: Optional[str] = None,
                    lease_until: Optional[datetime] = None) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            lock = " FOR UPDATE" if db.dialect in ("postgres", "mysql") else ""
            hint = " WITH (UPDLOCK, HOLDLOCK)" if db.dialect == "mssql" else ""
            due = "" if ignore_due else (
                f" AND ({q('SendAt')} IS NULL OR {q('SendAt')} <= ?) AND ({q('NextAttemptAt')} IS NULL OR {q('NextAttemptAt')} <= ?)")
            params: list[Any] = [message_id] if ignore_due else [message_id, iso(now), iso(now)]
            # The row is read under a lock with the update's conditions (the session API reports no affected row
            # count): only the worker that still sees it queued and due wins
            rows = await db.query(f"SELECT {q('Id')} FROM {t('Messages')}{hint} WHERE {q('Id')} = ? AND {q('Status')} = 'queued'{due}{lock}", params)
            if not rows:
                return None
            await db.query(
                f"UPDATE {t('Messages')} SET {q('Status')} = 'sending', {q('UpdatedAt')} = ?, {q('ClaimToken')} = ?, {q('LeaseUntil')} = ? "
                f"WHERE {q('Id')} = ? AND {q('Status')} = 'queued'",
                [iso(now), token or new_id(), iso(lease_until or now + timedelta(minutes=5)), message_id],
            )
            return self._message((await db.query(f"SELECT * FROM {t('Messages')} WHERE {q('Id')} = ?", [message_id]))[0])

        return await self._tx(run)

    async def update_message(self, message: Record, event: Optional[Record] = None, *, expect_token: Optional[str] = None,
                             expect_statuses: Optional[tuple[str, ...]] = None) -> bool:
        async def run(db: CliSqlSession, t: Any, q: Any) -> bool:
            conditions, cparams = [], []
            if expect_token is not None:
                conditions.append(f"{q('Status')} = 'sending' AND {q('ClaimToken')} = ?")
                cparams.append(expect_token)
            if expect_statuses:
                conditions.append(f"{q('Status')} IN ({', '.join('?' for _ in expect_statuses)})")
                cparams.extend(expect_statuses)
            if conditions:  # read under a lock with the conditions (the session API reports no affected row count)
                lock = " FOR UPDATE" if db.dialect in ("postgres", "mysql") else ""
                hint = " WITH (UPDLOCK, HOLDLOCK)" if db.dialect == "mssql" else ""
                held = await db.query(f"SELECT {q('Id')} FROM {t('Messages')}{hint} WHERE {q('Id')} = ? AND " + " AND ".join(conditions) + lock,
                                      [message["id"], *cparams])
                if not held:
                    return False
            fields = self._fields(message)
            await db.query(f"UPDATE {t('Messages')} SET {', '.join(q(n) + ' = ?' for n, _ in fields)} WHERE {q('Id')} = ?", [*[v for _, v in fields], message["id"]])
            if event:
                await self._event(db, t, q, event)
            return True

        return await self._tx(run)

    async def requeue_stuck(self, before: datetime, now: datetime) -> int:
        async def run(db: CliSqlSession, t: Any, q: Any) -> int:
            rows = await db.query(
                f"SELECT {q('Id')} FROM {t('Messages')} WHERE {q('Status')} = 'sending' AND (({q('LeaseUntil')} IS NOT NULL AND {q('LeaseUntil')} < ?) "
                f"OR ({q('LeaseUntil')} IS NULL AND {q('UpdatedAt')} < ?))", [iso(now), iso(before)])
            n = 0
            for r in rows:
                await db.query(
                    f"UPDATE {t('Messages')} SET {q('Status')} = 'queued', {q('UpdatedAt')} = ?, {q('ClaimToken')} = NULL, {q('LeaseUntil')} = NULL "
                    f"WHERE {q('Id')} = ? AND {q('Status')} = 'sending'",
                    [iso(now), r["Id"]],
                )
                n += 1
            return n

        return await self._tx(run)

    async def list_messages(self, query: MessageQuery) -> tuple[list[Record], int]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> tuple[list[Record], int]:
            where: list[str] = []
            params: list[Any] = []
            for column, value in (("Status", query.status), ("Channel", query.channel), ("Template", query.template)):
                if value:
                    where.append(f"m.{q(column)} = ?")
                    params.append(value)
            if query.since:
                where.append(f"m.{q('CreatedAt')} >= ?")
                params.append(iso(query.since))
            if query.until:
                where.append(f"m.{q('CreatedAt')} <= ?")
                params.append(iso(query.until))
            if query.to:
                where.append(f"m.{q('Id')} IN (SELECT {q('MessageId')} FROM {t('MessageRecipients')} WHERE {q('Address')} LIKE ? ESCAPE '!')")
                params.append(_like(query.to))
            if query.tag:
                # Tags are a JSON array of strings: a quoted match
                where.append(f"m.{q('Tags')} LIKE ? ESCAPE '!'")
                params.append(_like(_dump(query.tag), lower=False))
            w = f" WHERE {' AND '.join(where)}" if where else ""
            total = int((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('Messages')} m{w}", params))[0]["N"])
            sql, extra = self._page(db.dialect, query.skip, query.take)
            rows = await db.query(f"SELECT m.* FROM {t('Messages')} m{w} ORDER BY m.{q('CreatedAt')} DESC, m.{q('Id')} DESC{sql}", [*params, *extra])
            return [self._message(r) for r in rows], total

        return await self._run(run)

    async def list_events(self, message_id: str) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageEvents')} WHERE {q('MessageId')} = ? ORDER BY {q('At')}, {q('Id')}", [message_id])
            return [{"messageId": str(r["MessageId"]), "status": str(r["Status"]), "at": _dt(r["At"]), "detail": _s(r.get("Detail"))} for r in rows]

        return await self._run(run)

    async def count_recent(self, channel: str, address: str, since: datetime) -> int:
        async def run(db: CliSqlSession, t: Any, q: Any) -> int:
            rows = await db.query(
                f"SELECT COUNT(*) AS {q('N')} FROM {t('MessageRecipients')} r JOIN {t('Messages')} m ON m.{q('Id')} = r.{q('MessageId')} "
                f"WHERE r.{q('Channel')} = ? AND r.{q('Address')} = ? AND r.{q('CreatedAt')} >= ? AND m.{q('Status')} NOT IN ({_marks(len(NOT_COUNTED))})",
                [channel, address.lower(), iso(since), *NOT_COUNTED],
            )
            return int(rows[0]["N"])

        return await self._run(run)

    async def find_by_provider_message_id(self, provider_id: str, provider_message_id: str) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('Messages')} WHERE {q('ProviderId')} = ? AND {q('ProviderMessageId')} = ?", [provider_id, provider_message_id])
            return self._message(rows[0]) if rows else None

        return await self._run(run)

    async def stats(self, since: datetime) -> Record:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Record:
            by_status: dict[str, int] = {}
            for r in await db.query(f"SELECT {q('Status')}, COUNT(*) AS {q('N')} FROM {t('Messages')} WHERE {q('CreatedAt')} >= ? GROUP BY {q('Status')}", [iso(since)]):
                by_status[str(r["Status"])] = int(r["N"])
            providers: dict[str, Record] = {}
            for r in await db.query(
                f"SELECT {q('ProviderId')}, {q('Status')}, COUNT(*) AS {q('N')} FROM {t('Messages')} WHERE {q('CreatedAt')} >= ? "
                f"AND {q('ProviderId')} IS NOT NULL GROUP BY {q('ProviderId')}, {q('Status')}", [iso(since)],
            ):
                pid = str(r["ProviderId"])
                p = providers.setdefault(pid, {"provider": pid, "sent": 0, "delivered": 0, "failed": 0, "bounced": 0})
                status, n = str(r["Status"]), int(r["N"])
                if status in ("sent", "delivered", "failed"):
                    p[status] += n
                elif status in ("bounced", "complained"):
                    p["bounced"] += n
            return {"byStatus": by_status, "byProvider": sorted(providers.values(), key=lambda p: p["provider"])}

        return await self._run(run)

    async def delete_older_than(self, before: datetime) -> int:
        async def run(db: CliSqlSession, t: Any, q: Any) -> int:
            rows = await db.query(f"SELECT {q('Id')} FROM {t('Messages')} WHERE {q('UpdatedAt')} < ? AND {q('Status')} NOT IN ('queued', 'sending')", [iso(before)])
            ids = [str(r["Id"]) for r in rows]
            for i in range(0, len(ids), _CHUNK):
                part = ids[i:i + _CHUNK]
                for table in ("MessageEvents", "MessageRecipients"):
                    await db.query(f"DELETE FROM {t(table)} WHERE {q('MessageId')} IN ({_marks(len(part))})", part)
                await db.query(f"DELETE FROM {t('MessageAttachments')} WHERE {q('OwnerId')} IN ({_marks(len(part))})", part)
                await db.query(f"DELETE FROM {t('Messages')} WHERE {q('Id')} IN ({_marks(len(part))})", part)
            return len(ids)

        return await self._tx(run)

    # -- templates ----------------------------------------------------------------------------------------------

    @staticmethod
    def _template(r: Record) -> Record:
        return {"key": str(r["Key"]), "channel": str(r["Channel"]), "language": str(r["Language"]), "subject": _s(r.get("Subject")),
                "text": str(r.get("Text") or ""), "html": _s(r.get("Html")), "version": int(r.get("Version") or 0),
                "updatedAt": _dt(r["UpdatedAt"]), "updatedBy": _s(r.get("UpdatedBy"))}

    async def get_template(self, key: str, channel: str, language: str) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageTemplates')} WHERE {q('Key')} = ? AND {q('Channel')} = ? AND {q('Language')} = ?", [key, channel, language])
            return self._template(rows[0]) if rows else None

        return await self._run(run)

    async def list_templates(self) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            return [self._template(r) for r in await db.query(f"SELECT * FROM {t('MessageTemplates')} ORDER BY {q('Key')}, {q('Channel')}, {q('Language')}")]

        return await self._run(run)

    async def save_template(self, template: Record) -> None:
        async def run(db: CliSqlSession, t: Any, q: Any) -> None:
            key = [template["key"], template["channel"], template["language"]]
            where = f"{q('Key')} = ? AND {q('Channel')} = ? AND {q('Language')} = ?"
            exists = await db.query(f"SELECT {q('Key')} FROM {t('MessageTemplates')} WHERE {where}", key)
            values = [template.get("subject"), template["text"], template.get("html"), int(template.get("version") or 1), iso(template["updatedAt"]), template.get("updatedBy")]
            if exists:
                await db.query(
                    f"UPDATE {t('MessageTemplates')} SET {q('Subject')} = ?, {q('Text')} = ?, {q('Html')} = ?, {q('Version')} = ?, {q('UpdatedAt')} = ?, {q('UpdatedBy')} = ? WHERE {where}",
                    [*values, *key],
                )
            else:
                await db.query(
                    f"INSERT INTO {t('MessageTemplates')} ({q('Subject')}, {q('Text')}, {q('Html')}, {q('Version')}, {q('UpdatedAt')}, {q('UpdatedBy')}, {q('Key')}, {q('Channel')}, {q('Language')}) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", [*values, *key],
                )

        await self._tx(run)

    async def delete_template(self, key: str, channel: str, language: str) -> bool:
        async def run(db: CliSqlSession, t: Any, q: Any) -> bool:
            where = f"{q('Key')} = ? AND {q('Channel')} = ? AND {q('Language')} = ?"
            exists = await db.query(f"SELECT {q('Key')} FROM {t('MessageTemplates')} WHERE {where}", [key, channel, language])
            if exists:
                await db.query(f"DELETE FROM {t('MessageTemplates')} WHERE {where}", [key, channel, language])
            return bool(exists)

        return await self._tx(run)

    # -- suppressions -------------------------------------------------------------------------------------------

    @staticmethod
    def _suppression(r: Record) -> Record:
        return {"channel": str(r["Channel"]), "address": str(r["Address"]), "reason": str(r["Reason"]), "createdAt": _dt(r["CreatedAt"]), "detail": _s(r.get("Detail"))}

    async def get_suppression(self, channel: str, address: str) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageSuppressions')} WHERE {q('Channel')} = ? AND {q('Address')} = ?", [channel, address])
            return self._suppression(rows[0]) if rows else None

        return await self._run(run)

    async def list_suppressions(self, channel: Optional[str], q: Optional[str], skip: int, take: int) -> tuple[list[Record], int]:
        async def run(db: CliSqlSession, t: Any, qi: Any) -> tuple[list[Record], int]:
            where: list[str] = []
            params: list[Any] = []
            if channel:
                where.append(f"{qi('Channel')} = ?")
                params.append(channel)
            if q:
                where.append(f"{qi('Address')} LIKE ? ESCAPE '!'")
                params.append(_like(q))
            w = f" WHERE {' AND '.join(where)}" if where else ""
            total = int((await db.query(f"SELECT COUNT(*) AS {qi('N')} FROM {t('MessageSuppressions')}{w}", params))[0]["N"])
            sql, extra = self._page(db.dialect, skip, take)
            rows = await db.query(f"SELECT * FROM {t('MessageSuppressions')}{w} ORDER BY {qi('CreatedAt')} DESC, {qi('Address')}{sql}", [*params, *extra])
            return [self._suppression(r) for r in rows], total

        return await self._run(run)

    async def add_suppression(self, record: Record) -> bool:
        async def run(db: CliSqlSession, t: Any, q: Any) -> bool:
            key = [record["channel"], record["address"]]
            if await db.query(f"SELECT {q('Address')} FROM {t('MessageSuppressions')} WHERE {q('Channel')} = ? AND {q('Address')} = ?", key):
                return False
            detail = record.get("detail")
            await db.query(
                f"INSERT INTO {t('MessageSuppressions')} ({q('Channel')}, {q('Address')}, {q('Reason')}, {q('CreatedAt')}, {q('Detail')}) VALUES (?, ?, ?, ?, ?)",
                [*key, record["reason"], iso(record["createdAt"]), str(detail)[:500] if detail else None],
            )
            return True

        return await self._tx(run)

    async def remove_suppression(self, channel: str, address: str) -> bool:
        async def run(db: CliSqlSession, t: Any, q: Any) -> bool:
            where = f"{q('Channel')} = ? AND {q('Address')} = ?"
            exists = await db.query(f"SELECT {q('Address')} FROM {t('MessageSuppressions')} WHERE {where}", [channel, address])
            if exists:
                await db.query(f"DELETE FROM {t('MessageSuppressions')} WHERE {where}", [channel, address])
            return bool(exists)

        return await self._tx(run)

    # -- providers ----------------------------------------------------------------------------------------------

    async def list_providers(self) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageProviders')} ORDER BY {q('Priority')}, {q('Id')}")
            return [{"id": str(r["Id"]), "type": str(r["Type"]), "channels": _json(r.get("Channels"), []), "settings": _json(r.get("Settings"), {}),
                     "priority": int(r.get("Priority") or 0), "enabled": int(r.get("Enabled") or 0) == 1} for r in rows]

        return await self._run(run)

    async def save_provider(self, provider: Record) -> None:
        async def run(db: CliSqlSession, t: Any, q: Any) -> None:
            exists = await db.query(f"SELECT {q('Id')} FROM {t('MessageProviders')} WHERE {q('Id')} = ?", [provider["id"]])
            values = [provider["type"], _dump(list(provider.get("channels") or [])), _dump(provider.get("settings") or {}),
                      int(provider.get("priority") or 0), 1 if provider.get("enabled", True) else 0]
            if exists:
                await db.query(
                    f"UPDATE {t('MessageProviders')} SET {q('Type')} = ?, {q('Channels')} = ?, {q('Settings')} = ?, {q('Priority')} = ?, {q('Enabled')} = ? WHERE {q('Id')} = ?",
                    [*values, provider["id"]],
                )
            else:
                await db.query(
                    f"INSERT INTO {t('MessageProviders')} ({q('Type')}, {q('Channels')}, {q('Settings')}, {q('Priority')}, {q('Enabled')}, {q('Id')}) VALUES (?, ?, ?, ?, ?, ?)",
                    [*values, provider["id"]],
                )

        await self._tx(run)

    async def delete_provider(self, provider_id: str) -> bool:
        async def run(db: CliSqlSession, t: Any, q: Any) -> bool:
            exists = await db.query(f"SELECT {q('Id')} FROM {t('MessageProviders')} WHERE {q('Id')} = ?", [provider_id])
            if exists:
                await db.query(f"DELETE FROM {t('MessageProviders')} WHERE {q('Id')} = ?", [provider_id])
            return bool(exists)

        return await self._tx(run)

    # -- capture ------------------------------------------------------------------------------------------------

    async def add_capture(self, record: Record, attachments: Optional[list[Record]] = None) -> None:
        async def run(db: CliSqlSession, t: Any, q: Any) -> None:
            await db.query(
                f"INSERT INTO {t('MessageCapture')} ({q('Id')}, {q('MessageId')}, {q('Channel')}, {q('To')}, {q('Subject')}, {q('Text')}, {q('Html')}, {q('Data')}, {q('Attachments')}, {q('CreatedAt')}) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [record["id"], record["messageId"], record["channel"], _dump(record.get("to") or []), record.get("subject"), record.get("text"),
                 record.get("html"), _dump(record["data"]) if record.get("data") is not None else None,
                 _dump(record["attachments"]) if record.get("attachments") else None, iso(record["createdAt"])],
            )
            await self._put_attachments(db, t, q, record["id"], attachments)

        await self._tx(run)

    @staticmethod
    def _capture_record(r: Record) -> Record:
        return {"id": str(r["Id"]), "messageId": str(r["MessageId"]), "channel": str(r["Channel"]), "to": _json(r.get("To"), []),
                "subject": _s(r.get("Subject")), "text": _s(r.get("Text")), "html": _s(r.get("Html")), "data": _json(r.get("Data"), None),
                "attachments": _json(r.get("Attachments"), []), "createdAt": _dt(r["CreatedAt"])}

    async def get_capture(self, capture_id: str) -> Optional[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> Optional[Record]:
            rows = await db.query(f"SELECT * FROM {t('MessageCapture')} WHERE {q('Id')} = ?", [capture_id])
            return self._capture_record(rows[0]) if rows else None

        return await self._run(run)

    async def list_capture(self, limit: int) -> list[Record]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> list[Record]:
            sql, extra = self._page(db.dialect, 0, limit)
            rows = await db.query(f"SELECT * FROM {t('MessageCapture')} ORDER BY {q('CreatedAt')} DESC, {q('Id')} DESC{sql}", extra)
            return [self._capture_record(r) for r in rows]

        return await self._run(run)

    async def list_capture_page(self, skip: int, take: int) -> tuple[list[Record], int]:
        async def run(db: CliSqlSession, t: Any, q: Any) -> tuple[list[Record], int]:
            total = int((await db.query(f"SELECT COUNT(*) AS n FROM {t('MessageCapture')}"))[0]["n"])
            sql, extra = self._page(db.dialect, skip, take)
            rows = await db.query(f"SELECT * FROM {t('MessageCapture')} ORDER BY {q('CreatedAt')} DESC, {q('Id')} DESC{sql}", extra)
            return [self._capture_record(r) for r in rows], total

        return await self._run(run)

    async def clear_capture(self) -> None:
        async def run(db: CliSqlSession, t: Any, q: Any) -> None:
            await db.query(f"DELETE FROM {t('MessageAttachments')} WHERE {q('OwnerId')} IN (SELECT {q('Id')} FROM {t('MessageCapture')})")
            await db.query(f"DELETE FROM {t('MessageCapture')}")

        await self._tx(run)

    async def delete_capture_older_than(self, before: datetime) -> int:
        async def run(db: CliSqlSession, t: Any, q: Any) -> int:
            n = int((await db.query(f"SELECT COUNT(*) AS {q('N')} FROM {t('MessageCapture')} WHERE {q('CreatedAt')} < ?", [iso(before)]))[0]["N"])
            if n:
                await db.query(f"DELETE FROM {t('MessageAttachments')} WHERE {q('OwnerId')} IN (SELECT {q('Id')} FROM {t('MessageCapture')} WHERE {q('CreatedAt')} < ?)", [iso(before)])
                await db.query(f"DELETE FROM {t('MessageCapture')} WHERE {q('CreatedAt')} < ?", [iso(before)])
            return n

        return await self._tx(run)
