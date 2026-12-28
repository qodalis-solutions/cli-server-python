"""Elasticsearch-backed Data Explorer provider (``elasticsearch[async]``).

Queries use the REST API format (``VERB /path`` followed by an optional JSON body).  Supports ``_search`` and ``_cat``
endpoints; the workbench operations list the indices, describe them from their mapping, browse and count them, and explain a
search.

Every request is made through the client's transport (``client.transport``), not the generated API methods: the 9.x client
sends ``compatible-with=9`` media types on those, which an 8.x cluster refuses, and the explorer talks to whatever cluster it is
given.  A request carries the source's timeout, and a ``_search`` the user wrote gets the row cap as its ``size`` and the timeout
as its ``timeout``, so the engine stops too.  A cancel ends the awaiting task, which closes the HTTP request; the cluster then
cancels the search task.  Python reads JSON integers of any size exactly, so a ``long`` above 2^53 is never rounded.
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from ._driver import missing_driver

try:
    from elastic_transport import JsonSerializer
    from elasticsearch import AsyncElasticsearch
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    JsonSerializer = object  # type: ignore[assignment,misc]
    AsyncElasticsearch = missing_driver("AsyncElasticsearch", "elasticsearch")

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
    DataExplorerPlan,
    DataExplorerProperty,
    DataExplorerProviderOptions,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerSchemaColumn,
    DataExplorerSchemaResult,
    DataExplorerSchemaTable,
    IDataExplorerProvider,
    attempt_access,
    scrub_secrets,
)

from .elasticsearch_support import (
    ACCESS_CLUSTER_PRIVILEGES,
    ACCESS_INDEX_PRIVILEGES,
    MAX_RESULT_WINDOW,
    EngineError,
    access_of,
    engine_error,
    engine_message,
    flatten_mapping,
    hits_to_table,
    index_part_of,
    is_cat_path,
    is_plain_search_path,
    is_search_path,
    parse_request,
    properties_of,
    security_disabled_status,
)

#: The most bytes of an answer the provider parses: the ``size`` and the row cap bound the hits, this bounds what one hit or an aggregation adds.
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
DEFAULT_PAGE_SIZE = 50
DEFAULT_EXPORT_ROWS = 100000
#: Hits handed to ``on_rows`` at a time by an export.
EXPORT_CHUNK = 500
#: The columns ``_cat/indices`` is asked for.
CAT_COLUMNS = "index,health,status,docs.count,store.size,pri,rep"
WINDOW_MESSAGE = "Elasticsearch pages stop at 10,000 documents. Write a query with a filter or use search_after."
JSON_HEADERS = {"accept": "application/json", "content-type": "application/json"}


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _cell(value: Any) -> str | None:
    """Text of a cat cell (numbers arrive as text), or ``None`` for null and empty."""
    return None if value is None or value == "" else str(value)


def _elapsed(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _total_of(response: Any) -> tuple[int | None, str | None]:
    total = ((response or {}).get("hits") or {}).get("total") if isinstance(response, dict) else None
    if isinstance(total, dict):
        return total.get("value"), total.get("relation")
    return (total if isinstance(total, int) else None), None


def _js_json(value: Any) -> str:
    """The JSON text of an answer, two spaces of indent, as ``JSON.stringify(value, null, 2)`` writes it."""
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


class _AnswerDict(dict):  # type: ignore[type-arg]
    """An object answer that remembers the text the engine sent."""

    raw_text = ""


class _AnswerList(list):  # type: ignore[type-arg]
    """An array answer that remembers the text the engine sent."""

    raw_text = ""


class _AnswerSerializer(JsonSerializer):
    """Reads an answer as JSON and keeps the text the engine sent: the ``response`` cell of an answer that is no table is that
    text, numbers as the engine wrote them (``1.0`` stays ``1.0``), as the Node and .NET servers show it."""

    def json_loads(self, data: bytes) -> Any:
        if len(data) > MAX_RESPONSE_BYTES:
            raise EngineError(f"The answer is larger than {MAX_RESPONSE_BYTES // (1024 * 1024)} MiB and was not read")
        value = json.loads(data)
        kept: Any = _AnswerDict(value) if isinstance(value, dict) else _AnswerList(value) if isinstance(value, list) else None
        if kept is None:
            return value
        kept.raw_text = bytes(data).decode("utf-8")
        return kept


def _answer_text(response: Any) -> str:
    """The text of an answer: the engine's own when the client kept it, else the JSON of the value."""
    return getattr(response, "raw_text", "") or _js_json(response)


