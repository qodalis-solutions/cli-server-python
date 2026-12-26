"""A published version never changes, so its graph is compiled once: adjacency by port, resolved step types, templates and
expressions parsed once, the policy with its defaults.  A small cache keeps the 200 most recently used graphs."""

from __future__ import annotations

import dataclasses

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.expressions import FlowExpressionError, evaluate, parse_expression, parse_template, render_command_template, to_text
from qodalis_cli_server_abstractions.js_compat import is_number

from .model import DEFAULT_LIMITS, DEFAULT_POLICY, TRIGGER_NODE_ID, default_timeout, parse_duration
from .steps.registry import FlowStepRegistry

__all__ = ["CompiledCache", "CompiledGraph", "CompiledNode", "CompiledPolicy", "compile_definition"]

#: Renders one config value on a context: ``render(context, now)``.
ConfigRenderer = Callable[[Any, Optional[Callable[[], Any]]], Any]


@dataclass(frozen=True)
class CompiledPolicy:
    retries: int
    retry_delay_ms: float
    retry_strategy: str
    timeout_ms: float
    on_error: str


@dataclass(frozen=True)
class CompiledNode:
    id: str
    type: str
    #: The node's config as written.
    config: dict[str, Any]
    #: The type's ``configSchema`` when the type was registered while compiling.
    schema: Optional[dict[str, Any]]
    #: The type was registered and ``inline`` (pure) when compiled.
    inline: bool
    policy: CompiledPolicy
    #: Renders the config (templates and expressions parsed once); raises the text of a problem a parse found.
    render: ConfigRenderer
    #: For a ``control.loop``: the nodes of its body (reachable from its ``each`` port without passing through the loop and able to get back to it).
    body: Optional[frozenset] = None


class CompiledGraph:
    def __init__(self, definition: dict[str, Any], nodes: dict[str, CompiledNode], edges: dict[tuple[str, str], str]) -> None:
        self.definition = definition
        self.nodes = nodes
        self._edges = edges
        self.limits = {**DEFAULT_LIMITS, **(definition.get("limits") or {})}
        self.permissions: list[str] = list(definition.get("permissions") or [])
        self.variables: dict[str, Any] = definition.get("variables") or {}

    def next(self, node_id: str, port: str) -> Optional[str]:
        """The node an edge from ``node_id`` through ``port`` enters."""
        return self._edges.get((node_id, port))


def _compile_value(value: Any, schema: Optional[dict[str, Any]]) -> ConfigRenderer:
    schema = schema if isinstance(schema, dict) else None
    if isinstance(value, str):
        # A verbatim field (the SQL of databases.query) is never a template: the text goes to the step as written
        if schema and schema.get("verbatim") is True:
            return lambda context, now: value
        if schema and schema.get("format") == "expression":
            if value.strip() == "":
                return lambda context, now: ""
            node = parse_expression(value)
            return lambda context, now: evaluate(node, context, now)
        if schema and schema.get("format") == "command":
            return lambda context, now: render_command_template(value, context, now)
        parts, single = parse_template(value)
        if all(node is None for _, node in parts):
            text = "".join(t or "" for t, _ in parts)
            return lambda context, now: text
        wants_text = bool(schema and schema.get("type") == "string")
        if single:
            node = parts[0][1]

            def whole(context: Any, now: Any) -> Any:
                result = evaluate(node, context, now)
                # A whole-value placeholder keeps its type, except in a text field, which takes the text of a number or flag
                return to_text(result) if wants_text and (is_number(result) or isinstance(result, bool)) else result

            return whole

        def joined(context: Any, now: Any) -> str:
            return "".join(text if node is None else to_text(evaluate(node, context, now)) for text, node in parts)

        return joined
    if isinstance(value, list):
        items = schema.get("items") if schema and isinstance(schema.get("items"), dict) else None
        renderers = [_compile_value(item, items) for item in value]
        return lambda context, now: [render(context, now) for render in renderers]
    if isinstance(value, dict):
        properties = schema.get("properties") if schema and isinstance(schema.get("properties"), dict) else {}
        entries = [(key, _compile_value(value[key], properties.get(key))) for key in value]
        return lambda context, now: {key: render(context, now) for key, render in entries}
    return lambda context, now: value


