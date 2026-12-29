"""What a ``queued`` or ``waiting`` run waits for (contract 23.1).  The engine writes the facts with the park (:func:`describe_wait`); the answer of
the API is built here (:func:`waiting_for`): the stored kinds come from the run row, ``queue`` and ``worker`` are worked out from the queued run."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Callable, Optional

from .clock import parse_iso
from .store import FlowsStore, Record

__all__ = [
    "MAX_WAIT_DATA_BYTES",
    "MAX_WAIT_DETAIL",
    "STORED_WAIT_KINDS",
    "WAIT_KINDS",
    "WORKER_WAIT_MS",
    "describe_wait",
    "seal_wait_data",
    "waiting_for",
]

STORED_WAIT_KINDS = ("task", "event", "timer", "retry", "subflow", "debugger")
WAIT_KINDS = (*STORED_WAIT_KINDS, "queue", "worker")
#: A queued run with no other reason is "waiting for a worker" after this long.
WORKER_WAIT_MS = 10_000
MAX_WAIT_DETAIL = 200
#: ``waitingFor.data`` as stored (column ``WaitDataJson``).
MAX_WAIT_DATA_BYTES = 2048
_EPOCH = "1970-01-01T00:00:00.000Z"
_NO_DEADLINE = "9999-12-31T23:59:59.999Z"


def _cut(text: str) -> str:
    return text if len(text) <= MAX_WAIT_DETAIL else text[: MAX_WAIT_DETAIL - 1] + "…"


def _actors_text(actors: Any) -> str:
    parts: list[str] = []
    if isinstance(actors, dict):
        if actors.get("users"):
            parts.append("users " + ", ".join(actors["users"]))
        if actors.get("groups"):
            parts.append("groups " + ", ".join(actors["groups"]))
        if actors.get("permission"):
            parts.append(f"permission {actors['permission']}")
    return "; ".join(parts)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass"))


def seal_wait_data(data: Optional[Record]) -> Optional[Record]:
    """The facts of a wait as stored: at most 2 KB.  ``error`` is cut at 200 characters; when the whole would still be larger, a long ``match`` or ``actors``
    is replaced by ``{"truncated": true}`` (the field stays, only its content goes)."""
    if not data:
        return None
    sealed = dict(data)
    if isinstance(sealed.get("error"), str):
        sealed["error"] = _cut(sealed["error"])
    for key in ("match", "actors"):
        if _size(sealed) <= MAX_WAIT_DATA_BYTES:
            break
        if key in sealed:
            sealed[key] = {"truncated": True}
    return sealed


def describe_wait(kind: str, row: Optional[Record], attempt: Optional[int], retries: Optional[int], wake_at: str, step_name: str) -> Record:
    """What the engine writes with a park: ``ref`` (the task, the event type, the child run), ``detail`` (the line, at most 200 characters) and ``data``
    (the facts as fields)."""
    note = row.get("output") if row and isinstance(row.get("output"), dict) else {}
    if kind == "task":
        if isinstance(note.get("taskId"), str):
            actors = note.get("actors") if isinstance(note.get("actors"), dict) else {}
            return {"ref": note["taskId"], "detail": _cut(f"{note.get('title') or ''}: {_actors_text(actors)}"),
                    "data": {"title": str(note.get("title") or ""), "actors": {"users": list(actors.get("users") or []), "groups": list(actors.get("groups") or []),
                                                                                 **({"permission": actors["permission"]} if actors.get("permission") else {})}}}
        return {}
    if kind == "event":
        if isinstance(note.get("event"), str):
            match = note.get("match")
            text = f"{note['event']}{' matching ' + json.dumps(match, ensure_ascii=False, separators=(',', ':')) if match else ''}{' where ' + str(note['filter']) if note.get('filter') else ''}"
            return {"ref": note["event"], "detail": _cut(text), "data": {"type": note["event"], "match": match if isinstance(match, dict) else {}}}
        return {}
    if kind == "timer":
        return {"detail": "until it is signalled" if wake_at == _NO_DEADLINE else f"until {wake_at}"}
    if kind == "retry":
        message = ((row or {}).get("error") or {}).get("message") or "the step failed"
        max_attempts = retries + 1 if retries is not None else None
        text = f"attempt {attempt if attempt is not None else '?'}{f' of {max_attempts}' if max_attempts is not None else ''}: {message}"
        return {"detail": _cut(text), "data": {"attempt": attempt, "maxAttempts": max_attempts, "error": _cut(str(message))}}
    if kind == "subflow":
        if isinstance(note.get("runId"), str):
            flow = note.get("flow") if isinstance(note.get("flow"), str) else None
            return {"ref": note["runId"], **({"detail": _cut(flow)} if flow else {}), **({"data": {"flow": flow}} if flow else {})}
        return {}
    if kind == "debugger":
        return {"detail": _cut(f"paused before {step_name}"), "data": {"step": step_name}}
    return {}


async def waiting_for(run: Record, store: FlowsStore, now: Callable[[], datetime], active: Optional[dict[str, int]] = None,
                      max_concurrent: Optional[Callable[[str], float]] = None, with_child: bool = False) -> Optional[Record]:
    """The answer for one run (a list row or a record); ``with_child`` adds the child's status to a ``subflow`` wait."""
    if run["status"] == "queued":
        since = run["createdAt"]
        limit = max_concurrent(run["flowId"]) if max_concurrent else None
        count = active.get(run["flowId"], 0) if active is not None else None
        if limit is not None and count is not None and count >= limit:
            return {"kind": "queue", "since": since, "detail": f"{count} of {int(limit)} runs of this flow are active", "data": {"active": count, "max": int(limit)}}
        if now().timestamp() * 1000 - parse_iso(since) > WORKER_WAIT_MS:
            return {"kind": "worker", "since": since, "detail": "no worker picked it up"}
        return None
    if run["status"] != "waiting" or not run.get("waitKind") or not run.get("waitSince"):
        return None
    wake = run.get("wakeAt")
    out: Record = {"kind": run["waitKind"], **({"nodeId": run["waitNodeId"]} if run.get("waitNodeId") else {}), "since": run["waitSince"]}
    if wake and wake not in (_NO_DEADLINE, _EPOCH):
        out["until"] = wake
    if run.get("waitRef"):
        out["ref"] = run["waitRef"]
    if run.get("waitDetail"):
        out["detail"] = run["waitDetail"]
    if run.get("waitData"):
        out["data"] = dict(run["waitData"])
    if with_child and run["waitKind"] == "subflow" and run.get("waitRef"):
        child = await store.get_run(run["waitRef"])
        if child:
            out["detail"] = f"{run.get('waitDetail') or child['flowName']} ({child['status']})"
            out["data"] = {**(out.get("data") or {"flow": child["flowName"]}), "status": child["status"]}
    return out

