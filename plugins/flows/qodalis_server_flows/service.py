"""The flows service (contract sections 4, 9, 10 and 11): what the API, the terminal and MCP call.  Every method checks the caller's
permission first, validates, writes through the store and then audits and announces.  Errors are :class:`FlowsError`."""

from __future__ import annotations

import copy
import hashlib
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions.expressions import whole_numbers
from qodalis_server_abstractions import (
    QD_SECRET_REFERENCE_REFUSAL,
    QdCaller,
    FlowContext,
    FlowStepContext,
    FlowStepError,
    FlowStepPort,
    FlowStepType,
    IQdEventBus,
    qd_event_bus_with_source,
    has_qd_permission,
    host_allowed,
)
from qodalis_server_abstractions.cache import QdCacheOptions
from qodalis_server_abstractions.events import QdEventAudience
from qodalis_server_abstractions.expressions import check_expression as check_expression_text
from qodalis_server_abstractions.js_compat import is_number, js_number_to_string, ordered_keys
from qodalis_server_abstractions.paging import PagingError, parse_page_required

from .clock import iso_utc
from qodalis_server_abstractions.definitions import ParameterValuesError, actors_empty, check_parameter_values, parameters_to_schema, validate_parameters

from .errors import FlowsError
from .secret_rules import secret_names_of
from .guards import hide_list_row, hide_run, hide_step, run_needs_publish_guard
from .model import (
    DEFAULT_LIMITS,
    FLOW_NAME_PATTERN,
    MAX_DEFINITION_BYTES,
    MAX_EDGES,
    MAX_NODES,
    RESERVED_FLOW_NAMES,
    TRIGGER_NODE_ID,
    canonicalize,
    parse_duration,
    scope_problem,
)
from .secrets import SecretMasker
from .stats import DEFAULT_STATS_RANGE, STATS_RANGES, flow_stats
from .steps.check_config import check_config, check_input, check_rendered_config
from .steps.registry import FlowStepRegistry
from .steps.step_cache import step_cache_tag
from .store import ACTIVE_RUN_STATUSES, VersionCache, FINISHED_RUN_STATUSES, FlowNameTakenError, FlowsStore, PageRequest, Record
from .validate import FlowValidationContext, is_valid, validate_definition
from .waiting import STORED_WAIT_KINDS, WAIT_KINDS, WORKER_WAIT_MS, waiting_for

__all__ = ["FlowsCaller", "FlowsPermissions", "FlowsService", "SYSTEM_CALLER", "limits_of", "manual_input_schema", "runners_of", "scope_of", "stable", "trigger_of"]


@dataclass
class FlowsCaller:
    """Who is calling: a signed-in user with their permissions, or the system (sources, jobs, code), which may do everything."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    #: The caller's permission names, when known (a run's identity carries them).
    permissions: Optional[list[str]] = None
    #: The caller's groups and API token, when known: the rules of the vault judge a person by them.
    groups: Optional[list[str]] = None
    token_id: Optional[str] = None


SYSTEM_CALLER = FlowsCaller(can=lambda _p: True, user_id="system", user_name="system")


class FlowsPermissions:
    read = "flows:read"
    edit = "flows:edit"
    publish = "flows:publish"
    run = "flows:run"
    tasks = "flows:tasks"
    cache = "flows:cache"
    admin = "flows:admin"


@dataclass
class _NoLogger:
    def debug(self, *a: Any) -> None: ...
    def info(self, *a: Any) -> None: ...
    def warning(self, *a: Any) -> None: ...
    warn = warning
    def error(self, *a: Any) -> None: ...


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _manual_definition() -> dict[str, Any]:
    return {"schema": 1, "nodes": [{"id": TRIGGER_NODE_ID, "type": "trigger.manual", "config": {}}], "edges": []}


def stable(value: Any) -> str:
    """JSON with sorted keys: structural comparison, the key order is not part of a definition (``1`` and ``1.0`` are the same)."""
    if isinstance(value, list):
        return "[" + ",".join(stable(v) for v in value) + "]"
    if isinstance(value, dict):
        import json as _json

        return "{" + ",".join(f"{_json.dumps(k, ensure_ascii=False)}:{stable(value[k])}" for k in sorted(value)) + "}"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return js_number_to_string(value)
    import json as _json

    return _json.dumps(value, ensure_ascii=False)


def trigger_of(definition: dict[str, Any]) -> dict[str, Any]:
    """The columns a flow keeps of its trigger."""
    nodes = definition.get("nodes") or []
    node = next((n for n in nodes if n.get("id") == TRIGGER_NODE_ID), nodes[0] if nodes else None) or {}
    config = node.get("config") or {}
    trigger: dict[str, Any] = {"type": node.get("type") or "trigger.manual"}
    for key in ("event", "filter", "cron", "timeZone"):
        if isinstance(config.get(key), str) and config[key]:
            trigger[key] = config[key]
    return trigger


def scope_of(definition: dict[str, Any]) -> Optional[dict[str, str]]:
    """What the flow belongs to: the definition's ``scope``, None when it has none (or a malformed one, which validation refuses)."""
    scope = definition.get("scope")
    return {"plugin": scope["plugin"], "id": scope["id"]} if scope and not scope_problem(scope) else None