class Cluster:
    """One client of a call: every request goes through the transport and fails with :class:`EngineError` on a status of 400 or more."""

    def __init__(
        self, node: str, options: DataExplorerProviderOptions, signal: Any,
        username: str | None = None, password: str | None = None, api_key: str | None = None,
    ) -> None:
        auth: dict[str, Any] = {}
        if api_key:
            auth["api_key"] = api_key
        elif username:
            auth["basic_auth"] = (username, password or "")
        self._client = AsyncElasticsearch(node, max_retries=0, serializers={"application/json": _AnswerSerializer()}, **auth)
        self._options = options
        self._signal = signal

    async def close(self) -> None:
        await self._client.close()

    async def request(self, method: str, path: str, body: Any = None, querystring: dict[str, str] | None = None) -> Any:
        """One request to the cluster, with the source's timeout.  Answers the parsed body."""
        if self._signal is not None and self._signal.is_set():
            raise asyncio.CancelledError()
        target = path
        if querystring:
            from urllib.parse import urlencode

            target = f"{path}?{urlencode(querystring)}"
        timeout = self._options.timeout
        extra: dict[str, Any] = {}
        if timeout:
            extra["request_timeout"] = timeout / 1000
        response = await self._client.transport.perform_request(method, target, headers=JSON_HEADERS, body=body, **extra)
        status = response.meta.status
        if status >= 400:
            raise EngineError(engine_message(status, response.body), status)
        return response.body


