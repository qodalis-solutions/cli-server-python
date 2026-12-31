"""Flows in memory (lost on a restart; the default without a ``database`` setting).  Keeps the 1,000 newest finished runs and their
steps.  Every method runs to completion without awaiting, so it is atomic."""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Callable, Optional

from qodalis_server_abstractions.definitions import actor_keys

from .store import (
    ACTIVE_RUN_STATUSES,
    CLAIM_CANDIDATE_FACTOR,
    FINISHED_RUN_STATUSES,
    MEMORY_FINISHED_RUN_CAP,
    PRUNE_BATCH_SIZE,
    SLOT_RUN_STATUSES,
    FlowNameTakenError,
    FlowsStore,
    PageRequest,
    Record,
)
from .stats import bucket_start

_RUN_LIST_DROP = ("trigger", "input", "state", "output", "draftDefinition", "dedupKey", "claimToken", "leaseUntil")
_PATCH_FIELDS = {
    "enabled": "enabled", "missing": "missing", "enabledBySource": "enabledBySource", "publishedVersion": "publishedVersion",
    "draftChanged": "hasDraftChanges", "contentHash": "contentHash", "origin": "origin", "originSource": "originSource", "originDetail": "originDetail",
}


def _page(rows: list[Any], paging: Optional[PageRequest]) -> dict[str, Any]:
    paging = paging or PageRequest()
    return {"items": rows[paging.skip:paging.skip + paging.size], "total": len(rows)}


