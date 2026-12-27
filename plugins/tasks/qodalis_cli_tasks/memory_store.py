"""The projects and tasks in memory: lost on a restart (development, tests).  Every method runs to completion without awaiting, so it is atomic."""

from __future__ import annotations

import copy
from typing import Any, Optional

from .model import PRIORITY_WEIGHT, loose_name, plan_placement
from .ranks import rank_after, spread_ranks
from .store import (
    KeyTakenError,
    PageRequest,
    Record,
    StatusGoneError,
    TasksStore,
    compare_task_rows,
)

_clone = copy.deepcopy


def _page(rows: list[Any], paging: Optional[PageRequest]) -> Record:
    paging = paging or PageRequest()
    return {"items": rows[paging.skip:paging.skip + paging.size], "total": len(rows)}


def _by_rank(t: Record) -> tuple[str, str]:
    return (t["rank"], t["id"])


def _cmp(a: Any, b: Any) -> int:
    return -1 if a < b else (1 if a > b else 0)


def _anchor(t: Record) -> Record:
    return {"id": t["id"], "rank": t["rank"]}


class MemoryTasksStore(TasksStore):
    kind = "memory"

    def __init__(self) -> None:
        self._projects: dict[str, Record] = {}
        self._members: list[Record] = []
        self._statuses: dict[str, Record] = {}
        self._labels: dict[str, Record] = {}
        self._tasks: dict[str, Record] = {}
        self._comments: dict[str, Record] = {}
        self._activity: list[Record] = []
        self._watchers: list[Record] = []
        self._mentions: list[Record] = []
        self._reminder_runs: dict[str, str] = {}

    async def ready(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # ------------------------------------------------------------------ helpers

    def _members_of(self, project_id: str) -> list[Record]:
        return [m for m in self._members if m["projectId"] == project_id]

    def _visible(self, project: Record, scope: Record) -> bool:
        if scope.get("all"):
            return True
        if not project["private"] and not scope.get("membersOnly"):
            return True
        groups = {g.lower() for g in scope.get("groups") or []}
        return any(
            (m["subjectId"] == scope.get("userId")) if m["kind"] == "user" else (m["kind"] == "group" and m["subjectId"].lower() in groups)
            for m in self._members_of(project["id"])
        )

    def _category_of(self, status_id: str) -> Optional[str]:
        s = self._statuses.get(status_id)
        return s["category"] if s else None

    def _row(self, task: Record) -> Record:
        rest = {k: _clone(v) for k, v in task.items() if k != "description"}
        subtasks = sum(1 for t in self._tasks.values() if t["parentId"] == task["id"] and t["deletedAt"] is None)
        parent = self._tasks.get(task["parentId"]) if task["parentId"] else None
        return {**rest, "subtaskCount": subtasks, "parentNumber": parent["number"] if parent else None}

    def _column(self, status_id: str, exclude: Optional[str] = None) -> list[Record]:
        return sorted(
            (t for t in self._tasks.values() if t["statusId"] == status_id and t["deletedAt"] is None and t["id"] != exclude),
            key=_by_rank,
        )

    def _renumber(self, status_id: str) -> None:
        column = self._column(status_id)
        for t, rank in zip(column, spread_ranks(len(column))):
            t["rank"] = rank

    # ------------------------------------------------------------------ projects

    async def create_project(self, project: Record, statuses: list[Record], members: list[Record]) -> None:
        if any(p["key"] == project["key"] for p in self._projects.values()):
            raise KeyTakenError(project["key"])
        self._projects[project["id"]] = _clone(project)
        for s in statuses:
            self._statuses[s["id"]] = _clone(s)
        self._members.extend(_clone(members))

    async def get_project(self, by: Record) -> Optional[Record]:
        if "id" in by:
            found = self._projects.get(by["id"])
        else:
            found = next((p for p in self._projects.values() if p["key"] == by["key"]), None)
        return _clone(found) if found else None

    async def get_projects(self, ids: list[str]) -> list[Record]:
        return [_clone(self._projects[i]) for i in ids if i in self._projects]

    async def list_projects(self, query: Record) -> Record:
        needle = (query.get("q") or "").strip().lower()
        archived = query["archived"]
        rows = [p for p in self._projects.values() if self._visible(p, query["scope"])]
        rows = [p for p in rows if archived == "all" or (p["archivedAt"] is not None if archived == "true" else p["archivedAt"] is None)]
        if needle:
            rows = [p for p in rows if needle in p["name"].lower() or needle in p["key"].lower() or needle in p["description"].lower()]
        rows.sort(key=lambda p: (p["name"].lower(), p["id"]))
        out = _page(rows, query["paging"])
        items = []
        for p in out["items"]:
            live = [t for t in self._tasks.values() if t["projectId"] == p["id"] and t["deletedAt"] is None]
            items.append({**_clone(p), "taskCount": len(live), "openCount": sum(1 for t in live if self._category_of(t["statusId"]) != "done")})
        return {"items": items, "total": out["total"]}

    async def update_project(self, id: str, expected_version: Optional[int], patch: Record, now: str) -> Record:
        project = self._projects.get(id)
        if not project:
            return {"ok": False, "reason": "not_found"}
        if expected_version is not None and project["version"] != expected_version:
            return {"ok": False, "reason": "conflict", "current": _clone(project)}
        project.update({k: v for k, v in patch.items() if k in ("name", "description", "private", "archivedAt")})
        project["version"] += 1
        project["updatedAt"] = now
        return {"ok": True, "value": _clone(project)}

    async def delete_project(self, id: str) -> None:
        self._remove_tasks({t["id"] for t in self._tasks.values() if t["projectId"] == id})
        for sid in [k for k, s in self._statuses.items() if s["projectId"] == id]:
            del self._statuses[sid]
        for lid in [k for k, lb in self._labels.items() if lb["projectId"] == id]:
            del self._labels[lid]
        self._members = [m for m in self._members if m["projectId"] != id]
        self._projects.pop(id, None)

    def _remove_tasks(self, ids: set[str]) -> None:
        for i in ids:
            self._tasks.pop(i, None)
        for cid in [k for k, c in self._comments.items() if c["taskId"] in ids]:
            del self._comments[cid]
        self._activity = [a for a in self._activity if a["taskId"] not in ids]
        self._watchers = [w for w in self._watchers if w["taskId"] not in ids]
        self._mentions = [m for m in self._mentions if m["taskId"] not in ids]

    async def get_members(self, project_id: str) -> list[Record]:
        return _clone(self._members_of(project_id))

    async def get_members_of(self, project_ids: list[str]) -> list[Record]:
        wanted = set(project_ids)
        return _clone([m for m in self._members if m["projectId"] in wanted])

    async def replace_members(self, project_id: str, members: list[Record], now: str) -> None:
        self._members = [m for m in self._members if m["projectId"] != project_id] + _clone(members)

    async def flow_member_ids(self) -> list[str]:
        return sorted({m["subjectId"] for m in self._members if m["kind"] == "flow"})

    async def memberships_of(self, kind: str, subject_id: str) -> list[Record]:
        return _clone([m for m in self._members if m["kind"] == kind and m["subjectId"] == subject_id])

    async def remove_members_of(self, kind: str, subject_id: str) -> list[str]:
        gone = [m for m in self._members if m["kind"] == kind and m["subjectId"] == subject_id]
        self._members = [m for m in self._members if not (m["kind"] == kind and m["subjectId"] == subject_id)]
        return list(dict.fromkeys(m["projectId"] for m in gone))

    # ------------------------------------------------------------------ workflow

    async def list_statuses(self, project_id: str) -> list[Record]:
        return _clone(sorted((s for s in self._statuses.values() if s["projectId"] == project_id), key=lambda s: (s["position"], s["id"])))

    async def get_statuses(self, ids: list[str]) -> list[Record]:
        return [_clone(self._statuses[i]) for i in ids if i in self._statuses]

    async def insert_status(self, status: Record, now: str) -> None:
        self._statuses[status["id"]] = _clone(status)

    async def update_status(self, status: Record, completed: str, now: str) -> None:
        current = self._statuses.get(status["id"])
        if not current:
            return
        self._statuses[status["id"]] = _clone({**status, "position": current["position"]})
        if completed == "keep":
            return
        for t in self._tasks.values():
            if t["statusId"] != status["id"] or t["deletedAt"] is not None:
                continue
            if completed == "set":
                t["completedAt"] = t["completedAt"] or now
            elif completed == "clear":
                t["completedAt"] = None
            t["version"] += 1
            t["updatedAt"] = now

    async def reorder_statuses(self, project_id: str, ids: list[str], now: str) -> None:
        for i, sid in enumerate(ids):
            s = self._statuses.get(sid)
            if s and s["projectId"] == project_id:
                s["position"] = i

    async def delete_status(self, project_id: str, id: str, move_to: str, completed: str, now: str) -> list[Record]:
        for sid in (id, move_to):
            s = self._statuses.get(sid)
            if not s or s["projectId"] != project_id:
                raise StatusGoneError(sid)
        # Every task of the status, deleted ones too (they keep a status), in their order, after the last task of the target
        moving = sorted((t for t in self._tasks.values() if t["statusId"] == id and t["projectId"] == project_id), key=_by_rank)
        target = self._column(move_to)
        last = target[-1]["rank"] if target else None
        for t in moving:
            last = rank_after(last)
            t["statusId"] = move_to
            t["rank"] = last
            t["version"] += 1
            t["updatedAt"] = now
            if completed == "set":
                t["completedAt"] = t["completedAt"] or now
            elif completed == "clear":
                t["completedAt"] = None
        del self._statuses[id]
        # Positions stay a gapless order
        for i, s in enumerate(sorted((s for s in self._statuses.values() if s["projectId"] == project_id), key=lambda s: s["position"])):
            s["position"] = i
        if any(len(t["rank"]) > 64 for t in moving):
            self._renumber(move_to)
        return [{"id": t["id"], "number": t["number"], "version": t["version"]} for t in moving if t["deletedAt"] is None]

    # ------------------------------------------------------------------ labels

    async def list_labels(self, project_id: str) -> list[Record]:
        return _clone(sorted((lb for lb in self._labels.values() if lb["projectId"] == project_id), key=lambda lb: (lb["name"].lower(), lb["id"])))

    async def get_labels(self, ids: list[str]) -> list[Record]:
        return [_clone(self._labels[i]) for i in ids if i in self._labels]

    async def insert_label(self, label: Record, now: str) -> None:
        self._labels[label["id"]] = _clone(label)

    async def update_label(self, label: Record, now: str) -> None:
        if label["id"] in self._labels:
            self._labels[label["id"]] = _clone(label)

    async def delete_label(self, project_id: str, id: str) -> None:
        label = self._labels.get(id)
        if not label or label["projectId"] != project_id:
            return
        del self._labels[id]
        for t in self._tasks.values():
            t["labels"] = [x for x in t["labels"] if x != id]

    # ------------------------------------------------------------------ tasks

    async def count_flow_tasks(self, by: Record) -> int:
        flows = [t for t in self._tasks.values() if t.get("source") == "flows"]
        if "sourceRef" in by:
            return sum(1 for t in flows if t.get("sourceRef") == by["sourceRef"])
        if "runId" in by:
            # A run's own tasks: the key is ``<runId>:<nodeId>:<visit>``, so the run id is the whole ref or what comes before the first colon (not any prefix)
            return sum(1 for t in flows if t.get("sourceRef") == by["runId"] or bool(t.get("sourceRef")) and t["sourceRef"].startswith(f"{by['runId']}:"))
        return sum(1 for t in self._tasks.values() if t.get("source") == "flows" and t.get("reporterId") == by["reporterId"] and t["createdAt"] >= by["since"])

    async def create_task(self, task: Record, now: str, once: bool = False) -> Record:
        project = self._projects.get(task["projectId"])
        if not project:
            raise ValueError("unknown project")
        if once and task.get("source") and task.get("sourceRef"):
            there = next((t for t in self._tasks.values() if t["projectId"] == task["projectId"] and t.get("source") == task["source"] and t.get("sourceRef") == task["sourceRef"] and t["deletedAt"] is None), None)
            if there is not None and task["source"] == "flows":
                return {**_clone(there), "existed": True}
        if task["id"] in self._tasks:
            raise ValueError(f"duplicate task id {task['id']}")
        status = self._statuses.get(task["statusId"])
        if not status or status["projectId"] != task["projectId"]:
            raise StatusGoneError(task["statusId"])
        # Everything that can fail is checked above: the number is taken only for an insert that happens
        rest = {k: v for k, v in task.items() if k not in ("activity", "watchers", "mentions")}
        number = project["nextNumber"]
        project["nextNumber"] = number + 1
        column = self._column(rest["statusId"])
        rank = rest["rank"] if rest.get("rank") is not None else rank_after(column[-1]["rank"] if column else None)
        record = {
            **_clone(rest),
            "rank": rank,
            "assignees": sorted(rest["assignees"]),
            "labels": sorted(rest["labels"]),
            "number": number,
            "version": 1,
            "deletedAt": None,
            "updatedAt": rest["createdAt"],
        }
        self._tasks[record["id"]] = record
        if task.get("rank") is None and len(rank) > 64:
            self._renumber(record["statusId"])
        self._activity.extend(_clone(task["activity"]))
        self._add_watchers(record["id"], task["watchers"])
        self._mentions.extend(_clone(task["mentions"]))
        return _clone(record)

    async def get_task(self, by: Record) -> Optional[Record]:
        if "id" in by:
            found = self._tasks.get(by["id"])
        else:
            found = next((t for t in self._tasks.values() if t["projectId"] == by["projectId"] and t["number"] == by["number"]), None)
        return _clone(found) if found and found["deletedAt"] is None else None

    def _matches(self, t: Record, q: Record) -> bool:
        if t["deletedAt"] is not None:
            return False
        project = self._projects.get(t["projectId"])
        if not project or not self._visible(project, q["scope"]):
            return False
        if q.get("projectId") and t["projectId"] != q["projectId"]:
            return False
        status = self._statuses.get(t["statusId"])
        category = status["category"] if status else None
        if q.get("statusId") and t["statusId"] != q["statusId"]:
            return False
        if q.get("statusName") and (loose_name(status["name"]) if status else "") != loose_name(q["statusName"]):
            return False
        wanted = q.get("category")
        if wanted == "open":
            if category == "done":
                return False
        elif wanted and category != wanted:
            return False
        if q.get("assigneeId") and q["assigneeId"] not in t["assignees"]:
            return False
        if q.get("reporterId") and t["reporterId"] != q["reporterId"]:
            return False
        if q.get("labelId") and q["labelId"] not in t["labels"]:
            return False
        if q.get("labelName") and not any((self._labels.get(i) or {}).get("name", "").lower() == q["labelName"].lower() for i in t["labels"] if i in self._labels):
            return False
        if q.get("priority") and t["priority"] != q["priority"]:
            return False
        parent = q.get("parentId")
        if parent == "none":
            if t["parentId"] is not None:
                return False
        elif parent and t["parentId"] != parent:
            return False
        if not self._due_matches(t, q, category):
            return False
        needle = (q.get("q") or "").strip().lower()
        if needle:
            ref = q.get("qRef")
            ref_match = bool(ref) and project["key"] == ref["key"] and t["number"] == ref["number"]
            if not ref_match and needle not in t["title"].lower() and needle not in t["description"].lower():
                return False
        return True

    @staticmethod
    def _due_matches(t: Record, q: Record, category: Optional[str]) -> bool:
        due = q.get("due")
        due_at = t["dueAt"]
        if due:
            if due == "none":
                if due_at is not None:
                    return False
            else:
                if due_at is None:
                    return False
                if due == "overdue" and not (due_at < q["startOfToday"] and category != "done"):
                    return False
                if due == "today" and not (q["startOfToday"] <= due_at < q["endOfToday"]):
                    return False
                if due == "week" and not (q["startOfToday"] <= due_at < q["endOfWeek"]):
                    return False
        due_from, due_to = q.get("dueFrom"), q.get("dueTo")
        if due_from is not None or due_to is not None:
            if due_at is None or (due_from is not None and due_at < due_from) or (due_to is not None and due_at >= due_to):
                return False
        return True

    async def list_tasks(self, query: Record) -> Record:
        import functools

        def key_of(r: Record) -> str:
            p = self._projects.get(r["projectId"])
            return p["key"] if p else ""

        rows = [self._row(t) for t in self._tasks.values() if self._matches(t, query)]
        rows.sort(key=functools.cmp_to_key(lambda a, b: compare_task_rows(a, b, query["sort"], key_of, lambda p: PRIORITY_WEIGHT[p])))
        return _page(rows, query["paging"])

    async def board(self, project_id: str, per_status: int) -> list[Record]:
        out = []
        for s in await self.list_statuses(project_id):
            column = self._column(s["id"])
            out.append({"statusId": s["id"], "total": len(column), "items": [self._row(t) for t in column[:per_status]]})
        return out

    async def board_page(self, project_id: str, status_id: str, paging: PageRequest) -> Record:
        status = self._statuses.get(status_id)
        if not status or status["projectId"] != project_id:
            return {"items": [], "total": 0}
        out = _page(self._column(status_id), paging)
        return {"total": out["total"], "items": [self._row(t) for t in out["items"]]}

    async def update_task(self, id: str, change: Record) -> Record:
        task = self._tasks.get(id)
        if not task or task["deletedAt"] is not None:
            return {"ok": False, "reason": "not_found"}
        to_set = dict(change.get("set") or {})
        place = change.get("place")
        # The status the task is written into (a move inside its column carries only ``place``) must still be one of its project, and the task must
        # still be in it when ``set`` has no status
        for target in dict.fromkeys(x for x in (to_set.get("statusId"), place["statusId"] if place else None) if x is not None):
            s = self._statuses.get(target)
            if not s or s["projectId"] != task["projectId"]:
                raise StatusGoneError(target)
        expected = change.get("expectedVersion")
        if expected is not None and task["version"] != expected:
            return {"ok": False, "reason": "conflict", "current": _clone(task)}
        if place and to_set.get("statusId") is None and task["statusId"] != place["statusId"]:
            raise StatusGoneError(place["statusId"])
        renumber_after = bool(change.get("renumberColumn"))
        if place:
            plan = plan_placement(
                lambda: self._window_of(place["statusId"], id, place.get("before"), place.get("after")),
                lambda: self._renumber(place["statusId"]),
            )
            to_set["rank"] = plan["rank"]
            renumber_after = renumber_after or plan["renumber"]
        task.update(_clone(to_set))
        task["version"] += 1
        task["updatedAt"] = change["now"]
        if change.get("assignees") is not None:
            task["assignees"] = sorted(change["assignees"])
        if change.get("labels") is not None:
            task["labels"] = sorted(change["labels"])
        self._activity.extend(_clone(change["activity"]))
        self._add_watchers(id, change["watchers"])
        self._mentions.extend(_clone(change["mentions"]))
        if renumber_after:
            self._renumber(task["statusId"])
        return {"ok": True, "value": _clone(task)}

    async def count_subtasks(self, task_id: str) -> int:
        return sum(1 for t in self._tasks.values() if t["parentId"] == task_id and t["deletedAt"] is None)

    async def soft_delete_task(self, id: str, expected_version: Optional[int], activity: Record, now: str) -> Record:
        task = self._tasks.get(id)
        if not task or task["deletedAt"] is not None:
            return {"ok": False, "reason": "not_found"}
        if expected_version is not None and task["version"] != expected_version:
            return {"ok": False, "reason": "conflict", "current": _clone(task)}
        for t in self._tasks.values():
            if t["parentId"] == id and t["deletedAt"] is None:
                t.update({"deletedAt": now, "version": t["version"] + 1, "updatedAt": now})
        task.update({"deletedAt": now, "version": task["version"] + 1, "updatedAt": now})
        self._activity.append(_clone(activity))
        return {"ok": True, "value": _clone(task)}

    async def purge_deleted(self, before: str) -> int:
        ids = {t["id"] for t in self._tasks.values() if t["deletedAt"] is not None and t["deletedAt"] < before}
        self._remove_tasks(ids)
        return len(ids)

    # ------------------------------------------------------------------ the place of a task in a column

    def _window_of(self, status_id: str, exclude_id: Optional[str], before: Optional[str], after: Optional[str]) -> Record:
        """The window of a move, read synchronously (a write plans its rank in the same step it writes)."""
        column = self._column(status_id, exclude_id)
        window: Record = {"last": _anchor(column[-1]) if column else None}
        b = next((i for i, t in enumerate(column) if t["id"] == before), -1) if before else -1
        if b >= 0:
            window["before"] = {"anchor": _anchor(column[b]), "prev": _anchor(column[b - 1]) if b > 0 else None}
        a = next((i for i, t in enumerate(column) if t["id"] == after), -1) if after else -1
        if a >= 0:
            window["after"] = {"anchor": _anchor(column[a]), "next": _anchor(column[a + 1]) if a < len(column) - 1 else None}
        return window

    async def column_window(self, status_id: str, exclude_id: Optional[str], before: Optional[str], after: Optional[str]) -> Record:
        return self._window_of(status_id, exclude_id, before, after)

    async def renumber_column(self, status_id: str, now: str) -> None:
        self._renumber(status_id)

    async def last_rank(self, status_id: str) -> Optional[Record]:
        column = self._column(status_id)
        return _anchor(column[-1]) if column else None

    # ------------------------------------------------------------------ comments, activity, watchers, mentions

    def _add_watchers(self, task_id: str, user_ids: list[str]) -> None:
        for user_id in user_ids:
            if not any(w["taskId"] == task_id and w["userId"] == user_id for w in self._watchers):
                self._watchers.append({"taskId": task_id, "userId": user_id})

    async def insert_comment(self, comment: Record, activity: Record, mentions: list[Record], watchers: list[str]) -> Optional[Record]:
        if comment.get("sourceRef"):
            there = next((c for c in self._comments.values() if c["taskId"] == comment["taskId"] and c.get("sourceRef") == comment["sourceRef"] and c["deletedAt"] is None), None)
            if there is not None:
                return _clone(there)
        self._comments[comment["id"]] = _clone(comment)
        self._activity.append(_clone(activity))
        self._mentions.extend(_clone(mentions))
        self._add_watchers(comment["taskId"], watchers)
        return None

    async def get_comment(self, id: str) -> Optional[Record]:
        c = self._comments.get(id)
        return _clone(c) if c else None

    async def update_comment(self, id: str, patch: Record, activity: Record, mentions: list[Record], now: str) -> Optional[Record]:
        c = self._comments.get(id)
        if not c:
            return None
        c.update({k: v for k, v in patch.items() if k in ("body", "editedAt", "deletedAt")})
        c["updatedAt"] = now
        self._activity.append(_clone(activity))
        self._mentions.extend(_clone(mentions))
        return _clone(c)

    async def list_comments(self, task_id: str, paging: PageRequest) -> Record:
        rows = sorted((c for c in self._comments.values() if c["taskId"] == task_id), key=lambda c: (c["createdAt"], c["id"]))
        return _clone(_page(rows, paging))

    async def list_activity(self, task_id: str, paging: PageRequest) -> Record:
        rows = sorted((a for a in self._activity if a["taskId"] == task_id), key=lambda a: (a["at"], a["id"]), reverse=True)
        return _clone(_page(rows, paging))

    async def add_watchers(self, task_id: str, user_ids: list[str], now: str) -> None:
        self._add_watchers(task_id, user_ids)

    async def remove_watcher(self, task_id: str, user_id: str) -> None:
        self._watchers = [w for w in self._watchers if not (w["taskId"] == task_id and w["userId"] == user_id)]

    async def list_watchers(self, task_id: str) -> list[str]:
        return sorted(w["userId"] for w in self._watchers if w["taskId"] == task_id)

    async def mark_mentions_read(self, user_id: str, scope: Record, now: str, task_ids: Optional[list[str]] = None) -> int:
        wanted = set(task_ids) if task_ids is not None else None
        n = 0
        for m in self._mentions:
            if m["userId"] != user_id or m["readAt"] is not None or (wanted is not None and m["taskId"] not in wanted):
                continue
            task = self._tasks.get(m["taskId"])
            project = self._projects.get(task["projectId"]) if task else None
            if not task or task["deletedAt"] is not None or not project or not self._visible(project, scope):
                continue
            m["readAt"] = now
            n += 1
        return n

    # ------------------------------------------------------------------ the daily reminders

    async def claim_reminder_run(self, day: str, now: str) -> bool:
        if day in self._reminder_runs:
            return False
        self._reminder_runs[day] = now
        return True

    async def prune_reminder_runs(self, before: str) -> int:
        old = [d for d, at in self._reminder_runs.items() if at < before]
        for d in old:
            del self._reminder_runs[d]
        return len(old)

    # ------------------------------------------------------------------ my work

    def _my_tasks(self, kind: str, q: Record) -> list[Record]:
        """Entries ``{task, at}``."""

        def open_(t: Record) -> bool:
            project = self._projects.get(t["projectId"])
            return t["deletedAt"] is None and self._category_of(t["statusId"]) != "done" and bool(project) and not project["archivedAt"] and self._visible(project, q["scope"])

        tasks = list(self._tasks.values())
        user = q["userId"]
        if kind == "assigned":
            return [{"task": t, "at": None} for t in tasks if open_(t) and user in t["assignees"]]
        if kind == "due":
            return [{"task": t, "at": None} for t in tasks if open_(t) and user in t["assignees"] and t["dueAt"] is not None and t["dueAt"] < q["dueBefore"]]
        if kind == "watching":
            return [{"task": t, "at": None} for t in tasks if open_(t) and any(w["taskId"] == t["id"] and w["userId"] == user for w in self._watchers)]
        seen: dict[str, Record] = {}
        for m in sorted((x for x in self._mentions if x["userId"] == user and x["readAt"] is None), key=lambda x: x["at"], reverse=True):
            task = self._tasks.get(m["taskId"])
            if task and task["deletedAt"] is None and self._visible(self._projects[task["projectId"]], q["scope"]) and task["id"] not in seen:
                seen[task["id"]] = {"task": task, "at": m["at"]}
        return list(seen.values())

    async def my_work(self, kind: str, query: Record) -> list[Record]:
        def when(r: Record) -> str:
            return r["at"] or r["task"]["createdAt"]

        entries = self._my_tasks(kind, query)
        # priority weight descending, then newest first, then id ascending
        entries.sort(key=lambda r: r["task"]["id"])
        entries.sort(key=when, reverse=True)
        entries.sort(key=lambda r: PRIORITY_WEIGHT[r["task"]["priority"]], reverse=True)
        return [{"kind": kind, "task": self._row(r["task"]), "at": r["at"]} for r in entries[: query["limit"]]]

    async def my_work_counts(self, query: Record) -> Record:
        return {k: len(self._my_tasks(k, query)) for k in ("assigned", "due", "mentioned", "watching")}