class ElasticsearchDataExplorerProvider(IDataExplorerProvider):
    """Executes requests against an Elasticsearch cluster."""

    #: Browse by page and sort (``from``/``size``, up to 10,000 documents); an abort cancels the HTTP request.
    capabilities = {"browse": "page", "browse_sort": True, "cancel": "request", "parameters": False}

    def __init__(
        self, node: str = "http://localhost:9200", username: str | None = None, password: str | None = None, api_key: str | None = None,
    ) -> None:
        self._node = node
        self._username = username
        self._password = password
        self._api_key = api_key

    async def _with(self, options: DataExplorerProviderOptions, signal: Any, work: Callable[[Cluster], Awaitable[Any]]) -> Any:
        cluster = Cluster(self._node, options, signal, self._username, self._password, self._api_key)
        try:
            return await work(cluster)
        finally:
            await cluster.close()

    # ── Execute ─────────────────────────────────────────────────────

    async def execute_async(self, context: DataExplorerExecutionContext) -> DataExplorerResult:
        """Executes an HTTP request against the cluster."""
        start = time.monotonic()
        try:
            result = await self._with(context.options, context.signal, lambda cluster: self._execute_query(cluster, context))
            result.source = context.options.name
            result.language = context.options.language
            result.default_output_format = context.options.default_output_format
            result.execution_time = _elapsed(start)
            return result  # type: ignore[no-any-return]
        except Exception as exc:  # noqa: BLE001 - reported in the result, unless the run was cancelled
            if context.signal is not None and context.signal.is_set():
                raise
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
                error=scrub_secrets(engine_error(exc)[1]),
            )

    async def _execute_query(self, cluster: Cluster, context: DataExplorerExecutionContext) -> DataExplorerResult:
        parsed = parse_request(context.query)
        path = parsed.path
        querystring = dict(parsed.querystring)
        body: Any = parsed.body
        max_rows = context.max_rows if context.max_rows is not None else context.options.max_rows

        if is_cat_path(path):
            querystring["format"] = "json"

        requested: float | None = None
        if is_plain_search_path(path) and (body is None or _is_record(body)):
            has_size = (_is_record(body) and body.get("size") is not None) or "size" in querystring
            has_timeout = (_is_record(body) and body.get("timeout") is not None) or "timeout" in querystring
            patch: dict[str, Any] = {}
            if not has_size and max_rows is not None:
                patch["size"] = min(max_rows + 1, MAX_RESULT_WINDOW)
            elif max_rows is not None:
                # A ``size`` of the query's own above the row cap is lowered to it: the server reads one row past the cap, never more
                given = body.get("size") if _is_record(body) and body.get("size") is not None else querystring.get("size")
                try:
                    given_number = float(given)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    given_number = math.nan
                if math.isfinite(given_number) and given_number > max_rows + 1:
                    patch["size"] = max_rows + 1
            if not has_timeout and context.options.timeout:
                patch["timeout"] = f"{context.options.timeout}ms"
            if _is_record(body):
                body = {**body, **patch}
            else:
                for name, value in patch.items():
                    querystring[name] = str(value)
            size = body.get("size") if _is_record(body) and body.get("size") is not None else querystring.get("size")
            try:
                requested = None if size is None else float(size)
            except (TypeError, ValueError):
                requested = math.nan

        response = await cluster.request(parsed.method, path, body, querystring)
        return self._map_response(path, response, max_rows, requested)

    def _map_response(self, path: str, response: Any, max_rows: int | None, requested: float | None) -> DataExplorerResult:
        # _search responses: flatten hits.hits[]: _id, _index, _score, then the _source keys
        if is_search_path(path):
            data = response if isinstance(response, dict) else {}
            hits = (data.get("hits") or {}).get("hits") or []
            aggregations = data.get("aggregations") is not None

            # Aggregations without hits (size 0) have no rows: the whole response is the answer
            if not hits and aggregations:
                return self._generic(response)

            total_value, relation = _total_of(response)
            truncated = requested != 0 and (relation == "gte" or (total_value is not None and len(hits) < total_value))
            kept = hits
            if max_rows is not None and len(hits) > max_rows:
                kept = hits[:max_rows]
                truncated = True
            columns, rows = hits_to_table(kept)
            mirror = self._result(columns, rows, truncated)
            if not aggregations:
                return mirror
            # Hits and aggregations are two result sets: the hits, then one row per top-level aggregation
            entries = list(data["aggregations"].items())
            mirror.results = [
                DataExplorerResultSet(columns=columns, rows=rows, row_count=len(rows), truncated=truncated, execution_time=0, statement="hits"),
                DataExplorerResultSet(
                    columns=["aggregation", "value"], rows=[[name, value] for name, value in entries], row_count=len(entries),
                    truncated=False, execution_time=0, statement="aggregations",
                ),
            ]
            return mirror

        # _cat responses: already forced to JSON, should be an array of objects
        if is_cat_path(path):
            if not isinstance(response, list) or not response:
                return self._result([], [], False)
            columns = list(response[0].keys())
            return self._result(columns, [[record.get(col) for col in columns] for record in response], False)

        return self._generic(response)

    @staticmethod
    def _result(columns: list[str] | None, rows: list[list[Any]], truncated: bool) -> DataExplorerResult:
        """A successful result; the caller fills the source, the language and the time."""
        return DataExplorerResult(
            success=True, source="", language=None, default_output_format=None,  # type: ignore[arg-type]
            execution_time=0, columns=columns, rows=rows, row_count=len(rows), truncated=truncated, error=None,
        )

    def _generic(self, response: Any) -> DataExplorerResult:
        """Any other response: the JSON as the one cell of a ``response`` column."""
        return self._result(["response"], [[_answer_text(response)]], False)

    # ── Schema ──────────────────────────────────────────────────────

    async def get_schema_async(self, options: DataExplorerProviderOptions) -> DataExplorerSchemaResult | None:
        """Index names and their flattened field mappings (kept for readers of the schema; the objects listing is the workbench's)."""

        async def work(cluster: Cluster) -> DataExplorerSchemaResult:
            indices = await cluster.request("GET", "/_cat/indices", None, {"format": "json"})
            tables: list[DataExplorerSchemaTable] = []
            for record in indices if isinstance(indices, list) else []:
                name = record.get("index") if isinstance(record, dict) else None
                if not name or name.startswith("."):
                    continue
                id_column = DataExplorerSchemaColumn(name="_id", type="keyword", nullable=False, primary_key=True)
                try:
                    mapping = await cluster.request("GET", f"/{_encode(name)}/_mapping")
                    columns = [
                        DataExplorerSchemaColumn(name=f.name, type=f.type, nullable=True, primary_key=False)
                        for f in flatten_mapping(properties_of(mapping, name))
                    ]
                    tables.append(DataExplorerSchemaTable(name=name, type="index", columns=[id_column, *columns]))
                except Exception:  # noqa: BLE001 - an index whose mapping cannot be read still lists
                    tables.append(DataExplorerSchemaTable(name=name, type="index", columns=[id_column]))
            return DataExplorerSchemaResult(source=options.name, tables=tables)

        return await self._with(options, None, work)  # type: ignore[no-any-return]

    # ── Workbench operations ────────────────────────────────────────

    async def list_objects_async(self, request: DataExplorerObjectsRequest, context: DataExplorerOperationContext) -> DataExplorerObjectsPage:
        """Lists the indices from ``_cat/indices`` (open ones, without the dot-indices), filtered by ``q`` (case-insensitive
        substring), sorted by name and paged, with the total and the document count as ``rows``."""

        async def work(cluster: Cluster) -> DataExplorerObjectsPage:
            records = await cluster.request("GET", "/_cat/indices", None, {"format": "json", "h": CAT_COLUMNS, "expand_wildcards": "open"})
            q = (request.q or "").strip().lower()
            every = sorted(
                (r for r in (records if isinstance(records, list) else [])
                 if isinstance(r.get("index"), str) and not r["index"].startswith(".") and (not q or q in r["index"].lower())),
                key=lambda r: r["index"],
            )
            size = max(1, int(request.size if request.size is not None else DEFAULT_PAGE_SIZE))
            page = max(1, int(request.page if request.page is not None else 1))
            return DataExplorerObjectsPage(
                source=context.options.name, items=[self._object_of(r) for r in every[(page - 1) * size: page * size]], total=len(every),
            )

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def describe_access_async(self, request: DataExplorerAccessRequest, context: DataExplorerOperationContext) -> DataExplorerAccessResult:
        """The account: ``GET /_security/_authenticate`` (user, roles) and ``POST /_security/user/_has_privileges`` for the listed
        indices and a few cluster privileges, and the version from ``GET /``.  A cluster without security (the endpoint does not
        exist) is ``(security disabled)`` with every right.  A call that fails becomes ``unknown`` and a note."""
        indices = await request.objects()
        notes: list[str] = []

        async def work(cluster: Cluster) -> DataExplorerAccessResult:
            disabled = False

            async def authenticate() -> Any:
                nonlocal disabled
                try:
                    return await cluster.request("GET", "/_security/_authenticate")
                except EngineError as error:
                    if security_disabled_status(error.status):
                        disabled = True
                        return None
                    raise

            user = await attempt_access(notes, "the account", context.signal, authenticate)
            root = await attempt_access(notes, "the server version", context.signal, lambda: cluster.request("GET", "/"))
            privileges = None
            if not disabled and user:
                body: dict[str, Any] = {"cluster": ACCESS_CLUSTER_PRIVILEGES}
                if indices:
                    body["index"] = [{"names": [i.name for i in indices], "privileges": ACCESS_INDEX_PRIVILEGES}]
                privileges = await attempt_access(notes, "the privileges", context.signal, lambda: cluster.request("POST", "/_security/user/_has_privileges", body))
            version = root["version"].get("number") if isinstance(root, dict) and isinstance(root.get("version"), dict) else None
            return access_of(dict(user) if user else None, disabled, version if isinstance(version, str) else None, dict(privileges) if privileges else None, indices, notes)

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def resolve_object_async(self, name: str, context: DataExplorerOperationContext) -> DataExplorerObject | None:
        """Finds one index by exact name (``_cat/indices/<name>``); a dot-index, an alias or a pattern is not found."""
        if not isinstance(name, str) or name == "" or name.startswith("."):
            return None

        async def work(cluster: Cluster) -> DataExplorerObject | None:
            try:
                records = await cluster.request(
                    "GET", f"/_cat/indices/{_encode(name)}", None, {"format": "json", "h": CAT_COLUMNS, "expand_wildcards": "open"}
                )
            except EngineError as error:
                if error.status == 404:
                    return None
                raise
            found = next((r for r in (records if isinstance(records, list) else []) if r.get("index") == name), None)
            return self._object_of(found) if found else None

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def describe_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> DataExplorerObjectDetails:
        """Describes an index: the flattened mapping (``_id`` first as the primary key) and, from the cat, alias and settings
        calls, its documents, store size, shards, replicas, health, status, aliases and creation date.  A call that fails
        leaves its properties out."""

        async def work(cluster: Cluster) -> DataExplorerObjectDetails:
            index = _encode(obj.name)

            async def attempt(path: str, querystring: dict[str, str] | None = None) -> Any:
                try:
                    return await cluster.request("GET", path, None, querystring)
                except Exception:  # noqa: BLE001
                    if context.signal is not None and context.signal.is_set():
                        raise
                    return None

            mapping, cat, aliases, settings = await asyncio.gather(
                attempt(f"/{index}/_mapping"),
                attempt(f"/_cat/indices/{index}", {"format": "json", "h": CAT_COLUMNS, "expand_wildcards": "open"}),
                attempt(f"/{index}/_alias"),
                attempt(f"/{index}/_settings"),
            )
            fields = [
                DataExplorerField(name="_id", type="keyword", nullable=False, key="primary"),
                *flatten_mapping(properties_of(mapping, obj.name)),
            ]
            properties: list[DataExplorerProperty] = []

            def add(name: str, value: str | None) -> None:
                if value is not None:
                    properties.append(DataExplorerProperty(name=name, value=value))

            record = None
            if isinstance(cat, list):
                record = next((r for r in cat if r.get("index") == obj.name), cat[0] if cat else None)
            index_settings: dict[str, Any] = {}
            if isinstance(settings, dict) and settings:
                entry = settings.get(obj.name) or next(iter(settings.values()))
                index_settings = ((entry or {}).get("settings") or {}).get("index") or {}
            record = record or {}
            add("documents", _cell(record.get("docs.count")))
            add("store size", _cell(record.get("store.size")))
            add("primary shards", _cell(record.get("pri")) or _cell(index_settings.get("number_of_shards")))
            add("replicas", _cell(record.get("rep")) or _cell(index_settings.get("number_of_replicas")))
            add("health", _cell(record.get("health")))
            add("status", _cell(record.get("status")))
            if isinstance(aliases, dict) and aliases:
                entry = aliases.get(obj.name) or next(iter(aliases.values()))
                names = list(((entry or {}).get("aliases") or {}).keys())
                if names:
                    add("aliases", ", ".join(names))
            try:
                created = float(index_settings.get("creation_date"))
            except (TypeError, ValueError):
                created = 0
            if math.isfinite(created) and created > 0:
                moment = datetime.fromtimestamp(created / 1000, tz=timezone.utc)
                add("created", moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z")
            return DataExplorerObjectDetails(source=context.options.name, object=obj, fields=fields, indexes=[], references=[], properties=properties)

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        """Reads a page of an index with ``POST /<index>/_search`` (``from``, ``size``, ``track_total_hits``, ``match_all``).
        A sort field is checked against the mapping: a ``text`` field sorts by its ``.keyword`` sub-field, and has no sort
        without one.  Past 10,000 documents (``from + size``) the page is refused."""
        started = time.monotonic()
        size = max(1, int(request.size if request.size is not None else DEFAULT_PAGE_SIZE))
        page = max(1, int(request.page if request.page is not None else 1))
        start_at = (page - 1) * size
        if start_at + size > MAX_RESULT_WINDOW:
            raise ValueError(WINDOW_MESSAGE)

        async def work(cluster: Cluster) -> DataExplorerBrowseResult:
            index = _encode(obj.name)
            sort: list[Any] = []
            if request.sort:
                mapping = await cluster.request("GET", f"/{index}/_mapping")
                sort.append(_sort_clause(flatten_mapping(properties_of(mapping, obj.name)), request.sort["field"], request.sort.get("descending") is True))
            else:
                sort.append("_doc")
            source_fields = [f for f in fields if f != "_id"] if fields is not None else None
            body: dict[str, Any] = {
                "from": start_at,
                "size": size,
                "track_total_hits": True,
                "sort": sort,
                "_source": (source_fields if source_fields else False) if source_fields is not None else True,
                "query": {"match_all": {}},
            }
            if context.options.timeout:
                body["timeout"] = f"{context.options.timeout}ms"
            response = await cluster.request("POST", f"/{index}/_search", body)
            hits = ((response or {}).get("hits") or {}).get("hits") or []
            keys: list[str] = []
            seen = {"_id"}
            for hit in hits:
                for key in (hit.get("_source") or {}):
                    if key not in seen:
                        seen.add(key)
                        keys.append(key)
            rows = [[hit.get("_id"), *[(hit.get("_source") or {}).get(key) for key in keys]] for hit in hits]
            total, _relation = _total_of(response)
            return DataExplorerBrowseResult(
                columns=["_id", *keys], rows=rows, row_count=len(rows), truncated=False, execution_time=_elapsed(started),
                page=page, size=size, total=total,
            )

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def count_object_async(self, obj: DataExplorerObject, context: DataExplorerOperationContext) -> tuple[int, bool]:
        """The document count from ``GET /<index>/_count`` (a count, not an estimate)."""

        async def work(cluster: Cluster) -> tuple[int, bool]:
            answer = await cluster.request("GET", f"/{_encode(obj.name)}/_count")
            count = answer.get("count") if isinstance(answer, dict) else None
            if not isinstance(count, int):
                raise ValueError("Elasticsearch did not answer a count")
            return count, False

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        """Explains a ``_search`` request: its ``query`` goes to ``GET /<index>/_validate/query?explain=true&rewrite=true``, and
        the answer is one text line per index.  Another request has no explanation."""
        parsed = parse_request(context.query)
        if not is_plain_search_path(parsed.path) or parsed.method not in ("GET", "POST"):
            raise ValueError("Explain is not supported for this request: it explains a _search request")
        query = parsed.body["query"] if _is_record(parsed.body) and parsed.body.get("query") is not None else {"match_all": {}}

        async def work(cluster: Cluster) -> DataExplorerPlan:
            raw = await cluster.request(
                "GET", f"{index_part_of(parsed.path)}/_validate/query", {"query": query}, {"explain": "true", "rewrite": "true"}
            )
            raw = raw if isinstance(raw, dict) else {}
            lines: list[str] = []
            for e in raw.get("explanations") or []:
                if e.get("valid") is False:
                    lines.append(f"{e.get('index') or ''}: valid: false" + (f", {e['error']}" if e.get("error") else ""))
                else:
                    lines.append(f"{e.get('index') or ''}: {e.get('explanation') or 'valid: true'}")
            if not lines:
                lines.append("valid: false" + (f", {raw['error']}" if raw.get("error") else "") if raw.get("valid") is False else "valid: true")
            return DataExplorerPlan(source=context.options.name, format="text", text="\n".join(lines), raw=raw)

        return await self._with(context.options, context.signal, work)  # type: ignore[no-any-return]

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Streams a ``_search`` request in chunks of 500 hits: ``search_after`` on a point in time (``_shard_doc`` as the
        tiebreaker, closed at the end), or ``from``/``size`` up to 10,000 when the cluster gives no point in time (or the
        request has URL parameters a point in time does not take).  Later chunks keep the columns of the first.  Any other
        request is one execute."""
        parsed = parse_request(context.query)
        if not is_plain_search_path(parsed.path) or parsed.method not in ("GET", "POST") or (parsed.body is not None and not _is_record(parsed.body)):
            result = await self.execute_async(context)
            if not result.success:
                raise RuntimeError(result.error or "The request failed")
            await on_rows(result.columns, result.rows)
            return
        limit = (context.max_rows if context.max_rows is not None else DEFAULT_EXPORT_ROWS) + 1
        base: dict[str, Any] = dict(parsed.body or {})
        base.pop("size", None)
        base.pop("from", None)
        # An export reads the hits only: aggregations are not rows, and a scroll would open a context that nothing clears
        base.pop("aggs", None)
        base.pop("aggregations", None)
        raw_sort = base.get("sort")
        user_sort: list[Any] = [] if raw_sort is None else raw_sort if isinstance(raw_sort, list) else [raw_sort]
        params = dict(parsed.querystring)
        params.pop("size", None)
        params.pop("from", None)
        params.pop("scroll", None)

        state: dict[str, Any] = {"columns": None, "sent": 0}

        async def emit(hits: list[dict[str, Any]]) -> None:
            shown = hits if user_sort else [{k: v for k, v in hit.items() if k != "sort"} for hit in hits]
            columns, rows = hits_to_table(shown, state["columns"])
            state["columns"] = columns
            state["sent"] += len(hits)
            await on_rows(columns, rows)

        def cancelled() -> bool:
            return context.signal is not None and context.signal.is_set()

        async def work(cluster: Cluster) -> None:
            pit = await self._open_pit(cluster, index_part_of(parsed.path), context) if not params else None
            if pit:
                pit_id = pit
                try:
                    after: list[Any] | None = None
                    while state["sent"] < limit and not cancelled():
                        want = min(EXPORT_CHUNK, limit - state["sent"])
                        body = {
                            **base, "size": want, "track_total_hits": False, "pit": {"id": pit_id, "keep_alive": "1m"},
                            "sort": [*user_sort, {"_shard_doc": "asc"}], **({"search_after": after} if after else {}),
                        }
                        response = await cluster.request("POST", "/_search", body)
                        pit_id = (response or {}).get("pit_id") or pit_id
                        hits = ((response or {}).get("hits") or {}).get("hits") or []
                        if not hits:
                            break
                        await emit(hits)
                        after = hits[-1].get("sort")
                        if len(hits) < want or not after:
                            break
                finally:
                    try:
                        await asyncio.shield(cluster.request("DELETE", "/_pit", {"id": pit_id}))
                    except BaseException:  # noqa: BLE001 - closing the point in time is best effort
                        pass
                return
            from_ = 0
            while from_ < MAX_RESULT_WINDOW and state["sent"] < limit and not cancelled():
                want = min(EXPORT_CHUNK, MAX_RESULT_WINDOW - from_, limit - state["sent"])
                response = await cluster.request(parsed.method, parsed.path, {**base, "from": from_, "size": want}, params)
                hits = ((response or {}).get("hits") or {}).get("hits") or []
                if not hits:
                    break
                await emit(hits)
                from_ += len(hits)
                if len(hits) < want:
                    break

        await self._with(context.options, context.signal, work)

    # ── Internals ───────────────────────────────────────────────────

    @staticmethod
    async def _open_pit(cluster: Cluster, index_part: str, context: DataExplorerExecutionContext) -> str | None:
        """Opens a point in time on the indices of a search path; ``None`` when the cluster does not give one."""
        if not index_part:
            return None
        try:
            answer = await cluster.request("POST", f"{index_part}/_pit", None, {"keep_alive": "1m"})
        except Exception:  # noqa: BLE001
            if context.signal is not None and context.signal.is_set():
                raise
            return None
        pit = answer.get("id") if isinstance(answer, dict) else None
        return pit if isinstance(pit, str) else None

    @staticmethod
    def _object_of(record: dict[str, Any]) -> DataExplorerObject:
        health = _cell(record.get("health"))
        docs = _cell(record.get("docs.count"))
        rows: int | None = None
        if docs is not None:
            try:
                rows = int(float(docs))
            except ValueError:
                rows = None
        return DataExplorerObject(name=record["index"], label=record["index"], type="index", subtype=health or None, rows=rows)


def _encode(name: str) -> str:
    """A name as one path segment (``encodeURIComponent``)."""
    from urllib.parse import quote

    return quote(name, safe="-_.!~*'()")


def _sort_clause(mapped: list[DataExplorerField], field_name: str, descending: bool) -> Any:
    """The sort clause of a field the mapping has, or an error saying why it cannot sort."""
    order = "desc" if descending else "asc"
    known = next((f for f in mapped if f.name == field_name), None)
    if field_name == "_id":
        raise ValueError("Cannot sort by _id: Elasticsearch does not sort on it by default")
    if known is None:
        raise ValueError(f'Cannot sort by "{field_name}": it is not a field of the index')
    if known.type == "text":
        keyword = next((f for f in mapped if f.name == f"{field_name}.keyword" and f.type == "keyword"), None)
        if keyword is None:
            raise ValueError(f'Cannot sort by "{field_name}": it is a text field without a keyword sub-field')
        return {keyword.name: {"order": order}}
    return {field_name: {"order": order}}
