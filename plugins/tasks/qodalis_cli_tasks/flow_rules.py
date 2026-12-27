"""The pure rules of the flows and tasks plugins together (spec section 19): which task events start a flow with the trigger ``trigger.task``,
when a flow does not start itself, how deep a chain of flows may go, and when ``tasks.wait`` is satisfied.  No store, no clock; the shared vectors
(``2026-12-27-tasks-flows-vectors.json``) judge the Node, Python and .NET ports by the same cases."""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence

from .model import CATEGORIES, loose_name

__all__ = [
    "DEFAULT_FLOW_TASKS_PER_HOUR", "DEFAULT_FLOW_TASKS_PER_RUN", "DEFAULT_WAIT_MS", "FLOW_TRIGGER_MAX_DEPTH", "MAX_WAIT_MS", "TRIGGER_ON", "decide_task_trigger",
    "flow_limit_decision", "flow_source_ref", "parse_source_ref", "parse_wait_timeout", "publish_decision", "publish_refusal_text", "read_trigger_config",
    "run_data_decision", "task_trigger_prefilter", "trigger_config_problems", "trigger_event_types", "wait_config_problems", "wait_reached", "wait_resolution",
    "wait_target",
]

#: A run started by a task event may itself change tasks, which start more runs: the chain stops here (the sixth run is dropped and logged).
FLOW_TRIGGER_MAX_DEPTH = 5

TRIGGER_ON = ("created", "moved", "commented")
_EVENT_OF = {"created": "task:created", "moved": "task:moved", "commented": "task:commented"}


def trigger_event_types(on: Sequence[str]) -> list[str]:
    return [_EVENT_OF[o] for o in on]


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def _as_list(value: Any) -> list[Any]:
    return [] if value is None else value if isinstance(value, list) else [value]


def _given(value: Any) -> bool:
    return value is not None and value != ""


def trigger_config_problems(config: Any) -> list[dict[str, str]]:
    """The problems of a trigger config as written (none: it can be read with :func:`read_trigger_config`)."""
    out: list[dict[str, str]] = []
    c = config if _is_object(config) else {}
    on = _as_list(c.get("on"))
    if not on:
        out.append({"field": "on", "message": "on is required: one or more of created, moved, commented"})
    for o in on:
        if o not in TRIGGER_ON:
            out.append({"field": "on", "message": f"on must be some of {', '.join(TRIGGER_ON)}"})
    project = c.get("project")
    if not isinstance(project, str) or not project.strip():
        out.append({"field": "project", "message": "project is required: the key of a project the flow is a member of"})
    has_status, has_category = _given(c.get("toStatus")), _given(c.get("toCategory"))
    if has_status and not isinstance(c.get("toStatus"), str):
        out.append({"field": "toStatus", "message": "toStatus must be the name of a status"})
    if has_category and c.get("toCategory") not in CATEGORIES:
        out.append({"field": "toCategory", "message": f"toCategory must be one of {', '.join(CATEGORIES)}"})
    if has_status and has_category:
        out.append({"field": "toCategory", "message": "give toStatus or toCategory, not both"})
    if (has_status or has_category) and on and "moved" not in on:
        out.append({"field": "toStatus" if has_status else "toCategory", "message": "toStatus and toCategory apply to moved: add moved to on"})
    return out


def read_trigger_config(config: Any) -> dict[str, Any]:
    """The config read from what was written (call :func:`trigger_config_problems` first): ``on`` as a list without repeats in the canonical order,
    the project key upper-case."""
    c = config if _is_object(config) else {}
    listed = _as_list(c.get("on"))
    out: dict[str, Any] = {"on": [o for o in TRIGGER_ON if o in listed], "project": c["project"].strip().upper() if isinstance(c.get("project"), str) else ""}
    if isinstance(c.get("toStatus"), str) and c["toStatus"].strip():
        out["toStatus"] = c["toStatus"].strip()
    if isinstance(c.get("toCategory"), str) and c["toCategory"] in CATEGORIES:
        out["toCategory"] = c["toCategory"]
    return out


