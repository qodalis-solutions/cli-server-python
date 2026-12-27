"""Redis-backed Data Explorer provider (``redis.asyncio``).

Parses raw Redis commands and returns tabular results; the workbench operations list keys (``SCAN``, never ``KEYS``), describe a
key, browse its value by cursor and count it.  One connection per call, always closed.  Commands travel as argument lists,
and replies are read without the client's own conversions (so a reply has the shape Redis sent), as bytes until they are known
to be text.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Awaitable, Callable, TypeVar

from ._driver import missing_driver

try:
    import redis.asyncio as aioredis
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    aioredis = missing_driver("aioredis", "redis")
    Retry = missing_driver("Retry", "redis")
    NoBackoff = missing_driver("NoBackoff", "redis")

from qodalis_cli_server_abstractions import (
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerField,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerProperty,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
    attempt_access,
)

from .redis_bounded import bounded_call
from .redis_support import (
    ALLOWED_COMMANDS,
    acl_access_of,
    acl_user_of,
    command_refusal,
    decode_reply,
    list_pattern,
    next_stream_id,
    normalize_result,
    parse_command_args,
    score_of,
    stream_rows,
)

T = TypeVar("T")

# Names the unit tests and older code know
_ALLOWED_COMMANDS = ALLOWED_COMMANDS
_parse_command_args = parse_command_args
_normalise_result = normalize_result
_decode = decode_reply

#: ``COUNT`` hint of each ``SCAN`` of an object listing.
SCAN_COUNT = "200"
#: Round trips of one listing call at most: a sparse match returns a cursor to continue from.
MAX_LIST_TRIPS = 20
DEFAULT_PAGE_SIZE = 50
#: Rows a command answers at most when neither the run nor the source says.
DEFAULT_MAX_ROWS = 1000
MAX_PAGE_SIZE = 200
#: The part of a string value a browse reads.
STRING_BROWSE_BYTES = 1048576

#: The command that answers how long a key's value is, by type.
LENGTH_COMMAND = {"string": "STRLEN", "hash": "HLEN", "list": "LLEN", "set": "SCARD", "zset": "ZCARD", "stream": "XLEN"}


class OperationCancelled(Exception):
    """The request's signal was set: the connection was closed."""


def _text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _number(value: Any) -> int | float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError):
        return None
    if n != n or n in (float("inf"), float("-inf")):
        return None
    return int(n) if n.is_integer() else n


def _value_fields(kind: str) -> list[DataExplorerField]:
    """The fields a key's value has, by Redis type, as describe lists them."""

    def text(name: str, key: str | None = None) -> DataExplorerField:
        return DataExplorerField(name=name, type="string", nullable=False, key=key)  # type: ignore[arg-type]

    if kind == "string":
        return [text("value")]
    if kind == "hash":
        return [text("field", "primary"), text("value")]
    if kind == "list":
        return [DataExplorerField(name="index", type="integer", nullable=False, key="primary"), text("value")]
    if kind == "set":
        return [text("member", "primary")]
    if kind == "zset":
        return [text("member", "primary"), DataExplorerField(name="score", type="double", nullable=False)]
    if kind == "stream":
        return [text("id", "primary"), text("field"), text("value")]
    return [text("value")]


async def _close(client: Any) -> None:
    """Closes a client: ``aclose`` (redis 5.0.1+), else ``close`` (redis 4.x/5.0.0, deprecated later)."""
    close = getattr(client, "aclose", None) or getattr(client, "close", None)
    if close is not None:
        await close()


class Session:
    """One connection's operations: every round trip checks the cancel signal first."""

    def __init__(self, client: Any, signal: Any) -> None:
        self._client = client
        self._signal = signal

    def _check(self) -> None:
        if self._signal is not None and self._signal.is_set():
            raise OperationCancelled()

    async def call(self, *args: str) -> Any:
        """Sends one command as an argument list (never as one text) and answers the reply, text where it is text."""
        self._check()
        return decode_reply(await self._client.execute_command(*args))

    async def pipeline(self, commands: list[list[str]]) -> list[tuple[Exception | None, Any]]:
        """Sends several commands in one round trip; each answer is ``(error, value)``."""
        self._check()
        pipe = self._client.pipeline(transaction=False)
        for command in commands:
            pipe.execute_command(*command)
        answers = await pipe.execute(raise_on_error=False)
        return [(a, None) if isinstance(a, Exception) else (None, decode_reply(a)) for a in answers]


