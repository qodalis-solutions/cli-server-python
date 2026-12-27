"""Turns the answer of MySQL's ``EXPLAIN FORMAT=JSON`` into a plan tree.  MariaDB answers another shape; a shape this reader
does not know gives ``None``, and the provider then shows the JSON as text."""

from __future__ import annotations

import json
from typing import Any

from qodalis_cli_server_abstractions import DataExplorerPlanNode, DataExplorerProperty

#: Operations that wrap the rest of the block, with the label they get.
_WRAPPERS = {
    "ordering_operation": "Order",
    "grouping_operation": "Group",
    "duplicates_removal": "Remove duplicates",
    "buffer_result": "Buffer result",
    "windowing": "Window",
}


def _js_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    return str(value)


def _number_of(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value if value == value else None
    if isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
        return number if number == number and abs(number) != float("inf") else None
    return None


def _properties_of(source: dict[str, Any], skip: set[str]) -> list[DataExplorerProperty]:
    """The scalar entries of an object (and the arrays of scalars, joined) as properties, minus the keys already shown."""
    properties: list[DataExplorerProperty] = []
    for key, value in source.items():
        if key in skip or value is None:
            continue
        if isinstance(value, list) and all(not isinstance(v, (dict, list)) for v in value):
            properties.append(DataExplorerProperty(name=key, value=", ".join(_js_text(v) for v in value)))
        elif not isinstance(value, (dict, list)):
            properties.append(DataExplorerProperty(name=key, value=_js_text(value)))
    return properties


def _with_properties(node: DataExplorerPlanNode, properties: list[DataExplorerProperty]) -> DataExplorerPlanNode:
    if properties:
        node.properties = properties
    return node


def _table_node(table: dict[str, Any]) -> DataExplorerPlanNode:
    """The node of a ``table`` entry: the table, how it is read, its cost and rows."""
    access = table.get("access_type") if isinstance(table.get("access_type"), str) else None
    name = table["table_name"] if isinstance(table.get("table_name"), str) else "table"
    label = f"{access} on {name}" if access else name
    if isinstance(table.get("key"), str):
        label += f" using {table['key']}"
    cost_info = table.get("cost_info")
    cost = _number_of(cost_info.get("prefix_cost")) if isinstance(cost_info, dict) else None
    rows = _number_of(table.get("rows_examined_per_scan"))
    node = DataExplorerPlanNode(label=label, children=[])
    if isinstance(table.get("attached_condition"), str):
        node.detail = table["attached_condition"]
    if cost is not None:
        node.cost = cost
    if rows is not None:
        node.rows = rows
    _with_properties(node, _properties_of(table, {"table_name", "access_type", "key", "attached_condition", "rows_examined_per_scan"}))
    materialized = table.get("materialized_from_subquery")
    if isinstance(materialized, dict) and isinstance(materialized.get("query_block"), dict):
        node.children.append(_block_node(materialized["query_block"], "Materialized subquery"))
    node.children.extend(_subquery_nodes(table))
    return node


def _subquery_nodes(source: dict[str, Any]) -> list[DataExplorerPlanNode]:
    """Subqueries a block or table lists under ``*_subqueries`` keys."""
    nodes: list[DataExplorerPlanNode] = []
    for key, value in source.items():
        if not key.endswith("_subqueries") or not isinstance(value, list):
            continue
        for sub in value:
            if isinstance(sub, dict) and isinstance(sub.get("query_block"), dict):
                nodes.append(_block_node(sub["query_block"], "Subquery"))
    return nodes


def _children_of(container: dict[str, Any]) -> list[DataExplorerPlanNode]:
    """The nodes a block, or an operation inside one, holds."""
    nodes: list[DataExplorerPlanNode] = []
    if isinstance(container.get("nested_loop"), list):
        loop = DataExplorerPlanNode(label="Nested loop", children=[])
        for item in container["nested_loop"]:
            if isinstance(item, dict):
                loop.children.extend(_children_of(item))
        nodes.append(loop)
    if isinstance(container.get("table"), dict):
        nodes.append(_table_node(container["table"]))
    for key, label in _WRAPPERS.items():
        inner = container.get(key)
        if not isinstance(inner, dict):
            continue
        node = DataExplorerPlanNode(label=label, children=_children_of(inner))
        _with_properties(node, _properties_of(inner, set()))
        nodes.append(node)
    union_result = container.get("union_result")
    if isinstance(union_result, dict):
        union = DataExplorerPlanNode(label="Union", children=[])
        specs = union_result.get("query_specifications")
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, dict) and isinstance(spec.get("query_block"), dict):
                    union.children.append(_block_node(spec["query_block"], "Query block"))
        _with_properties(union, _properties_of(union_result, set()))
        nodes.append(union)
    nodes.extend(_subquery_nodes(container))
    return nodes


def _block_node(block: dict[str, Any], fallback_label: str) -> DataExplorerPlanNode:
    select_id = _number_of(block.get("select_id"))
    label = fallback_label if select_id is None else f"{fallback_label} #{_js_text(select_id)}"
    node = DataExplorerPlanNode(label=label, children=_children_of(block))
    if isinstance(block.get("message"), str):
        node.detail = block["message"]
    cost_info = block.get("cost_info")
    cost = _number_of(cost_info.get("query_cost")) if isinstance(cost_info, dict) else None
    if cost is not None:
        node.cost = cost
    return node


def plan_tree_of(answer: Any) -> DataExplorerPlanNode | None:
    """The tree of an ``EXPLAIN FORMAT=JSON`` answer (an object with ``query_block``, or the same as text), or ``None``."""
    value = answer
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or not isinstance(value.get("query_block"), dict):
        return None
    node = _block_node(value["query_block"], "Query block")
    return node if node.children or node.detail is not None else None