def _event_kind(event: dict[str, Any]) -> Optional[str]:
    return next((o for o in TRIGGER_ON if _EVENT_OF[o] == event.get("type")), None)


def _data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def _actor_flow_id(event: dict[str, Any]) -> Any:
    actor = _data(event).get("actor")
    return actor.get("flowId") if isinstance(actor, dict) else None


def decide_task_trigger(config: dict[str, Any], flow_id: str, event: dict[str, Any], statuses: Sequence[dict[str, Any]] = ()) -> dict[str, Any]:
    """Whether a task event starts a flow with this trigger config (the membership of the flow in the project is checked separately, with the store):
    the event is one of ``on`` (a comment that was edited or deleted is not a ``commented``); it is in the project; for ``moved``, the status (by name,
    among the project's ``statuses``) or category it moved to; the change was not made by a step of the flow itself (a flow never starts itself;
    another flow's change does start it); and the chain of flows is not deeper than :data:`FLOW_TRIGGER_MAX_DEPTH` (``hops``)."""
    on = _event_kind(event)
    if on is None or on not in config["on"]:
        return {"start": False, "reason": "event"}
    data = _data(event)
    if str(data.get("projectKey") or "").upper() != config["project"].upper():
        return {"start": False, "reason": "project"}
    action = data.get("commentAction")
    if on == "commented" and action is not None and action != "added":
        return {"start": False, "reason": "event"}
    if on == "moved":
        # The event names the status by id (never by name: an event carries no values); its name is the project's status of that id
        if "toStatus" in config:
            name = next((s["name"] for s in statuses if s["id"] == data.get("toStatusId")), "")
            if loose_name(name) != loose_name(config["toStatus"]):
                return {"start": False, "reason": "status"}
        if "toCategory" in config and data.get("toCategory") != config["toCategory"]:
            return {"start": False, "reason": "category"}
    actor_flow = _actor_flow_id(event)
    if actor_flow is not None and actor_flow == flow_id:
        return {"start": False, "reason": "self"}
    if (event.get("hops") or 0) >= FLOW_TRIGGER_MAX_DEPTH:
        return {"start": False, "reason": "depth"}
    return {"start": True}


def task_trigger_prefilter(config: dict[str, Any], flow_id: str, event: dict[str, Any]) -> bool:
    """The cheap, synchronous part of :func:`decide_task_trigger`, for the flows plugin to call before a flow is counted or admitted: the event is one
    of ``on``, in the project, a comment that was added, a move to the category asked for, and not the flow's own change.  It leaves out what needs the
    store (the name of the status, the membership) and the depth, which the flows plugin judges for the events that pass."""
    on = _event_kind(event)
    if on is None or on not in config["on"]:
        return False
    data = _data(event)
    if str(data.get("projectKey") or "").upper() != config["project"].upper():
        return False
    action = data.get("commentAction")
    if on == "commented" and action is not None and action != "added":
        return False
    if on == "moved" and "toCategory" in config and data.get("toCategory") != config["toCategory"]:
        return False
    actor_flow = _actor_flow_id(event)
    return not (actor_flow is not None and actor_flow == flow_id)


# ---------------------------------------------------------------------------------------------------------------- tasks.wait


def wait_config_problems(config: Any) -> list[dict[str, str]]:
    c = config if _is_object(config) else {}
    out: list[dict[str, str]] = []
    has_status, has_category = _given(c.get("status")), _given(c.get("category"))
    if has_status and not isinstance(c.get("status"), str):
        out.append({"field": "status", "message": "status must be the name of a status"})
    if has_category and c.get("category") not in CATEGORIES:
        out.append({"field": "category", "message": f"category must be one of {', '.join(CATEGORIES)}"})
    if has_status and has_category:
        out.append({"field": "category", "message": "give status or category, not both"})
    return out


