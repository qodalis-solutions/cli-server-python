"""The flow definition (contract section 4): constants, durations and the canonical form the server stores.

A definition is the JSON object itself (``dict``); nodes, edges, policies and limits are dicts too, so what a client sends is
what is stored (no field is lost or invented)."""

from __future__ import annotations

import copy
import re
from typing import Any, Optional

from qodalis_server_abstractions.definitions import actors_empty, validate_actors
from qodalis_server_abstractions.js_compat import is_number, to_double

__all__ = [
    "DEFAULT_HTTP_TIMEOUT",
    "DEFAULT_LIMITS",
    "DEFAULT_POLICY",
    "FLOW_NAME_PATTERN",
    "MAX_DEFINITION_BYTES",
    "MAX_EDGES",
    "MAX_NODES",
    "MAX_NODE_NAME_LENGTH",
    "NODE_ID_PATTERN",
    "ON_ERROR_MODES",
    "OVERLAPS",
    "RESERVED_FLOW_NAMES",
    "RETRY_STRATEGIES",
    "TRIGGER_NODE_ID",
    "canonical_actors",
    "canonicalize",
    "scope_problem",
    "default_timeout",
    "is_trigger_type",
    "issue",
    "parse_duration",
]

TRIGGER_NODE_ID = "trigger"
#: The plugin of a flow's ``scope``: a plugin id.
SCOPE_PLUGIN_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,39}\Z", re.ASCII)
#: The id of a flow's ``scope``: 1 to 100 characters, no white space or control character.
SCOPE_ID_PATTERN = re.compile(r"[^\s\u0000-\u001f\u007f\ufeff]{1,100}\Z")
FLOW_NAME_PATTERN = re.compile(r"[a-z][a-z0-9-]{0,59}\Z", re.ASCII)
NODE_ID_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,39}\Z", re.ASCII)
#: The source text of :data:`NODE_ID_PATTERN` as the contract writes it (messages quote it).
NODE_ID_PATTERN_SOURCE = "^[a-z][a-z0-9_]{0,39}$"
#: Names no flow can take: they are the routes below ``/flows``.
RESERVED_FLOW_NAMES = ("steps", "runs", "schema", "yaml", "import", "sources", "stats", "actions", "tasks", "hooks", "validate")

MAX_NODES = 200
MAX_EDGES = 400
#: The most bytes of a definition as JSON (256 KB).
MAX_DEFINITION_BYTES = 256 * 1024
MAX_NODE_NAME_LENGTH = 80

DEFAULT_POLICY = {"retries": 0, "retryDelay": "30s", "retryStrategy": "fixed", "timeout": "5m"}
#: ``action.http`` times out sooner by default.
DEFAULT_HTTP_TIMEOUT = "30s"
DEFAULT_LIMITS = {"maxConcurrentRuns": 10, "overlap": "queue", "maxQueued": 1000}

RETRY_STRATEGIES = ("fixed", "linear", "exponential")
ON_ERROR_MODES = ("fail", "continue", "branch")
OVERLAPS = ("queue", "skip")


def issue(code: str, message: str, *, node_id: Optional[str] = None, edge_id: Optional[str] = None, field: Optional[str] = None,
          severity: str = "error") -> dict[str, Any]:
    """A validation issue ``{code, message, severity, nodeId?, edgeId?, field?}``."""
    out: dict[str, Any] = {}
    if node_id is not None:
        out["nodeId"] = node_id
    if edge_id is not None:
        out["edgeId"] = edge_id
    if field is not None:
        out["field"] = field
    out.update({"code": code, "message": message, "severity": severity})
    return out


def default_timeout(step_type: str) -> str:
    """The step's default ``timeout`` (a duration text)."""
    return DEFAULT_HTTP_TIMEOUT if step_type == "action.http" else DEFAULT_POLICY["timeout"]


_UNITS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}
_DURATION = re.compile(r"([0-9]+(?:\.[0-9]+)?)(ms|s|m|h|d)\Z", re.ASCII)


def parse_duration(text: Any) -> Optional[float]:
    """``90s``, ``5m``, ``1.5h`` (units ms, s, m, h, d) as milliseconds; ``None`` when it is not a duration."""
    if not isinstance(text, str):
        return None
    match = _DURATION.match(text)
    if not match:
        return None
    try:
        value = float(match.group(1)) * _UNITS[match.group(2)]
    except OverflowError:
        return None
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def is_trigger_type(registry: Any, step_type: Any) -> bool:
    """True when the registry says the type is a trigger."""
    step = registry.get(step_type) if isinstance(step_type, str) else None
    return step is not None and step.group == "trigger"


