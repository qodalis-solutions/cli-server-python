"""MongoDB-backed Data Explorer provider (``motor``).

Queries use the shell-like grammar ``db.<collection>.<operation>(...)`` (read as data by the shared parser, never
evaluated) plus ``show collections`` and ``show dbs``; the workbench operations list collections, describe them from sampled
documents, browse by page, count and explain.

Every driver call carries ``maxTimeMS`` (the source's timeout) and a ``comment`` unique to the call; on cancel the cursors are
closed and the operation is killed on the server by that comment (``$currentOp`` and ``killOp`` on a second client; best
effort).  At most ``max_rows + 1`` documents are read.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TypeVar

from ._driver import missing_driver

try:
    import pymongo
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    pymongo = missing_driver("pymongo", "motor")
    AsyncIOMotorClient = missing_driver("AsyncIOMotorClient", "motor")

from qodalis_cli_server_abstractions import (
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerProperty,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
    attempt_access,
    parse_mongo_query,
)

from .mongo_support import access_of, describe_index, infer_fields, json_safe, plan_of, projection_of, to_driver_value, to_plain_value

T = TypeVar("T")

#: Documents sampled to infer the fields of a collection.
SAMPLE_SIZE = 20
#: Documents handed to ``on_rows`` at a time by an export.
EXPORT_CHUNK = 500
#: Seconds the kill of a cancelled operation may take before the cancel is reported anyway.
KILL_WAIT_SECONDS = 2.0
#: Milliseconds the row estimate of one listed collection may take.
ROW_ESTIMATE_MS = 1000
DEFAULT_TIMEOUT_MS = 30000
DEFAULT_MAX_ROWS = 1000


class OperationCancelled(Exception):
    """The request's signal was set: the operation was killed on the server."""


@dataclass
class Scope:
    """What every driver call of one provider operation carries: the client, the database, the time bound and the comment
    ``killOp`` finds the operation by, and the cursors a cancel closes."""

    client: AsyncIOMotorClient
    db: Any
    max_time_ms: int
    comment: str
    cursors: list[Any] = field(default_factory=list)

    def track(self, cursor: T) -> T:
        """Registers a cursor so a cancel can close it."""
        self.cursors.append(cursor)
        return cursor

    @property
    def read(self) -> dict[str, Any]:
        """``maxTimeMS`` and ``comment`` for a driver command that takes both (aggregate, count, distinct)."""
        return {"maxTimeMS": self.max_time_ms, "comment": self.comment}


def _parse_message(error: str) -> str:
    """A parse error with the forms an argument may take (queries once relied on JavaScript there, such as ``new Date()``)."""
    return f'{error}. Arguments are data, not code: use JSON, ObjectId("..."), ISODate("..."), NumberLong(...) or NumberDecimal("...")'


def _document_arg(args: list[Any], index: int) -> dict[str, Any]:
    """The argument at ``index`` as a document (a missing one is the empty document)."""
    if index >= len(args):
        return {}
    value = args[index]
    if not isinstance(value, dict):
        raise ValueError(f"Argument {index + 1} must be a document")
    return value


def _array_arg(args: list[Any], index: int, message: str) -> list[Any]:
    value = args[index] if index < len(args) else None
    if not isinstance(value, list):
        raise ValueError(message)
    return value


def _pipeline_of(args: list[Any]) -> list[Any]:
    """The pipeline of an ``aggregate`` call (a missing one is empty)."""
    return [] if not args else _array_arg(args, 0, "aggregate takes an array of stages")


def _js_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


async def _read_up_to(cursor: Any, maximum: int, close: bool = True) -> list[Any]:
    """Reads at most ``maximum`` documents from a cursor, one by one, so nothing past the bound is pulled; closes it unless
    told not to."""
    docs: list[Any] = []
    try:
        while len(docs) < maximum:
            try:
                doc = await cursor.__anext__()
            except StopAsyncIteration:
                break
            docs.append(to_plain_value(doc))
    finally:
        if close:
            try:
                await cursor.close()
            except Exception:  # noqa: BLE001
                pass
    return docs


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