def _ms(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() * 1000


def _list_row(flow: Record) -> Record:
    row = copy.deepcopy(flow)
    row.pop("draft", None)
    row.pop("draftRevision", None)
    return row


def _run_list_row(run: Record) -> Record:
    row = copy.deepcopy(run)
    for key in _RUN_LIST_DROP:
        row.pop(key, None)
    row["debug"] = row.get("debug") is True
    for key in ("wakeAt", "waitKind", "waitNodeId", "waitSince", "waitRef", "waitDetail", "waitData"):
        row[key] = row.get(key)
    return row


class MemoryFlowsStore(FlowsStore):
    kind = "memory"

    # -- tasks for people ---------------------------------------------------------------------------------------------------

    @staticmethod
    def _mine(task: Record, mine: Record) -> bool:
        if task["claimedBy"] and task["claimedBy"]["id"] == mine["userId"]:
            return True
        have = {f"{k['kind']}:{k['value']}" for k in mine["keys"]}
        return any(f"{k['kind']}:{k['value']}" in have for k in actor_keys(task["actors"]))

    async def insert_task(self, task: Record) -> bool:
        if any(t["runId"] == task["runId"] and t["nodeId"] == task["nodeId"] and t["visit"] == task["visit"] for t in self._tasks.values()):
            return False
        # A task made for a run that ended meanwhile is closed at once
        owner = self._runs.get(task["runId"])
        ended = owner is not None and owner["status"] in FINISHED_RUN_STATUSES
        self._tasks[task["id"]] = {**copy.deepcopy(task), "status": "cancelled", "completedAt": task["createdAt"], "remindAt": None} if ended else copy.deepcopy(task)
        return True

    async def get_task(self, task_id: str) -> Optional[Record]:
        t = self._tasks.get(task_id)
        return copy.deepcopy(t) if t else None

    async def get_task_by_visit(self, run_id: str, node_id: str, visit: int) -> Optional[Record]:
        t = next((x for x in self._tasks.values() if x["runId"] == run_id and x["nodeId"] == node_id and x["visit"] == visit), None)
        return copy.deepcopy(t) if t else None

    async def list_tasks(self, status=None, flow=None, run=None, mine=None, paging=None, now=None) -> dict[str, Any]:
        statuses = None if status is None else list(status) if isinstance(status, (list, tuple)) else [status]
        seen = [{**t, "status": "expired"} if now and t["status"] == "open" and t.get("dueAt") and t["dueAt"] <= now else t for t in self._tasks.values()]
        rows = [t for t in seen if (statuses is None or t["status"] in statuses) and (not flow or flow in (t["flowId"], t["flowName"]))
                and (not run or t["runId"] == run) and (not mine or self._mine(t, mine))]
        rows.sort(key=lambda t: (t["createdAt"], t["id"]), reverse=True)
        return _page([copy.deepcopy(t) for t in rows], paging)

    async def count_tasks(self, mine: Record, now=None) -> Record:
        open_ = [t for t in self._tasks.values() if t["status"] == "open" and not (now and t.get("dueAt") and t["dueAt"] <= now) and self._mine(t, mine)]
        return {"open": len(open_), "claimedByMe": sum(1 for t in open_ if t["claimedBy"] and t["claimedBy"]["id"] == mine["userId"]),
                "claimedByOthers": sum(1 for t in open_ if t["claimedBy"] and t["claimedBy"]["id"] != mine["userId"])}

    async def open_task_permissions(self) -> list[str]:
        return list(dict.fromkeys(t["actors"]["permission"] for t in self._tasks.values() if t["status"] == "open" and t["actors"].get("permission")))

    async def claim_task(self, task_id: str, by: Record, at: str) -> bool:
        t = self._tasks.get(task_id)
        if t is None or t["status"] != "open" or (t["claimedBy"] and t["claimedBy"]["id"] != by["id"]):
            return False
        t["claimedBy"], t["claimedAt"] = dict(by), at
        return True

    async def release_task(self, task_id: str, by_id: Optional[str]) -> bool:
        t = self._tasks.get(task_id)
        if t is None or t["status"] != "open" or not t["claimedBy"] or (by_id is not None and t["claimedBy"]["id"] != by_id):
            return False
        t["claimedBy"], t["claimedAt"] = None, None
        return True

    async def complete_task(self, task_id: str, by: Record, done: Record, at: str) -> bool:
        t = self._tasks.get(task_id)
        if t is None or t["status"] != "open" or (t["claimedBy"] and t["claimedBy"]["id"] != by["id"]):
            return False
        t.update(status="completed", completedBy=dict(by), completedAt=at, outcome=done["outcome"], values=copy.deepcopy(done.get("values")), comment=done.get("comment"), remindAt=None)
        return True

    async def close_task(self, task_id: str, status: str, at: str) -> bool:
        t = self._tasks.get(task_id)
        if t is None or t["status"] != "open":
            return False
        t.update(status=status, completedAt=at, remindAt=None)
        return True

    async def close_tasks_of_run(self, run_id: str, at: str) -> list[Record]:
        closed = []
        for t in self._tasks.values():
            if t["runId"] == run_id and t["status"] == "open":
                t.update(status="cancelled", completedAt=at, remindAt=None)
                closed.append(copy.deepcopy(t))
        return closed

    async def reassign_task(self, task_id: str, actors: Record) -> bool:
        t = self._tasks.get(task_id)
        if t is None or t["status"] != "open":
            return False
        t["actors"], t["claimedBy"], t["claimedAt"] = copy.deepcopy(actors), None, None
        return True

    async def due_tasks(self, now: str, limit: int) -> list[Record]:
        rows = sorted((t for t in self._tasks.values() if t["status"] == "open" and t["dueAt"] is not None and t["dueAt"] <= now), key=lambda t: t["dueAt"])
        return [copy.deepcopy(t) for t in rows[:limit]]

    async def remindable_tasks(self, now: str, limit: int) -> list[Record]:
        return [copy.deepcopy(t) for t in [t for t in self._tasks.values() if t["status"] == "open" and t["remindAt"] is not None and t["remindAt"] <= now][:limit]]

    async def clear_remind(self, task_id: str) -> None:
        t = self._tasks.get(task_id)
        if t:
            t["remindAt"] = None

    async def signal_run(self, run_id: str, node_id: str, visit: int, result: Record, wake_at: str) -> str:
        run = self._runs.get(run_id)
        tok = run["state"]["tokens"][0] if run and run["state"]["tokens"] else None
        if run is None or run["status"] in FINISHED_RUN_STATUSES or tok is None or tok["nodeId"] != node_id or tok["visit"] != visit or tok.get("result"):
            return "not_waiting"
        if run["status"] == "waiting" and tok.get("signal"):
            tok["result"] = copy.deepcopy(result)
            run["wakeAt"] = wake_at
            return "delivered"
        if tok.get("wait"):
            return "not_waiting"
        # The step made something answerable and has not parked yet: keep the signal for the park (``save_run`` hands it over)
        kept = self._pending.setdefault(run_id, [])
        if not any(k["nodeId"] == node_id and k["visit"] == visit for k in kept):
            kept.append({"nodeId": node_id, "visit": visit, "result": copy.deepcopy(result)})
        return "recorded"

    # -- webhook tokens -----------------------------------------------------------------------------------------------------

    async def flow_of_hook(self, token: str) -> Optional[str]:
        return self._hooks.get(token)

    async def hook_of_flow(self, flow_id: str) -> Optional[str]:
        return next((t for t, f in self._hooks.items() if f == flow_id), None)

    async def set_hook(self, flow_id: str, token: str, at: str) -> bool:
        owner = self._hooks.get(token)
        if owner is not None and owner != flow_id:
            return False
        for t in [t for t, f in self._hooks.items() if f == flow_id]:
            del self._hooks[t]
        self._hooks[token] = flow_id
        return True

    # -- custom actions -----------------------------------------------------------------------------------------------------

    async def list_actions(self, q: Optional[str] = None, paging: Optional[PageRequest] = None) -> dict[str, Any]:
        needle = (q or "").strip().lower()
        rows = sorted((a for a in self._actions.values() if not needle or needle in a["name"].lower() or needle in a["title"].lower()), key=lambda a: a["name"])
        return _page([copy.deepcopy(r) for r in rows], paging)

    async def all_actions(self) -> list[Record]:
        return [copy.deepcopy(a) for a in sorted(self._actions.values(), key=lambda a: a["name"])]

    async def get_action(self, id_or_name: str) -> Optional[Record]:
        found = self._actions.get(id_or_name) or next((a for a in self._actions.values() if a["name"] == id_or_name), None)
        return copy.deepcopy(found) if found else None

    async def insert_action(self, action: Record) -> None:
        if any(a["name"] == action["name"] for a in self._actions.values()):
            raise FlowNameTakenError(action["name"])
        self._actions[action["id"]] = copy.deepcopy(action)

    async def update_action(self, action: Record, expected_revision: int) -> bool:
        current = self._actions.get(action["id"])
        if current is None or current["revision"] != expected_revision:
            return False
        self._actions[action["id"]] = {**copy.deepcopy(action), "revision": expected_revision + 1, "createdAt": current["createdAt"], "createdBy": current["createdBy"]}
        return True

    async def delete_action(self, action_id: str) -> None:
        self._actions.pop(action_id, None)

    async def action_stamp(self) -> dict[str, Any]:
        latest = None
        for a in self._actions.values():
            if latest is None or a["updatedAt"] > latest:
                latest = a["updatedAt"]
        return {"count": len(self._actions), "latest": latest}

    def __init__(self) -> None:
        self._flows: dict[str, Record] = {}
        self._versions: dict[str, dict[int, Record]] = {}
        self._runs: dict[str, Record] = {}
        #: Signals that came before their step parked (see ``signal_run``): run id -> [{nodeId, visit, result}]
        self._pending: dict[str, list[Record]] = {}
        self._event_waits: dict[str, Record] = {}
        self._steps: dict[str, dict[int, Record]] = {}
        self._dedup: dict[str, str] = {}
        self._actions: dict[str, Record] = {}
        self._tasks: dict[str, Record] = {}
        self._hooks: dict[str, str] = {}

    async def ready(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # -- flows ------------------------------------------------------------------------------------------------------------

    async def list_flows(self, q=None, enabled=None, origin=None, paging=None, scope=None):
        needle = q.strip().lower() if q else ""
        rows = [
            f for f in self._flows.values()
            if (not needle or needle in f["name"].lower() or needle in f["title"].lower())
            and (enabled is None or f["enabled"] == enabled)
            and (not origin or (f["origin"] == origin if origin in ("ui", "code") else f["originSource"] == origin))
            and (not scope or (f.get("scope") or {}).get("plugin") == scope["plugin"] and (f.get("scope") or {}).get("id") == scope["id"])
        ]
        rows.sort(key=lambda f: f["name"])
        return _page([_list_row(f) for f in rows], paging)

    async def list_trigger_flows(self):
        return [
            {"id": f["id"], "name": f["name"], "publishedVersion": f["publishedVersion"], "trigger": copy.deepcopy(f["trigger"]), "limits": dict(f["limits"]),
             "hasTriggerError": bool(f.get("lastTriggerError"))}
            for f in self._flows.values() if f["enabled"] and f["publishedVersion"] is not None
        ]

    async def get_flow(self, id_or_name):
        found = self._flows.get(id_or_name)
        if found is not None:
            return copy.deepcopy(found)
        for flow in self._flows.values():
            if flow["name"] == id_or_name:
                return copy.deepcopy(flow)
        return None

    def _name_taken(self, name: str, except_id: str) -> bool:
        return any(f["name"] == name and f["id"] != except_id for f in self._flows.values())

    async def insert_flow(self, flow):
        if flow["id"] in self._flows:
            raise ValueError(f"flow {flow['id']} exists")
        if self._name_taken(flow["name"], flow["id"]):
            raise FlowNameTakenError(flow["name"])
        self._flows[flow["id"]] = copy.deepcopy(flow)
        self._flows[flow["id"]].setdefault("scope", None)

    async def update_flow(self, flow, expected_revision):
        current = self._flows.get(flow["id"])
        if current is None or current["draftRevision"] != expected_revision:
            return False
        if self._name_taken(flow["name"], flow["id"]):
            raise FlowNameTakenError(flow["name"])
        updated = copy.deepcopy(flow)
        updated.setdefault("scope", None)
        updated.update(draftRevision=expected_revision + 1, createdAt=current["createdAt"], createdBy=current["createdBy"], lastRun=current["lastRun"])
        updated.pop("lastTriggerError", None)
        if current.get("lastTriggerError"):
            updated["lastTriggerError"] = current["lastTriggerError"]
        self._flows[flow["id"]] = updated
        return True

    async def record_trigger_error(self, flow_id, error, min_interval_ms):
        flow = self._flows.get(flow_id)
        if flow is None:
            return False
        stored = flow.get("lastTriggerError")
        if stored and _ms(error["at"]) - _ms(stored["at"]) < min_interval_ms:
            return False
        flow["lastTriggerError"] = dict(error)
        return True

    async def clear_trigger_error(self, flow_ids):
        cleared = 0
        for flow_id in flow_ids:
            flow = self._flows.get(flow_id)
            if flow is not None and flow.get("lastTriggerError"):
                del flow["lastTriggerError"]
                cleared += 1
        return cleared

    async def set_flow_state(self, flow_id, patch, updated_at, updated_by=...):
        flow = self._flows.get(flow_id)
        if flow is None:
            return False
        for key, target in _PATCH_FIELDS.items():
            if key in patch:
                flow[target] = patch[key]
        if "trigger" in patch:
            flow["trigger"] = copy.deepcopy(patch["trigger"])
        if "limits" in patch:
            flow["limits"] = dict(patch["limits"])
        if "runners" in patch:
            flow["runners"] = copy.deepcopy(patch["runners"]) if patch["runners"] else None
        if "scope" in patch:
            flow["scope"] = dict(patch["scope"]) if patch["scope"] else None
        if "recipe" in patch:
            if patch["recipe"]:
                flow["recipe"] = copy.deepcopy(patch["recipe"])
            else:
                flow.pop("recipe", None)
        flow["updatedAt"] = updated_at
        if updated_by is not ...:
            flow["updatedBy"] = updated_by
        return True

    async def delete_flow(self, flow_id):
        self._flows.pop(flow_id, None)
        self._versions.pop(flow_id, None)
        for token in [t for t, f in self._hooks.items() if f == flow_id]:
            del self._hooks[token]
        for run in [r for r in self._runs.values() if r["flowId"] == flow_id]:
            self._remove_run(run["id"])

    async def change_stamp(self):
        latest = max((f["updatedAt"] for f in self._flows.values()), default=None)
        return {"count": len(self._flows), "latest": latest}

    # -- versions ---------------------------------------------------------------------------------------------------------

    async def insert_version(self, version):
        by_number = self._versions.setdefault(version["flowId"], {})
        if version["version"] in by_number:
            raise ValueError(f"version {version['version']} of {version['flowId']} exists")
        by_number[version["version"]] = copy.deepcopy(version)

    async def get_version(self, flow_id, version):
        found = self._versions.get(flow_id, {}).get(version)
        return copy.deepcopy(found) if found else None

    async def list_versions(self, flow_id, paging=None):
        rows = sorted(self._versions.get(flow_id, {}).values(), key=lambda v: -v["version"])
        return _page([{k: copy.deepcopy(v) for k, v in row.items() if k != "definition"} for row in rows], paging)

    # -- runs -------------------------------------------------------------------------------------------------------------

    def _touch_last_run(self, run: Record) -> None:
        flow = self._flows.get(run["flowId"])
        if flow is None:
            return
        at = run["startedAt"] or run["createdAt"]
        last = flow["lastRun"]
        if last is None or last["id"] == run["id"] or last["startedAt"] <= at:
            flow["lastRun"] = {"id": run["id"], "status": run["status"], "startedAt": at}

    def _remove_run(self, run_id: str) -> None:
        self._pending.pop(run_id, None)
        for wait_id in [i for i, w in self._event_waits.items() if w["runId"] == run_id]:
            del self._event_waits[wait_id]
        run = self._runs.pop(run_id, None)
        if run and run.get("dedupKey"):
            self._dedup.pop(run["dedupKey"], None)
        self._steps.pop(run_id, None)
        # The tasks go with their run
        for task_id in [i for i, t in self._tasks.items() if t["runId"] == run_id]:
            del self._tasks[task_id]

    def _trim(self) -> None:
        """Keeps the newest 1,000 finished runs (by completion)."""
        finished = [r for r in self._runs.values() if r["status"] in FINISHED_RUN_STATUSES]
        if len(finished) <= MEMORY_FINISHED_RUN_CAP:
            return
        finished.sort(key=lambda r: r["completedAt"] or r["createdAt"])
        for run in finished[:len(finished) - MEMORY_FINISHED_RUN_CAP]:
            self._remove_run(run["id"])

    def _add(self, run: Record) -> bool:
        if run["id"] in self._runs:
            raise ValueError(f"run {run['id']} exists")
        key = run.get("dedupKey")
        if key and key in self._dedup:
            return False
        self._runs[run["id"]] = copy.deepcopy(run)
        if key:
            self._dedup[key] = run["id"]
        self._touch_last_run(run)
        return True

    async def insert_run(self, run):
        added = self._add(run)
        if added:
            self._trim()
        return added

    async def run_id_of_dedup_key(self, key):
        return self._dedup.get(key)

    async def insert_runs(self, runs):
        added = sum(1 for run in runs if self._add(run))
        if added:
            self._trim()
        return added

    async def active_run_counts(self, flow_ids=None):
        only = set(flow_ids) if flow_ids is not None else None
        counts: dict[str, int] = {}
        for run in self._runs.values():
            if run["status"] in SLOT_RUN_STATUSES and (only is None or run["flowId"] in only):
                counts[run["flowId"]] = counts.get(run["flowId"], 0) + 1
        return counts

    async def run_counts(self, flow_ids):
        only = set(flow_ids)
        counts: dict[str, dict[str, int]] = {}
        for run in self._runs.values():
            if run["flowId"] not in only or run["status"] not in ACTIVE_RUN_STATUSES:
                continue
            c = counts.setdefault(run["flowId"], {"queued": 0, "active": 0})
            c["queued" if run["status"] == "queued" else "active"] += 1
        return counts

    async def queued_run_count(self, flow_id):
        return sum(1 for r in self._runs.values() if r["flowId"] == flow_id and r["status"] == "queued")

    async def unfinished_run_count(self, flow_id):
        return sum(1 for r in self._runs.values() if r["flowId"] == flow_id and r["status"] in ACTIVE_RUN_STATUSES)

    async def claim_runs(self, now, limit, token, lease_until, max_concurrent: Callable[[str], int]):
        def due(r: Record) -> bool:
            # A run with a cancel requested is due at once, whatever its wake time, and needs no slot
            if r["cancelRequested"] and r["status"] in ("queued", "waiting"):
                return True
            return (r["status"] == "queued" or (r["status"] == "waiting" and r["wakeAt"] is not None and r["wakeAt"] <= now)
                    or (r["status"] == "running" and (r["leaseUntil"] is None or r["leaseUntil"] < now)))

        cap = max(limit * CLAIM_CANDIDATE_FACTOR, 100)
        candidates = sorted((r for r in self._runs.values() if due(r)), key=lambda r: (r["createdAt"], r["id"]))[:cap]
        active = await self.active_run_counts(list({r["flowId"] for r in candidates if r["status"] == "queued" and not r["cancelRequested"]}))
        picked: list[Record] = []
        for run in candidates:
            if len(picked) >= limit:
                break
            if run["status"] == "queued" and not run["cancelRequested"]:
                taken = sum(1 for p in picked if p["flowId"] == run["flowId"] and p["status"] == "queued" and not p["cancelRequested"])
                if active.get(run["flowId"], 0) + taken >= max_concurrent(run["flowId"]):
                    continue
            picked.append(run)
        out = []
        for run in picked:
            run["status"] = "running"
            run["claimToken"] = token
            run["leaseUntil"] = lease_until
            # The run resumes: it waits for nothing now
            for key in ("waitKind", "waitNodeId", "waitSince", "waitRef", "waitDetail", "waitData"):
                run[key] = None
            out.append(copy.deepcopy(run))
        return out

    async def save_run(self, run, claim_token, insert_steps=None, update_steps=None):
        current = self._runs.get(run["id"])
        if current is None or current["claimToken"] != claim_token:
            return False
        saved = copy.deepcopy(run)
        saved["cancelRequested"] = current["cancelRequested"]
        # A cancel asked for while the step ran: a run that parks is due at once, whatever it waits for
        if saved["status"] == "waiting" and current["cancelRequested"]:
            saved["wakeAt"] = "1970-01-01T00:00:00.000Z"
        # A signal that came while the step executed is handed to it as it parks (one write, so no order of the two loses it); kept signals go with a finished run
        kept = self._pending.get(run["id"])
        if kept and saved["status"] in FINISHED_RUN_STATUSES:
            self._pending.pop(run["id"], None)
        elif kept and saved["status"] == "waiting":
            tok = saved["state"]["tokens"][0] if saved["state"]["tokens"] else None
            at = next((i for i, k in enumerate(kept) if k["nodeId"] == tok["nodeId"] and k["visit"] == tok["visit"]), -1) if tok and tok.get("signal") and not tok.get("result") else -1
            if at >= 0:
                tok["result"] = kept.pop(at)["result"]
                saved["wakeAt"] = "1970-01-01T00:00:00.000Z"
                if not kept:
                    self._pending.pop(run["id"], None)
        self._runs[run["id"]] = saved
        if current.get("dedupKey") != run.get("dedupKey"):
            if current.get("dedupKey"):
                self._dedup.pop(current["dedupKey"], None)
            if run.get("dedupKey"):
                self._dedup[run["dedupKey"]] = run["id"]
        rows = self._steps.setdefault(run["id"], {})
        for step in [*(insert_steps or []), *(update_steps or [])]:
            rows[step["seq"]] = copy.deepcopy(step)
        if not rows:
            self._steps.pop(run["id"], None)
        # As in the SQL store: the flow's last-run fields are written when a run starts and when it ends, not at every checkpoint
        if (current.get("startedAt") is None and run.get("startedAt") is not None) or run["status"] in FINISHED_RUN_STATUSES:
            self._touch_last_run(run)
        self._trim()
        return True

    async def renew_lease(self, run_id, claim_token, lease_until):
        run = self._runs.get(run_id)
        if run is None or run["claimToken"] != claim_token or run["status"] != "running":
            return False
        run["leaseUntil"] = lease_until
        return True

    async def release_claim(self, run_id, claim_token):
        run = self._runs.get(run_id)
        if run is None or run["claimToken"] != claim_token:
            return False
        run["claimToken"] = None
        run["leaseUntil"] = None
        return True

    async def get_run(self, run_id):
        run = self._runs.get(run_id)
        return copy.deepcopy(run) if run else None

    async def list_runs(self, flow_id=None, status=None, from_=None, to=None, paging=None, waiting_for=None, worker_before=None, waiting_before=None, debug=None, sort=None):
        statuses = None if status is None else list(status) if isinstance(status, (list, tuple)) else [status]
        # The flows whose active runs fill their ``maxConcurrentRuns`` (for the kinds ``queue`` and ``worker``)
        at_limit: set[str] = set()
        if waiting_for and any(k in ("queue", "worker") for k in waiting_for):
            for fid, n in (await self.active_run_counts()).items():
                flow = self._flows.get(fid)
                if n >= (flow["limits"]["maxConcurrentRuns"] if flow else float("inf")):
                    at_limit.add(fid)

        def waits(r: Record) -> bool:
            if r.get("waitKind") and r["waitKind"] in waiting_for:
                return True
            if r["status"] != "queued":
                return False
            if "queue" in waiting_for and r["flowId"] in at_limit:
                return True
            return "worker" in waiting_for and r["flowId"] not in at_limit and (worker_before is None or r["createdAt"] < worker_before)

        rows = [
            r for r in self._runs.values()
            if (not flow_id or r["flowId"] == flow_id) and (statuses is None or r["status"] in statuses)
            and (not from_ or r["createdAt"] >= from_) and (not to or r["createdAt"] < to)
            and (not waiting_for or waits(r))
            and (not waiting_before or (bool(r.get("waitSince")) and r["waitSince"] <= waiting_before))
            and (debug is None or (r.get("debug") is True) == debug)
        ]
        if sort == "waiting":
            rows.sort(key=lambda r: (r.get("waitSince") or "9999", r["id"]))
        else:
            rows.sort(key=lambda r: (r["createdAt"], r["id"]), reverse=True)
        return _page([_run_list_row(r) for r in rows], paging)

    async def run_stats(self, from_, to, bucket_seconds, sample_limit):
        now = {"queued": 0, "running": 0, "waiting": 0, "waitingSince": None}
        by_flow: dict[tuple[str, str, str], Record] = {}
        by_bucket: dict[tuple[str, str], Record] = {}
        finished: list[Record] = []
        for run in self._runs.values():
            if run["status"] in ACTIVE_RUN_STATUSES:
                now[run["status"]] += 1
                wait = run.get("waitSince")
                if run["status"] == "waiting" and wait and (now["waitingSince"] is None or wait < now["waitingSince"]):
                    now["waitingSince"] = wait
            created = run["createdAt"]
            if created < from_ or created >= to:
                continue
            done = run.get("completedAt") or created
            row = by_flow.get((run["flowId"], run["flowName"], run["status"]))
            if row:
                row["runs"] += 1
                row["lastCreatedAt"] = max(row["lastCreatedAt"], created)
                row["lastDoneAt"] = max(row["lastDoneAt"], done)
            else:
                by_flow[(run["flowId"], run["flowName"], run["status"])] = {"flowId": run["flowId"], "flowName": run["flowName"], "status": run["status"], "runs": 1,
                                                                            "lastCreatedAt": created, "lastDoneAt": done}
            at = bucket_start(created, bucket_seconds)
            bucket = by_bucket.get((at, run["status"]))
            if bucket:
                bucket["runs"] += 1
            else:
                by_bucket[(at, run["status"])] = {"at": at, "status": run["status"], "runs": 1}
            if run["status"] in FINISHED_RUN_STATUSES and run.get("startedAt") and run.get("completedAt"):
                finished.append(run)
        finished.sort(key=lambda r: (r["completedAt"], r["id"]), reverse=True)
        flows = list(self._flows.values())
        return {"flows": {"total": len(flows), "enabled": sum(1 for f in flows if f["enabled"])}, "now": now, "byFlow": list(by_flow.values()), "byBucket": list(by_bucket.values()),
                "sample": [{"flowId": r["flowId"], "startedAt": r["startedAt"], "completedAt": r["completedAt"]} for r in finished[:sample_limit]]}

    async def last_failure_codes(self, flow_ids, from_, to):
        wanted = set(flow_ids)
        latest: dict[str, Record] = {}
        for run in self._runs.values():
            if run["flowId"] not in wanted or run["status"] not in ("failed", "timed_out") or run["createdAt"] < from_ or run["createdAt"] >= to:
                continue
            best = latest.get(run["flowId"])
            done = run.get("completedAt") or run["createdAt"]
            if best is None or (done, run["id"]) > (best.get("completedAt") or best["createdAt"], best["id"]):
                latest[run["flowId"]] = run
        return {flow_id: (run.get("error") or {}).get("code") for flow_id, run in latest.items()}

    async def request_cancel(self, run_id):
        run = self._runs.get(run_id)
        if run is None or run["status"] not in ACTIVE_RUN_STATUSES:
            return False
        run["cancelRequested"] = True
        return True

    async def is_cancel_requested(self, run_id):
        run = self._runs.get(run_id)
        return bool(run and run["cancelRequested"])

    async def retry_run(self, run_id, state):
        run = self._runs.get(run_id)
        if run is None or run["status"] not in ("failed", "timed_out"):
            return None
        run.update(status="queued", state=copy.deepcopy(state), output=None, error=None, startedAt=None, completedAt=None, wakeAt=None,
                   claimToken=None, leaseUntil=None, cancelRequested=False)
        self._touch_last_run(run)
        return copy.deepcopy(run)

    async def list_steps(self, run_id, paging=None):
        rows = sorted(self._steps.get(run_id, {}).values(), key=lambda s: s["seq"])
        return _page([copy.deepcopy(s) for s in rows], paging)

    async def steps_with_status(self, run_id, statuses):
        rows = sorted((s for s in self._steps.get(run_id, {}).values() if s["status"] in statuses), key=lambda s: s["seq"])
        return [copy.deepcopy(s) for s in rows]

    # -- runs waiting for an event ------------------------------------------------------------------------------------------

    async def insert_event_wait(self, row):
        # A second row of the same run, step and token replaces the first
        for wait_id in [i for i, w in self._event_waits.items() if w["runId"] == row["runId"] and w["stepId"] == row["stepId"] and w["tokenId"] == row["tokenId"]]:
            del self._event_waits[wait_id]
        self._event_waits[row["id"]] = dict(row)

    async def insert_event_waits(self, rows):
        if not rows:
            return
        first = rows[0]
        for wait_id in [i for i, w in self._event_waits.items() if w["runId"] == first["runId"] and w["stepId"] == first["stepId"] and w["tokenId"] == first["tokenId"]]:
            del self._event_waits[wait_id]
        for row in rows:
            self._event_waits[row["id"]] = dict(row)

    async def event_waits_of_types(self, types):
        return [dict(w) for w in self._event_waits.values() if w["type"] in types]

    async def event_wait_counts(self, limit):
        counts: dict[tuple, Record] = {}
        for w in self._event_waits.values():
            run = self._runs.get(w["runId"])
            flow = self._flows.get(run["flowId"]) if run else None
            if run is None or flow is None:
                continue
            known = counts.get((flow["id"], w["type"]))
            if known is not None:
                known["count"] += 1
            else:
                counts[(flow["id"], w["type"])] = {"flowId": flow["id"], "flowName": flow["name"], "type": w["type"], "count": 1}
        return sorted(counts.values(), key=lambda c: (c["flowName"], c["type"]))[:limit]

    async def delete_event_waits(self, *, ids=None, run_id=None, step_id=None, token_id=None, created_before=None):
        def visit(w: Record) -> bool:
            return run_id is not None and w["runId"] == run_id and (step_id is None or w["stepId"] == step_id) and (token_id is None or w["tokenId"] == token_id)

        gone = [i for i, w in self._event_waits.items() if (ids and i in ids) or visit(w) or (created_before is not None and w["createdAt"] < created_before)]
        for wait_id in gone:
            del self._event_waits[wait_id]
        return len(gone)

    async def prune_runs(self, before, batch_size=PRUNE_BATCH_SIZE):
        old = sorted((r for r in self._runs.values() if r["status"] in FINISHED_RUN_STATUSES and r["completedAt"] is not None and r["completedAt"] < before),
                     key=lambda r: r["completedAt"])
        for run in old:
            self._remove_run(run["id"])
        return len(old)