def wait_target(config: Any) -> dict[str, str]:
    """What ``tasks.wait`` waits for: a status by name, or a category (default ``done``)."""
    c = config if _is_object(config) else {}
    if isinstance(c.get("status"), str) and c["status"].strip():
        return {"status": c["status"].strip()}
    return {"category": c["category"] if isinstance(c.get("category"), str) and c["category"] in CATEGORIES else "done"}


def wait_reached(target: dict[str, str], status: dict[str, Any]) -> bool:
    """Whether a task in this status has reached the target: the status name by the one matcher, or the category."""
    if "status" in target:
        return loose_name(status["name"]) == loose_name(target["status"])
    return status["category"] == target.get("category")


def wait_resolution(target: dict[str, str], event_type: str, current: Any, moved: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """What an event does to a wait.  ``task:deleted`` leaves by ``deleted``.  A task the flow can no longer read (``current`` is ``"forbidden"``:
    membership removed, grant revoked) fails the wait with ``forbidden``; one that is gone (``current`` is ``None``) leaves by ``deleted``.
    ``task:moved`` is judged by where it moved (``moved``, when given), so a task reopened before the event is processed still counts; otherwise,
    and for ``task:updated``, by the task as it is now (``current``).  Anything else keeps waiting."""
    if event_type == "task:deleted":
        return {"resolved": True, "port": "deleted"}
    if event_type not in ("task:moved", "task:updated"):
        return {"resolved": False}
    if current == "forbidden":
        return {"resolved": True, "error": "forbidden"}
    if current is None:
        return {"resolved": True, "port": "deleted"}
    if event_type == "task:moved" and moved and ("toCategory" in moved or "toStatusName" in moved):
        if "status" in target:
            reached = loose_name(moved.get("toStatusName") or "") == loose_name(target["status"])
        else:
            reached = moved.get("toCategory") == target.get("category")
        return {"resolved": True, "port": "out"} if reached else {"resolved": False}
    return {"resolved": True, "port": "out"} if wait_reached(target, current["status"]) else {"resolved": False}


# ---------------------------------------------------------------------------------------------------------------- run data and publishing (spec 19.1)


def run_data_decision(callerAdmin: bool, projects: Sequence[dict[str, Any]]) -> bool:  # noqa: N803
    """May a caller read what the runs of a flow hold (input, outputs, variables, error texts)?  ``tasks:admin`` always; otherwise the caller must be
    able to see every private project the flow is a member of.  ``flows:admin`` does not count here."""
    return callerAdmin or all(not p["private"] or p["callerCanSee"] for p in projects)


_RANK = {"viewer": 1, "member": 2, "admin": 3}


def publish_decision(callerAdmin: bool, flowGrantsAdmin: bool, projects: Sequence[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
    """May a caller put a version of a flow live (publish, enable, run the draft)?  ``tasks:admin`` always.  Otherwise, in each project the flow is a
    member of, the caller's role must be at least the flow's; a version that grants ``tasks:admin`` to the flow needs a caller who holds it.
    ``callerRole`` is ``None`` where the caller cannot see the project."""
    if callerAdmin:
        return {"allowed": True, "visible": [], "hidden": 0, "needsAdmin": False}
    refused = [p for p in projects if p["callerRole"] is None or _RANK[p["callerRole"]] < _RANK[p["flowRole"]]]
    visible = sorted(p["key"] for p in refused if p["callerRole"] is not None)
    hidden = len(refused) - len(visible)
    return {"allowed": not refused and not flowGrantsAdmin, "visible": visible, "hidden": hidden, "needsAdmin": flowGrantsAdmin}


def publish_refusal_text(decision: dict[str, Any]) -> str:
    """The text of a refusal: the visible projects by key, "and N they cannot see" for the rest."""
    if decision["needsAdmin"] and not decision["visible"] and not decision["hidden"]:
        return "granting tasks:admin to a flow needs tasks:admin"
    parts = [*decision["visible"], *([f"{'and ' if decision['visible'] else ''}{decision['hidden']} they cannot see"] if decision["hidden"] else [])]
    joined = ", ".join(parts).replace(", and ", " and ")
    return f"the flow acts in projects where you do not have its role: {joined}{'; granting tasks:admin to a flow needs tasks:admin' if decision['needsAdmin'] else ''}"


# ---------------------------------------------------------------------------------------------------------------- limits and source references (spec 19.1)

DEFAULT_FLOW_TASKS_PER_RUN = 100
DEFAULT_FLOW_TASKS_PER_HOUR = 1000


def flow_limit_decision(perRun: int, perHour: int, inRun: int, inHour: int) -> dict[str, Any]:  # noqa: N803
    """``limit_reached`` when a flow made as many tasks as allowed in the run or in the last hour (0: no limit).  The run is judged first."""
    if perRun > 0 and inRun >= perRun:
        return {"ok": False, "limit": "run", "max": perRun}
    if perHour > 0 and inHour >= perHour:
        return {"ok": False, "limit": "hour", "max": perHour}
    return {"ok": True}


def flow_source_ref(run_id: str, node_id: str, visit: int) -> str:
    """The ``sourceRef`` of a task or comment a step made: ``<runId>:<nodeId>:<visit>``."""
    return f"{run_id}:{node_id}:{visit}"


def parse_source_ref(ref: Any) -> Optional[dict[str, Any]]:
    """What a ``sourceRef`` names: the run (the text before the first ``:``; an older task has only the run id) and, from a step, its node and visit."""
    if not isinstance(ref, str) or not ref:
        return None
    first = ref.find(":")
    if first < 0:
        return {"runId": ref}
    run_id = ref[:first]
    if not run_id:
        return None
    last = ref.rfind(":")
    tail = ref[last + 1:]
    if last == first or not re.fullmatch(r"\d+", tail):
        return {"runId": run_id}
    return {"runId": run_id, "nodeId": ref[first + 1:last], "visit": int(tail)}


# ---------------------------------------------------------------------------------------------------------------- the wait's time

DEFAULT_WAIT_MS = 7 * 86_400_000
MAX_WAIT_MS = 30 * 86_400_000
_WAIT_DURATION = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)\Z")
_WAIT_UNITS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000}


def parse_wait_timeout(value: Any) -> dict[str, Any]:
    """The time of ``tasks.wait`` as a duration text: a number and ``ms``, ``s``, ``m``, ``h`` or ``d`` (a fraction is fine, no spaces, no other
    units, case matters).  Absent, null or empty: 7 days.  At most 30 days; zero and anything else is an error."""
    if value is None or value == "":
        return {"ms": DEFAULT_WAIT_MS}
    m = _WAIT_DURATION.match(value if isinstance(value, str) else str(value))
    ms = float(m.group(1)) * _WAIT_UNITS[m.group(2)] if m else None
    if ms is None or ms <= 0:
        return {"error": "timeout must be a duration such as 30s, 5m or 2d"}
    if ms > MAX_WAIT_MS:
        return {"error": "a wait is at most 30 days"}
    return {"ms": int(ms) if float(ms).is_integer() else ms}


def task_trigger_refusal(grants_use: bool, member: bool, project: str) -> Optional[dict[str, str]]:
    """Why a ``trigger.task`` refuses an event that passed its prefilter for a reason the flow's owner must fix (shown as the flow's last trigger error):
    the flow is not granted ``tasks:use`` (``forbidden``, judged first), or is not a member of the project its own config names (``not_member``;
    ``tasks:admin`` is no membership).  The message names only the key from the flow's config, never data of the event.  ``None``: no refusal."""
    if not grants_use:
        return {"code": "forbidden", "message": "the flow is not granted tasks:use"}
    if not member:
        return {"code": "not_member", "message": f"the flow is not a member of the project {project}"}
    return None
