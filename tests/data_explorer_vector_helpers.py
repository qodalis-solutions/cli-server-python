"""The shared data explorer test vectors (spec: web-cli ``docs/superpowers/specs/2026-12-26-data-explorer-vectors.json``)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

# The data explorer plugin is not pip-installed in CI: import its sources.
_PLUGIN = os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer")
if _PLUGIN not in sys.path:
    sys.path.insert(0, _PLUGIN)

VECTORS_NAME = "2026-12-26-data-explorer-vectors.json"
VECTORS_PATH = Path(__file__).parent / "fixtures" / VECTORS_NAME


def load_vectors() -> dict[str, list[dict[str, Any]]]:
    """The vectors, by section."""
    return json.loads(VECTORS_PATH.read_text(encoding="utf-8"))


def same(a: Any, b: Any) -> bool:
    """Equality that tells ``True`` from ``1`` (as JSON does) and compares lists and dicts deeply."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return list(a) == list(b) and all(same(a[k], b[k]) for k in a) or (set(a) == set(b) and all(same(a[k], b[k]) for k in a))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    return type(a) is type(b) and a == b
