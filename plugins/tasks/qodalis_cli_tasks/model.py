"""The model of the tasks plugin and its pure rules (keys and refs, limits, statuses and categories, who sees what, mentions, the place a
moved task takes).  Nothing here touches a store, a clock or the network, so the shared vectors (``2026-12-26-tasks-vectors.json``) judge the
Node, Python and .NET ports by the same cases.

Records are plain dicts with the camelCase keys of the API:

* project: ``id, key, name, description, private, archivedAt, nextNumber, version, createdAt, updatedAt``;
* member: ``projectId, kind ('user'|'group'), subjectId, role ('viewer'|'member'|'admin')``;
* status: ``id, projectId, name, category ('todo'|'active'|'done'), position, color``; label: ``id, projectId, name, color``;
* task: ``id, projectId, number, title, description, statusId, priority, reporterId, parentId, dueAt, startAt, rank, completedAt, version,
  source, sourceRef, deletedAt, createdAt, updatedAt, assignees, labels``;
* comment: ``id, taskId, authorId, body, editedAt, deletedAt, createdAt, updatedAt``;
* activity: ``id, taskId, actorId, at, kind, field, from, to``; mention: ``id, taskId, commentId, userId, byId, at, readAt``;
* anchor: ``{id, rank}``; move window: ``{last, before?: {anchor, prev}, after?: {anchor, next}}``; move plan ``{rank, renumber}`` or ``{tie: True}``;
* access subject: ``{userId?, groups, use, admin}``; a parsed ref ``{kind: 'ref', key, number}`` or ``{kind: 'id', id}``.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from calendar import monthrange
from typing import Any, Callable, Optional, Sequence

from .ranks import MAX_RANK_LENGTH, RankError, is_rank, rank_after, rank_between

__all__ = [
    "CATEGORIES",
    "DEFAULT_STATUSES",
    "LIMITS",
    "MAX_TASK_NUMBER",
    "FLOW_ACTOR_PREFIX",
    "MEMBER_KINDS",
    "NIL_ID",
    "PRIORITIES",
    "PRIORITY_WEIGHT",
    "PROJECT_KEY_PATTERN",
    "ROLES",
    "TASKS_PERMISSIONS",
    "TASKS_PLUGIN_ID",
    "TASKS_PREFIX",
    "added_mention_names",
    "can_see_project",
    "flow_actor_id",
    "is_flow_actor_id",
    "change_category_problem",
    "completed_at_after",
    "default_status_of",
    "delete_status_problem",
    "format_ref",
    "is_project_key",
    "is_uuid",
    "parse_date_text",
    "parse_due_day",
    "parse_mentions",
    "parse_project_ref",
    "parse_task_ref",
    "plan_move",
    "plan_placement",
    "plan_placement_async",
    "role_at_least",
    "role_in",
    "is_member_of",
    "loose_name",
    "status_move_data",
    "text_length",
    "usable_rank",
    "within_limit",
    "workflow_problems",
]

TASKS_PLUGIN_ID = "tasks"
TASKS_PERMISSIONS = {"use": "tasks:use", "admin": "tasks:admin"}
TASKS_PREFIX = "/api/v1/qcli/tasks"

ROLES = ("viewer", "member", "admin")
CATEGORIES = ("todo", "active", "done")
PRIORITIES = ("none", "low", "medium", "high", "urgent")
MEMBER_KINDS = ("user", "group", "flow")
#: The id a flow has as a reporter, a comment author and an actor of the history: ``flow:<flowId>`` (the name is read from the flows plugin).
FLOW_ACTOR_PREFIX = "flow:"


def flow_actor_id(flow_id: str) -> str:
    return f"{FLOW_ACTOR_PREFIX}{flow_id}"


def is_flow_actor_id(id_: str) -> bool:
    return id_.startswith(FLOW_ACTOR_PREFIX)

#: The weight of a priority in the order of My work (urgent first).
PRIORITY_WEIGHT = {"none": 0, "low": 1, "medium": 2, "high": 3, "urgent": 4}

#: Section 4 (the first group) and the limits this version adds where the spec was silent (the rest).
LIMITS = {
    "title": 300,
    "description": 50_000,
    "comment": 50_000,
    "labelsPerProject": 50,
    "statusesPerProject": 20,
    "assigneesPerTask": 20,
    "labelsPerTask": 10,
    # Settled by Node
    "projectName": 100,
    "projectDescription": 5_000,
    "statusName": 50,
    "labelName": 50,
    "membersPerProject": 1_000,
    "bulkRefs": 200,
    "boardPageSize": 50,
    "maxPageSize": 100,
}


def within_limit(limit: str, n: Any) -> bool:
    """Whether a length or a count is within the limit (a text's length is counted in Unicode code points)."""
    return isinstance(n, int) and not isinstance(n, bool) and 0 <= n <= LIMITS[limit]


def text_length(text: str) -> int:
    """The length of a text in Unicode code points."""
    return len(text)


# ------------------------------------------------------------------------------------------------------------ keys and refs

#: A project key: 2 to 10 upper-case letters and digits, starting with a letter.
PROJECT_KEY_PATTERN = re.compile(r"[A-Z][A-Z0-9]{1,9}")
_UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_REF_PATTERN = re.compile(r"([A-Z][A-Z0-9]{1,9})-([1-9][0-9]{0,9})")
MAX_TASK_NUMBER = 2_147_483_647
#: Matches no row: a lookup that must cost the same as a real one uses it.
NIL_ID = "00000000-0000-0000-0000-000000000000"


def is_project_key(value: Any) -> bool:
    return isinstance(value, str) and PROJECT_KEY_PATTERN.fullmatch(value) is not None


def is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID_PATTERN.fullmatch(value) is not None


def parse_task_ref(value: Any) -> Optional[dict[str, Any]]:
    """A task address: ``RB-42`` (upper-case key, a number from 1 to 2147483647 without leading zeros) or a UUID; anything else is None."""
    if not isinstance(value, str):
        return None
    m = _REF_PATTERN.fullmatch(value)
    if m:
        number = int(m.group(2))
        return {"kind": "ref", "key": m.group(1), "number": number} if number <= MAX_TASK_NUMBER else None
    return {"kind": "id", "id": value} if _UUID_PATTERN.fullmatch(value) else None


def parse_project_ref(value: Any) -> Optional[dict[str, Any]]:
    """A project address: a key or a UUID."""
    if is_project_key(value):
        return {"kind": "key", "key": value}
    return {"kind": "id", "id": value} if is_uuid(value) else None


def format_ref(key: str, number: int) -> str:
    return f"{key}-{number}"


# ------------------------------------------------------------------------------------------------------------ who sees what

_ROLE_RANK = {"viewer": 1, "member": 2, "admin": 3}


def role_at_least(role: Optional[str], needed: str) -> bool:
    return role is not None and _ROLE_RANK[role] >= _ROLE_RANK[needed]


def role_in(project: dict[str, Any], members: Sequence[dict[str, Any]], subject: dict[str, Any]) -> Optional[str]:
    """The role a caller has in a project, or None when the project is hidden from them.  ``tasks:admin`` is ``admin`` everywhere; without
    ``tasks:use`` (or ``tasks:admin``) there is no access at all; a member has the best role of their own and their groups'; a project that
    is not private is ``viewer`` for every ``tasks:use`` holder."""
    if subject.get("admin"):
        return "admin"
    if not subject.get("use"):
        return None
    # A flow has no account and no groups: a project is open to it only through its membership (a public project is not)
    if subject.get("flowId") is not None:
        return next((m["role"] for m in members if m["kind"] == "flow" and m["subjectId"] == subject["flowId"]), None)
    groups = {g.lower() for g in subject.get("groups") or []}
    user_id = subject.get("userId")
    best: Optional[str] = None
    for m in members:
        mine = (user_id is not None and m["subjectId"] == user_id) if m["kind"] == "user" else (m["kind"] == "group" and m["subjectId"].lower() in groups)
        if mine and (best is None or _ROLE_RANK[m["role"]] > _ROLE_RANK[best]):
            best = m["role"]
    if best:
        return best
    return None if project["private"] else "viewer"


def is_member_of(members: Sequence[dict[str, Any]], subject: dict[str, Any]) -> bool:
    """Whether the account, or one of its groups, is in the project's members list (``tasks:admin`` and a public project give a role without it)."""
    if subject.get("flowId") is not None:
        return any(m["kind"] == "flow" and m["subjectId"] == subject["flowId"] for m in members)
    groups = {g.lower() for g in subject.get("groups") or []}
    user_id = subject.get("userId")
    return any((user_id is not None and m["subjectId"] == user_id) if m["kind"] == "user" else (m["kind"] == "group" and m["subjectId"].lower() in groups) for m in members)


def loose_name(text: Any) -> str:
    """A name compared loosely, the matcher of the commands and tools: case, and spaces, ``-`` and ``_`` count alike (``in-progress`` is ``In progress``)."""
    return re.sub(r"[\s_-]+", " ", ("" if text is None else str(text)).strip().lower())


def can_see_project(project: dict[str, Any], members: Sequence[dict[str, Any]], subject: dict[str, Any]) -> bool:
    """Whether an account (an assignee, a mention) can see a project: the same rule as :func:`role_in` for someone else."""
    return role_in(project, members, subject) is not None


# ------------------------------------------------------------------------------------------------------------ statuses


def workflow_problems(statuses: Sequence[dict[str, Any]]) -> list[str]:
    """A workflow keeps at least one ``todo`` and one ``done`` status and at most ``LIMITS['statusesPerProject']``.  Returns the problems."""
    problems: list[str] = []
    if not any(s["category"] == "todo" for s in statuses):
        problems.append("a project keeps at least one todo status")
    if not any(s["category"] == "done" for s in statuses):
        problems.append("a project keeps at least one done status")
    if len(statuses) > LIMITS["statusesPerProject"]:
        problems.append(f"a project has at most {LIMITS['statusesPerProject']} statuses")
    return problems


def delete_status_problem(statuses: Sequence[dict[str, Any]], id: str, move_to: Optional[str]) -> Optional[str]:
    """Whether a status may be deleted: ``move_to`` names another status of the project, and the workflow still has a ``todo`` and a ``done``
    status without it.  Returns the code of the first rule broken (``move_to_required``, ``move_to_same``, ``move_to_unknown``,
    ``last_of_category``), or None."""
    if not move_to:
        return "move_to_required"
    if move_to == id:
        return "move_to_same"
    if not any(s["id"] == move_to for s in statuses):
        return "move_to_unknown"
    return "last_of_category" if workflow_problems([s for s in statuses if s["id"] != id]) else None


def change_category_problem(statuses: Sequence[dict[str, Any]], id: str, category: str) -> Optional[str]:
    """Whether a status may change category (the workflow must still hold a ``todo`` and a ``done`` status)."""
    return "last_of_category" if workflow_problems([{**s, "category": category} if s["id"] == id else s for s in statuses]) else None


def completed_at_after(from_category: Optional[str], to: str, current: Optional[str], now: str) -> Optional[str]:
    """``completedAt`` after a task changes status: set when it enters a ``done`` status (a new task in one too), cleared when it leaves, kept
    when it stays in ``done`` (set if it had none), None otherwise.  ``from_category`` is None for a new task."""
    if to != "done":
        return None
    return (current or now) if from_category == "done" else now


#: The statuses of a new project (settings ``defaultStatuses``): Backlog, To do, In progress, Review, Done, Cancelled.
DEFAULT_STATUSES = [
    {"name": "Backlog", "category": "todo", "color": "#94a3b8"},
    {"name": "To do", "category": "todo", "color": "#64748b"},
    {"name": "In progress", "category": "active", "color": "#3b82f6"},
    {"name": "Review", "category": "active", "color": "#a855f7"},
    {"name": "Done", "category": "done", "color": "#22c55e"},
    {"name": "Cancelled", "category": "done", "color": "#ef4444"},
]


def default_status_of(statuses: Sequence[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """The status a new task starts in: the first ``todo`` status by position."""
    todo = sorted((s for s in statuses if s["category"] == "todo"), key=lambda s: (s["position"], s["id"]))
    return todo[0] if todo else None


# ------------------------------------------------------------------------------------------------------------ moves


def _anchor_before(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a["rank"] < b["rank"] or (a["rank"] == b["rank"] and a["id"] < b["id"])


def _between(lower: Optional[dict[str, Any]], upper: Optional[dict[str, Any]]) -> dict[str, Any]:
    if lower and upper and lower["rank"] >= upper["rank"]:
        return {"tie": True}
    try:
        rank = rank_between(lower["rank"] if lower else None, upper["rank"] if upper else None)
    except RankError:
        # A malformed stored rank: the column is renumbered
        return {"tie": True}
    return {"rank": rank, "renumber": len(rank) > MAX_RANK_LENGTH}


def plan_move(window: dict[str, Any]) -> dict[str, Any]:
    """The rank of a moved task (section 7).  ``window`` is what the store read at the place of a move, in the target status without the
    moving task: ``{last, before?: {anchor, prev}, after?: {anchor, next}}``.  Rules, in order:

    1. a neighbour that is not in the target status (or is the moving task) does not count; with none left the task goes to the end;
    2. ``before: B``: right above B (between B's predecessor and B); ``after: A``: right below A (between A and A's successor);
    3. both, with A above B: between A and B; both in any other order: ``before`` alone;
    4. neighbours with the same rank cannot take a rank between them: ``{tie: True}`` (the column is renumbered, then the move planned again);
    5. a rank longer than 64 characters is kept and asks for the renumbering of the column after the write (``renumber: True``).
    """
    before = window.get("before")
    after = window.get("after")
    if before and after and _anchor_before(after["anchor"], before["anchor"]):
        return _between(after["anchor"], before["anchor"])
    if before:
        return _between(before.get("prev"), before["anchor"])
    if after:
        return _between(after["anchor"], after.get("next"))
    return _between(window.get("last"), None)


def status_move_data(from_status: Optional[dict[str, Any]], to: dict[str, Any]) -> dict[str, Any]:
    """The where-from and where-to of a status change, as the data of ``task:moved`` (a status that is already gone reads as none)."""
    return {
        "fromStatusId": from_status["id"] if from_status else None,
        "toStatusId": to["id"],
        "fromCategory": from_status["category"] if from_status else None,
        "toCategory": to["category"],
    }


def _placed_at_end(window: dict[str, Any]) -> dict[str, Any]:
    plan = plan_move({"last": window.get("last")})
    return {"rank": rank_after(None), "renumber": True} if plan.get("tie") else plan


def plan_placement(read: Callable[[], dict[str, Any]], renumber: Callable[[], None]) -> dict[str, Any]:
    """The rank of a card written into a column, planned inside the write transaction (spec section 16): from the window as it is read
    there; on a tie the column is renumbered and the window read again; a tie after that puts the card at the end.  Never raises.
    ``read`` and ``renumber`` run in the transaction of the write.  Returns ``{rank, renumber}``."""
    first = plan_move(read())
    if not first.get("tie"):
        return first
    renumber()
    window = read()
    second = plan_move(window)
    return _placed_at_end(window) if second.get("tie") else second


async def plan_placement_async(read: Callable[[], Any], renumber: Callable[[], Any]) -> dict[str, Any]:
    """:func:`plan_placement` for a store that reads in a database transaction (``read`` and ``renumber`` are coroutine functions)."""
    first = plan_move(await read())
    if not first.get("tie"):
        return first
    await renumber()
    window = await read()
    second = plan_move(window)
    return _placed_at_end(window) if second.get("tie") else second


def usable_rank(rank: Any) -> bool:
    """True for a stored rank the rules can use."""
    return is_rank(rank)


# ------------------------------------------------------------------------------------------------------------ mentions

_FENCE = re.compile(r"```.*?```", re.S)
_INLINE = re.compile(r"`[^`\n]*`")
# `@` not after a word character or `@` (an e-mail address is not a mention); a name has letters, digits, `_`, `.`, `-`
_MENTION = re.compile(r"(^|[^\w@])@([A-Za-z0-9_][A-Za-z0-9_.-]{0,63})", re.ASCII)
_NAME_TAIL = re.compile(r"[.-]+$")


def parse_mentions(text: str) -> list[str]:
    """The user names written as ``@name`` in a text, in order of appearance, without repeats; code (fenced or inline) is skipped."""
    plain = _INLINE.sub(" ", _FENCE.sub(" ", text))
    seen: set[str] = set()
    out: list[str] = []
    for m in _MENTION.finditer(plain):
        name = _NAME_TAIL.sub("", m.group(2))
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            out.append(name)
    return out


def added_mention_names(before: str, after: str) -> list[str]:
    """The names a new text mentions that the old one did not (case-insensitive): the mentions an edit adds, the only ones that are checked."""
    had = {n.lower() for n in parse_mentions(before)}
    return [n for n in parse_mentions(after) if n.lower() not in had]


# ------------------------------------------------------------------------------------------------------------ dates

_DATE = re.compile(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,3}))?)?(Z|[+-]\d{2}:?\d{2})?)?", re.ASCII)


