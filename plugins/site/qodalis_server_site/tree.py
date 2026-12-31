"""Walks over parsed documents (pages, parts): structure, never the text of their JSON (Node: ``plugins/site/tree.ts``)."""
from __future__ import annotations

from typing import Any, Callable

_MAX_DEPTH = 200


def for_each_block(documents: Any, visit: Callable[[dict], None]) -> None:
    """Calls ``visit`` for every block in documents (any depth: the ``blocks`` and ``children`` lists of the trees); a text that merely contains ``"type":"x"`` is not a block."""

    def walk(node: Any, depth: int) -> None:
        if depth > _MAX_DEPTH or not isinstance(node, (dict, list)):
            return
        if isinstance(node, list):
            for item in node:
                walk(item, depth + 1)
            return
        for key, value in node.items():
            if key in ("blocks", "children") and isinstance(value, list):
                for block in value:
                    if isinstance(block, dict) and isinstance(block.get("type"), str):
                        visit(block)
            walk(value, depth + 1)

    walk(documents, 0)


def parse_source(source: str) -> Any:
    """The source a version was published from, parsed; ``None`` when it is not JSON."""
    import json
    try:
        return json.loads(source)
    except ValueError:
        return None


def block_types_of(documents: Any) -> set[str]:
    """The types of the blocks in documents."""
    out: set[str] = set()
    for_each_block(documents, lambda b: out.add(b["type"]))
    return out


def tree_has(node: Any, test: Callable[[dict], bool], depth: int = 0) -> bool:
    """Whether an object of the document tree (a parsed document, never its text) satisfies ``test``: a structural walk, so text that looks like JSON never matches."""
    if depth > _MAX_DEPTH or not isinstance(node, (dict, list)):
        return False
    if isinstance(node, list):
        return any(tree_has(x, test, depth + 1) for x in node)
    return bool(test(node)) or any(tree_has(x, test, depth + 1) for x in node.values())


def has_text_binding(node: Any, name: str) -> bool:
    """A binding to the text ``name`` (``{"bind": {"text": name}}``) anywhere in the tree."""
    return tree_has(node, lambda o: isinstance(o.get("bind"), dict) and o["bind"].get("text") == name)