def canonicalize(definition: dict[str, Any], registry: Any) -> dict[str, Any]:
    """The definition in canonical form (what the server stores): the trigger node first, the other nodes as given; edges
    ordered by the position of their ``from`` node, then by the order of its ports (``out``, ``true``, ``false``, the ``case:``
    ports in the order of ``cases``, ``default``, ``error``), with the ids ``e1``, ``e2``, ...; defaults are not written (policy
    members equal to their default, ``variables`` ``{}``, ``limits`` members equal to the defaults, ``permissions`` ``[]``; a
    node's ``name`` and ``position`` when absent); ``config`` and ``edges`` are always there.  Config values are kept as written.
    Does not change its input; canonicalizing a canonical definition changes nothing."""
    source = copy.deepcopy(definition)
    given = [n for n in source["nodes"]] if isinstance(source.get("nodes"), list) else []

    def node_of(n: Any) -> dict[str, Any]:
        return n if isinstance(n, dict) else {}

    first_trigger = next((i for i, n in enumerate(given) if is_trigger_type(registry, node_of(n).get("type"))), -1)
    trigger_index = first_trigger if first_trigger >= 0 else next((i for i, n in enumerate(given) if node_of(n).get("id") == TRIGGER_NODE_ID), -1)
    ordered = [given[trigger_index]] + [n for i, n in enumerate(given) if i != trigger_index] if trigger_index > 0 else given

    edges = [e for e in source["edges"]] if isinstance(source.get("edges"), list) else []
    has_error_edge = {e.get("from") for e in edges if isinstance(e, dict) and e.get("port") == "error"}

    nodes: list[dict[str, Any]] = []
    for node in ordered:
        node = node_of(node)
        out: dict[str, Any] = {"id": node.get("id"), "type": node.get("type"), "config": node["config"] if _is_object(node.get("config")) else {}}
        if node.get("name") is not None:
            out["name"] = node["name"]
        if node.get("position") is not None:
            out["position"] = node["position"]
        if node.get("lane") is not None:
            out["lane"] = node["lane"]
        policy = _canonical_policy(node, node.get("id") in has_error_edge)
        if policy:
            out["policy"] = policy
        nodes.append(out)

    node_index: dict[Any, int] = {}
    for i, n in enumerate(nodes):
        node_index.setdefault(n["id"], i)

    def port_rank(edge: dict[str, Any]) -> int:
        at = node_index.get(edge.get("from"), -1)
        node = nodes[at] if at >= 0 else None
        ports = registry.node_ports(node["type"], node["config"]) if node else []
        return ports.index(edge.get("port")) if edge.get("port") in ports else len(ports)

    big = 2 ** 53 - 1
    indexed = [(edge if isinstance(edge, dict) else {}, position) for position, edge in enumerate(edges)]
    indexed.sort(key=lambda pair: (node_index.get(pair[0].get("from"), big), port_rank(pair[0]), pair[1]))
    sorted_edges = [{"id": f"e{i + 1}", "from": e.get("from"), "to": e.get("to"), "port": e.get("port")} for i, (e, _) in enumerate(indexed)]

    result: dict[str, Any] = {"schema": 1, "nodes": nodes, "edges": sorted_edges}
    if _is_object(source.get("variables")) and len(source["variables"]) > 0:
        result["variables"] = source["variables"]
    if isinstance(source.get("permissions"), list) and len(source["permissions"]) > 0:
        result["permissions"] = source["permissions"]
    limits = _canonical_limits(source.get("limits"))
    if limits:
        result["limits"] = limits
    if source.get("scope") is not None:
        # A malformed value is kept as written, so validation can name it
        scope = source["scope"]
        result["scope"] = scope if scope_problem(scope) else {"plugin": scope["plugin"], "id": scope["id"]}
    if source.get("runners") is not None:
        # A malformed value is kept as written, so validation can name it
        runners = source["runners"]
        if not _is_object(runners) or validate_actors(runners, "runners"):
            result["runners"] = runners
        elif not actors_empty(runners):
            result["runners"] = canonical_actors(runners)
    return result


def scope_problem(scope: Any) -> Optional[str]:
    """Why a value is not a scope (``{plugin, id}``, nothing else), or None."""
    if not _is_object(scope):
        return "scope must be an object: plugin, id"
    extra = next((k for k in scope if k not in ("plugin", "id")), None)
    if extra is not None:
        return f"scope has an unknown key: {extra}"
    if not isinstance(scope.get("plugin"), str) or not SCOPE_PLUGIN_PATTERN.match(scope["plugin"]):
        return "scope.plugin must be a plugin id (a letter, then letters, digits and -, at most 40)"
    if not isinstance(scope.get("id"), str) or not SCOPE_ID_PATTERN.match(scope["id"]):
        return "scope.id must be 1 to 100 characters without white space"
    return None


def canonical_actors(actors: dict[str, Any]) -> dict[str, Any]:
    """The actors with empty members dropped, in the order users, groups, permission."""
    out: dict[str, Any] = {}
    if isinstance(actors.get("users"), list) and actors["users"]:
        out["users"] = actors["users"]
    if isinstance(actors.get("groups"), list) and actors["groups"]:
        out["groups"] = actors["groups"]
    if isinstance(actors.get("permission"), str) and actors["permission"]:
        out["permission"] = actors["permission"]
    return out


def _differs(value: Any, default: Any) -> bool:
    if is_number(value) and is_number(default):
        return to_double(value) != to_double(default)
    return not (type(value) is type(default) and value == default)


def _canonical_policy(node: dict[str, Any], error_edge: bool) -> Optional[dict[str, Any]]:
    policy = node.get("policy")
    if not _is_object(policy):
        return None
    out: dict[str, Any] = {}
    for key in ("retries", "retryDelay", "retryStrategy"):
        if key in policy and policy[key] is not None and _differs(policy[key], DEFAULT_POLICY[key]):
            out[key] = policy[key]
    if policy.get("timeout") is not None and _differs(policy["timeout"], default_timeout(str(node.get("type")))):
        out["timeout"] = policy["timeout"]
    if policy.get("onError") is not None and _differs(policy["onError"], "branch" if error_edge else "fail"):
        out["onError"] = policy["onError"]
    return out or None


def _canonical_limits(limits: Any) -> Optional[dict[str, Any]]:
    if not _is_object(limits):
        return None
    out: dict[str, Any] = {}
    for key in ("maxConcurrentRuns", "overlap", "maxQueued"):
        if limits.get(key) is not None and _differs(limits[key], DEFAULT_LIMITS[key]):
            out[key] = limits[key]
    return out or None