def _iso(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    return f"{utc.year:04d}" + utc.strftime("-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"  # %Y is not zero-padded below year 1000 on glibc


def parse_date_text(value: str) -> Optional[str]:
    """A due or start time as written (``2026-12-30``, ``2026-12-30T08:15``, ``2026-12-30T08:15:30.5Z``, ``2026-12-30 08:15:30+02:00``; no zone:
    UTC) as ISO 8601 UTC text with milliseconds, or None when it is not a real date (31 February, hour 24, other formats)."""
    m = _DATE.fullmatch(value) if isinstance(value, str) else None
    if not m:
        return None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    h, mi, sec = int(m.group(4) or 0), int(m.group(5) or 0), int(m.group(6) or 0)
    if not 1 <= mo <= 12 or y < 1 or d < 1 or d > monthrange(y, mo)[1] or h > 23 or mi > 59 or sec > 59:
        return None
    ms = int((m.group(7) or "0").ljust(3, "0"))
    offset = timedelta(0)
    zone = m.group(8)
    if zone and zone != "Z":
        digits = zone[1:].replace(":", "")
        oh, om = int(digits[:2]), int(digits[2:])
        if om > 59 or oh > 23:
            return None
        offset = timedelta(hours=oh, minutes=om) * (1 if zone[0] == "+" else -1)
    try:
        dt = datetime(y, mo, d, h, mi, sec, ms * 1000, tzinfo=timezone(offset))
        return _iso(dt)
    except (ValueError, OverflowError):
        return None


def parse_due_day(value: str) -> Optional[str]:
    """A due date (spec section 17): a calendar day.  Takes ``YYYY-MM-DD`` or an ISO date-time and keeps only the date part exactly as
    written; answers ``YYYY-MM-DDT00:00:00.000Z`` (it names the day, it is not an instant), or None when the text is not a real date or time."""
    if parse_date_text(value) is None:
        return None
    return f"{value[:10]}T00:00:00.000Z"
