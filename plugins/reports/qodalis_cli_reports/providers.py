"""Data providers (contract section 5a): every dataset reads through one. The reports plugin keeps a registry of providers and
calls them through :class:`IReportDataProvider`; ``data-explorer`` (every data explorer source) and ``code`` (handlers
registered with ``add_data_source``) are built in, any plugin or host adds more with ``add_data_provider``."""

from __future__ import annotations

import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from .model import ID_PATTERN, AbortSignal, ReportError, ReportHandlerContext
from .query_builder import compile_query
from .records import ReportsCaller, ReportsPermissions
from .sql_names import sql_parameter_names

Record = Dict[str, Any]


@dataclass
class ReportDataRequest:
    """What a provider's ``execute`` gets (section 5a)."""

    source: str
    parameters: Dict[str, Any]
    resolved: Dict[str, Any]
    max_rows: int
    timeout_ms: float
    signal: AbortSignal
    time_zone: str = "UTC"
    query: Optional[str] = None
    model: Optional[Dict[str, Any]] = None
    options: Dict[str, Any] = field(default_factory=dict)
    user: Optional[str] = None
    caller: Optional[ReportsCaller] = None
    services: Any = None
    origin: str = "reports"


class Services:
    """What a handler or provider reaches the host's services through: ``get(name)``, ``has(name)``."""

    def __init__(self, get: Callable[[str], Any], has: Callable[[str], bool]) -> None:
        self._get, self._has = get, has

    def get(self, name: str) -> Any:
        return self._get(name)

    def has(self, name: str) -> bool:
        return bool(self._has(name))


class IReportDataProvider:
    """A data provider. ``id``, ``title``; override what the provider can do: ``sources``, ``execute`` and ``can_use`` are required,
    ``schema``, ``compile`` (a model to a query) and ``validate`` are optional (the base methods mean "not supported").
    Any of them may be async. ``execute`` answers ``{ columns?, rows, truncated? }`` (rows as lists or dicts)."""

    id: str = ""
    title: str = ""

    def sources(self, caller: Optional[ReportsCaller] = None) -> Union[List[Record], Awaitable[List[Record]]]:
        raise NotImplementedError

    def schema(self, source: str, caller: Optional[ReportsCaller] = None) -> Any:
        raise NotImplementedError

    def compile(self, source: str, model: Record, params: Record, lenient: bool = False) -> Any:
        raise NotImplementedError

    def validate(self, dataset: Record, caller: Optional[ReportsCaller] = None) -> Any:
        return None

    def can_use(self, caller: ReportsCaller, source: str) -> bool:
        raise NotImplementedError

    def execute(self, request: ReportDataRequest) -> Any:
        raise NotImplementedError


def overrides(provider: Any, name: str) -> bool:
    """Whether the provider implements the optional method ``name`` (``schema``, ``compile``, ``validate``)."""
    method = getattr(provider, name, None)
    if method is None:
        return False
    base = getattr(IReportDataProvider, name, None)
    return getattr(method, "__func__", method) is not base