def _compile_node(node: dict[str, Any], has_error_edge: bool, registry: FlowStepRegistry) -> CompiledNode:
    step = registry.get(node.get("type"))
    schema = step.config_schema if step else None
    config = node["config"] if isinstance(node.get("config"), dict) else {}
    try:
        render = _compile_value(config, schema)
    except FlowExpressionError as err:
        message = err.message

        def render(context: Any, now: Any, message: str = message) -> Any:  # type: ignore[misc]
            raise ValueError(message)
    policy = node.get("policy") or {}
    return CompiledNode(
        id=node["id"], type=node["type"], config=config, schema=schema, inline=bool(step and step.inline is True),
        policy=CompiledPolicy(
            retries=policy.get("retries", DEFAULT_POLICY["retries"]),
            retry_delay_ms=parse_duration(policy.get("retryDelay", DEFAULT_POLICY["retryDelay"])) or 30_000,
            retry_strategy=policy.get("retryStrategy", DEFAULT_POLICY["retryStrategy"]),
            timeout_ms=parse_duration(policy.get("timeout", default_timeout(node["type"]))) or 300_000,
            on_error=policy.get("onError", "branch" if has_error_edge else "fail"),
        ),
        render=render,
    )


def _body_of(loop_id: str, edges: dict[tuple[str, str], str]) -> frozenset:
    """The body of a loop: the nodes on a path that leaves its ``each`` port and comes back to the loop without passing through it (the nodes reachable from
    ``each`` that can reach the loop).  A token coming back from one of them continues the loop; from anywhere else it starts it over."""
    forward: dict[str, list[str]] = {}
    backward: dict[str, list[str]] = {}
    for (source, _port), target in edges.items():
        forward.setdefault(source, []).append(target)
        backward.setdefault(target, []).append(source)

    def reach(starts: list[str], nxt: dict[str, list[str]]) -> set[str]:
        seen: set[str] = set()
        queue = list(starts)
        while queue:
            node_id = queue.pop(0)
            if node_id == loop_id or node_id in seen:
                continue
            seen.add(node_id)
            queue.extend(nxt.get(node_id, []))
        return seen

    each = edges.get((loop_id, "each"))
    out = reach([each], forward) if each else set()
    back = reach(backward.get(loop_id, []), backward)
    return frozenset(out & back)


def compile_definition(definition: dict[str, Any], registry: FlowStepRegistry) -> CompiledGraph:
    """An immutable graph of a definition."""
    edges: dict[tuple[str, str], str] = {}
    error_from: set[str] = set()
    for edge in definition.get("edges", []):
        edges[(edge["from"], edge["port"])] = edge["to"]
        if edge["port"] == "error":
            error_from.add(edge["from"])
    nodes = {node["id"]: _compile_node(node, node["id"] in error_from, registry) for node in definition.get("nodes", [])}
    for node_id, compiled in list(nodes.items()):
        if compiled.type == "control.loop":
            nodes[node_id] = dataclasses.replace(compiled, body=_body_of(node_id, edges))
    return CompiledGraph(definition, nodes, edges)


class CompiledCache:
    """The compiled graphs by flow and version: the 200 most recently used; a draft run's graph is keyed by its run id."""

    def __init__(self, registry: FlowStepRegistry, max_size: int = 200) -> None:
        self.registry = registry
        self._max = max_size
        self._graphs: "OrderedDict[str, CompiledGraph]" = OrderedDict()
        self._limits_by_flow: dict[str, int] = {}
        #: How many definitions were compiled (tests count it).
        self.compiles = 0
        #: Reads that found a graph and reads that did not (the Cache tab).
        self.hits = 0
        self.misses = 0

    @staticmethod
    def key(flow_id: str, version: int, run_id: str) -> str:
        return f"draft:{run_id}" if version == 0 else f"{flow_id}:{version}"

    def peek(self, key: str) -> Optional[CompiledGraph]:
        hit = self._graphs.get(key)
        if hit is not None:
            self.hits += 1
            self._graphs.move_to_end(key)
        else:
            self.misses += 1
        return hit

    def compile(self, key: str, flow_id: str, definition: dict[str, Any]) -> CompiledGraph:
        graph = compile_definition(definition, self.registry)
        self.compiles += 1
        self._graphs[key] = graph
        self._graphs.move_to_end(key)
        if not key.startswith("draft:"):
            self._limits_by_flow[flow_id] = graph.limits["maxConcurrentRuns"]
        while len(self._graphs) > self._max:
            self._graphs.popitem(last=False)
        return graph

    def drop(self, key: str) -> None:
        """Drops a graph (a draft run's, when the run ends)."""
        self._graphs.pop(key, None)

    def clear(self) -> None:
        """Drops every graph (an administrator cleared the cache; they compile again on use)."""
        self._graphs.clear()

    def max_concurrent_runs(self, flow_id: str) -> int:
        """``maxConcurrentRuns`` of the flow's newest compiled published version, else the default."""
        return self._limits_by_flow.get(flow_id, DEFAULT_LIMITS["maxConcurrentRuns"])

    @property
    def size(self) -> int:
        return len(self._graphs)