def runners_of(definition: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Who may start the flow: the definition's ``runners``, None when it names nobody."""
    runners = definition.get("runners")
    return runners if runners and not actors_empty(runners) else None


def manual_input_schema(definition: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The schema a manual trigger asks its input to fit: built from ``params``, or the written ``inputSchema``."""
    trigger = next((n for n in definition["nodes"] if n.get("id") == TRIGGER_NODE_ID), None)
    if trigger is None or trigger.get("type") != "trigger.manual":
        return None
    config = trigger["config"]
    if isinstance(config.get("params"), list) and not validate_parameters(config["params"], "params"):
        return parameters_to_schema(config["params"])
    return config["inputSchema"] if _is_object(config.get("inputSchema")) else None


def limits_of(definition: dict[str, Any]) -> dict[str, Any]:
    """The limits of a definition as the columns keep them (defaults filled in)."""
    limits = definition.get("limits") or {}
    return {key: limits.get(key, DEFAULT_LIMITS[key]) for key in ("maxConcurrentRuns", "overlap", "maxQueued")}


def _dedupe_issues(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The same warning once: by code, node and field."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for issue in issues:
        key = f"{issue.get('code')}|{issue.get('nodeId')}|{issue.get('field')}"
        if key not in seen:
            seen.add(key)
            out.append(issue)
    return out


def _draft_hash(draft: dict[str, Any]) -> str:
    """The hash a recipe marker holds: of the draft as the plugin made it (key order is not part of a definition)."""
    return hashlib.sha256(stable(draft).encode("utf-8")).hexdigest()


def _recipe_of(given: Any, draft: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The marker of a flow a plugin makes from a recipe (``{recipe, params}``), bound to the draft it made; None when nothing valid is given."""
    if not isinstance(given, dict) or not isinstance(given.get("recipe"), str):
        return None
    params = given.get("params")
    return {"recipe": given["recipe"], "params": copy.deepcopy(params) if isinstance(params, dict) else {}, "hash": _draft_hash(draft)}


def _recipe_kept(flow: dict[str, Any], draft: dict[str, Any], given: Any = None) -> Optional[dict[str, Any]]:
    """The marker after a save: the one given, else the old one while the draft is still what the recipe made, else none."""
    if given:
        return _recipe_of(given, draft)
    old = flow.get("recipe")
    return old if old and old.get("hash") == _draft_hash(draft) else None


def _with_recipe(flow: dict[str, Any], recipe: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The flow with ``recipe`` set, or without the key when there is none."""
    rest = {k: v for k, v in flow.items() if k != "recipe"}
    return {**rest, "recipe": recipe} if recipe else rest


def _row(flow: Record) -> Record:
    return {k: v for k, v in flow.items() if k not in ("draft", "draftRevision")}


#: Seconds ``GET /flows/stats`` is kept in the cache (contract 35.5).
FLOW_STATS_CACHE_SECONDS = 10
#: The grouped reads of a large runs table may take longer than the cache's default of 30 seconds for a factory; the lock outlives it.
FLOW_STATS_FACTORY_SECONDS = 120


class FlowsService:
    def __init__(self, store: FlowsStore, registry: FlowStepRegistry, event_bus: IQdEventBus, permissions: Any,
                 audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None, clock: Optional[Callable[[], datetime]] = None,
                 logger: Any = None, command_permissions: Optional[Callable[[str], list[str]]] = None, reserved_event_type: Optional[Callable[[str], bool]] = None, event_trigger: Optional[Callable[[str, list[str]], Optional[dict[str, Any]]]] = None, close_run_tasks: Optional[Callable[[str], Awaitable[Any]]] = None, settings: Optional[dict[str, Any]] = None,
                 on_run_queued: Optional[Callable[[], None]] = None, origin_title: Optional[Callable[[str], Optional[str]]] = None, secrets: Any = None,
                 guards: Any = None, secret_use: Optional[Callable[[FlowsCaller, str], bool]] = None) -> None:
        self.store = store
        #: Whether the caller may use the named secret (the rules of the vault, in the caller's own view): saving a definition that newly reads a secret the caller
        #: may not use is refused, so a flow cannot be used to read what its author could not.  Existing references keep working.  Without it nothing is checked.
        self.secret_use = secret_use
        #: What other plugins guard about flows: who reads run data, who puts a version live (a :class:`~.guards.FlowGuardSet`).
        self.guards = guards
        #: The server's cache, the namespace ``flows`` (given when the plugin is mounted): ``GET /flows/stats`` is kept in it (contract 35.5).
        self.cache: Any = None
        #: The view of the cache namespace ``flows.steps`` (the plugin sets it): where the results kept by the ``cache`` option of steps live.
        self.step_cache: Optional[Callable[[], Any]] = None
        self.version_cache = VersionCache(store)
        self.registry = registry
        self.bus = qd_event_bus_with_source(event_bus, "flows")
        #: ``has(name)``: the permission catalog knows the permission.
        self.permissions = permissions
        self.audit_log = audit
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.logger = logger
        self.command_permissions = command_permissions
        self.reserved_event_type = reserved_event_type
        self.event_trigger = event_trigger
        #: Closes the open tasks of a run (their notifications too): deleting a flow with ``force`` does it for every run it cancels, before the runs are deleted.
        self.close_run_tasks = close_run_tasks
        self.settings = settings if settings is not None else {}
        #: Called after a run is queued, so the worker looks for it now instead of at its next tick.
        self.on_run_queued = on_run_queued
        self.origin_title = origin_title
        #: Where ``{{ secrets.x }}`` reads (also for the jobs that render their templates through the service).
        self.secrets = secrets
        self._sources_port: Any = None
        self.actor_matcher = self._default_actor_matcher

    async def flow_names(self, ids: list[str]) -> dict[str, str]:
        """The names of the flows with these ids (what other plugins show: who did what, the members of a project); a flow that does not exist is left out."""
        out: dict[str, str] = {}
        for flow_id in dict.fromkeys(ids):
            flow = await self.store.get_flow(flow_id)
            if flow and flow["id"] == flow_id:
                out[flow_id] = flow["name"]
        return out

    async def when_ready(self) -> None:
        """Resolves when the flows store is opened and migrated (raises when it could not be opened): other plugins ask names of flows only after it."""
        await self.store.ready()

    async def fail_event_waits(self, flow_id: str, step_type: str, error: dict[str, str], filter: Optional[Callable[[dict[str, Any]], bool]] = None) -> int:  # noqa: A002
        """Ends the parked event waits of steps of ``step_type`` in the runs of a flow (a plugin took away what the wait stands on): each such run's step
        fails with ``error``, so the flow's own error handling applies, and its wait rows are dropped.  ``filter`` judges a wait by ``waitingFor.data``.
        Answers how many runs ended."""
        ended = 0
        seen: set[str] = set()
        page = 1
        while True:
            waiting = await self.store.list_runs(flow_id=flow_id, status="waiting", waiting_for=["event"], worker_before=iso_utc(self.clock()), paging=PageRequest(page, 100, (page - 1) * 100))
            fresh = [r for r in waiting["items"] if r["id"] not in seen]
            ended_here = 0
            for row in fresh:
                seen.add(row["id"])
                if filter is not None and not filter(row.get("waitData") or {}):
                    continue
                run = await self.store.get_run(row["id"])
                token = (run["state"]["tokens"] or [None])[0] if run else None
                if not run or not token:
                    continue
                definition = run.get("draftDefinition")
                if definition is None:
                    version = await self.store.get_version(run["flowId"], run["flowVersion"])
                    definition = version["definition"] if version else None
                node = next((n for n in (definition or {}).get("nodes", []) if n.get("id") == token["nodeId"]), None)
                if not node or node.get("type") != step_type:
                    continue
                if await self.signal(run["id"], token["nodeId"], token["visit"], {"port": "out", "error": error}):
                    await self.store.delete_event_waits(run_id=run["id"], step_id=token["nodeId"], token_id=str(token["visit"]))
                    ended += 1
                    ended_here += 1
            # A signalled run leaves ``waiting`` while the pages are read, so the next page of the shrinking set is page 1 again (what was read and kept
            # stays in front of it: ``seen`` skips it, and the walk goes on only while a page brought runs not seen before)
            if not waiting["items"]:
                return ended
            page = 1 if ended_here else page + 1

    def register_step(self, step: FlowStepType, plugin_id: str) -> None:
        self.registry.register(step, plugin_id)

    def step_catalog(self, caller: FlowsCaller) -> list[dict[str, Any]]:
        self._require(caller, FlowsPermissions.read)
        return self.registry.catalog()

    # -- helpers ----------------------------------------------------------------------------------------------------------

    def _now(self) -> str:
        return iso_utc(self.clock())

    @staticmethod
    def _require(caller: FlowsCaller, permission: str) -> None:
        if not caller.can(permission):
            raise FlowsError.forbidden(permission)

    @staticmethod
    def _actor(caller: FlowsCaller) -> str:
        return caller.user_name or caller.user_id or "system"

    async def _audit(self, event: str, caller: FlowsCaller, target: str, details: str, properties: Optional[dict[str, Any]] = None) -> None:
        if self.audit_log is None:
            return
        try:
            name = self._actor(caller)
            entry: dict[str, Any] = {"event": event, "username": name, "actor": name, "target": target, "details": details}
            if properties:
                entry["properties"] = properties
            await self.audit_log(entry)
        except Exception as err:  # noqa: BLE001 - an audit failure never fails the action
            if self.logger is not None:
                self.logger.warning("flows: audit failed: %s", err)

    async def _emit(self, event_type: str, flow: Record, **extra: Any) -> None:
        # The results kept by the ``cache`` option of its steps go when a new version is published and when the flow is disabled or deleted (contract 35.6)
        if event_type in ("flow:published", "flow:disabled", "flow:deleted") and self.step_cache is not None:
            try:
                view = self.step_cache()
                if view is not None:
                    await view.delete_by_tag(step_cache_tag(flow["id"]))
            except Exception as err:  # noqa: BLE001
                if self.logger is not None:
                    self.logger.warning("flows: dropping the cached results of flow %s failed: %s", flow["name"], err)
        await self.bus.publish(event_type, {"flowId": flow["id"], "name": flow["name"], **extra}, QdEventAudience(permission=FlowsPermissions.read))

    @staticmethod
    def _paging(query: dict[str, Any]) -> PageRequest:
        try:
            page, size = parse_page_required(query)
        except PagingError as err:
            raise FlowsError.invalid_field(err.field, err.message) from err
        return PageRequest.of(page, size)

    async def can_run(self, caller: FlowsCaller, runners: Optional[dict[str, Any]]) -> bool:
        """Whether the caller may start a flow by hand: ``flows:run``, and when the flow names runners, one of them (or ``flows:admin``)."""
        if not caller.can(FlowsPermissions.run):
            return False
        if not runners or actors_empty(runners) or caller.can(FlowsPermissions.admin):
            return True
        return await self.actor_matcher(caller, runners)

    async def may_run(self, caller: FlowsCaller, id_or_name: str) -> Optional[bool]:
        """Whether the caller may start the flow by hand; ``None`` when there is no such flow.  Jobs, custom actions and subflow steps are checked with
        this when they are saved."""
        try:
            flow = await self._load(id_or_name)
        except FlowsError:
            return None
        return await self.can_run(caller, flow.get("runners"))

    #: Matches a caller against actors (users, groups, a permission): replaced by the plugin, which knows the users' groups.
    actor_matcher: Callable[[FlowsCaller, dict[str, Any]], Awaitable[bool]]

    def set_actor_matcher(self, matcher: Callable[[FlowsCaller, dict[str, Any]], Awaitable[bool]]) -> None:
        self.actor_matcher = matcher

    async def _default_actor_matcher(self, caller: FlowsCaller, actors: dict[str, Any]) -> bool:
        return bool(actors.get("permission")) and caller.can(actors["permission"])

    async def _check_guards(self, caller: FlowsCaller, flow: Record, definition: dict[str, Any]) -> None:
        """The guards of other plugins may refuse to let the caller put this definition of the flow live (403 ``forbidden``)."""
        if self.guards is None:
            return
        refusal = await self.guards.publish_refusal(caller, {"id": flow["id"], "name": flow["name"]}, definition)
        if refusal:
            raise FlowsError(403, "forbidden", refusal["message"])

    async def _data_hidden(self, caller: FlowsCaller, flow: dict[str, Any], memo: Optional[dict[str, bool]] = None) -> bool:
        """Whether a guard hides the data of this flow's runs from the caller (cached for one answer by ``memo``)."""
        if self.guards is None:
            return False
        if memo is not None and flow["id"] in memo:
            return memo[flow["id"]]
        hidden = await self.guards.hidden(caller, flow)
        if memo is not None:
            memo[flow["id"]] = hidden
        return hidden

    async def _guard_issues(self, flow: Optional[dict[str, Any]], definition: dict[str, Any]) -> list[dict[str, Any]]:
        """The warnings the guards of other plugins give a definition (a flow that is not a member of the project its trigger names, ...)."""
        return await self.guards.issues(flow or {}, definition) if self.guards is not None else []

    async def _check_subflow_runners(self, caller: FlowsCaller, definition: dict[str, Any]) -> None:
        """Saving a definition that starts other flows with ``run_flow``: the saver may start each of them (a name written out; a template is only known at run time)."""
        for node in definition.get("nodes") or []:
            name = (node.get("config") or {}).get("flow") if node.get("type") == "control.subflow" else None
            if not isinstance(name, str) or not name or "{{" in name:
                continue
            if await self.may_run(caller, name) is False:
                raise FlowsError.runner_escalation(name)

    async def _load(self, id_or_name: str) -> Record:
        flow = await self.store.get_flow(id_or_name)
        if flow is None:
            raise FlowsError.not_found("flow")
        return flow

    @staticmethod
    def _is_code(flow: Record) -> bool:
        return flow["origin"] == "code"

    def _issues_of(self, definition: dict[str, Any]) -> list[dict[str, Any]]:
        return validate_definition(definition, self.registry, FlowValidationContext(has_permission=lambda n: bool(self.permissions.has(n)), command_permissions=self.command_permissions, reserved_event_type=self.reserved_event_type, event_trigger=self.event_trigger,
                                                                                                    max_run_days=self.settings.get("maxRunDays"), cache_namespaces=list(self.settings.get("cacheNamespaces") or [])))

    def _titled(self, row: Record) -> Record:
        title = self.origin_title(row["originSource"]) if self.origin_title and row.get("originSource") else None
        return {**row, "originTitle": title} if title else row

    async def _view_of(self, flow: Record) -> Record:
        """The view of a flow with the warnings the guards of other plugins give its draft (every answer that carries ``issues`` carries them)."""
        view = self._view(flow)
        return {**view, "issues": _dedupe_issues([*view["issues"], *await self._guard_issues(flow, flow["draft"])])}

    def _view(self, flow: Record) -> Record:
        row = _row(flow)
        schema = manual_input_schema(flow["draft"])
        return {**self._titled(row), **({"inputSchema": schema} if schema else {}), "definition": flow["draft"], "draftRevision": flow["draftRevision"], "issues": self._issues_of(flow["draft"])}

    def _secrets_of(self, node: dict[str, Any]) -> list[str]:
        """The names of the secrets one step reads, by its settings."""
        if not self.registry.is_available(node.get("type")):
            return []
        step = self.registry.get(node.get("type"))
        return list(secret_names_of(getattr(step, "config_schema", None), node.get("config") if _is_object(node.get("config")) else {}))

    def _check_secret_use(self, caller: FlowsCaller, definition: dict[str, Any], before: Optional[dict[str, Any]] = None) -> None:
        """A person who saves a definition may only keep a read of a secret they may not use themselves (their own view, the rules for people included) where it was:
        the same step (id and type) with every input of it unchanged (type, settings, policy; the name, place and lane of the step are not inputs).  A read in a new
        step, a step edited in any way, a moved or copied one is judged like a new read.  Judged by the rules whether or not the secret exists; one message for every refusal."""
        may = self.secret_use
        if may is None or caller is SYSTEM_CALLER:
            return

        def inputs(node: dict[str, Any]) -> str:
            return stable({"type": node.get("type"), "config": node.get("config"), "policy": node.get("policy")})

        prior = {n.get("id"): n for n in (before or {}).get("nodes") or []}
        for node in definition.get("nodes") or []:
            refused = [name for name in self._secrets_of(node) if not may(caller, name)]
            if not refused:
                continue
            old = prior.get(node.get("id"))
            if old is not None and old.get("type") == node.get("type") and inputs(old) == inputs(node):
                continue
            raise FlowsError.invalid_field("definition", f"{QD_SECRET_REFERENCE_REFUSAL}: {refused[0]}")

    def _definition_of(self, raw: Any) -> dict[str, Any]:
        """A definition from a request: an object that fits the size limits (its problems are reported by validation), canonicalized."""
        if not _is_object(raw) or raw.get("schema") != 1 or not isinstance(raw.get("nodes"), list) or not isinstance(raw.get("edges"), list):
            raise FlowsError.invalid_field("definition", "definition must be an object { schema: 1, nodes, edges }")
        from qodalis_server_abstractions.expressions import compact_json

        try:
            too_big = len(compact_json(raw).encode("utf-8", "surrogatepass")) > MAX_DEFINITION_BYTES
        except RecursionError:
            too_big = True
        if len(raw["nodes"]) > MAX_NODES or len(raw["edges"]) > MAX_EDGES or too_big:
            raise FlowsError.invalid_field("definition", f"a flow has at most {MAX_NODES} nodes, {MAX_EDGES} edges and {MAX_DEFINITION_BYTES // 1024} KB")
        return canonicalize(raw, self.registry)

    @staticmethod
    def _check_name(name: Any) -> str:
        # These would be shadowed by the routes of the API (``GET /flows/steps``, ``/runs``, ...)
        if isinstance(name, str) and name in RESERVED_FLOW_NAMES:
            raise FlowsError.invalid_field("name", f"{name} is a reserved name")
        if not isinstance(name, str) or not FLOW_NAME_PATTERN.match(name):
            raise FlowsError.invalid_field("name", "name must start with a letter and have 1 to 60 lowercase letters, digits or hyphens")
        return name

    @staticmethod
    def _check_text(value: Any, field_name: str, maximum: int) -> Optional[str]:
        if value is None:
            return None
        from qodalis_server_abstractions.js_compat import utf16_length

        if not isinstance(value, str) or utf16_length(value) > maximum:
            raise FlowsError.invalid_field(field_name, f"{field_name} must be text of at most {maximum} characters")
        return value

    async def _changed_from_published(self, flow: Record, draft: dict[str, Any]) -> bool:
        """True when the draft is not the published definition (or nothing is published): definitions only."""
        if flow["publishedVersion"] is None:
            return True
        published = await self.version_cache.get(flow["id"], flow["publishedVersion"])
        return published is None or stable(published["definition"]) != stable(draft)

    # -- flows ------------------------------------------------------------------------------------------------------------

    async def list(self, caller: FlowsCaller, query: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.read)
        query = query or {}
        paging = self._paging(query)
        enabled: Optional[bool] = None
        if query.get("enabled") not in (None, ""):
            if query["enabled"] not in ("true", "false", True, False):
                raise FlowsError.invalid_field("enabled", "enabled must be true or false")
            enabled = query["enabled"] in (True, "true")
        q = query["q"] if isinstance(query.get("q"), str) and query["q"] else None
        origin = query["origin"] if isinstance(query.get("origin"), str) and query["origin"] else None
        scope: Optional[dict[str, str]] = None
        if query.get("scope") not in (None, ""):
            text = query["scope"] if isinstance(query["scope"], str) else ""
            colon = text.find(":")
            scope = {"plugin": text[:colon], "id": text[colon + 1:]} if colon > 0 else None
            if scope is None or scope_problem(scope):
                raise FlowsError.invalid_field("scope", "scope must be <plugin>:<id>")
        page = await self.store.list_flows(q=q, enabled=enabled, origin=origin, paging=paging, scope=scope)
        return {**page, "items": [{**self._titled(r), "canRun": await self.can_run(caller, r.get("runners"))} for r in page["items"]]}

    async def get(self, caller: FlowsCaller, id_or_name: str) -> Record:
        self._require(caller, FlowsPermissions.read)
        flow = await self._load(id_or_name)
        view = await self._view_of(flow)
        return {**view, "canRun": await self.can_run(caller, flow.get("runners"))}

    async def check_create(self, caller: FlowsCaller, body: dict[str, Any]) -> Record:
        """What ``create`` checks before it writes: the permission, the name, texts and definition, and the secrets the caller may use.  Writes nothing."""
        self._require(caller, FlowsPermissions.edit)
        name = self._check_name(body.get("name"))
        title = self._check_text(body.get("title"), "title", 200)
        title = name if title is None else title
        description = self._check_text(body.get("description"), "description", 2000)
        description = "" if description is None else description
        draft = _manual_definition() if body.get("definition") is None else self._definition_of(body["definition"])
        self._check_secret_use(caller, draft)
        return {"name": name, "title": title, "description": description, "draft": draft}

    async def create(self, caller: FlowsCaller, body: dict[str, Any], audit: bool = True) -> Record:
        checked = await self.check_create(caller, body)
        name, title, description, draft = checked["name"], checked["title"], checked["description"], checked["draft"]
        now = self._now()
        flow: Record = {
            "id": str(uuid.uuid4()), "name": name, "title": title, "description": description, "enabled": False, "publishedVersion": None, "hasDraftChanges": True,
            "trigger": trigger_of(draft), "limits": limits_of(draft), "runners": runners_of(draft), "scope": scope_of(draft), "origin": "ui", "originSource": None, "originDetail": None, "contentHash": None,
            "missing": False, "enabledBySource": False, "lastRun": None, "createdAt": now, "createdBy": self._actor(caller), "updatedAt": now,
            "updatedBy": self._actor(caller), "draft": draft, "draftRevision": 1,
        }
        flow = _with_recipe(flow, _recipe_of(body.get("recipe"), draft))
        await self._insert(flow)
        if audit:
            await self._audit("flows.create", caller, f"flow:{name}", f"Created flow {name}", {"flowId": flow["id"]})
        await self._emit("flow:created", flow)
        return await self._view_of(flow)

    async def _insert(self, flow: Record) -> None:
        try:
            await self.store.insert_flow(flow)
        except FlowNameTakenError as err:
            raise FlowsError.name_taken(flow["name"]) from err

    async def check_save_draft(self, caller: FlowsCaller, id_or_name: str, body: dict[str, Any]) -> Record:
        """What ``save_draft`` checks before it writes (the revision is compared with the stored one here and again, atomically, by the write).  Writes nothing."""
        self._require(caller, FlowsPermissions.edit)
        revision = body.get("expectedRevision")
        if not is_number(revision) or isinstance(revision, bool) or float(revision) != int(revision) or revision < 1:
            raise FlowsError.invalid_field("expectedRevision", "expectedRevision must be the draftRevision you loaded")
        revision = int(revision)
        title = self._check_text(body.get("title"), "title", 200)
        description = self._check_text(body.get("description"), "description", 2000)
        definition = self._definition_of(body["definition"]) if body.get("definition") is not None else None
        flow = await self._load(id_or_name)
        if self._is_code(flow):
            raise FlowsError.code_flow()
        if definition is not None:
            self._check_secret_use(caller, definition, flow["draft"])
        draft = definition if definition is not None else flow["draft"]
        return {"flow": flow, "expectedRevision": revision, "title": title, "description": description, "draft": draft}

    async def save_draft(self, caller: FlowsCaller, id_or_name: str, body: dict[str, Any], audit: bool = True) -> Record:
        checked = await self.check_save_draft(caller, id_or_name, body)
        flow, revision, title, description, draft = checked["flow"], checked["expectedRevision"], checked["title"], checked["description"], checked["draft"]
        unpublished = flow["publishedVersion"] is None
        nxt = {
            **flow, "title": flow["title"] if title is None else title, "description": flow["description"] if description is None else description, "draft": draft,
            "hasDraftChanges": await self._changed_from_published(flow, draft),
            # The trigger columns are those of the published version while there is one
            "trigger": trigger_of(draft) if unpublished else flow["trigger"], "limits": limits_of(draft) if unpublished else flow["limits"],
            "runners": runners_of(draft) if unpublished else flow.get("runners"), "scope": scope_of(draft), "updatedAt": self._now(), "updatedBy": self._actor(caller),
        }
        nxt = _with_recipe(nxt, _recipe_kept(flow, draft, body.get("recipe")))
        try:
            saved = await self.store.update_flow(nxt, revision)
        except FlowNameTakenError as err:
            raise FlowsError.name_taken(nxt["name"]) from err
        if not saved:
            current = await self.store.get_flow(flow["id"])
            if current is None:
                raise FlowsError.not_found("flow")
            raise FlowsError.conflict(current["draftRevision"])
        if audit:
            await self._audit("flows.update", caller, f"flow:{flow['name']}", f"Updated the draft of flow {flow['name']}", {"flowId": flow["id"]})
        await self._emit("flow:updated", flow)
        return await self._view_of({**nxt, "draftRevision": revision + 1})

    async def remove(self, caller: FlowsCaller, id_or_name: str, force: bool = False) -> None:
        self._require(caller, FlowsPermissions.edit)
        flow = await self._load(id_or_name)
        if self._is_code(flow):
            raise FlowsError.code_flow()
        unfinished = await self.store.unfinished_run_count(flow["id"])
        if unfinished > 0:
            if not force:
                raise FlowsError.has_active_runs(unfinished)
            # Every active run, not the first page: each is cancelled and its open tasks closed (with their notifications) before the runs are deleted
            page = 1
            while True:
                active = await self.store.list_runs(flow_id=flow["id"], status=list(ACTIVE_RUN_STATUSES), paging=PageRequest.of(page, 100))
                for run in active["items"]:
                    await self.store.request_cancel(run["id"])
                    if self.close_run_tasks is not None:
                        await self.close_run_tasks(run["id"])
                if page * 100 >= active["total"]:
                    break
                page += 1
        await self.store.delete_flow(flow["id"])
        await self._audit("flows.delete", caller, f"flow:{flow['name']}", f"Deleted flow {flow['name']}", {"flowId": flow["id"], "force": force is True})
        await self._emit("flow:deleted", flow)

    async def duplicate(self, caller: FlowsCaller, id_or_name: str, body: dict[str, Any]) -> Record:
        self._require(caller, FlowsPermissions.edit)
        name = self._check_name(body.get("name"))
        source = await self._load(id_or_name)
        # A copy is a new flow: every read in it is judged like a new one
        self._check_secret_use(caller, source["draft"])
        title = self._check_text(body.get("title"), "title", 200)
        title = source["title"] if title is None else title
        now = self._now()
        flow: Record = {
            **copy.deepcopy(source), "id": str(uuid.uuid4()), "name": name, "title": title, "enabled": False, "publishedVersion": None, "hasDraftChanges": True,
            "trigger": trigger_of(source["draft"]), "limits": limits_of(source["draft"]), "runners": runners_of(source["draft"]), "scope": scope_of(source["draft"]), "origin": "ui", "originSource": None, "originDetail": None,
            "contentHash": None, "missing": False, "enabledBySource": False, "lastRun": None, "createdAt": now, "createdBy": self._actor(caller),
            "updatedAt": now, "updatedBy": self._actor(caller), "draftRevision": 1,
        }
        # A copy is not made by the recipe: it has no marker
        flow = _with_recipe(flow, None)
        await self._insert(flow)
        await self._audit("flows.create", caller, f"flow:{name}", f"Duplicated flow {source['name']} as {name}", {"flowId": flow["id"], "from": source["id"]})
        await self._emit("flow:created", flow)
        return await self._view_of(flow)

    async def validate(self, caller: FlowsCaller, id_or_name: str, body: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.read)
        flow = await self._load(id_or_name)
        raw = (body or {}).get("definition")
        definition = flow["draft"] if raw is None else self._definition_of(raw)
        issues = self._issues_of(definition)
        return {"valid": is_valid(issues), "issues": [*issues, *await self._guard_issues(flow, definition)]}

    # -- versions and publishing ------------------------------------------------------------------------------------------

    async def check_publish(self, caller: FlowsCaller, id_or_name: str, body: Optional[dict[str, Any]] = None) -> Record:
        """What ``publish`` checks before it writes: the permission, a valid draft that differs from the published one, the permissions it lists, the subflow
        runners and the guards of other plugins.  Writes nothing."""
        self._require(caller, FlowsPermissions.publish)
        note = self._check_text((body or {}).get("note"), "note", 500)
        flow = await self._load(id_or_name)
        if self._is_code(flow):
            raise FlowsError.code_flow()
        issues = self._issues_of(flow["draft"])
        if not is_valid(issues):
            raise FlowsError.invalid_definition(issues)
        if not await self._changed_from_published(flow, flow["draft"]):
            raise FlowsError.nothing_to_publish()
        lacking = [p for p in flow["draft"].get("permissions") or [] if not caller.can(p)]
        if lacking:
            raise FlowsError.permission_escalation(lacking)
        await self._check_subflow_runners(caller, flow["draft"])
        await self._check_guards(caller, flow, flow["draft"])
        return {"flow": flow, "note": note, "issues": issues}

    async def published_definition(self, flow: Record) -> Optional[dict[str, Any]]:
        """The published version of a flow as a definition (``None`` before the first publication)."""
        if flow["publishedVersion"] is None:
            return None
        version = await self.store.get_version(flow["id"], flow["publishedVersion"])
        return version["definition"] if version else None

    async def publish(self, caller: FlowsCaller, id_or_name: str, body: Optional[dict[str, Any]] = None) -> Record:
        checked = await self.check_publish(caller, id_or_name, body)
        flow, note, issues = checked["flow"], checked["note"], checked["issues"]
        newest = (await self.store.list_versions(flow["id"], PageRequest(1, 1, 0)))["items"]
        version = max(newest[0]["version"] if newest else 0, flow["publishedVersion"] or 0) + 1
        now = self._now()
        await self.store.insert_version({"flowId": flow["id"], "version": version, "definition": copy.deepcopy(flow["draft"]), "note": note, "publishedAt": now, "publishedBy": self._actor(caller)})
        await self.store.set_flow_state(flow["id"], {"publishedVersion": version, "draftChanged": False, "trigger": trigger_of(flow["draft"]), "limits": limits_of(flow["draft"]),
                                                      "runners": runners_of(flow["draft"])}, now, self._actor(caller))
        await self._audit("flows.publish", caller, f"flow:{flow['name']}", f"Published version {version} of flow {flow['name']}", {"flowId": flow["id"], "version": version})
        # A new version may fix what the trigger refused: the stored error goes (not an edit of the flow)
        await self.store.clear_trigger_error([flow["id"]])
        await self._emit("flow:published", flow, version=version)
        return {"version": version, "issues": _dedupe_issues([*issues, *await self._guard_issues(flow, flow["draft"])])}

    async def scope_of(self, id_or_name: str, version: Optional[int] = None) -> Optional[dict[str, str]]:
        """What a flow belongs to (``{"plugin", "id"}``), or None: the site plugin's steps use it to keep a flow scoped to a site inside that site.
        A run of a published ``version`` is bound by the scope that version declares, not by the draft's (``version`` 0 or None: the flow's own)."""
        flow = await self.store.get_flow(id_or_name)
        if flow is None:
            return None
        if isinstance(version, int) and not isinstance(version, bool) and version > 0:
            found = await self.store.get_version(flow["id"], version)
            if found is not None:
                return scope_of(found["definition"])
        return flow.get("scope") or None

    async def disable_scope(self, scope: dict[str, str], by: str) -> int:
        """Disables every enabled flow of a scope (what a plugin does when the thing the flows belong to is deleted); the flows stay, so they can be moved
        or read.  A flow a definition source switches by its file (``enabledBySource``) is left alone.  Done by the plugin on its own account (``by`` names
        who asked); answers how many were disabled."""
        disabled = 0
        page = 1
        while True:
            rows = await self.store.list_flows(enabled=True, scope=scope, paging=PageRequest(page, 200, (page - 1) * 200))
            for row in rows["items"]:
                if row.get("enabledBySource"):
                    continue
                await self.store.set_flow_state(row["id"], {"enabled": False}, self._now(), by)
                await self._audit("flows.disable", SYSTEM_CALLER, f"flow:{row['name']}", f"Disabled flow {row['name']}: {scope['plugin']} {scope['id']} was deleted",
                                  {"flowId": row["id"], "scope": scope})
                await self._emit("flow:disabled", row)
                disabled += 1
            if page * 200 >= rows["total"]:
                return disabled
            page += 1

    async def set_enabled(self, caller: FlowsCaller, id_or_name: str, enabled: bool) -> Record:
        self._require(caller, FlowsPermissions.publish)
        flow = await self._load(id_or_name)
        if self._is_code(flow) and flow["enabledBySource"]:
            raise FlowsError.code_flow()
        if enabled and flow["publishedVersion"] is None:
            raise FlowsError.not_published()
        if enabled:
            published = await self.store.get_version(flow["id"], flow["publishedVersion"])
            await self._check_guards(caller, flow, published["definition"] if published else flow["draft"])
        now = self._now()
        await self.store.set_flow_state(flow["id"], {"enabled": enabled}, now, self._actor(caller))
        await self._audit("flows.enable" if enabled else "flows.disable", caller, f"flow:{flow['name']}", f"{'Enabled' if enabled else 'Disabled'} flow {flow['name']}", {"flowId": flow["id"]})
        await self._emit("flow:enabled" if enabled else "flow:disabled", flow)
        return {**_row(flow), "enabled": enabled, "updatedAt": now, "updatedBy": self._actor(caller)}

    async def versions(self, caller: FlowsCaller, id_or_name: str, query: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.read)
        flow = await self._load(id_or_name)
        return await self.store.list_versions(flow["id"], self._paging(query or {}))

    async def version(self, caller: FlowsCaller, id_or_name: str, version: Any) -> Record:
        self._require(caller, FlowsPermissions.read)
        flow = await self._load(id_or_name)
        found = await self.store.get_version(flow["id"], version) if isinstance(version, int) and not isinstance(version, bool) else None
        if found is None:
            raise FlowsError.not_found("version")
        return found

    async def restore(self, caller: FlowsCaller, id_or_name: str, version: Any) -> Record:
        self._require(caller, FlowsPermissions.edit)
        flow = await self._load(id_or_name)
        if self._is_code(flow):
            raise FlowsError.code_flow()
        found = await self.store.get_version(flow["id"], version) if isinstance(version, int) and not isinstance(version, bool) else None
        if found is None:
            raise FlowsError.not_found("version")
        draft = copy.deepcopy(found["definition"])
        self._check_secret_use(caller, draft, flow["draft"])
        unpublished = flow["publishedVersion"] is None
        nxt = {**flow, "draft": draft, "hasDraftChanges": await self._changed_from_published(flow, draft), "trigger": trigger_of(draft) if unpublished else flow["trigger"],
               "limits": limits_of(draft) if unpublished else flow["limits"], "runners": runners_of(draft) if unpublished else flow.get("runners"), "scope": scope_of(draft),
               "updatedAt": self._now(), "updatedBy": self._actor(caller)}
        nxt = _with_recipe(nxt, _recipe_kept(flow, draft))
        if not await self.store.update_flow(nxt, flow["draftRevision"]):
            current = await self.store.get_flow(flow["id"])
            raise FlowsError.conflict(current["draftRevision"] if current else flow["draftRevision"])
        await self._audit("flows.restore", caller, f"flow:{flow['name']}", f"Restored version {version} of flow {flow['name']} into the draft", {"flowId": flow["id"], "version": version})
        await self._emit("flow:updated", flow)
        return await self._view_of({**nxt, "draftRevision": flow["draftRevision"] + 1})

    # -- runs -------------------------------------------------------------------------------------------------------------

    async def start_run(self, id_or_name: str, body: Optional[dict[str, Any]] = None, caller: FlowsCaller = SYSTEM_CALLER, origin: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.run)
        body = body or {}
        origin = origin or {"kind": "manual"}
        flow = await self._load(id_or_name)
        draft_copy: Optional[dict[str, Any]] = None
        requested = body.get("version")
        if requested == "draft":
            self._require(caller, FlowsPermissions.edit)
            definition = flow["draft"]
            flow_version = 0
            draft_copy = copy.deepcopy(flow["draft"])
            # The draft runs with the permissions it declares: the caller must hold them all, as for publishing
            lacking = [p for p in flow["draft"].get("permissions") or [] if not caller.can(p)]
            if lacking:
                raise FlowsError.permission_escalation(lacking)
            await self._check_subflow_runners(caller, flow["draft"])
            await self._check_guards(caller, flow, flow["draft"])
        elif requested is not None:
            found = await self.store.get_version(flow["id"], requested) if isinstance(requested, int) and not isinstance(requested, bool) else None
            if found is None:
                raise FlowsError.not_found("version")
            definition, flow_version = found["definition"], found["version"]
            # A version other than the published one was not put live as it is: whoever starts it must be allowed to publish it (spec 19.2)
            if run_needs_publish_guard(found["version"], flow["publishedVersion"], False):
                await self._check_guards(caller, flow, definition)
        else:
            if flow["publishedVersion"] is None:
                raise FlowsError.not_published()
            found = await self.version_cache.get(flow["id"], flow["publishedVersion"])
            if found is None:
                raise FlowsError.not_published()
            definition, flow_version = found["definition"], found["version"]

        # Who may start it by hand: the runners of the latest published version, whatever version is run.  Triggers start runs by themselves and are not checked; a job, a custom action or a subflow
        # step is checked when it is saved (``may_run``), not here.
        if origin.get("templatedName") and flow.get("runners"):
            raise FlowsError(403, "permission_denied", f"{flow['name']} limits who may start it; name it without a template")
        checked_at_save = origin["kind"] == "flow" or origin.get("checkedAtSave") is True
        if not checked_at_save and not await self.can_run(caller, flow.get("runners")):
            raise FlowsError.not_runner()
        # A start from another run takes its input and trigger payload; the debug options are checked against the definition that runs
        from_data: Any = None
        if body.get("fromRun") is not None:
            if not isinstance(body["fromRun"], str) or not body["fromRun"]:
                raise FlowsError.invalid_request("fromRun must be a run id")
            self._require(caller, FlowsPermissions.read)
            source = await self.store.get_run(body["fromRun"])
            if source is None:
                raise FlowsError.not_found("run")
            if await self._data_hidden(caller, {"id": source["flowId"], "name": source["flowName"]}):
                raise FlowsError(403, "forbidden", "the data of that run is hidden from you")
            body = {**body, "input": source.get("input")}
            from_data = (source.get("trigger") or {}).get("data") if isinstance(source.get("trigger"), dict) else None
        debug = self._debug_options(caller, body, definition)
        if debug and requested != "draft" and run_needs_publish_guard(None, flow["publishedVersion"], True):
            # A debug run (pause, breakpoints, mocks that steer a step) is not the published version run as it is (spec 19.2)
            await self._check_guards(caller, flow, definition)
        trigger_node = next((n for n in definition["nodes"] if n["id"] == TRIGGER_NODE_ID), None)
        manual = trigger_node["config"] if trigger_node and trigger_node["type"] == "trigger.manual" and _is_object(trigger_node.get("config")) else None
        schema = manual.get("inputSchema") if manual else None
        run_input = {} if "input" not in body or body["input"] is None else whole_numbers(body["input"])
        if manual is not None and isinstance(manual.get("params"), list):
            # Parameters: the shared check, defaults applied, no value the list does not name
            try:
                run_input = whole_numbers(check_parameter_values(manual["params"], body.get("input")))
            except ParameterValuesError as err:
                raise FlowsError.invalid_input(err.field or None, str(err)) from None
        elif _is_object(schema):
            problem = check_input(schema, run_input)
            if problem:
                raise FlowsError.invalid_input(problem.get("field"), problem["message"])

        # A subflow is started once: the child of a step visit has the key <parent run>:<step>:<visit>, so a step that runs again (a lost lease, a crash
        # before it parked, a retry) finds the child it already made
        dedup_key = f"{origin['parent']['runId']}:{origin['parent']['nodeId']}:{origin['parent']['visit']}" if origin["kind"] == "flow" else None
        if dedup_key:
            existing = await self.store.run_id_of_dedup_key(dedup_key)
            if existing:
                return {"runId": existing}
        # The published version's limits are columns of the flow; another version or the draft brings its own
        limits = flow["limits"] if requested is None else limits_of(definition)
        unfinished = await self.store.unfinished_run_count(flow["id"])
        if body.get("test") is True:
            # A test run does not count against ``overlap`` (``maxQueued`` still holds: a test really does the work) and says so in its payload
            run_input = {**(run_input if _is_object(run_input) else {}), "test": True}
        elif limits["overlap"] == "skip" and unfinished >= limits["maxConcurrentRuns"]:
            raise FlowsError.flow_busy(f"the flow already has {unfinished} unfinished run(s) (overlap: skip)")
        if await self.store.queued_run_count(flow["id"]) >= limits["maxQueued"]:
            raise FlowsError.flow_busy(f"the flow has {limits['maxQueued']} queued runs (maxQueued)")

        by = {"userId": caller.user_id or "system", "userName": caller.user_name or caller.user_id or "system"}
        run: Record = {
            "id": str(uuid.uuid4()), "flowId": flow["id"], "flowName": flow["name"], "flowVersion": flow_version, "status": "queued", "error": None,
            "correlationId": origin["correlationId"] if origin["kind"] == "flow" else str(uuid.uuid4()), "hops": origin["hops"] if origin["kind"] == "flow" else 0, "cancelRequested": False, "startedBy": by, "createdAt": self._now(), "startedAt": None, "completedAt": None,
            "trigger": {"kind": origin["kind"], "input": run_input, "data": from_data if from_data is not None else run_input, "by": by,
                        **({"parent": origin["parent"], "wait": origin["wait"]} if origin["kind"] == "flow" else {})}, "input": run_input,
            "state": {"tokens": [{"id": str(uuid.uuid4()), "nodeId": TRIGGER_NODE_ID, "visit": 1, "attempt": 1}], "vars": copy.deepcopy(definition.get("variables") or {}),
                      "steps": {}, "visits": {}, "stepCount": 0, **({"debug": debug} if debug else {})},
            "output": None, "draftDefinition": draft_copy, "dedupKey": dedup_key, "wakeAt": None, "claimToken": None, "leaseUntil": None,
            **({"debug": True} if debug else {}),
        }
        if not await self.store.insert_run(run):
            existing = await self.store.run_id_of_dedup_key(dedup_key) if dedup_key else None
            if existing:
                return {"runId": existing}
            raise FlowsError.flow_busy("the run could not be made")
        which = " (draft)" if flow_version == 0 else f" (version {flow_version})"
        await self._audit("flows.run", caller, f"flow:{flow['name']}", f"Started a run of flow {flow['name']}{which}", {"flowId": flow["id"], "runId": run["id"], "version": flow_version})
        if self.on_run_queued:
            self.on_run_queued()
        return {"runId": run["id"]}

    def _debug_options(self, caller: FlowsCaller, body: dict[str, Any], definition: dict[str, Any]) -> Optional[Record]:
        """Checks the debug options of a start (23.3) and builds the state of a debug run; None for an ordinary run."""
        wants = any(k in body and body[k] is not None for k in ("pause", "breakpoints", "mocks"))
        if body.get("debug") is not True:
            if wants:
                raise FlowsError.invalid_request("pause, breakpoints and mocks need debug: true")
            return None
        self._require(caller, FlowsPermissions.edit)
        pause = body.get("pause")
        if pause is not None and pause not in ("first", "each"):
            raise FlowsError.invalid_request("pause must be 'first' or 'each'")
        return {**({"pause": pause} if pause else {}), "breakpoints": self._check_breakpoints(body.get("breakpoints"), definition), "mocks": self._check_mocks(body.get("mocks"), definition)}

    @staticmethod
    def _check_breakpoints(value: Any, definition: dict[str, Any]) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(b, str) for b in value):
            raise FlowsError.invalid_request("breakpoints must be a list of step ids")
        unknown = [b for b in value if not any(n["id"] == b for n in definition["nodes"])]
        if unknown:
            raise FlowsError.invalid_request(f"no step {', '.join(unknown)} in the flow")
        return list(dict.fromkeys(value))

    def _check_mocks(self, value: Any, definition: dict[str, Any]) -> Record:
        if value is None:
            return {}
        if not _is_object(value):
            raise FlowsError.invalid_request("mocks must be an object of step id to { port, output }")
        out: Record = {}
        for node_id, mock in value.items():
            node = next((n for n in definition["nodes"] if n["id"] == node_id), None)
            if node is None:
                raise FlowsError.invalid_request(f"no step {node_id} in the flow")
            if node["type"].startswith("trigger.") or node["type"] in ("control.end", "control.fail"):
                raise FlowsError.invalid_request(f"{node_id} ({node['type']}) cannot be mocked")
            m = mock if _is_object(mock) else None
            port = m["port"] if m and isinstance(m.get("port"), str) else "out"
            ports = self.registry.node_ports(node["type"], node.get("config") if _is_object(node.get("config")) else {})
            if port not in ports:
                raise FlowsError.invalid_request(f"{node_id} has no port {port} (it has {', '.join(ports)})")
            out[node_id] = {"port": port, **({"output": m["output"]} if m is not None and "output" in m else {})}
        return out

    async def debug_action(self, caller: FlowsCaller, run_id: str, body: dict[str, Any]) -> Record:
        """The debugger's answer to a paused run (23.3): ``step``, ``continue`` or ``stop``, with the breakpoints and mocks that replace the run's."""
        self._require(caller, FlowsPermissions.run)
        self._require(caller, FlowsPermissions.edit)
        run = await self._load_run(run_id)
        if run.get("debug") is not True:
            raise FlowsError.not_debug()
        tok = run["state"]["tokens"][0] if run["state"]["tokens"] else None
        if run["status"] != "waiting" or not tok or not tok.get("pause"):
            raise FlowsError.not_paused()
        action = body.get("action")
        if action not in ("step", "continue", "stop"):
            raise FlowsError.invalid_request("action must be 'step', 'continue' or 'stop'")
        definition = run.get("draftDefinition")
        if definition is None:
            version = await self.store.get_version(run["flowId"], run["flowVersion"])
            definition = version["definition"] if version else {"schema": 1, "nodes": [], "edges": []}
        breakpoints = None if body.get("breakpoints") is None else self._check_breakpoints(body["breakpoints"], definition)
        mocks = None if body.get("mocks") is None else self._check_mocks(body["mocks"], definition)
        if mocks:
            flow = await self.store.get_flow(run["flowId"])
            if flow is not None:
                await self._check_guards(caller, flow, definition)
        outcome = await self.store.signal_run(run_id, tok["nodeId"], tok["visit"], {"port": "out", "output": {"action": action, **({"breakpoints": breakpoints} if breakpoints is not None else {}),
                                                                                                          **({"mocks": mocks} if mocks is not None else {})}}, self._now())
        if outcome == "not_waiting":
            raise FlowsError.not_paused()
        await self._audit("flows.run.debug", caller, f"flow:{run['flowName']}", f"Debugger {action} on run {run_id} of flow {run['flowName']}", {"flowId": run["flowId"], "runId": run_id, "action": action})
        if self.on_run_queued:
            self.on_run_queued()
        return {"runId": run_id, "action": action}

    async def runs(self, caller: FlowsCaller, query: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.read)
        query = query or {}
        paging = self._paging(query)
        flow_id: Optional[str] = None
        if isinstance(query.get("flow"), str) and query["flow"]:
            # A value that names no flow is used as a flow id: the runs of a deleted flow, or an empty page
            found = await self.store.get_flow(query["flow"])
            flow_id = found["id"] if found else query["flow"]
        status: Any = None
        if isinstance(query.get("status"), str) and query["status"]:
            statuses = query["status"].split(",")
            known = [*ACTIVE_RUN_STATUSES, *FINISHED_RUN_STATUSES]
            if any(s not in known for s in statuses):
                raise FlowsError.invalid_field("status", f"status must be one of {', '.join(known)}")
            status = statuses[0] if len(statuses) == 1 else statuses

        def moment(name: str) -> Optional[str]:
            raw = query.get(name)
            if raw in (None, ""):
                return None
            try:
                if not isinstance(raw, str):
                    raise ValueError
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                return iso_utc(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))
            except ValueError:
                raise FlowsError.invalid_field(name, f"{name} must be an ISO date and time") from None

        kinds = [k for k in query["waitingFor"].split(",")] if isinstance(query.get("waitingFor"), str) and query["waitingFor"] else []
        if any(k not in WAIT_KINDS for k in kinds):
            raise FlowsError.invalid_field("waitingFor", f"waitingFor must be some of {', '.join(WAIT_KINDS)}")
        waiting_before: Optional[str] = None
        if isinstance(query.get("waitingOver"), str) and query["waitingOver"]:
            ms = parse_duration(query["waitingOver"])
            if ms is None:
                raise FlowsError.invalid_field("waitingOver", "waitingOver must be a duration such as 30m, 1h or 2d")
            waiting_before = iso_utc(self.clock() - timedelta(milliseconds=ms))
        debug_filter = True if query.get("debug") in ("true", True) else False if query.get("debug") in ("false", False) else None
        if query.get("sort") not in (None, "", "waiting"):
            raise FlowsError.invalid_field("sort", "sort must be waiting")
        # ``queue`` and ``worker`` are read from the queued runs inside the query, so ``total`` is right for paging
        result = await self.store.list_runs(flow_id=flow_id, status=status, from_=moment("from"), to=moment("to"), paging=paging, waiting_for=kinds or None,
                                            worker_before=iso_utc(self.clock() - timedelta(milliseconds=WORKER_WAIT_MS)), waiting_before=waiting_before, debug=debug_filter,
                                            sort="waiting" if query.get("sort") == "waiting" else None)
        queued_flows = list({r["flowId"] for r in result["items"] if r["status"] == "queued"})
        active = await self.store.active_run_counts(queued_flows) if queued_flows else {}
        limits: dict[str, float] = {}
        for fid in queued_flows:
            # A flow with no active run has a free slot whatever its limit: its definition is not read
            flow = await self.store.get_flow(fid) if active.get(fid, 0) > 0 else None
            limits[fid] = flow["limits"]["maxConcurrentRuns"] if flow else float("inf")
        items = []
        memo: dict[str, bool] = {}
        for r in result["items"]:
            waiting = await waiting_for(r, self.store, self.clock, active, lambda fid: limits.get(fid, float("inf")))
            row = {**r, **({"waitingFor": waiting} if waiting else {})}
            items.append(hide_list_row(row) if await self._data_hidden(caller, {"id": r["flowId"], "name": r["flowName"]}, memo) else row)
        return {"items": items, "total": result["total"]}

    async def stats(self, caller: FlowsCaller, query: Optional[dict[str, Any]] = None) -> Record:
        """``GET /flows/stats`` (contract 25.1): computed from the stored runs when asked."""
        self._require(caller, FlowsPermissions.read)
        raw = (query or {}).get("range")
        raw = DEFAULT_STATS_RANGE if raw is None or raw == "" else raw
        if not isinstance(raw, str) or raw not in STATS_RANGES:
            raise FlowsError.invalid_field("range", f"range must be one of {', '.join(STATS_RANGES)}")
        cache = self.cache
        if cache is None:
            stats = await flow_stats(self.store, raw, self.clock())
            return await self._stats_for(caller, stats)
        # The answer does not depend on the caller (only ``flows:read``, checked above): one computation per range for 10 seconds, whichever copy and viewer
        # asks; its ``to`` and buckets are those of the computation that is kept.  Nothing invalidates it: the time is the bound (contract 35.5).
        stats = await cache.get_or_create(f"stats:{raw}", lambda: flow_stats(self.store, raw, self.clock()), QdCacheOptions(ttl=FLOW_STATS_CACHE_SECONDS, tags=["stats"], factory_timeout=FLOW_STATS_FACTORY_SECONDS, lock_seconds=FLOW_STATS_FACTORY_SECONDS + 30))
        return await self._stats_for(caller, stats)

    async def _stats_for(self, caller: FlowsCaller, stats: Record) -> Record:
        """The text of the last error of a flow may hold what its run read: left out for a caller a guard keeps from that data (with or without a cache)."""
        if self.guards is None:
            return stats
        memo: dict[str, bool] = {}
        failing = [({**f, "lastError": None} if await self._data_hidden(caller, {"id": f["flowId"], "name": f["flowName"]}, memo) else f) for f in stats["failing"]]
        return {**stats, "failing": failing}

    async def _load_run(self, run_id: str) -> Record:
        run = await self.store.get_run(run_id)
        if run is None:
            raise FlowsError.not_found("run")
        return run

    async def run(self, caller: FlowsCaller, run_id: str) -> Record:
        self._require(caller, FlowsPermissions.read)
        run = await self._load_run(run_id)
        draft = run.pop("draftDefinition", None)
        run.pop("claimToken", None)
        run.pop("leaseUntil", None)
        definition = draft
        if definition is None:
            version = await self.version_cache.get(run["flowId"], run["flowVersion"])
            definition = version["definition"] if version else None
        active = await self.store.active_run_counts([run["flowId"]]) if run["status"] == "queued" else None
        flow = await self.store.get_flow(run["flowId"]) if active and active.get(run["flowId"], 0) > 0 else None
        limit = flow["limits"]["maxConcurrentRuns"] if flow else float("inf")
        waiting = await waiting_for(run, self.store, self.clock, active, lambda _fid: limit, with_child=True)
        view = {**run, "debug": run.get("debug") is True, "definition": definition, **({"waitingFor": waiting} if waiting else {})}
        return hide_run(view) if await self._data_hidden(caller, {"id": run["flowId"], "name": run["flowName"]}) else view

    async def explain_run(self, caller: FlowsCaller, run_id: str) -> Record:
        """Why a run failed or where it is stuck (23.4, ``flows_run_explain``): status, what it waits for, the failing step with its error and rendered input, and
        the trace of a debug run."""
        run = await self.run(caller, run_id)
        rows: list[Record] = []
        for page in range(1, 11):
            chunk = await self.store.list_steps(run_id, PageRequest(page, 100, (page - 1) * 100))
            rows.extend(chunk["items"])
            if page * 100 >= chunk["total"]:
                break
        failing = next((r for r in reversed(rows) if r["status"] in ("failed", "timed_out")), None)
        if failing is None and (run.get("error") or {}).get("nodeId"):
            failing = next((r for r in reversed(rows) if r["nodeId"] == run["error"]["nodeId"]), None)
        return {
            "runId": run["id"], "flow": run["flowName"], "version": run["flowVersion"], "status": run["status"], "debug": run.get("debug") is True,
            **({"waitingFor": run["waitingFor"]} if run.get("waitingFor") else {}), **({"error": run["error"]} if run.get("error") else {}),
            **({"dataHidden": True} if run.get("dataHidden") else {}),
            **(({"failingStep": {"nodeId": failing["nodeId"], "type": failing["type"], "status": failing["status"], "attempt": failing["attempt"],
                                 "error": {"code": failing["error"]["code"], "message": "[hidden]"} if failing["error"] else None}} if run.get("dataHidden") else
                {"failingStep": {"nodeId": failing["nodeId"], "type": failing["type"], "status": failing["status"], "attempt": failing["attempt"], "error": failing["error"],
                                 "input": failing["input"], "output": failing["output"]}}) if failing else {}),
            "steps": [{"nodeId": r["nodeId"], "visit": r["visit"], "status": r["status"], "port": r["port"], **({"trace": r["trace"]} if r.get("trace") and not run.get("dataHidden") else {})} for r in rows],
        }

    async def steps(self, caller: FlowsCaller, run_id: str, query: Optional[dict[str, Any]] = None) -> Record:
        self._require(caller, FlowsPermissions.read)
        run = await self._load_run(run_id)
        page = await self.store.list_steps(run_id, self._paging(query or {}))
        if not await self._data_hidden(caller, {"id": run["flowId"], "name": run["flowName"]}):
            return page
        return {**page, "items": [hide_step(r) for r in page["items"]], "dataHidden": True}

    async def cancel(self, caller: FlowsCaller, run_id: str) -> Record:
        self._require(caller, FlowsPermissions.run)
        run = await self._load_run(run_id)
        if not await self.store.request_cancel(run_id):
            raise FlowsError.not_cancellable()
        await self._audit("flows.run.cancel", caller, f"flow:{run['flowName']}", f"Cancelled run {run_id} of flow {run['flowName']}", {"flowId": run["flowId"], "runId": run_id})
        if self.on_run_queued:
            self.on_run_queued()
        return {"runId": run_id, "cancelRequested": True}

    async def signal(self, run_id: str, node_id: str, visit: int, result: dict[str, Any]) -> bool:
        """Delivers a result to a run that waits for a signal at ``node_id`` and ``visit`` (a step that answered ``FlowStepWait(signal=True)``): the run is due
        at once and the node completes by ``result["port"]``.  For plugins and the tasks of people, not an API route.  False when the run is not parked there
        (finished, cancelled, already signalled, another visit); True when it was delivered, or kept for the step to take as it parks (the store hands it over in the
        write that parks the run)."""
        outcome = await self.store.signal_run(run_id, node_id, visit, result, self._now())
        if outcome == "delivered" and self.on_run_queued:
            self.on_run_queued()
        return outcome != "not_waiting"

    async def retry(self, caller: FlowsCaller, run_id: str) -> Record:
        self._require(caller, FlowsPermissions.run)
        run = await self._load_run(run_id)
        if run["status"] not in ("failed", "timed_out"):
            raise FlowsError.not_retryable()
        owner = await self.store.get_flow(run["flowId"])
        if owner and not await self.can_run(caller, owner.get("runners")):
            raise FlowsError.not_runner()
        failed = next(iter(reversed(await self.store.steps_with_status(run_id, ["failed"]))), None)
        tokens = run["state"]["tokens"]
        node_id = (run.get("error") or {}).get("nodeId") or (tokens[0]["nodeId"] if tokens else None) or (failed["nodeId"] if failed else None)
        if not node_id:
            raise FlowsError.not_retryable()
        state = copy.deepcopy(run["state"])
        state["steps"].pop(node_id, None)
        state["tokens"] = [{"id": str(uuid.uuid4()), "nodeId": node_id, "visit": run["state"]["visits"].get(node_id, 0) + 1, "attempt": 1}]
        if await self.store.retry_run(run_id, state) is None:
            raise FlowsError.not_retryable()
        await self._audit("flows.run.retry", caller, f"flow:{run['flowName']}", f"Retried run {run_id} of flow {run['flowName']} from {node_id}", {"flowId": run["flowId"], "runId": run_id, "nodeId": node_id})
        if self.on_run_queued:
            self.on_run_queued()
        return {"runId": run_id}

    async def prune_runs(self, caller: FlowsCaller, older_than_ms: float) -> Record:
        """Deletes finished runs older than ``older_than_ms`` (``flows runs prune``); returns how many."""
        self._require(caller, FlowsPermissions.admin)
        if not is_number(older_than_ms) or older_than_ms < 60_000:
            raise FlowsError.invalid_field("older", "older must be a duration of at least 1m")
        from datetime import timedelta

        before = iso_utc(self.clock() - timedelta(milliseconds=older_than_ms))
        removed = await self.store.prune_runs(before)
        await self._audit("flows.runs.prune", caller, "flows", f"Pruned {removed} finished run(s) older than {before}", {"removed": removed, "before": before})
        return {"removed": removed}

    async def wait_for_run(self, caller: FlowsCaller, run_id: str, timeout_ms: Optional[float] = None, abort: Any = None, poll_ms: float = 200,
                           sleep: Optional[Callable[[float], Awaitable[None]]] = None) -> Record:
        """Waits until a run is finished, polling the store; answers the run as :meth:`run` shows it.  Gives up with the run as it is
        after ``timeout_ms`` (default the setting ``maxRunSeconds``) or when ``abort`` (an ``asyncio.Event``) is set."""
        import asyncio
        import time

        limit = time.monotonic() + (timeout_ms if timeout_ms is not None else self.settings.get("maxRunSeconds", 86_400) * 1000) / 1000
        pause = sleep or asyncio.sleep
        while True:
            run = await self.run(caller, run_id)
            if run["status"] in FINISHED_RUN_STATUSES or (abort is not None and abort.is_set()) or time.monotonic() >= limit:
                return run
            await pause(poll_ms / 1000)

    # -- YAML ---------------------------------------------------------------------------------------------------------------

    def _read_yaml(self, yaml_text: Any, defaults: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if not isinstance(yaml_text, str):
            raise FlowsError.invalid_field("yaml", "yaml must be text")
        from .flow_yaml import read_flow_yaml

        return read_flow_yaml(yaml_text, self.registry, {
            "has_permission": lambda n: bool(self.permissions.has(n)), "command_permissions": self.command_permissions, "reserved_event_type": self.reserved_event_type, "event_trigger": self.event_trigger, "defaults": defaults,
            "cache_namespaces": lambda: list(self.settings.get("cacheNamespaces") or []),
        })

    async def yaml_check(self, caller: FlowsCaller, body: dict[str, Any]) -> Record:
        """The reader's result for a text: the flows it gives and the problems with line and column.  Writes nothing."""
        self._require(caller, FlowsPermissions.read)
        raw = body.get("defaults")
        defaults = ({"name": raw["name"] if isinstance(raw.get("name"), str) else None, "title": raw["title"] if isinstance(raw.get("title"), str) else None}
                    if _is_object(raw) else None)
        read = self._read_yaml(body.get("yaml"), defaults)
        # Each flow's warnings carry the guards' too: the stored flow of that name when there is one (so the membership is judged), else only what needs no id
        flows = []
        for flow in read["flows"]:
            stored = await self.store.get_flow(flow["name"])
            guard = await self._guard_issues(stored, flow["definition"])
            flows.append({**flow, "issues": _dedupe_issues([*(flow.get("issues") or []), *guard])})
        return {**read, "flows": flows}

    async def to_yaml(self, caller: FlowsCaller, body: dict[str, Any]) -> Record:
        """YAML text of the given flows (``ids``: stored flows, by id or name) or of one definition given in the body."""
        from .flow_yaml import write_flow_yaml

        self._require(caller, FlowsPermissions.read)
        if body.get("ids") is not None:
            ids = body["ids"]
            if not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids):
                raise FlowsError.invalid_field("ids", "ids must be a list of flow ids or names")
            flows = []
            for flow_id in ids:
                flow = await self._load(flow_id)
                flows.append({"name": flow["name"], "title": flow["title"], "description": flow.get("description"), "enabled": flow["enabled"], "definition": flow["draft"]})
            return {"yaml": write_flow_yaml(flows, self.registry)}
        definition = self._definition_of(body.get("definition"))
        name = body["name"] if isinstance(body.get("name"), str) and body["name"] else "flow"
        title = body["title"] if isinstance(body.get("title"), str) and body["title"] else name
        flow: Record = {"name": name, "title": title, "definition": definition}
        if isinstance(body.get("description"), str):
            flow["description"] = body["description"]
        if isinstance(body.get("enabled"), bool):
            flow["enabled"] = body["enabled"]
        return {"yaml": write_flow_yaml([flow], self.registry)}

    async def import_yaml(self, caller: FlowsCaller, body: dict[str, Any]) -> Record:
        """Imports every flow of a text, or none: the text is read (any problem is 400 ``invalid_yaml`` with ``errors``), the names are
        checked against the store, then the flows are written as drafts (disabled; ``enabled: true`` publishes and enables them, with the
        publisher's permission check).  ``overwrite`` replaces the draft of an existing flow of the Console; a flow of a file or of code is
        never overwritten."""
        self._require(caller, FlowsPermissions.edit)
        overwrite = body.get("overwrite") is True
        if body.get("overwrite") is not None and not isinstance(body["overwrite"], bool):
            raise FlowsError.invalid_field("overwrite", "overwrite must be true or false")
        read = self._read_yaml(body.get("yaml"))
        if read["errors"]:
            raise FlowsError.invalid_yaml(read["errors"])
        if not read["flows"]:
            raise FlowsError.invalid_field("yaml", "the text holds no flow")
        seen: set[str] = set()
        existing: dict[str, Record] = {}
        for flow in read["flows"]:
            if flow["name"] in seen:
                raise FlowsError.name_taken(flow["name"])
            seen.add(flow["name"])
            found = await self.store.get_flow(flow["name"])
            if found is not None:
                if self._is_code(found):
                    raise FlowsError.code_flow()
                if not overwrite:
                    raise FlowsError.name_taken(flow["name"])
                existing[flow["name"]] = found
        publishing = [f for f in read["flows"] if f.get("enabled") is True]
        if publishing:
            self._require(caller, FlowsPermissions.publish)
            for flow in publishing:
                lacking = [p for p in flow["definition"].get("permissions") or [] if not caller.can(p)]
                if lacking:
                    raise FlowsError.permission_escalation(lacking)
        result: list[Record] = []
        for flow in read["flows"]:
            before = existing.get(flow["name"])
            if before is not None:
                view = await self.save_draft(caller, before["id"], {"title": flow["title"], "description": flow.get("description") or "", "definition": flow["definition"],
                                                                     "expectedRevision": before["draftRevision"]}, audit=False)
            else:
                view = await self.create(caller, {"name": flow["name"], "title": flow["title"], "description": flow.get("description"), "definition": flow["definition"]}, audit=False)
            if flow.get("enabled") is True:
                try:
                    await self.publish(caller, view["id"], {"note": "Imported from YAML"})
                except FlowsError as err:
                    # an overwrite that changed nothing has nothing new to publish
                    if err.code != "nothing_to_publish":
                        raise
                await self.set_enabled(caller, view["id"], True)
            await self._audit("flows.import", caller, f"flow:{flow['name']}", f"{'Replaced the draft of' if before else 'Imported'} flow {flow['name']} from YAML",
                              {"flowId": view["id"], "overwrite": before is not None})
            result.append({"id": view["id"], "name": flow["name"], "created": before is None, "issues": view["issues"]})
        return {"flows": result}

    # -- definition sources -------------------------------------------------------------------------------------------------

    def set_sources(self, port: Any) -> None:
        """What the sources part of the service needs of the definition sources (``list()`` and ``async reload(id)``; set by the plugin)."""
        self._sources_port = port

    def list_sources(self, caller: FlowsCaller) -> list[Record]:
        """The definition sources with their state (flows:admin)."""
        self._require(caller, FlowsPermissions.admin)
        return self._sources_port.list() if self._sources_port is not None else []

    async def reload_source(self, caller: FlowsCaller, source_id: str) -> Record:
        self._require(caller, FlowsPermissions.admin)
        if self._sources_port is None:
            raise FlowsError.not_found("source")
        info = await self._sources_port.reload(source_id)
        await self._audit("flows.source.reload", caller, f"flows-source:{source_id}", f"Reloaded the flow definition source {source_id}", {"source": source_id})
        return info

    def read_source_text(self, text: str) -> dict[str, Any]:
        """Reads source text like the API does (the permission catalog and command permissions count as warnings)."""
        return self._read_yaml(text)

    async def find_for_source(self, name: str) -> Optional[Record]:
        """A flow by name, for a source's conflict checks (no permission: sources are the system)."""
        flow = await self.store.get_flow(name)
        return {"origin": flow["origin"], "originSource": flow["originSource"], "missing": flow["missing"]} if flow else None

    async def source_flow_names(self, source: str) -> list[str]:
        """The names of the code flows a source owns (also those it no longer lists)."""
        names: list[str] = []
        page = 1
        while True:
            rows = await self.store.list_flows(origin=source, paging=PageRequest.of(page, 200))
            names += [r["name"] for r in rows["items"] if r["origin"] == "code" and r["originSource"] == source]
            if len(rows["items"]) < 200:
                return names
            page += 1

    async def orphaned_source_flows(self, known: Callable[[str], bool]) -> list[dict[str, str]]:
        """Code flows whose source is not one of ``known`` and which are not yet marked missing (a source taken out of the configuration)."""
        found: list[dict[str, str]] = []
        page = 1
        while True:
            rows = await self.store.list_flows(origin="code", paging=PageRequest.of(page, 200))
            found += [{"name": r["name"], "originSource": r["originSource"]} for r in rows["items"]
                      if r["origin"] == "code" and not r["missing"] and r["originSource"] and not known(r["originSource"])]
            if len(rows["items"]) < 200:
                return found
            page += 1

    async def apply_source_flow(self, name: str, title: str, description: str, definition: Any, hash: str, source: str, detail: Optional[str],  # noqa: A002
                                enabled: Optional[bool] = None) -> str:
        """Creates or updates the code flow of a source (applied with the source's trust: no permission or escalation checks).  A changed
        content hash publishes a new version (note ``from <detail>``), an unchanged one does nothing, a missing one that came back is
        restored.  ``enabled`` follows the document when it has the key (then the Console may not change it), else a new flow is enabled
        and an existing one keeps its state.  Answers ``created``, ``updated``, ``restored`` or ``unchanged``."""
        canonical = self._definition_of(definition)
        existing = await self.store.get_flow(name)
        if existing is not None and existing["origin"] != "code":
            raise FlowsError.name_taken(name)
        now = self._now()
        by = "system"
        enabled_by_source = enabled is not None
        note = f"from {detail if detail is not None else 'code'}"
        if existing is None:
            on = True if enabled is None else enabled
            flow: Record = {
                "id": str(uuid.uuid4()), "name": name, "title": title, "description": description, "enabled": on, "publishedVersion": 1, "hasDraftChanges": False,
                "trigger": trigger_of(canonical), "limits": limits_of(canonical), "scope": scope_of(canonical), "origin": "code", "originSource": source, "originDetail": detail, "contentHash": hash,
                "missing": False, "enabledBySource": enabled_by_source, "lastRun": None, "createdAt": now, "createdBy": by, "updatedAt": now, "updatedBy": by,
                "draft": canonical, "draftRevision": 1,
            }
            await self._insert(flow)
            await self.store.insert_version({"flowId": flow["id"], "version": 1, "definition": copy.deepcopy(canonical), "note": note, "publishedAt": now, "publishedBy": by})
            await self._emit("flow:created", flow)
            await self._emit("flow:published", flow, version=1)
            if on:
                await self._emit("flow:enabled", flow)
            return "created"
        restoring = bool(existing["missing"])
        on = enabled if enabled is not None else (True if restoring else existing["enabled"])
        same_detail = existing["originSource"] == source and existing["originDetail"] == detail
        if existing["contentHash"] == hash and not restoring and same_detail:
            return "unchanged"
        version = existing["publishedVersion"]
        if existing["contentHash"] != hash or existing["publishedVersion"] is None:
            nxt = {**existing, "title": title, "description": description, "draft": canonical, "hasDraftChanges": False, "updatedAt": now, "updatedBy": by}
            if not await self.store.update_flow(nxt, existing["draftRevision"]):
                current = await self.store.get_flow(existing["id"])
                raise FlowsError.conflict(current["draftRevision"] if current else existing["draftRevision"])
            newest = (await self.store.list_versions(existing["id"], PageRequest(1, 1, 0)))["items"]
            version = max(newest[0]["version"] if newest else 0, existing["publishedVersion"] or 0) + 1
            await self.store.insert_version({"flowId": existing["id"], "version": version, "definition": copy.deepcopy(canonical), "note": note, "publishedAt": now, "publishedBy": by})
        await self.store.set_flow_state(
            existing["id"], {"publishedVersion": version, "draftChanged": False, "trigger": trigger_of(canonical), "limits": limits_of(canonical), "scope": scope_of(canonical), "contentHash": hash,
                             "origin": "code", "originSource": source, "originDetail": detail, "missing": False, "enabledBySource": enabled_by_source, "enabled": on},
            now, by)
        if version != existing["publishedVersion"]:
            await self._emit("flow:published", existing, version=version)
        if on != existing["enabled"]:
            await self._emit("flow:enabled" if on else "flow:disabled", existing)
        return "restored" if restoring else "updated"

    async def mark_source_flows_missing(self, source: str, names: list[str]) -> None:
        """A flow a source no longer has: disabled and marked ``missing``; its versions and runs stay."""
        now = self._now()
        for name in names:
            flow = await self.store.get_flow(name)
            if flow is None or flow["origin"] != "code" or flow["originSource"] != source or flow["missing"]:
                continue
            await self.store.set_flow_state(flow["id"], {"missing": True, "enabled": False}, now, "system")
            if flow["enabled"]:
                await self._emit("flow:disabled", flow)

    async def seed_flow(self, name: str, title: str, description: str, definition: Any, source: str, detail: Optional[str], enabled: Optional[bool] = None) -> bool:
        """Imports a flow of a ``seed`` source once as a normal editable flow (origin ``ui``, the source kept for information).  ``False``
        when the name exists.  A document that marks the flow enabled has it published and enabled."""
        existing = await self.store.get_flow(name)
        if existing is not None:
            # a code flow of this very source that the source gave up (its mode changed from code to seed): it becomes an editable flow
            if existing["origin"] != "code" or existing["originSource"] != source or not existing["missing"]:
                return False
            await self.store.set_flow_state(existing["id"], {"origin": "ui", "missing": False, "enabledBySource": False, "contentHash": None, "originDetail": detail},
                                            self._now(), "system")
            return True
        view = await self.create(SYSTEM_CALLER, {"name": name, "title": title, "description": description, "definition": definition}, audit=False)
        await self.store.set_flow_state(view["id"], {"originSource": source, "originDetail": detail}, self._now(), "system")
        if enabled is True:
            await self.publish(SYSTEM_CALLER, view["id"], {"note": f"from {detail if detail is not None else 'code'}"})
            await self.set_enabled(SYSTEM_CALLER, view["id"], True)
        return True

    # -- steps as jobs and other plugins use them -------------------------------------------------------------------------

    def check_expression(self, expression: str) -> Optional[str]:
        """The problem of an expression's text, or ``None`` when it parses."""
        err = check_expression_text(expression)
        return err.message if err else None

    def check_http_target(self, url: str) -> Optional[str]:
        """Whether the HTTP step may call this address now: ``None``, or why not (an ``https`` literal whose host passes ``httpAllowedHosts``).  The step checks again
        when it runs.  What a plugin that makes flows from a recipe asks before it keeps an address."""
        from urllib.parse import urlsplit

        try:
            parts = urlsplit(url)
            host = parts.hostname
            parts.port  # noqa: B018 - a bad port is an invalid address, as for a URL parser
        except ValueError:
            return "the address is not valid"
        if not parts.scheme or not host:
            return "the address is not valid"
        if parts.scheme.lower() != "https":
            return "the address must start with https://"
        allowed = list(self.settings.get("httpAllowedHosts") or [])
        return f"the host {host} is not one this server may call" if allowed and not host_allowed(host, allowed) else None

    def step_kind(self, step_type: str) -> Optional[dict[str, Any]]:
        """A step type of the registry as a job sees it: ``None`` for an unknown type."""
        entry = next((e for e in self.registry.catalog() if e["type"] == step_type), None)
        if entry is None:
            return None
        return {"title": entry["title"], "available": entry["available"], "ports": list(entry["ports"]), "requiredPermissions": list(entry["requiredPermissions"]), "configSchema": entry["configSchema"]}

    def secret_scope(self) -> dict[str, Any]:
        """The secrets a template may read and the function that masks them in text (a job run keeps its own scope): ``{secrets, mask}``."""
        masker = SecretMasker()
        return {"secrets": masker.reader(self.secrets), "mask": masker.text}

    def matches(self, expression: str, context: Any) -> bool:
        """Whether an expression is true over ``context`` (a job's event filter)."""
        from qodalis_server_abstractions.expressions import evaluate, is_truthy

        return is_truthy(evaluate(expression, context, self.clock))

    def check_step_config(self, step_type: str, config: dict[str, Any]) -> list[dict[str, str]]:
        """The problems of a step type's settings as written (a text with ``{{ }}`` is a template and is not checked until it is rendered)."""
        step = self.registry.get(step_type)
        if step is None:
            return []
        return [{"field": i.get("field") or "", "message": i["message"]} for i in check_config(step.config_schema, config) if i.get("severity") == "error"]

    async def run_step(self, step_type: str, config: dict[str, Any], caller: dict[str, Any], signal: Any = None, idempotency_key: Optional[str] = None,
                       label: Optional[str] = None, run_id: Optional[str] = None) -> Record:
        """Runs one step type once, outside any flow, as ``caller`` (a job's identity: ``userId``, ``userName``, ``permissions``): the type
        must be available and have the port ``out`` only, the caller must hold its permissions, the settings are checked.  Answers
        ``{output}``; a failing step raises its :class:`FlowStepError`."""
        import asyncio

        step = self.registry.get(step_type)
        if step is None or not self.registry.is_available(step_type):
            raise FlowStepError("step_unavailable", f"the step type {step_type} is not available")
        ports = step.ports(config) if callable(step.ports) else step.ports
        if step.execute is None or re.match(r"(trigger|control)\.", step_type) or "out" not in ports or any(p not in ("out", "error") for p in ports):
            raise FlowStepError("config_error", f"{step_type} cannot run as a job (a job runs actions: the port out, and error)")
        held = caller.get("permissions") or []
        missing = [p for p in step.required_permissions or [] if not has_qd_permission(held, p)]
        if missing:
            raise FlowStepError("permission_denied", f"missing permission: {', '.join(missing)}")
        # The settings are rendered by now: what a template produced is data
        problems = [i for i in check_rendered_config(step.config_schema, config) if i.get("severity") == "error"]
        if problems:
            raise FlowStepError("config_error", problems[0]["message"])
        name = caller.get("userName") or caller.get("userId") or "job"
        ident = run_id or label or name
        masker = SecretMasker()
        ctx = FlowStepContext(
            config=config, context=FlowContext(trigger={"kind": "job", "id": name}, steps={}, vars={}, run={"id": ident, "correlationId": ident}, flow={"id": name, "name": name, "version": 0},
                                               secrets=masker.reader(self.secrets)),
            idempotency_key=idempotency_key or f"{name}:{uuid.uuid4()}", cancellation_event=signal or asyncio.Event(),
            caller=QdCaller(user_id=caller.get("userId") or name, user_name=name, permissions=list(held)), logger=self.logger or _NoLogger(),
            now=lambda: self.clock(), flow={"id": name, "name": name, "version": 0}, run_id=ident, node_id=step_type,
        )
        try:
            result = await step.execute(ctx)
        except FlowStepError as err:
            # What a secret rendered into is masked before the failure reaches a log
            raise FlowStepError(err.code, masker.text(err.message), None if err.output is None else masker.value(err.output)) from None
        if isinstance(result, FlowStepPort):
            return {"output": masker.value(result.output)}
        raise FlowStepError("config_error", f"{step_type} did not finish in one go")
