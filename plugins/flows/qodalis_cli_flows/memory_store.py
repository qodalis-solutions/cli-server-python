"""Flows in memory (lost on a restart; the default without a ``database`` setting).  Keeps the 1,000 newest finished runs and their
steps.  Every method runs to completion without awaiting, so it is atomic."""

from __future__ import annotations

import copy
from typing import Any, Callable, Optional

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

_RUN_LIST_DROP = ("trigger", "input", "state", "output", "draftDefinition", "dedupKey", "wakeAt", "claimToken", "leaseUntil")
_PATCH_FIELDS = {
    "enabled": "enabled", "missing": "missing", "enabledBySource": "enabledBySource", "publishedVersion": "publishedVersion",
    "draftChanged": "hasDraftChanges", "contentHash": "contentHash", "origin": "origin", "originSource": "originSource", "originDetail": "originDetail",
}


def _page(rows: list[Any], paging: Optional[PageRequest]) -> dict[str, Any]:
    paging = paging or PageRequest()
    return {"items": rows[paging.skip:paging.skip + paging.size], "total": len(rows)}


def _list_row(flow: Record) -> Record:
    row = copy.deepcopy(flow)
    row.pop("draft", None)
    row.pop("draftRevision", None)
    return row


def _run_list_row(run: Record) -> Record:
    row = copy.deepcopy(run)
    for key in _RUN_LIST_DROP:
        row.pop(key, None)
    return row


class MemoryFlowsStore(FlowsStore):
    kind = "memory"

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
        self._steps: dict[str, dict[int, Record]] = {}
        self._dedup: dict[str, str] = {}
        self._actions: dict[str, Record] = {}

    async def ready(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # -- flows ------------------------------------------------------------------------------------------------------------

    async def list_flows(self, q=None, enabled=None, origin=None, paging=None):
        needle = q.strip().lower() if q else ""
        rows = [
            f for f in self._flows.values()
            if (not needle or needle in f["name"].lower() or needle in f["title"].lower())
            and (enabled is None or f["enabled"] == enabled)
            and (not origin or (f["origin"] == origin if origin in ("ui", "code") else f["originSource"] == origin))
        ]
        rows.sort(key=lambda f: f["name"])
        return _page([_list_row(f) for f in rows], paging)

    async def list_trigger_flows(self):
        return [
            {"id": f["id"], "name": f["name"], "publishedVersion": f["publishedVersion"], "trigger": copy.deepcopy(f["trigger"]), "limits": dict(f["limits"])}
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

    async def update_flow(self, flow, expected_revision):
        current = self._flows.get(flow["id"])
        if current is None or current["draftRevision"] != expected_revision:
            return False
        if self._name_taken(flow["name"], flow["id"]):
            raise FlowNameTakenError(flow["name"])
        updated = copy.deepcopy(flow)
        updated.update(draftRevision=expected_revision + 1, createdAt=current["createdAt"], createdBy=current["createdBy"], lastRun=current["lastRun"])
        self._flows[flow["id"]] = updated
        return True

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
        flow["updatedAt"] = updated_at
        if updated_by is not ...:
            flow["updatedBy"] = updated_by
        return True

    async def delete_flow(self, flow_id):
        self._flows.pop(flow_id, None)
        self._versions.pop(flow_id, None)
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
        run = self._runs.pop(run_id, None)
        if run and run.get("dedupKey"):
            self._dedup.pop(run["dedupKey"], None)
        self._steps.pop(run_id, None)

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
            out.append(copy.deepcopy(run))
        return out

    async def save_run(self, run, claim_token, insert_steps=None, update_steps=None):
        current = self._runs.get(run["id"])
        if current is None or current["claimToken"] != claim_token:
            return False
        saved = copy.deepcopy(run)
        saved["cancelRequested"] = current["cancelRequested"]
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

    async def list_runs(self, flow_id=None, status=None, from_=None, to=None, paging=None):
        statuses = None if status is None else list(status) if isinstance(status, (list, tuple)) else [status]
        rows = [
            r for r in self._runs.values()
            if (not flow_id or r["flowId"] == flow_id) and (statuses is None or r["status"] in statuses)
            and (not from_ or r["createdAt"] >= from_) and (not to or r["createdAt"] < to)
        ]
        rows.sort(key=lambda r: (r["createdAt"], r["id"]), reverse=True)
        return _page([_run_list_row(r) for r in rows], paging)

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

    async def prune_runs(self, before, batch_size=PRUNE_BATCH_SIZE):
        old = sorted((r for r in self._runs.values() if r["status"] in FINISHED_RUN_STATUSES and r["completedAt"] is not None and r["completedAt"] < before),
                     key=lambda r: r["completedAt"])
        for run in old:
            self._remove_run(run["id"])
        return len(old)
