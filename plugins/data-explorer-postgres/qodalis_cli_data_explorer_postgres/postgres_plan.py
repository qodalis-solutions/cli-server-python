"""Turns the answer of PostgreSQL's ``EXPLAIN (FORMAT JSON)`` into a plan tree."""

from __future__ import annotations

import json
from typing import Any

from qodalis_cli_server_abstractions import DataExplorerPlanNode, DataExplorerProperty

#: Keys the label, cost, rows or children already say; every other scalar key becomes a property.
_SHOWN_KEYS = {"Node Type", "Relation Name", "Index Name", "Alias", "Total Cost", "Plan Rows", "Plans"}

#: The conditions a node can carry, shown as its detail in this order.
_CONDITION_KEYS = ["Index Cond", "Recheck Cond", "Hash Cond", "Merge Cond", "Join Filter", "Filter", "Sort Key", "Group Key"]


def js_text(value: Any) -> str:
    """A scalar as JavaScript's ``String(value)`` writes it, so the servers answer the same text."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    return str(value)


def _text(value: Any) -> str:
    return ", ".join(js_text(v) for v in value) if isinstance(value, list) else js_text(value)


def _node_of(plan: dict[str, Any]) -> DataExplorerPlanNode:
    label = str(plan.get("Node Type", "Plan"))
    if isinstance(plan.get("Index Name"), str):
        label += f" using {plan['Index Name']}"
    if isinstance(plan.get("Relation Name"), str):
        label += f" on {plan['Relation Name']}"
    detail = "; ".join(f"{key}: {_text(plan[key])}" for key in _CONDITION_KEYS if key in plan)
    properties = [
        DataExplorerProperty(name=key, value=js_text(value))
        for key, value in plan.items()
        if key not in _SHOWN_KEYS and key not in _CONDITION_KEYS and value is not None and not isinstance(value, (dict, list))
    ]
    node = DataExplorerPlanNode(label=label, children=[])
    if detail:
        node.detail = detail
    total_cost = plan.get("Total Cost")
    if isinstance(total_cost, (int, float)) and not isinstance(total_cost, bool):
        node.cost = total_cost
    plan_rows = plan.get("Plan Rows")
    if isinstance(plan_rows, (int, float)) and not isinstance(plan_rows, bool):
        node.rows = plan_rows
    if properties:
        node.properties = properties
    children = plan.get("Plans")
    if isinstance(children, list):
        node.children = [_node_of(c) for c in children if isinstance(c, dict)]
    return node


def plan_tree_of(answer: Any) -> DataExplorerPlanNode | None:
    """The tree of an ``EXPLAIN (FORMAT JSON)`` answer (a list with one object holding ``Plan``, or the same as text), or
    ``None`` when the answer has another shape."""
    value = answer
    if isinstance(value, (str, bytes)):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    first = value[0] if isinstance(value, list) and value else value
    plan = first.get("Plan") if isinstance(first, dict) else None
    return _node_of(plan) if isinstance(plan, dict) else None
