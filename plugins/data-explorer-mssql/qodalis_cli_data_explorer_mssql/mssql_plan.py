"""Turns the XML plan SQL Server answers under ``SET SHOWPLAN_XML ON`` into a plan tree.  Only the ``RelOp`` elements (the
operators) matter, so a small tolerant scanner reads the tags instead of a full XML parser: the operators nest in the XML as
they nest in the plan, and the operator's own ``Object`` element names the table or index it reads."""

from __future__ import annotations

import re

from qodalis_cli_server_abstractions import DataExplorerPlanNode, DataExplorerProperty

_TAG = re.compile(r"""<(/?)([A-Za-z_][\w:.-]*)((?:[^>"']|"[^"]*"|'[^']*')*?)(/?)>""")
_ATTRIBUTE = re.compile(r"""([\w:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_ENTITIES = {"&lt;": "<", "&gt;": ">", "&amp;": "&", "&quot;": '"', "&apos;": "'"}

#: The attributes of a ``RelOp`` that become properties.
_PROPERTY_ATTRIBUTES = ["EstimateIO", "EstimateCPU", "AvgRowSize", "TableCardinality", "Parallel", "EstimatedExecutionMode"]


def _decode(value: str) -> str:
    return re.sub(r"&(?:lt|gt|amp|quot|apos);", lambda m: _ENTITIES[m.group(0)], value)


def _attributes_of(text: str) -> dict[str, str]:
    return {m.group(1): _decode(m.group(2) if m.group(2) is not None else m.group(3) or "") for m in _ATTRIBUTE.finditer(text)}


def _number_of(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        n = float(value)
    except ValueError:
        return None
    return n if n == n and abs(n) != float("inf") else None


def _unbracket(name: str | None) -> str | None:
    """An object name from the plan (``[dbo]``, ``[Orders]``) without its brackets."""
    if name is None:
        return None
    return re.sub(r"\]$", "", re.sub(r"^\[", "", name))


def _node_of(attributes: dict[str, str]) -> DataExplorerPlanNode:
    physical = attributes.get("PhysicalOp") or "Operator"
    logical = attributes.get("LogicalOp")
    node = DataExplorerPlanNode(label=f"{physical} ({logical})" if logical and logical != physical else physical, children=[])
    cost = _number_of(attributes.get("EstimatedTotalSubtreeCost"))
    rows = _number_of(attributes.get("EstimateRows"))
    if cost is not None:
        node.cost = cost
    if rows is not None:
        node.rows = rows
    properties = [DataExplorerProperty(name=key, value=attributes[key]) for key in _PROPERTY_ATTRIBUTES if key in attributes]
    if properties:
        node.properties = properties
    return node


def _object_detail(attributes: dict[str, str]) -> str | None:
    """The detail an ``Object`` element gives its operator: ``schema.table (index)``."""
    table = _unbracket(attributes.get("Table"))
    if not table:
        return None
    schema = _unbracket(attributes.get("Schema"))
    index = _unbracket(attributes.get("Index"))
    return f"{schema + '.' if schema else ''}{table}{f' ({index})' if index else ''}"


def plan_tree_of(xml: str) -> DataExplorerPlanNode | None:
    """The operators of a showplan XML as a tree: one root when the plan has one top operator, else a ``Query plan`` node
    holding each top operator.  ``None`` when the text holds no ``RelOp`` (the provider then answers the XML as text)."""
    roots: list[DataExplorerPlanNode] = []
    stack: list[DataExplorerPlanNode] = []
    # The element names open at each point, so a closing ``RelOp`` pops the stack and nothing else does
    opened: list[DataExplorerPlanNode | None] = []
    for match in _TAG.finditer(xml):
        closing, name, rest, self_closing = match.group(1), match.group(2), match.group(3), match.group(4)
        if closing:
            if opened:
                node = opened.pop()
                if node is not None and stack:
                    stack.pop()
            continue
        if name == "RelOp":
            node = _node_of(_attributes_of(rest))
            if stack:
                stack[-1].children.append(node)
            else:
                roots.append(node)
            if not self_closing:
                stack.append(node)
                opened.append(node)
            continue
        if name == "Object" and stack:
            current = stack[-1]
            if current.detail is None:
                current.detail = _object_detail(_attributes_of(rest))
        if not self_closing:
            opened.append(None)
    if not roots:
        return None
    return roots[0] if len(roots) == 1 else DataExplorerPlanNode(label="Query plan", children=roots)
