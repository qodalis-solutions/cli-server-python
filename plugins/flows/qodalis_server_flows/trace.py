"""What a debug run records per step and its limits (contract 23.2).  An ordinary run records none of it."""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from .store import Record

__all__ = [
    "DEBUG_PAUSE_MS",
    "MAX_TRACE_BYTES",
    "MAX_TRACE_EVALUATIONS",
    "MAX_TRACE_VALUE_CHARS",
    "MAX_TRACE_VARS_BYTES",
    "evaluations_of",
    "new_trace",
    "seal_trace",
]

MAX_TRACE_BYTES = 64 * 1024
MAX_TRACE_EVALUATIONS = 50
MAX_TRACE_VALUE_CHARS = 2000
MAX_TRACE_VARS_BYTES = 16 * 1024
#: A paused debug run is cancelled after this long (``debug_timeout``).
DEBUG_PAUSE_MS = 3_600_000


def new_trace() -> Record:
    return {"evaluations": [], "mocked": False, "events": []}


def _text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _cut(value: Any) -> Any:
    text = _text(value)
    if len(text) <= MAX_TRACE_VALUE_CHARS:
        return value
    return text[:MAX_TRACE_VALUE_CHARS] + "…"


def evaluations_of(raw: Any, rendered: Any, schema: Optional[Record] = None, mask: Callable[[Any], Any] = lambda v: v) -> list[Record]:
    """Every template or expression of a step's config with the value it rendered to, in the order of the config: a string with ``{{ }}`` anywhere, and a
    string field the type's schema marks ``format: expression`` at the top level."""
    out: list[Record] = []
    props = (schema or {}).get("properties") or {}

    def walk(r: Any, v: Any, path: str, top: Optional[str]) -> None:
        if len(out) >= MAX_TRACE_EVALUATIONS:
            return
        if isinstance(r, str):
            if "{{" in r or (top is not None and top == path and (props.get(top) or {}).get("format") == "expression"):
                out.append({"path": path, "source": r, "value": _cut(mask(v))})
        elif isinstance(r, list):
            for i, item in enumerate(r):
                walk(item, v[i] if isinstance(v, list) and i < len(v) else None, f"{path}[{i}]", None)
        elif isinstance(r, dict):
            for k, item in r.items():
                walk(item, v.get(k) if isinstance(v, dict) else None, f"{path}.{k}" if path else k, None if path else k)

    walk(raw, rendered, "", None)
    return out


def seal_trace(trace: Record, vars_: Optional[Record] = None) -> Record:
    """The trace as saved: the variables cut at 16 KB, the whole at 64 KB (evaluations, then events, are dropped from the end), ``truncated`` set when something
    was cut."""
    sealed = dict(trace)
    if vars_ is not None:
        sealed["vars"] = {"truncated": True} if len(_text(vars_).encode("utf-8", "surrogatepass")) > MAX_TRACE_VARS_BYTES else vars_
        if sealed["vars"] == {"truncated": True}:
            sealed["truncated"] = True
    while len(_text(sealed).encode("utf-8", "surrogatepass")) > MAX_TRACE_BYTES and (len(sealed["evaluations"]) > 0 or len(sealed["events"]) > 1):
        if sealed["evaluations"]:
            sealed["evaluations"] = sealed["evaluations"][: len(sealed["evaluations"]) // 2]
        else:
            sealed["events"] = sealed["events"][: len(sealed["events"]) // 2 + 1]
        sealed["truncated"] = True
    return sealed