class MongoDataExplorerProvider(IDataExplorerProvider):
    """Executes queries against a MongoDB database.

    Browse by page and sort; a running operation is stopped on the database (``killOp``); one operation per request.
    """

    capabilities = {"browse": "page", "browse_sort": True, "cancel": "database", "parameters": False}

    def __init__(self, connection_string: str, database: str) -> None:
        self._connection_string = connection_string
        self._database = database

    # ── Schema ──────────────────────────────────────────────────────

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Return collection names and inferred field schemas from sample documents."""

        async def work(scope: Scope) -> DataExplorerSchemaResult:
            collections = await self._collections(scope)
            tables: list[DataExplorerSchemaTable] = []
            for coll in collections:
                docs = await self._sample(scope, coll["name"])
                columns = [
                    DataExplorerSchemaColumn(name=f.name, type=f.type, nullable=True if f.nullable is None else f.nullable, primary_key=f.key == "primary")
                    for f in infer_fields(docs)
                ]
                tables.append(DataExplorerSchemaTable(name=coll["name"], type=coll.get("type") or "collection", columns=columns))
            return DataExplorerSchemaResult(source=options.name, tables=tables)

        return await self._scoped(None, options, work)

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a MongoDB query or command."""
        start = time.monotonic()
        try:
            parsed = parse_mongo_query(context.query.strip())
            if "error" in parsed:
                return self._error(context, start, _parse_message(parsed["error"]))
            args = to_driver_value(parsed["args"]) if parsed["kind"] == "call" else []
            return await self._scoped(context.signal, context.options, lambda scope: self._run(scope, context, start, parsed, args))
        except Exception as exc:  # noqa: BLE001 - reported in the result, unless the run was cancelled
            if context.signal is not None and context.signal.is_set():
                raise
            return self._error(context, start, str(exc) or type(exc).__name__)

    async def _run(self, scope: Scope, context: DataExplorerExecutionContext, start: float, parsed: dict[str, Any], args: list[Any]) -> DataExplorerResult:
        max_rows = context.max_rows if context.max_rows is not None else (context.options.max_rows or DEFAULT_MAX_ROWS)
        if parsed["kind"] == "show":
            if parsed["what"] == "collections":
                listed = await self._collections(scope)
                return self._success(context, start, None, [{"name": c["name"], "type": c.get("type")} for c in listed])
            result = await scope.client.get_database("admin").command({"listDatabases": 1, **scope.read})
            return self._success(
                context, start, None,
                [{"name": d["name"], "sizeOnDisk": to_plain_value(d.get("sizeOnDisk")), "empty": d.get("empty")} for d in result["databases"]],
            )

        collection = scope.db[parsed["collection"]]
        operation = parsed["operation"]
        if operation == "find":
            cursor = scope.track(self._find_cursor(scope, collection, parsed, args, max_rows + 1))
            wanted = min(parsed["limit"], max_rows + 1) if parsed.get("limit") else max_rows + 1
            return self._documents(context, start, await _read_up_to(cursor, wanted), max_rows)
        if operation == "findOne":
            kwargs: dict[str, Any] = {"max_time_ms": scope.max_time_ms, "comment": scope.comment}
            if len(args) > 1 and args[1]:
                kwargs["projection"] = _document_arg(args, 1)
            doc = await collection.find_one(_document_arg(args, 0), **kwargs)
            return self._success(context, start, None, [to_plain_value(doc)] if doc else [])
        if operation == "aggregate":
            cursor = scope.track(collection.aggregate(_pipeline_of(args), batchSize=min(max_rows + 1, 1000), **scope.read))
            return self._documents(context, start, await _read_up_to(cursor, max_rows + 1), max_rows)
        if operation == "countDocuments":
            count = await collection.count_documents(_document_arg(args, 0), **scope.read)
            return self._success(context, start, ["count"], [[count]])
        if operation == "estimatedDocumentCount":
            count = await collection.estimated_document_count(**scope.read)
            return self._success(context, start, ["count"], [[count]])
        if operation == "distinct":
            if not args or not isinstance(args[0], str):
                raise ValueError("distinct takes the field name as its first argument")
            values = await collection.distinct(args[0], _document_arg(args, 1), **scope.read)
            return self._documents(context, start, [{"value": to_plain_value(v)} for v in values[: max_rows + 1]], max_rows)
        comment = {"comment": scope.comment}
        # A write carries the source's timeout as a time limit on the server (``pymongo.timeout`` sends maxTimeMS with the command;
        # the write options have none), and the comment a cancel finds it by
        time_limit = getattr(pymongo, "timeout", None)  # pymongo 4.2 and later
        with time_limit(scope.max_time_ms / 1000) if time_limit else contextlib.nullcontext():
            return await self._write_operation(context, start, collection, operation, args, comment)

    async def _write_operation(self, context: Any, start: float, collection: Any, operation: str, args: list[Any], comment: dict[str, Any]) -> DataExplorerResult:
        if operation == "insertOne":
            inserted = await collection.insert_one(_document_arg(args, 0), **comment)
            return self._write(context, start, 1, f"Inserted 1 document (id {to_plain_value(inserted.inserted_id)})")
        if operation == "insertMany":
            many = await collection.insert_many(_array_arg(args, 0, "insertMany takes an array of documents"), **comment)
            count = len(many.inserted_ids)
            return self._write(context, start, count, f"Inserted {count} documents")
        if operation in ("updateOne", "updateMany"):
            update = args[1] if len(args) > 1 and args[1] is not None else {}
            method = collection.update_one if operation == "updateOne" else collection.update_many
            updated = await method(_document_arg(args, 0), update, **comment)
            return self._write(context, start, updated.modified_count, f"Matched {updated.matched_count}, modified {updated.modified_count}")
        if operation in ("deleteOne", "deleteMany"):
            method = collection.delete_one if operation == "deleteOne" else collection.delete_many
            deleted = await method(_document_arg(args, 0), **comment)
            return self._write(context, start, deleted.deleted_count, f"Deleted {deleted.deleted_count}")
        raise ValueError(f"Unsupported operation: {operation}")

    @staticmethod
    def _find_cursor(scope: Scope, collection: Any, parsed: dict[str, Any], args: list[Any], cap: int | None) -> Any:
        """``find(filter, projection)`` with the parsed ``sort``, ``skip`` and ``limit``, the read bound to ``cap`` documents."""
        kwargs: dict[str, Any] = {"max_time_ms": scope.max_time_ms, "comment": scope.comment}
        if len(args) > 1 and args[1]:
            kwargs["projection"] = _document_arg(args, 1)
        cursor = collection.find(_document_arg(args, 0), **kwargs)
        if parsed.get("sort"):
            cursor = cursor.sort(list(parsed["sort"].items()))
        if parsed.get("skip"):
            cursor = cursor.skip(parsed["skip"])
        limit = parsed.get("limit")
        bound = (min(limit, cap) if cap is not None else limit) if limit else cap
        if bound is not None:
            cursor = cursor.limit(int(bound))
        return cursor

    # ── Objects ─────────────────────────────────────────────────────

    async def list_objects_async(self, request: DataExplorerObjectsRequest, context: DataExplorerOperationContext) -> DataExplorerObjectsPage:
        async def work(scope: Scope) -> DataExplorerObjectsPage:
            q = request.q.strip().lower() if request.q else None
            listed = await self._collections(scope)
            every = sorted(
                (c for c in listed if not c["name"].startswith("system.") and (not q or q in c["name"].lower())),
                key=lambda c: c["name"],
            )
            size = max(1, request.size or 50)
            page = max(1, request.page or 1)

            async def one(c: dict[str, Any]) -> DataExplorerObject:
                obj = DataExplorerObject(name=c["name"], label=c["name"], type=c.get("type") or "collection")
                if obj.type != "view":
                    try:
                        obj.rows = await scope.db[c["name"]].estimated_document_count(maxTimeMS=ROW_ESTIMATE_MS, comment=scope.comment)
                    except Exception:  # noqa: BLE001 - the estimate is a courtesy: left out when it fails
                        pass
                return obj

            items = await asyncio.gather(*(one(c) for c in every[(page - 1) * size: page * size]))
            return DataExplorerObjectsPage(source=context.options.name, items=list(items), total=len(every))

        return await self._scoped(context.signal, context.options, work)

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: ``connectionStatus`` with ``showPrivileges: true`` (the authenticated users, their roles and the
        privileges per resource), and the server version from ``buildInfo``.  A connection with no authenticated user is
        reported as ``(no authentication)`` with every right.  A call that fails becomes ``unknown`` and a note."""
        objects = await request.objects()
        notes: list[str] = []

        async def work(scope: Scope) -> DataExplorerAccessResult:
            status = await attempt_access(notes, "the connection status", context.signal, lambda: scope.db.command({"connectionStatus": 1, "showPrivileges": True}))
            build = await attempt_access(notes, "the server version", context.signal, lambda: scope.db.command({"buildInfo": 1}))
            version = build.get("version") if isinstance(build, dict) and isinstance(build.get("version"), str) else None
            return access_of(status, version, self._database, objects, notes)

        return await self._scoped(context.signal, context.options, work)  # type: ignore[no-any-return]

    async def resolve_object_async(self, name: str, context: DataExplorerOperationContext) -> DataExplorerObject | None:
        if name.startswith("system."):
            return None

        async def work(scope: Scope) -> DataExplorerObject | None:
            listed = await self._collections(scope, {"name": name})
            found = next((c for c in listed if c["name"] == name), None)
            return DataExplorerObject(name=found["name"], label=found["name"], type=found.get("type") or "collection") if found else None

        return await self._scoped(context.signal, context.options, work)

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        async def work(scope: Scope) -> DataExplorerObjectDetails:
            is_view = obj.type == "view"
            fields = infer_fields(await self._sample(scope, obj.name))
            indexes = []
            try:
                listed = await scope.track(scope.db[obj.name].list_indexes(comment=scope.comment)).to_list(None)
                indexes = [describe_index(i) for i in listed]
            except Exception:  # noqa: BLE001 - a view has no indexes (the server refuses to list them)
                if not is_view:
                    raise
            properties = await (self._view_properties(scope, obj.name) if is_view else self._storage_properties(scope, obj.name))
            return DataExplorerObjectDetails(source=context.options.name, object=obj, fields=fields, indexes=indexes, references=[], properties=properties)

        return await self._scoped(context.signal, context.options, work)

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        start = time.monotonic()

        async def work(scope: Scope) -> DataExplorerBrowseResult:
            collection = scope.db[obj.name]
            size = max(1, request.size or 50)
            page = max(1, request.page or 1)
            sort = [(request.sort["field"], -1 if request.sort.get("descending") else 1)] if request.sort else [("_id", 1)]
            kwargs: dict[str, Any] = {"max_time_ms": scope.max_time_ms, "comment": scope.comment}
            if fields:
                kwargs["projection"] = projection_of(fields)
            cursor = scope.track(collection.find({}, **kwargs).sort(sort).skip((page - 1) * size).limit(size))
            rows = await _read_up_to(cursor, size)
            if obj.type == "view":
                total = await collection.count_documents({}, **scope.read)
            else:
                total = await collection.estimated_document_count(**scope.read)
            return DataExplorerBrowseResult(
                columns=None, rows=rows, row_count=len(rows), truncated=False, execution_time=_elapsed(start), page=page, size=size, total=total,
            )

        return await self._scoped(context.signal, context.options, work)

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        async def work(scope: Scope) -> tuple[int, bool]:
            collection = scope.db[obj.name]
            if obj.type == "view":
                return await collection.count_documents({}, **scope.read), False
            return await collection.estimated_document_count(**scope.read), True

        return await self._scoped(context.signal, context.options, work)

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        parsed = parse_mongo_query(context.query.strip())
        if "error" in parsed:
            raise ValueError(_parse_message(parsed["error"]))
        if parsed["kind"] != "call" or parsed["operation"] not in ("find", "aggregate"):
            raise ValueError("Explain is not supported for this operation: use find or aggregate")
        args = to_driver_value(parsed["args"])

        async def work(scope: Scope) -> DataExplorerPlan:
            if parsed["operation"] == "find":
                command: dict[str, Any] = {"find": parsed["collection"], "filter": _document_arg(args, 0)}
                if len(args) > 1 and args[1]:
                    command["projection"] = _document_arg(args, 1)
                if parsed.get("sort"):
                    command["sort"] = parsed["sort"]
                if parsed.get("skip"):
                    command["skip"] = parsed["skip"]
                if parsed.get("limit"):
                    command["limit"] = parsed["limit"]
            else:
                command = {"aggregate": parsed["collection"], "pipeline": _pipeline_of(args), "cursor": {}}
            raw = await scope.db.command({"explain": {**command, **scope.read}, "verbosity": "queryPlanner"})
            return DataExplorerPlan(source=context.options.name, format="tree", plan=plan_of(raw), raw=json_safe(raw))

        return await self._scoped(context.signal, context.options, work)

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        parsed = parse_mongo_query(context.query.strip())
        if "error" in parsed:
            raise ValueError(_parse_message(parsed["error"]))
        if parsed["kind"] != "call" or parsed["operation"] not in ("find", "aggregate"):
            result = await self.execute_async(context)
            if not result.success:
                raise ValueError(result.error or "The query failed")
            await on_rows(result.columns, result.rows)
            return
        args = to_driver_value(parsed["args"])
        maximum = float("inf") if context.max_rows is None else context.max_rows + 1

        async def work(scope: Scope) -> None:
            collection = scope.db[parsed["collection"]]
            if parsed["operation"] == "find":
                cursor = scope.track(self._find_cursor(scope, collection, parsed, args, None if maximum == float("inf") else int(maximum)))
            else:
                cursor = scope.track(collection.aggregate(_pipeline_of(args), batchSize=EXPORT_CHUNK, **scope.read))
            sent = 0
            try:
                while sent < maximum and not (context.signal is not None and context.signal.is_set()):
                    want = int(min(EXPORT_CHUNK, maximum - sent))
                    chunk = await _read_up_to(cursor, want, close=False)
                    if not chunk:
                        break
                    sent += len(chunk)
                    await on_rows(None, chunk)
                    # a short chunk means the cursor is exhausted
                    if len(chunk) < want:
                        break
            finally:
                try:
                    await cursor.close()
                except Exception:  # noqa: BLE001
                    pass

        await self._scoped(context.signal, context.options, work)

    @staticmethod
    async def _collections(scope: Scope, name_filter: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """The collections (and views) of the database; a ``filter`` narrows them.  ``list_collections`` answers a cursor, or
        an awaitable of one in the newer drivers."""
        found = scope.db.list_collections(filter=name_filter, maxTimeMS=scope.max_time_ms, comment=scope.comment)
        if inspect.isawaitable(found):
            found = await found
        return await found.to_list(None)  # type: ignore[no-any-return]

    # ── Describe helpers ────────────────────────────────────────────

    async def _sample(self, scope: Scope, name: str) -> list[dict[str, Any]]:
        """Up to :data:`SAMPLE_SIZE` documents."""
        collection = scope.db[name]
        try:
            return await scope.track(collection.aggregate([{"$sample": {"size": SAMPLE_SIZE}}], **scope.read)).to_list(None)  # type: ignore[no-any-return]
        except Exception:  # noqa: BLE001 - a view or a restricted account may refuse $sample
            return await scope.track(collection.find({}, max_time_ms=scope.max_time_ms, comment=scope.comment).limit(SAMPLE_SIZE)).to_list(None)  # type: ignore[no-any-return]

    async def _storage_properties(self, scope: Scope, name: str) -> list[DataExplorerProperty]:
        stats: dict[str, Any] | None
        try:
            first = await scope.db[name].aggregate([{"$collStats": {"storageStats": {}}}], **scope.read).to_list(1)
            stats = first[0].get("storageStats") if first else None
        except Exception:  # noqa: BLE001
            try:
                stats = await scope.db.command({"collStats": name, **scope.read})
            except Exception:  # noqa: BLE001
                return []
        if not stats:
            return []
        properties: list[DataExplorerProperty] = []
        for label, key in (
            ("Documents", "count"), ("Size (bytes)", "size"), ("Storage size (bytes)", "storageSize"),
            ("Average document size (bytes)", "avgObjSize"), ("Total index size (bytes)", "totalIndexSize"), ("Capped", "capped"),
        ):
            value = stats.get(key)
            if value is not None:
                properties.append(DataExplorerProperty(name=label, value=_js_text(to_plain_value(value))))
        return properties

    async def _view_properties(self, scope: Scope, name: str) -> list[DataExplorerProperty]:
        try:
            listed = await self._collections(scope, {"name": name})
            options = (listed[0].get("options") if listed else None) or {}
            properties: list[DataExplorerProperty] = []
            if options.get("viewOn") is not None:
                properties.append(DataExplorerProperty(name="View on", value=str(options["viewOn"])))
            if options.get("pipeline") is not None:
                properties.append(DataExplorerProperty(name="Pipeline", value=json.dumps(json_safe(options["pipeline"]), separators=(",", ":"))))
            return properties
        except Exception:  # noqa: BLE001
            return []

    # ── Connection, bounds and cancel ───────────────────────────────

    async def _scoped(self, signal: Any, options: Any, work: Callable[[Scope], Awaitable[T]]) -> T:
        """Runs ``work`` on a fresh client (always closed) with the time bound and comment of this call.  When ``signal`` is
        set (or the awaiting task is cancelled): the cursors are closed, the operation is killed by its comment on a second
        client (failures are swallowed: the account may lack ``killop``, and ``maxTimeMS`` still bounds the work) and the
        call ends with :class:`OperationCancelled` (or the cancellation)."""
        if signal is not None and signal.is_set():
            raise OperationCancelled()
        comment = f"qcli-data-explorer-{uuid.uuid4()}"
        client = AsyncIOMotorClient(self._connection_string)
        scope = Scope(client=client, db=client[self._database], max_time_ms=int(getattr(options, "timeout", None) or DEFAULT_TIMEOUT_MS), comment=comment)
        task: "asyncio.Future[T] | None" = None
        watcher: "asyncio.Future[Any] | None" = None
        try:
            task = asyncio.ensure_future(work(scope))
            if signal is None:
                return await task
            watcher = asyncio.ensure_future(signal.wait())
            await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            await self._abort(scope, task)
            raise OperationCancelled()
        except asyncio.CancelledError:
            if task is not None and not task.done():
                await self._abort(scope, task)
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            if task is not None and not task.done():
                task.cancel()
            try:
                client.close()
            except Exception:  # noqa: BLE001
                pass

    async def _abort(self, scope: Scope, task: "asyncio.Future[Any]") -> None:
        """Closes the cursors and kills the operation on the server, then stops waiting for the work."""
        await asyncio.gather(*(self._close(c) for c in scope.cursors), return_exceptions=True)
        await self._kill(scope.comment)
        task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001 - whatever the killed operation raised
            pass

    @staticmethod
    async def _close(cursor: Any) -> None:
        try:
            await cursor.close()
        except Exception:  # noqa: BLE001
            pass

    async def _kill(self, comment: str) -> None:
        """Kills the operation that carries ``comment``, on a second client.  Best effort: never raises."""
        killer = AsyncIOMotorClient(self._connection_string)

        async def attempt() -> None:
            admin = killer.get_database("admin")
            operations = await admin.aggregate([
                {"$currentOp": {}},
                {"$match": {"$or": [{"command.comment": comment}, {"originatingCommand.comment": comment}]}},
            ]).to_list(None)
            for operation in operations:
                await admin.command({"killOp": 1, "op": operation["opid"]})

        try:
            await asyncio.wait_for(attempt(), KILL_WAIT_SECONDS)
        except BaseException:  # noqa: BLE001 - never fails the cancel
            pass
        finally:
            try:
                killer.close()
            except Exception:  # noqa: BLE001
                pass

    # ── Result builders ─────────────────────────────────────────────

    def _documents(self, context: DataExplorerExecutionContext, start: float, docs: list[Any], max_rows: int) -> DataExplorerResult:
        truncated = len(docs) > max_rows
        return self._success(context, start, None, docs[:max_rows] if truncated else docs, truncated)

    def _write(self, context: DataExplorerExecutionContext, start: float, affected: int, message: str) -> DataExplorerResult:
        result = self._success(context, start, None, [])
        result.affected_rows = affected
        result.messages = [message]
        return result

    def _success(
        self, context: DataExplorerExecutionContext, start: float, columns: list[str] | None, rows: list[Any], truncated: bool = False,
    ) -> DataExplorerResult:
        return DataExplorerResult(
            success=True,
            source=context.options.name,
            language=context.options.language,
            default_output_format=context.options.default_output_format,
            execution_time=_elapsed(start),
            columns=columns,
            rows=rows,
            row_count=len(rows),
            truncated=truncated,
            error=None,
        )

    def _error(self, context: DataExplorerExecutionContext, start: float, error: str) -> DataExplorerResult:
        return DataExplorerResult(
            success=False,
            source=context.options.name,
            language=context.options.language,
            default_output_format=context.options.default_output_format,
            execution_time=_elapsed(start),
            columns=None,
            rows=[],
            row_count=0,
            truncated=False,
            error=error,
        )
