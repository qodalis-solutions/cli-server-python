"""Validation of a flow definition (contract section 4): every code of the table, with the ``field``, ``nodeId`` and ``edgeId`` the
contract names.  A definition is valid when none of the issues has the severity ``error``."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_server_abstractions import missing_permissions
from qodalis_server_abstractions.definitions import validate_actors, validate_parameters
from qodalis_server_abstractions.expressions import check_expression
from qodalis_server_abstractions.js_compat import is_number, to_double, utf16_length

from qodalis_server_abstractions.expressions import compact_json
from .model import (
    MAX_DEFINITION_BYTES,
    MAX_EDGES,
    MAX_NODES,
    MAX_NODE_NAME_LENGTH,
    NODE_ID_PATTERN,
    NODE_ID_PATTERN_SOURCE,
    ON_ERROR_MODES,
    OVERLAPS,
    RETRY_STRATEGIES,
    TRIGGER_NODE_ID,
    issue,
    parse_duration,
    scope_problem,
)
from .secret_rules import secret_issues, webhook_secret_issue
from .steps.check_config import check_config
from .steps.registry import FlowStepRegistry
from .steps.step_cache import STEP_CACHE_NAMESPACE
from .tasks.model import validate_task_config
import re

__all__ = ["FlowValidationContext", "is_valid", "validate_definition"]

_MAX_WAIT_MS = 30 * 86_400_000


@dataclass
class FlowValidationContext:
    #: True when the permission catalog has the permission.
    has_permission: Callable[[str], bool]
    #: What ``commands.executor.required_permissions(command)`` answers for a literal command line (``commands:execute`` is a step
    #: permission anyway).
    command_permissions: Optional[Callable[[str], list[str]]] = None
    #: The setting ``maxRunDays``: a task's due time, a wait or an event wait longer than this can never finish inside the run's life.
    max_run_days: Optional[float] = None
    #: True for an event type another plugin declares without ``publishable``: a literal one in ``publish_event`` is the issue ``reserved_event_type``.
    reserved_event_type: Optional[Callable[[str], bool]] = None
    #: Why an event type may not start or resume a flow holding these permissions (``{"code", "message"}``), or ``None``: a literal type in a
    #: ``trigger.event`` or ``control.waitForEvent`` step is the issue of that code (``event_permission``, ``event_not_triggerable``).
    event_trigger: Optional[Callable[[str, list[str]], Optional[dict[str, Any]]]] = None
    #: The plugin option ``cacheNamespaces``: namespaces besides ``flows.steps`` a ``cache.invalidate`` step may name (default none).
    cache_namespaces: Optional[list[str]] = None


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _non_empty(value: Any) -> bool:
    return value is not None and value != ""


def _whole(value: Any, low: int, high: int) -> bool:
    return is_number(value) and math.isfinite(to_double(value)) and float(value).is_integer() and low <= value <= high


def _check_duration(value: Any, field: str, node_id: str, low: float, high: float, out: list[dict[str, Any]]) -> None:
    ms = parse_duration(value)
    if ms is None:
        out.append(issue("invalid_field", f"{field} must be a duration such as 30s, 5m or 1.5h", node_id=node_id, field=field))
    elif ms < low or ms > high:
        out.append(issue("invalid_field", f"{field} must be from 1s to 1h", node_id=node_id, field=field))


def _check_policy(node: dict[str, Any], has_error_edge: bool, out: list[dict[str, Any]]) -> None:
    policy = node.get("policy")
    if policy is None:
        return
    node_id = node.get("id")
    if not _is_object(policy):
        out.append(issue("invalid_field", "policy must be an object", node_id=node_id, field="policy"))
        return
    if "retries" in policy and not _whole(policy["retries"], 0, 10):
        out.append(issue("invalid_field", "policy.retries must be a whole number from 0 to 10", node_id=node_id, field="policy.retries"))
    if "retryDelay" in policy:
        _check_duration(policy["retryDelay"], "policy.retryDelay", node_id, 1000, 3_600_000, out)
    if "timeout" in policy:
        _check_duration(policy["timeout"], "policy.timeout", node_id, 1000, 3_600_000, out)
    if "retryStrategy" in policy and not (isinstance(policy["retryStrategy"], str) and policy["retryStrategy"] in RETRY_STRATEGIES):
        out.append(issue("invalid_field", "policy.retryStrategy must be fixed, linear or exponential", node_id=node_id, field="policy.retryStrategy"))
    if "onError" in policy and not (isinstance(policy["onError"], str) and policy["onError"] in ON_ERROR_MODES):
        out.append(issue("invalid_field", "policy.onError must be fail, continue or branch", node_id=node_id, field="policy.onError"))
    elif policy.get("onError") == "branch" and not has_error_edge:
        out.append(issue("no_error_branch", "onError is branch but no edge leaves the error port", node_id=node_id))


def _check_limits(definition: dict[str, Any], out: list[dict[str, Any]]) -> None:
    limits = definition.get("limits")
    if limits is None:
        return
    if not _is_object(limits):
        out.append(issue("invalid_field", "limits must be an object", field="limits"))
        return
    if "maxConcurrentRuns" in limits and not _whole(limits["maxConcurrentRuns"], 1, 100):
        out.append(issue("invalid_field", "limits.maxConcurrentRuns must be a whole number from 1 to 100", field="limits.maxConcurrentRuns"))
    if "overlap" in limits and not (isinstance(limits["overlap"], str) and limits["overlap"] in OVERLAPS):
        out.append(issue("invalid_field", "limits.overlap must be queue or skip", field="limits.overlap"))
    if "maxQueued" in limits and not _whole(limits["maxQueued"], 1, 100_000):
        out.append(issue("invalid_field", "limits.maxQueued must be a whole number from 1 to 100000", field="limits.maxQueued"))


def _cycles_without_wait(order: list[str], waits: set[str], edges: list[tuple[str, str]]) -> list[str]:
    """First node of each group of nodes that can reach itself without passing a wait, in node order (Tarjan, iterative)."""
    index = {node_id: i for i, node_id in enumerate(order)}
    following: dict[str, list[str]] = {}
    self_loop: set[str] = set()
    for src, dst in edges:
        if src in waits or dst in waits:
            continue
        if src == dst:
            self_loop.add(src)
        following.setdefault(src, []).append(dst)
    low: dict[str, int] = {}
    num: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    found: list[str] = []
    counter = 0
    for root in order:
        if root in num or root in waits:
            continue
        work: list[list[Any]] = [[root, 0]]
        num[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            frame = work[-1]
            targets = following.get(frame[0], [])
            if frame[1] < len(targets):
                to = targets[frame[1]]
                frame[1] += 1
                if to not in num:
                    num[to] = low[to] = counter
                    counter += 1
                    stack.append(to)
                    on_stack.add(to)
                    work.append([to, 0])
                elif to in on_stack:
                    low[frame[0]] = min(low[frame[0]], num[to])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[frame[0]])
            if low[frame[0]] == num[frame[0]]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == frame[0]:
                        break
                if len(component) > 1 or component[0] in self_loop:
                    found.append(sorted(component, key=lambda m: index[m])[0])
    return found


def _too_large(definition: Any, nodes: list[Any], edges: list[Any]) -> bool:
    if len(nodes) > MAX_NODES or len(edges) > MAX_EDGES:
        return True
    try:
        return len(compact_json(definition if definition is not None else {}).encode("utf-8", "surrogatepass")) > MAX_DEFINITION_BYTES
    except RecursionError:
        return True


def _check_step_cache(node: dict[str, Any], config: dict[str, Any], out: list[dict[str, Any]]) -> None:
    """The ``cache`` option of ``action.http`` (GET only) and ``action.command`` (contract 35.6): the generic check says missing members and wrong types; this adds the rules of the contract."""
    if config.get("cache") is None:
        return
    if node["type"] == "action.http":
        method = config.get("method")
        if method is not None and method != "" and not (isinstance(method, str) and method == "GET"):
            out.append(issue("invalid_field", "a step can cache its result only for method GET (written as GET, not a template)", node_id=node["id"], field="cache"))


_MAX_INVALIDATE_ITEMS = 50


def _check_cache_invalidate(node: dict[str, Any], config: dict[str, Any], options: list[str], out: list[dict[str, Any]]) -> None:
    """The ``cache.invalidate`` step: a namespace the plugin allows, tags and/or keys, at most 50 of each (contract 35.6)."""
    node_id = node["id"]
    allowed = [STEP_CACHE_NAMESPACE, *options]
    namespace = config.get("namespace")
    if isinstance(namespace, str) and namespace != "" and namespace not in allowed:
        out.append(issue("invalid_field", f"a flow may invalidate only {', '.join(allowed)} (the plugin option cacheNamespaces adds more), not {namespace}", node_id=node_id, field="namespace"))
    given = 0
    problems = False
    for field in ("tags", "keys"):
        value = config.get(field)
        if value is None or not isinstance(value, list):
            continue  # the generic check says it must be a list
        if len(value) > _MAX_INVALIDATE_ITEMS:
            out.append(issue("invalid_field", f"{field} has at most {_MAX_INVALIDATE_ITEMS} entries", node_id=node_id, field=field))
            problems = True
        else:
            given += len(value)
        for i, item in enumerate(value):
            if not isinstance(item, str) or item == "":
                out.append(issue("invalid_field", f"{field}.{i} must be text that is not empty", node_id=node_id, field=f"{field}.{i}"))
                problems = True
    # Nothing to delete (and no other problem with the lists to report instead)
    if given == 0 and not problems and not any(i.get("nodeId") == node_id and (i.get("field") in ("tags", "keys") or str(i.get("field") or "").startswith(("tags.", "keys."))) for i in out):
        out.append(issue("missing_field", "give tags or keys to delete", node_id=node_id, field="tags"))


def validate_definition(definition: Any, registry: FlowStepRegistry, context: FlowValidationContext) -> list[dict[str, Any]]:
    """Validates a definition.  See the module's docstring."""
    definition = definition if _is_object(definition) else {}
    nodes = definition["nodes"] if isinstance(definition.get("nodes"), list) else []
    edges = definition["edges"] if isinstance(definition.get("edges"), list) else []
    if _too_large(definition, nodes, edges):
        return [issue("too_large", f"a flow has at most {MAX_NODES} nodes, {MAX_EDGES} edges and {MAX_DEFINITION_BYTES // 1024} KB")]
    out: list[dict[str, Any]] = []
    nodes = [n if _is_object(n) else {} for n in nodes]
    edges = [e if _is_object(e) else {} for e in edges]

    # Nodes: the first of a shared id is the node, the second is only reported
    by_id: dict[Any, dict[str, Any]] = {}
    unique: list[dict[str, Any]] = []
    for node in nodes:
        if node.get("id") in by_id:
            out.append(issue("duplicate_id", f"the node id {node.get('id')} is used twice", node_id=node.get("id")))
            continue
        by_id[node.get("id")] = node
        unique.append(node)

    def is_trigger(node: dict[str, Any]) -> bool:
        step = registry.get(node.get("type"))
        return step is not None and step.group == "trigger"

    triggers = [n for n in unique if is_trigger(n)]
    edge_ids: set[Any] = set()
    used_ports: set[tuple[Any, Any]] = set()
    valid_edges: list[dict[str, Any]] = []
    error_from = {e.get("from") for e in edges if e.get("port") == "error"}

    # Flow-level fields
    variables = definition.get("variables")
    if variables is not None and not _is_object(variables):
        out.append(issue("invalid_field", "variables must be an object", field="variables"))
    if definition.get("scope") is not None:
        message = scope_problem(definition["scope"])
        if message:
            out.append(issue("invalid_field", message, field="scope"))
    if definition.get("runners") is not None:
        for i in validate_actors(definition["runners"], "runners"):
            out.append(issue("invalid_field", i["message"], field=i["field"]))
    for node in unique:
        lane = node.get("lane")
        if lane is not None and (not isinstance(lane, str) or lane.strip() == "" or len(lane) > 40):
            out.append(issue("invalid_field", "lane must be text of 1 to 40 characters", node_id=node.get("id"), field="lane"))
    granted: list[str] = []
    permissions = definition.get("permissions")
    if permissions is not None:
        if not isinstance(permissions, list) or any(not isinstance(p, str) for p in permissions):
            out.append(issue("invalid_field", "permissions must be a list of permission names", field="permissions"))
        else:
            for name in permissions:
                granted.append(name)
                if not context.has_permission(name):
                    out.append(issue("unknown_permission", f"the permission {name} is not in the catalog", field="permissions"))
    _check_limits(definition, out)

    if not triggers:
        out.append(issue("no_trigger", "a flow needs a trigger"))
    for extra in triggers[1:]:
        out.append(issue("many_triggers", "a flow has one trigger", node_id=extra.get("id")))

    for node in unique:
        node_id = node.get("id")
        trigger = is_trigger(node)
        if not isinstance(node_id, str) or not NODE_ID_PATTERN.match(node_id):
            out.append(issue("invalid_id", f"the node id {node_id} must match {NODE_ID_PATTERN_SOURCE}", node_id=node_id))
        elif trigger and node_id != TRIGGER_NODE_ID:
            out.append(issue("invalid_id", 'the id of a trigger is "trigger"', node_id=node_id))
        elif not trigger and node_id == TRIGGER_NODE_ID:
            out.append(issue("invalid_id", 'only a trigger is named "trigger"', node_id=node_id))
        name = node.get("name")
        if name is not None and (not isinstance(name, str) or utf16_length(name) > MAX_NODE_NAME_LENGTH):
            out.append(issue("invalid_field", f"name must be text of at most {MAX_NODE_NAME_LENGTH} characters", node_id=node_id, field="name"))
        if not registry.is_available(node.get("type")):
            out.append(issue("unknown_type", f"the step type {node.get('type')} is not available", node_id=node_id))
            continue
        step = registry.get(node["type"])
        config = node["config"] if _is_object(node.get("config")) else {}
        for found in check_config(step.config_schema, config):
            out.append({**found, "nodeId": node_id})
        if step.check_config is not None:
            for found in step.check_config(config) or []:
                out.append(issue("invalid_field", found["message"], node_id=node_id, field=found["field"]))
        for found in secret_issues(step.config_schema, config, step.secrets, "secret" if node["type"] == "trigger.webhook" else None):
            out.append({**found, "nodeId": node_id})
        if node["type"] == "action.publishEvent" and isinstance(config.get("event"), str) and "{{" not in config["event"] and context.reserved_event_type and context.reserved_event_type(config["event"]):
            out.append(issue("reserved_event_type", f"{config['event']} is an event of another plugin: a flow cannot publish it", node_id=node_id, field="event"))
        if node["type"] == "control.waitForEvent" and isinstance(config.get("event"), str) and "*" in config["event"]:
            out.append(issue("invalid_field", "event is one event type, not a pattern", node_id=node_id, field="event"))
        if node["type"] in ("trigger.event", "control.waitForEvent") and isinstance(config.get("event"), str) and "{{" not in config["event"] and "*" not in config["event"] and context.event_trigger:
            refused = context.event_trigger(config["event"], list(definition.get("permissions") or []))
            if refused:
                out.append(issue(refused["code"], refused["message"], node_id=node_id, field="event"))
        if node["type"] == "databases.query" and isinstance(config.get("sql"), str) and "{{" in config["sql"]:
            out.append(issue("sql_template", "sql is not a template: write @name in the statement and give the value in parameters", node_id=node_id, field="sql"))
        if node["type"] == "trigger.webhook":
            literal = webhook_secret_issue(config.get("secret"))
            if literal:
                out.append({**literal, "nodeId": node_id})

        if node["type"] == "control.waitForEvent" and isinstance(config.get("filter"), str) and config["filter"].strip() and "{{" not in config["filter"]:
            error = check_expression(config["filter"])
            if error:
                out.append(issue("invalid_expression", f"filter: {error.message} (position {error.position})", node_id=node_id, field="filter"))
        if node["type"] == "control.loop" and isinstance(config.get("as"), str) and config["as"] and not re.match(r"[a-z][a-zA-Z0-9_]{0,39}\Z", config["as"]):
            out.append(issue("invalid_field", "as must be a variable name: a letter, then letters, digits and _", node_id=node_id, field="as"))
        if node["type"] == "human.task":
            for p in validate_task_config(config):
                out.append(issue(p["code"], p["message"], node_id=node_id, field=p["field"]))
        if context.max_run_days is not None:
            limit = context.max_run_days * 86_400_000
            for field in (["due"] if node["type"] == "human.task" else ["duration"] if node["type"] == "control.wait" else ["timeout"] if node["type"] == "control.waitForEvent" else []):
                v = config.get(field)
                ms = parse_duration(v) if isinstance(v, str) and "{{" not in v else None
                if ms is not None and ms > limit and ms <= _MAX_WAIT_MS:
                    out.append(issue("invalid_field", f"{field} is longer than {context.max_run_days:g} days, the longest a run may live (setting maxRunDays)", node_id=node_id, field=field))

        if node["type"] == "control.wait":
            duration = _non_empty(config.get("duration"))
            until = _non_empty(config.get("until"))
            if not duration and not until:
                out.append(issue("missing_field", "a wait needs a duration or an until", node_id=node_id, field="duration"))
            elif duration and until:
                out.append(issue("invalid_field", "a wait takes a duration or an until, not both", node_id=node_id, field="until"))
            elif duration:
                ms = parse_duration(config.get("duration"))
                if ms is not None and ms > _MAX_WAIT_MS:
                    out.append(issue("invalid_field", "a wait is at most 30 days", node_id=node_id, field="duration"))
        if trigger:
            if node.get("policy") is not None:
                out.append(issue("invalid_field", "a trigger has no policy", node_id=node_id, field="policy"))
            if node["type"] == "trigger.manual" and config.get("params") is not None:
                if config.get("inputSchema") is not None:
                    out.append(issue("invalid_field", "a manual trigger takes params or an input schema, not both", node_id=node_id, field="inputSchema"))
                for p in validate_parameters(config["params"], "params"):
                    out.append(issue(p["code"], p["message"], node_id=node_id, field=p["field"]))
        else:
            _check_policy(node, node_id in error_from, out)

        if node["type"] in ("action.http", "action.command"):
            _check_step_cache(node, config, out)
        if node["type"] == "cache.invalidate":
            _check_cache_invalidate(node, config, context.cache_namespaces or [], out)

        required = list(step.required_permissions or [])
        command = config.get("command")
        if node["type"] == "action.command" and isinstance(command, str) and command.strip() and "{{" not in command and context.command_permissions:
            required.extend(context.command_permissions(command) or [])
        missing = missing_permissions(list(dict.fromkeys(required)), granted)
        if missing:
            out.append(issue("missing_permission", f"the flow must grant {', '.join(missing)} for {node_id}", node_id=node_id, field="permissions"))

    # Edges
    for edge in edges:
        edge_id = edge.get("id")
        if edge_id in edge_ids:
            out.append(issue("duplicate_id", f"the edge id {edge_id} is used twice", edge_id=edge_id))
        edge_ids.add(edge_id)
        src = by_id.get(edge.get("from"))
        dst = by_id.get(edge.get("to"))
        if src is None or dst is None:
            out.append(issue("unknown_node", f"the edge {edge_id} leaves or enters a node that does not exist", edge_id=edge_id))
            continue
        valid_edges.append(edge)
        if is_trigger(dst):
            out.append(issue("unknown_port", "no edge enters a trigger", edge_id=edge_id))
            continue
        if registry.is_available(src.get("type")):
            ports = registry.node_ports(src["type"], src["config"] if _is_object(src.get("config")) else {})
            if edge.get("port") not in ports:
                out.append(issue("unknown_port", f"{src.get('id')} has no port {edge.get('port')}", edge_id=edge_id))
                continue
        key = (src.get("id"), edge.get("port"))
        if key in used_ports:
            out.append(issue("unknown_port", f"the port {edge.get('port')} of {src.get('id')} already has an edge", edge_id=edge_id))
        used_ports.add(key)

    # Reachability from the first trigger
    if triggers:
        following: dict[Any, list[Any]] = {}
        for e in valid_edges:
            following.setdefault(e.get("from"), []).append(e.get("to"))
        seen = {triggers[0].get("id")}
        queue = deque([triggers[0].get("id")])
        while queue:
            for to in following.get(queue.popleft(), []):
                if to not in seen:
                    seen.add(to)
                    queue.append(to)
        for node in unique:
            if node.get("id") not in seen and not (is_trigger(node) and node is not triggers[0]):
                out.append(issue("unreachable", f"no path from the trigger reaches {node.get('id')}", node_id=node.get("id"), severity="warning"))

    # Cycles that pass through no wait
    # A wait (also a task or an event wait), or a loop, makes a cycle harmless: a loop is the one cycle allowed without a wait
    waits = {n.get("id") for n in unique if n.get("type") in ("control.wait", "control.waitForEvent", "human.task", "control.loop") or (registry.get(n.get("type")) is not None and registry.get(n.get("type")).parks_on_events is True)}
    for node_id in _cycles_without_wait([n.get("id") for n in unique], waits, [(e.get("from"), e.get("to")) for e in valid_edges]):
        out.append(issue("cycle_without_wait", f"{node_id} is part of a cycle with no wait", node_id=node_id))
    # Two checks can find the same problem (the settings schema and a step's own rule): it is reported once
    seen_keys: set[tuple] = set()
    deduped: list[dict[str, Any]] = []
    for found in out:
        key = (found.get("code"), found.get("nodeId") or "", found.get("edgeId") or "", found.get("field") or "", found.get("severity"))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(found)
    return deduped


def is_valid(issues: list[dict[str, Any]]) -> bool:
    """True when the issues hold no error."""
    return not any(i.get("severity", "error") == "error" for i in issues)