async def maybe(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def validate_provider(provider: Any) -> None:
    if not provider or not isinstance(getattr(provider, "id", None), str) or not ID_PATTERN.fullmatch(provider.id):
        raise ValueError("a data provider needs an id matching ^[a-z0-9][a-z0-9._-]{0,63}$")
    for method in ("sources", "execute", "can_use"):
        if not callable(getattr(provider, method, None)):
            raise ValueError(f"the data provider {provider.id} needs {method}()")


def to_source_schema(result: Any) -> Record:
    """A data explorer schema (``DataExplorerSchemaResult``) as the compiler needs it."""
    tables = getattr(result, "tables", None)
    if tables is None and isinstance(result, dict):
        tables = result.get("tables") or []
    out = []
    for t in tables or []:
        name = t["name"] if isinstance(t, dict) else t.name
        columns = t["columns"] if isinstance(t, dict) else t.columns
        out.append({"name": name, "columns": [{"name": c["name"], "type": c.get("type")} if isinstance(c, dict) else {"name": c.name, "type": c.type} for c in columns]})
    return {"tables": out}


def explorer_error(code: Optional[str], message: str) -> ReportError:
    """Maps a data explorer refusal or failure to a report error (the dataset's ``error.code``)."""
    if code in ("forbidden", "object_not_allowed", "masked_column"):
        return ReportError.of("source_forbidden", message)
    if code in ("missing_parameter", "unknown_source", "read_only", "rate_limited"):
        return ReportError.of(code, message)
    if re.search("parameter", message, re.I) and re.search("support|bind", message, re.I):
        return ReportError.of("parameters_unsupported", message)
    return ReportError.of("dataset_failed", message)


def _value(v: Any) -> Any:
    return getattr(v, "value", v)


class DataExplorerProvider(IReportDataProvider):
    """Every data explorer source (SQL, Mongo, Elasticsearch, Redis, ...), through the server's ``data-explorer`` service.
    Without the service (or with no source) it lists no sources."""

    id = "data-explorer"
    title = "Data explorer"

    def __init__(self, service: Callable[[], Any], max_rows: Callable[[], int] = lambda: 50_000) -> None:
        self._service = service
        self._max_rows = max_rows

    def _de(self) -> Any:
        return self._service()

    def _infos(self) -> List[Any]:
        de = self._de()
        return list(de.sources()) if de is not None else []

    def _info(self, source: str) -> Optional[Any]:
        return next((s for s in self._infos() if s.name == source), None)

    def sources(self, caller: Optional[ReportsCaller] = None) -> List[Record]:
        de = self._de()
        out: List[Record] = []
        for s in self._infos():
            if caller is not None and not de.can_query(caller.explorer, s.name):
                continue
            language = _value(s.language)
            dialect = getattr(s, "dialect", None)
            item: Record = {
                "id": s.name, "title": s.name, "language": language,
                "capabilities": {"query": True, "builder": bool(dialect), "schema": True, "parameters": language == "sql"},
            }
            if getattr(s, "description", ""):
                item["description"] = s.description
            if dialect:
                item["dialect"] = _value(dialect)
            out.append(item)
        return out

    async def schema(self, source: str, caller: Optional[ReportsCaller] = None) -> Record:
        de = self._de()
        if de is None or self._info(source) is None:
            raise ReportError.of("unknown_source", f'unknown source "{source}"')
        try:
            return to_source_schema(await de.schema(source))
        except ValueError as e:
            raise ReportError.of("unknown_source", str(e)) from e

    async def compile(self, source: str, model: Record, params: Record, lenient: bool = False, max_rows: Optional[int] = None) -> Record:
        info = self._info(source)
        if info is None:
            raise ReportError.of("unknown_source", f'unknown source "{source}"')
        dialect = getattr(info, "dialect", None)
        if not dialect:
            raise ReportError.of("builder_unsupported", f'the source "{source}" has no known SQL dialect, so it cannot be used with the visual builder', {"path": "source"})
        schema = await self.schema(source)
        compiled = compile_query(model, _value(dialect), schema, params, max_rows=max_rows if max_rows is not None else self._max_rows(), lenient=lenient)
        return {"query": compiled["sql"], "language": "sql", "parameters": compiled["parameters"]}

    def can_use(self, caller: ReportsCaller, source: str) -> bool:
        de = self._de()
        return de is not None and bool(de.can_query(caller.explorer, source))

    async def execute(self, request: ReportDataRequest) -> Record:
        de = self._de()
        if de is None:
            raise ReportError.of("unknown_source", "the data explorer is not available on this server")
        if request.model is not None:
            compiled = await self.compile(request.source, request.model, request.resolved, False, request.max_rows)
            query, parameters = compiled["query"], compiled["parameters"]
        else:
            query = request.query or ""
            parameters = {n: request.parameters[n] for n in sql_parameter_names(query) if n in request.parameters}
        from qodalis_cli_server_abstractions import CliDataExplorerRequest

        result = await de.execute(CliDataExplorerRequest(
            source=request.source, query=query, parameters=parameters or None, max_rows=request.max_rows,
            timeout_ms=max(1, int(request.timeout_ms)), origin=request.origin,
        ))
        if not result.success:
            raise explorer_error(_value(result.error_code) if result.error_code else None, result.error or "the query failed")
        return {"columns": result.columns, "rows": result.rows, "truncated": bool(result.truncated)}


class CodeProvider(IReportDataProvider):
    """The handlers registered with ``add_data_source(id, handler, info=None)``: ``(params, context) -> rows | { columns, rows }``."""

    id = "code"
    title = "Code"

    def __init__(self, services: Callable[[], Any] = lambda: None) -> None:
        self.handlers: Dict[str, Callable[..., Any]] = {}
        self.infos: Dict[str, Record] = {}
        self._services = services

    def add(self, id_: str, handler: Callable[..., Any], info: Optional[Record] = None) -> None:
        if not id_ or not callable(handler):
            raise ValueError("add_data_source needs an id and a function")
        self.handlers[id_] = handler
        self.infos[id_] = dict(info or {})

    def sources(self, caller: Optional[ReportsCaller] = None) -> List[Record]:
        if caller is not None and not caller.can(ReportsPermissions.ADMIN):
            return []
        out = []
        for id_ in self.handlers:
            info = self.infos.get(id_, {})
            caps: Record = {"query": False, "builder": False, "schema": False, "parameters": True}
            if info.get("params"):
                caps["params"] = list(info["params"])
            item: Record = {"id": id_, "title": info.get("title") or id_, "capabilities": caps}
            if info.get("description"):
                item["description"] = info["description"]
            out.append(item)
        return out

    def can_use(self, caller: ReportsCaller, source: str) -> bool:
        return caller.can(ReportsPermissions.ADMIN)

    def validate(self, dataset: Record, caller: Optional[ReportsCaller] = None) -> None:
        src = dataset["source"]
        if src["source"] not in self.handlers:
            raise ReportError.of("unknown_source", f'the data source "{src["source"]}" is not registered', {"dataset": dataset["id"]})

    async def execute(self, request: ReportDataRequest) -> Record:
        handler = self.handlers.get(request.source)
        if handler is None:
            raise ReportError.of("unknown_source", f'the data source "{request.source}" is not registered')
        # Both forms: the resolved parameters ({ from, to } for a dateRange) and the bound names (range_from, range_to)
        params = {**request.parameters, **request.resolved}
        services = request.services if isinstance(request.services, dict) else {}
        context = ReportHandlerContext(signal=request.signal, max_rows=request.max_rows, time_zone=request.time_zone, user=request.user, services=services)
        if request.services is not None and not isinstance(request.services, dict):
            context.services = request.services  # a Services accessor
        result = await maybe(handler(params, context))
        if isinstance(result, dict):
            return {"columns": result.get("columns"), "rows": result.get("rows") or []}
        return {"rows": result if result is not None else []}