class RedisDataExplorerProvider(IDataExplorerProvider):
    """Executes Redis commands against a Redis server.

    Browse by cursor and no sort.  A running command cannot be stopped on the server: a cancel stops the next round trip of a
    multi-step operation, closes the connection and ends the call.
    """

    capabilities = {"browse": "cursor", "browse_sort": False, "cancel": "request", "parameters": False}

    def __init__(self, connection_string: str = "redis://localhost:6379") -> None:
        self._connection_string = connection_string

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Execute a Redis command against the server."""
        start = time.monotonic()

        def failure(error: str) -> DataExplorerResult:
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

        parts = parse_command_args(context.query.strip())
        if not parts:
            return failure("Empty command")
        command = parts[0].upper()
        args = parts[1:]
        refusal = command_refusal(command, args)
        if refusal:
            return failure(refusal)
        try:
            # One element more than the row cap: a reply of more than the cap is seen to be cut, and no reply is read whole
            limit = context.max_rows if context.max_rows is not None else context.options.max_rows
            bound = limit if limit is not None else DEFAULT_MAX_ROWS
            bounded = await self._scoped(context.signal, lambda session: bounded_call(session, command, args, bound + 1))
            columns, rows = normalize_result(command, args, bounded.reply)
            truncated = bounded.truncated or len(rows) > bound
            kept = rows[:bound] if len(rows) > bound else rows
            return DataExplorerResult(
                success=True,
                source=context.options.name,
                language=context.options.language,
                default_output_format=context.options.default_output_format,
                execution_time=_elapsed(start),
                columns=columns,
                rows=kept,
                row_count=len(kept),
                truncated=truncated,
                error=None,
                messages=bounded.messages or None,
            )
        except Exception as exc:  # noqa: BLE001 - reported in the result, unless the run was cancelled
            if context.signal is not None and context.signal.is_set():
                raise
            return failure(str(exc) or type(exc).__name__)

    # ── Objects ─────────────────────────────────────────────────────

    async def list_objects_async(self, request: DataExplorerObjectsRequest, context: DataExplorerOperationContext) -> DataExplorerObjectsPage:
        """Lists keys with ``SCAN <cursor> MATCH <pattern> COUNT 200``, repeated until ``size`` keys are collected, the cursor
        returns to 0 or 20 round trips were made, then one ``TYPE`` pipeline.  A key ``SCAN`` returned twice appears once.  One
        ``SCAN`` may return more keys than are needed (a small keyspace comes back whole): the page keeps ``size`` and its
        ``next_cursor`` is then ``<scan cursor of that call>:<keys of it already shown>``, so the next page repeats that call
        (``SCAN`` answers the same for the same cursor) and skips what was shown.  Otherwise ``next_cursor`` is the scan cursor
        while it is not 0.  There is no total (a keyspace cannot be counted by a scan)."""
        given = re.fullmatch(r"(\d{1,20})(?::(\d{1,9}))?", request.cursor if request.cursor is not None else "0")
        if given is None and request.cursor != "":
            raise ValueError("The cursor is not valid: it is the cursor of a previous answer")
        start_cursor = given.group(1) if given else "0"
        skip = int(given.group(2) or 0) if given else 0
        size = min(max(1, int(request.size if request.size is not None else DEFAULT_PAGE_SIZE)), MAX_PAGE_SIZE)
        pattern = list_pattern(request.q)

        async def work(session: Session) -> DataExplorerObjectsPage:
            cursor = start_cursor
            to_skip = skip
            found: dict[str, None] = {}
            next_cursor: str | None = None
            trips = 0
            while True:
                answer = await session.call("SCAN", cursor, "MATCH", pattern, "COUNT", SCAN_COUNT)
                begin = cursor
                cursor = _text(answer[0] if isinstance(answer, list) and answer else "0")
                trips += 1
                keys = [_text(k) for k in answer[1]] if isinstance(answer, list) and len(answer) > 1 and isinstance(answer[1], list) else []
                used = to_skip
                to_skip = 0
                while used < len(keys) and len(found) < size:
                    found.setdefault(keys[used], None)
                    used += 1
                if used < len(keys):
                    next_cursor = f"{begin}:{used}"
                    break
                if not (cursor != "0" and len(found) < size and trips < MAX_LIST_TRIPS):
                    break
            if next_cursor is None and cursor != "0":
                next_cursor = cursor
            names = list(found)
            types = await session.pipeline([["TYPE", key] for key in names]) if names else []
            items = []
            for i, key in enumerate(names):
                error, kind = types[i] if i < len(types) else (None, None)
                item = DataExplorerObject(name=key, label=key, type="key")
                if not error and isinstance(kind, str):
                    item.subtype = kind
                items.append(item)
            return DataExplorerObjectsPage(source=context.options.name, items=items, next_cursor=next_cursor)

        return await self._scoped(context.signal, work)

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: ``ACL WHOAMI`` and ``ACL GETUSER`` (the command rules, key patterns and channels), and the version from
        ``INFO server``.  Redis has no per-object privileges: ``objects`` is empty and the key patterns are in ``grants``.  A
        server without ACL support (Redis before 6) answers ``unknown`` with a note; a call that fails becomes ``unknown`` and a
        note."""
        notes: list[str] = []

        async def work(session: Session) -> DataExplorerAccessResult:
            unsupported = False

            async def who() -> str | None:
                nonlocal unsupported
                try:
                    return _text(await session.call("ACL", "WHOAMI"))
                except Exception as error:  # noqa: BLE001
                    if re.search(r"unknown command|unknown subcommand|ERR unknown", str(error), re.IGNORECASE):
                        unsupported = True
                        return None
                    raise

            whoami = await attempt_access(notes, "the account", context.signal, who)

            async def rules() -> Any:
                return acl_user_of(await session.call("ACL", "GETUSER", whoami or ""))

            user = await attempt_access(notes, "the account's rules", context.signal, rules) if whoami else None

            async def server_info() -> str:
                return _text(await session.call("INFO", "server"))

            info = await attempt_access(notes, "the server version", context.signal, server_info)
            return acl_access_of(whoami, user, info, notes, unsupported)

        return await self._scoped(context.signal, work)  # type: ignore[no-any-return]

    async def resolve_object_async(self, name: str, context: DataExplorerOperationContext) -> DataExplorerObject | None:
        """Finds one key by ``TYPE <name>`` (no scan): ``none`` means it does not exist."""
        if not isinstance(name, str) or name == "":
            return None

        async def work(session: Session) -> DataExplorerObject | None:
            kind = _text(await session.call("TYPE", name))
            return None if kind == "none" else DataExplorerObject(name=name, label=name, type="key", subtype=kind)

        return await self._scoped(context.signal, work)

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        """Describes a key in one pipeline: ``TYPE``, ``TTL``, ``PTTL``, ``OBJECT ENCODING``, ``MEMORY USAGE`` and the length by
        type.  A command that fails (``MEMORY`` can be disabled on a managed service) leaves its property out."""

        async def work(session: Session) -> DataExplorerObjectDetails:
            key = obj.name
            known = obj.subtype or _text(await session.call("TYPE", key))
            length_command = LENGTH_COMMAND.get(known)
            commands = [
                ["TYPE", key], ["TTL", key], ["PTTL", key], ["OBJECT", "ENCODING", key], ["MEMORY", "USAGE", key],
                *([[length_command, key]] if length_command else []),
            ]
            answers = await session.pipeline(commands)

            def value(i: int) -> Any:
                return answers[i][1] if i < len(answers) and not answers[i][0] else None

            kind = known if value(0) is None else _text(value(0))
            if kind == "none":
                raise ValueError("The key does not exist")
            properties = [DataExplorerProperty(name="type", value=kind)]
            ttl = _number(value(1))
            pttl = _number(value(2))
            if ttl is not None and ttl != -2:
                if ttl == -1:
                    shown = "no expiry"
                elif ttl == 0 and pttl is not None and pttl > 0:
                    shown = f"{pttl} ms"
                else:
                    shown = f"{ttl} s"
                properties.append(DataExplorerProperty(name="ttl", value=shown))
            encoding = value(3)
            if isinstance(encoding, str):
                properties.append(DataExplorerProperty(name="encoding", value=encoding))
            memory = _number(value(4))
            if memory is not None:
                properties.append(DataExplorerProperty(name="memory", value=f"{memory} bytes"))
            length = _number(value(5)) if length_command and kind == known else None
            if length is not None:
                properties.append(DataExplorerProperty(name="length", value=str(length)))
            return DataExplorerObjectDetails(
                source=context.options.name, object=obj, fields=_value_fields(kind), indexes=[], references=[], properties=properties,
            )

        return await self._scoped(context.signal, work)

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        """Reads ``size`` items of a key's value, by its type, from ``cursor``: ``HSCAN``, ``SSCAN`` and ``ZSCAN`` with their own
        cursor; ``LRANGE`` with the next offset as the cursor; ``XRANGE`` with the last id (exclusive, ``(<id>``, Redis 6.2 and
        later; on an older server the same page is read from the incremented id); a string is one row, cut at 1 MB.
        ``next_cursor`` is absent at the end."""
        started = time.monotonic()
        size = min(max(1, int(request.size if request.size is not None else DEFAULT_PAGE_SIZE)), MAX_PAGE_SIZE)
        cursor = None if request.cursor is None or request.cursor == "" else request.cursor

        async def work(session: Session) -> DataExplorerBrowseResult:
            key = obj.name
            kind = obj.subtype or _text(await session.call("TYPE", key))
            page = await self._read_page(session, key, kind, size, cursor)
            wanted = [i for i, c in enumerate(page["columns"]) if c in fields] if fields else None
            columns = [page["columns"][i] for i in wanted] if wanted is not None else page["columns"]
            rows = [[row[i] for i in wanted] for row in page["rows"]] if wanted is not None else page["rows"]
            return DataExplorerBrowseResult(
                columns=columns, rows=rows, row_count=len(rows), truncated=page.get("truncated", False), execution_time=_elapsed(started),
                size=size, next_cursor=page.get("next_cursor"),
            )

        return await self._scoped(context.signal, work)

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        """The number of rows browse returns for a key: a string is one row, the others their length.  Never an estimate."""

        async def work(session: Session) -> tuple[int, bool]:
            kind = obj.subtype or _text(await session.call("TYPE", obj.name))
            command = LENGTH_COMMAND.get(kind)
            if command is None:
                raise ValueError("The key does not exist" if kind == "none" else f"Counting a {kind} key is not supported")
            # A string is one row, as browse returns it; its length stays in describe's properties
            if kind == "string":
                return 1, False
            count = _number(await session.call(command, obj.name))
            if count is None:
                raise ValueError("Redis did not answer a length")
            return int(count), False

        return await self._scoped(context.signal, work)

    async def _read_page(self, session: Session, key: str, kind: str, size: int, cursor: str | None) -> dict[str, Any]:
        def scan_cursor() -> str:
            if cursor is not None and not re.fullmatch(r"\d{1,20}", cursor):
                raise ValueError("The cursor is not valid: it is the cursor of a previous answer")
            return cursor if cursor is not None else "0"

        def after(nxt: Any) -> str | None:
            return _text(nxt) if _text(nxt) != "0" else None

        if kind == "none":
            raise ValueError("The key does not exist")
        if kind == "string":
            (value_error, value), (length_error, length) = await session.pipeline(
                [["GETRANGE", key, "0", str(STRING_BROWSE_BYTES - 1)], ["STRLEN", key]]
            )
            if value_error:
                raise value_error
            total = None if length_error else _number(length)
            return {"columns": ["value"], "rows": [[value]], "truncated": total is not None and total > STRING_BROWSE_BYTES}
        if kind == "hash":
            nxt, flat = await session.call("HSCAN", key, scan_cursor(), "COUNT", str(size))
            rows = [[flat[i], flat[i + 1]] for i in range(0, len(flat) - 1, 2)]
            return {"columns": ["field", "value"], "rows": rows, "next_cursor": after(nxt)}
        if kind == "set":
            nxt, flat = await session.call("SSCAN", key, scan_cursor(), "COUNT", str(size))
            return {"columns": ["member"], "rows": [[m] for m in flat], "next_cursor": after(nxt)}
        if kind == "zset":
            nxt, flat = await session.call("ZSCAN", key, scan_cursor(), "COUNT", str(size))
            rows = [[flat[i], score_of(flat[i + 1])] for i in range(0, len(flat) - 1, 2)]
            return {"columns": ["member", "score"], "rows": rows, "next_cursor": after(nxt)}
        if kind == "list":
            offset = 0 if scan_cursor() == "0" else int(scan_cursor())
            # one item more than the page says whether there is a next page
            items = await session.call("LRANGE", key, str(offset), str(offset + size)) or []
            page = items[:size]
            return {
                "columns": ["index", "value"],
                "rows": [[offset + i, v] for i, v in enumerate(page)],
                "next_cursor": str(offset + size) if len(items) > size else None,
            }
        if kind == "stream":
            if cursor is not None and not re.fullmatch(r"\(?\d+(-\d+)?", cursor):
                raise ValueError("The cursor is not valid: it is the cursor of a previous answer")
            entries = await self._read_stream(session, key, cursor, size + 1)
            page = entries[:size]
            last = page[-1] if page else None
            return {
                "columns": ["id", "field", "value"],
                "rows": stream_rows(page),
                "next_cursor": f"({_text(last[0])}" if len(entries) > size and last else None,
            }
        return {"columns": ["value"], "rows": [[f"(unsupported type {kind})"]]}

    @staticmethod
    async def _read_stream(session: Session, key: str, cursor: str | None, count: int) -> list[Any]:
        """``XRANGE key <start> + COUNT n``; ``(id`` is exclusive on Redis 6.2+, older servers get the incremented id."""
        start = cursor if cursor is not None else "-"
        try:
            return await session.call("XRANGE", key, start, "+", "COUNT", str(count)) or []
        except Exception as error:  # noqa: BLE001
            if not start.startswith("(") or not re.search(r"invalid stream id", str(error), re.IGNORECASE):
                raise
            return await session.call("XRANGE", key, next_stream_id(start[1:]), "+", "COUNT", str(count)) or []

    # ── Connection ──────────────────────────────────────────────────

    async def _scoped(self, signal: Any, work: Callable[[Session], Awaitable[T]]) -> T:
        """Runs ``work`` on a fresh connection (always closed).  Each round trip checks the signal first; when the signal is
        set (or the awaiting task is cancelled) the connection is closed (the command in flight is abandoned, Redis cannot be
        told to stop it) and the call ends with :class:`OperationCancelled` (or the cancellation)."""
        if signal is not None and signal.is_set():
            raise OperationCancelled()
        # RESP2 (newer clients default to RESP3, which answers other shapes) and the reply as Redis sent it: the client's own
        # conversions (HGETALL as a dict, SCAN with an int cursor, ...) are off
        # No retry: a Redis that is down fails the call once instead of retrying (and its errors are the call's own)
        client = aioredis.from_url(
            self._connection_string, decode_responses=False, protocol=2, retry=Retry(NoBackoff(), 0), socket_connect_timeout=10,
        )
        client.response_callbacks.clear()
        task: "asyncio.Future[T] | None" = None
        watcher: "asyncio.Future[Any] | None" = None
        try:
            task = asyncio.ensure_future(work(Session(client, signal)))
            if signal is None:
                return await task
            watcher = asyncio.ensure_future(signal.wait())
            await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                return task.result()
            task.cancel()
            raise OperationCancelled()
        except asyncio.CancelledError:
            if task is not None and not task.done():
                task.cancel()
            raise
        finally:
            if watcher is not None:
                watcher.cancel()
            if task is not None and not task.done():
                task.cancel()
            try:
                await client.connection_pool.disconnect()
                await _close(client)
            except Exception:  # noqa: BLE001
                pass

    # ── Schema ──────────────────────────────────────────────────────

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Scan keys and group them by Redis type to form a schema (a bounded ``SCAN`` sample, never ``KEYS``).  Kept for
        servers and clients that read the schema; the objects listing lists the keys themselves, by cursor."""
        client: aioredis.Redis | None = None
        try:
            client = aioredis.from_url(self._connection_string, decode_responses=True)

            keys: list[str] = []
            cursor: int = 0
            max_keys = 1000
            while True:
                cursor, batch = await client.scan(cursor=cursor, count=100)
                keys.extend(batch)
                if cursor == 0 or len(keys) >= max_keys:
                    break
            keys = keys[:max_keys]

            type_to_keys: dict[str, list[str]] = {}
            for key in keys:
                key_type: str = await client.type(key)  # type: ignore[assignment]
                type_to_keys.setdefault(key_type, []).append(key)

            def column(name: str, kind: str, nullable: bool, primary: bool = False) -> DataExplorerSchemaColumn:
                return DataExplorerSchemaColumn(name=name, type=kind, nullable=nullable, primary_key=primary)

            type_columns: dict[str, list[DataExplorerSchemaColumn]] = {
                "string": [column("key", "string", False, True), column("value", "string", True)],
                "hash": [column("key", "string", False, True), column("field", "string", False), column("value", "string", True)],
                "list": [column("key", "string", False, True), column("index", "integer", False), column("value", "string", True)],
                "set": [column("key", "string", False, True), column("member", "string", True)],
                "zset": [column("key", "string", False, True), column("member", "string", False), column("score", "float", False)],
                "stream": [column("key", "string", False, True), column("id", "string", False), column("fields", "object", True)],
            }

            tables: list[DataExplorerSchemaTable] = []
            for redis_type, _type_keys in sorted(type_to_keys.items()):
                columns = type_columns.get(redis_type, [column("key", "string", False, True), column("value", "string", True)])
                tables.append(DataExplorerSchemaTable(name=redis_type, type="table", columns=columns))

            return DataExplorerSchemaResult(source=options.name, tables=tables)
        finally:
            if client is not None:
                await _close(client)


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)
