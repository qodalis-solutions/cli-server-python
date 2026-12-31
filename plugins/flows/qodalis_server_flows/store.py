"""Where flows, versions, runs and step rows live: :class:`FlowsStore` (an ABC) with a memory and a SQL implementation that pass one
test suite.  Records are plain dicts with the camelCase keys of the API (times are ISO 8601 UTC text, ``2026-12-24T10:00:00.000Z``,
fixed width, so they sort and compare as text):

* flow list row: ``id, name, title, description, enabled, publishedVersion (None while nothing is published), hasDraftChanges,
  trigger {type, event?, filter?, cron?, timeZone?}, limits {maxConcurrentRuns, overlap, maxQueued}, origin ('ui'|'code'),
  originSource, originDetail, recipe? ({recipe, params, hash}), contentHash, missing, enabledBySource, lastRun ({id, status, startedAt}|None), createdAt, createdBy,
  updatedAt, updatedBy``; a flow record adds ``draft`` (the definition) and ``draftRevision`` (starts at 1);
* trigger row: ``id, name, publishedVersion, trigger, limits``;
* version: ``flowId, version, note, publishedAt, publishedBy`` (+ ``definition``);
* run list row: ``id, flowId, flowName, flowVersion (0 for a run of the draft), status, error ({code, message, nodeId?}|None),
  correlationId, hops, cancelRequested, startedBy ({userId, userName}|None), createdAt, startedAt, completedAt, debug, wakeAt, and what the run waits
  for, written when it parks and cleared by the claim: waitKind, waitNodeId, waitSince, waitRef, waitDetail, waitData``; a run record adds
  ``trigger, input, state {tokens, vars, steps, visits, stepCount}, output, draftDefinition, dedupKey, wakeAt, claimToken, leaseUntil``;
* task: ``id, runId, flowId, flowName, nodeId, visit, title, description, form, outcomes, actors, status, claimedBy, claimedAt, completedBy, completedAt,
  outcome, values, comment, dueAt, remindAt, createdAt``;
* action: ``id, name, title, group, definition, revision, createdAt, createdBy, updatedAt, updatedBy``;
* step: ``runId, seq, nodeId, type, status, visit, attempt, port, input, output, error, startedAt, completedAt, trace`` (only a debug run has a trace).

Lists never load documents: a flow list row has no draft, a run list row no state, trigger, input or output."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

__all__ = [
    "ACTIVE_RUN_STATUSES",
    "CLAIM_CANDIDATE_FACTOR",
    "FINISHED_RUN_STATUSES",
    "FlowNameTakenError",
    "FlowsStore",
    "MEMORY_FINISHED_RUN_CAP",
    "PRUNE_BATCH_SIZE",
    "PageRequest",
    "Record",
    "SLOT_RUN_STATUSES",
    "STATS_SAMPLE_LIMIT",
]

Record = dict[str, Any]

ACTIVE_RUN_STATUSES = ("queued", "running", "waiting")
FINISHED_RUN_STATUSES = ("completed", "failed", "cancelled", "timed_out")
#: The statuses a run counts against ``maxConcurrentRuns`` while it holds a slot.
SLOT_RUN_STATUSES = ("running", "waiting")

#: A claim tick looks at most ``limit * 10`` (at least 100) candidates, so a flow at its limit cannot starve the others.
CLAIM_CANDIDATE_FACTOR = 10
MEMORY_FINISHED_RUN_CAP = 1000
PRUNE_BATCH_SIZE = 500
#: The duration sample of ``GET /flows/stats`` holds at most this many finished runs (the most recently completed).
STATS_SAMPLE_LIMIT = 5000


@dataclass
class PageRequest:
    page: int = 1
    size: int = 20
    skip: int = 0

    @staticmethod
    def of(page: int = 1, size: int = 20) -> "PageRequest":
        return PageRequest(page, size, (page - 1) * size)


class FlowNameTakenError(Exception):
    """A flow name is taken (the ``Name`` unique index)."""

    code = "name_taken"

    def __init__(self, flow_name: str) -> None:
        super().__init__(f"the flow name {flow_name} is taken")
        self.flow_name = flow_name


class VersionCache:
    """Published versions never change, so a version row is read once: the service (start, run view) and the engine (claim) share this cache."""

    def __init__(self, store: "FlowsStore", size: int = 256) -> None:
        self.store = store
        self.size = size
        self._rows: dict[tuple[str, int], Record] = {}

    async def get(self, flow_id: str, version: int) -> Optional[Record]:
        key = (flow_id, version)
        row = self._rows.get(key)
        if row is None:
            row = await self.store.get_version(flow_id, version)
            if row is None:
                return None
            if len(self._rows) >= self.size:
                self._rows.pop(next(iter(self._rows)))
            self._rows[key] = row
        return row


class FlowsStore(ABC):
    kind = "memory"

    @abstractmethod
    async def ready(self) -> None: ...

    @abstractmethod
    async def close(self) -> None: ...

    # -- flows ------------------------------------------------------------------------------------------------------------

    @abstractmethod
    async def list_flows(self, q: Optional[str] = None, enabled: Optional[bool] = None, origin: Optional[str] = None,
                         paging: Optional[PageRequest] = None, scope: Optional[dict[str, str]] = None) -> dict[str, Any]:
        """``{items, total}`` ordered by name.  ``q``: text in the name or the title (case-insensitive); ``origin``: ``ui``,
        ``code`` or a source id; ``scope``: only the flows of that scope (``{plugin, id}``)."""

    @abstractmethod
    async def list_trigger_flows(self) -> list[Record]:
        """Enabled flows with a published version, trigger columns only (the trigger index)."""

    @abstractmethod
    async def get_flow(self, id_or_name: str) -> Optional[Record]: ...

    @abstractmethod
    async def insert_flow(self, flow: Record) -> None:
        """Raises :class:`FlowNameTakenError` when the name is taken."""

    @abstractmethod
    async def update_flow(self, flow: Record, expected_revision: int) -> bool:
        """Writes the flow's fields (everything but its id, creation and last run) when its draft revision is still
        ``expected_revision``, and sets the revision to ``expected_revision + 1``.  False (nothing written) when it moved."""

    @abstractmethod
    async def record_trigger_error(self, flow_id: str, error: Record, min_interval_ms: float) -> bool:
        """Stores the flow's last trigger error (``{"message", "at", "code"?}``) unless one is stored that is younger than ``min_interval_ms`` (judged by the stored
        ``at`` against ``error["at"]``, so several copies write no more often than one); answers whether it wrote.  Not an edit: ``updatedAt``, ``updatedBy``, the
        draft revision and the published version stay."""

    @abstractmethod
    async def clear_trigger_error(self, flow_ids: list[str]) -> int:
        """Clears the stored trigger error of these flows; answers how many had one (no statement when none did)."""

    @abstractmethod
    async def set_flow_state(self, flow_id: str, patch: Record, updated_at: str, updated_by: Any = ...) -> bool:
        """Changes state columns (``enabled, missing, enabledBySource, publishedVersion, draftChanged, trigger, limits,
        contentHash, origin, originSource, originDetail, runners, scope, recipe``) without touching the draft or its revision; ``updated_at`` moves the
        change stamp.  False when there is no such flow.  ``updated_by`` left out keeps the column."""

    @abstractmethod
    async def delete_flow(self, flow_id: str) -> None:
        """Deletes the flow, its versions, runs and step rows."""

    @abstractmethod
    async def change_stamp(self) -> dict[str, Any]:
        """``{count, latest}``: how many flows there are and the latest ``updatedAt``; another instance's change moves it."""

    # -- versions ---------------------------------------------------------------------------------------------------------

    @abstractmethod
    async def insert_version(self, version: Record) -> None: ...

    @abstractmethod
    async def get_version(self, flow_id: str, version: int) -> Optional[Record]: ...

    @abstractmethod
    async def list_versions(self, flow_id: str, paging: Optional[PageRequest] = None) -> dict[str, Any]:
        """Newest first, without the definition."""

    # -- runs -------------------------------------------------------------------------------------------------------------

    @abstractmethod
    async def insert_run(self, run: Record) -> bool:
        """False when the run's ``dedupKey`` exists."""

    @abstractmethod
    async def run_id_of_dedup_key(self, key: str) -> Optional[str]:
        """The id of the run that holds this ``dedupKey``, when there is one."""

    @abstractmethod
    async def insert_runs(self, runs: list[Record]) -> int:
        """One transaction; skips runs whose ``dedupKey`` exists (or repeats within the batch); how many were new."""

    @abstractmethod
    async def claim_runs(self, now: str, limit: int, token: str, lease_until: str, max_concurrent: Callable[[str], int]) -> list[Record]:
        """Claims up to ``limit`` runs, oldest first: ``queued`` ones that have a slot, ``waiting`` ones with ``wakeAt <= now`` and
        ``running`` ones whose lease expired (or was released); a run with a cancel requested is due at once and needs no slot.
        Claimed runs become ``running`` with ``token`` and ``lease_until``; the full records are answered.  ``max_concurrent(flow_id)``
        is the flow's ``maxConcurrentRuns``.  The claim is one conditional update that repeats the due condition, so a run another
        instance took meanwhile is not claimed twice."""

    @abstractmethod
    async def active_run_counts(self, flow_ids: Optional[list[str]] = None) -> dict[str, int]:
        """Runs holding a slot (``running`` + ``waiting``) per flow, one grouped query; all flows when ``flow_ids`` is None."""

    @abstractmethod
    async def run_counts(self, flow_ids: list[str]) -> dict[str, dict[str, int]]:
        """``{flowId: {queued, active}}``: queued and held runs of the given flows, in one grouped query."""

    @abstractmethod
    async def queued_run_count(self, flow_id: str) -> int: ...

    @abstractmethod
    async def unfinished_run_count(self, flow_id: str) -> int:
        """``queued``, ``running`` and ``waiting`` runs of a flow."""

    @abstractmethod
    async def save_run(self, run: Record, claim_token: str, insert_steps: Optional[list[Record]] = None,
                       update_steps: Optional[list[Record]] = None) -> bool:
        """A checkpoint, as ONE transaction: writes the run (when ``claim_token`` is still its claim), inserts the steps (a row
        that exists is replaced) and updates the others, and moves the flow's last-run columns.  False, with nothing written,
        when the claim was lost.  ``cancelRequested`` is never written here."""

    @abstractmethod
    async def renew_lease(self, run_id: str, claim_token: str, lease_until: str) -> bool: ...

    @abstractmethod
    async def release_claim(self, run_id: str, claim_token: str) -> bool:
        """Gives the claim up (a drain): the run is claimable at once."""

    @abstractmethod
    async def get_run(self, run_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_runs(self, flow_id: Optional[str] = None, status: Any = None, from_: Optional[str] = None, to: Optional[str] = None,
                        paging: Optional[PageRequest] = None, waiting_for: Optional[list[str]] = None, worker_before: Optional[str] = None,
                        waiting_before: Optional[str] = None, debug: Optional[bool] = None, sort: Optional[str] = None) -> dict[str, Any]:
        """Newest first.  ``status``: one status or a list; ``from_``/``to``: ISO times on ``createdAt`` (from inclusive, to exclusive).
        ``waiting_for``: only runs that wait for one of these kinds (contract 23.1); ``queue`` (queued, the flow is at its ``maxConcurrentRuns``) and
        ``worker`` (queued before ``worker_before``, the flow has room) are read from the queued runs in the query, so ``total`` is right for paging.
        ``waiting_before``: only runs waiting since then or before; ``debug``: only debug runs (True) or only the others (False);
        ``sort="waiting"``: the longest-waiting first."""

    @abstractmethod
    async def run_stats(self, from_: str, to: str, bucket_seconds: int, sample_limit: int) -> dict[str, Any]:
        """The grouped counts and the duration sample behind ``GET /flows/stats``: counts are grouped in the store, only the sample reads rows.
        ``from_``/``to``: ISO times on ``createdAt`` (from inclusive, to exclusive); ``bucket_seconds``: 60 or 3600.  Answers
        ``{flows: {total, enabled}, now: {queued, running, waiting, waitingSince}, byFlow, byBucket, sample}``: ``now`` counts the active runs at this moment
        (not limited by the range) and the oldest ``waitSince`` of the waiting ones; ``byFlow``: runs created in the range by flow id, the name stored on the run and
        status (``flowId, flowName, status, runs, lastCreatedAt, lastDoneAt`` = the latest ``createdAt`` and the latest ``completedAt ?? createdAt``); ``byBucket``:
        by bucket start (an ISO time at a bucket boundary) and status, empty buckets absent (``at, status, runs``); ``sample``: finished runs created in the range
        with ``startedAt`` and ``completedAt``, the most recently completed ``sample_limit`` of them, newest first (ties: the larger run id first)
        (``flowId, startedAt, completedAt``)."""

    @abstractmethod
    async def last_failure_codes(self, flow_ids: list[str], from_: str, to: str) -> dict[str, Optional[str]]:
        """The error code of the most recent failed or timed-out run (by ``completedAt ?? createdAt``, then the larger id) of each flow among the runs created in
        ``[from_, to)``; None when that run has no error code.  A flow without such a run is absent."""

    @abstractmethod
    async def request_cancel(self, run_id: str) -> bool:
        """Sets ``cancelRequested`` on a ``queued``, ``running`` or ``waiting`` run; false for a finished or unknown run."""

    @abstractmethod
    async def is_cancel_requested(self, run_id: str) -> bool: ...

    @abstractmethod
    async def retry_run(self, run_id: str, state: Record) -> Optional[Record]:
        """Puts a ``failed`` or ``timed_out`` run back to ``queued`` in one conditional update: ``state`` replaces its state, and its
        output, error, start, completion, wake time, claim and cancel request are cleared (``createdAt`` is kept).  The run, or None."""

    @abstractmethod
    async def list_steps(self, run_id: str, paging: Optional[PageRequest] = None) -> dict[str, Any]:
        """Ordered by ``seq``."""

    @abstractmethod
    async def steps_with_status(self, run_id: str, statuses: list[str]) -> list[Record]:
        """Every step row of the run in one of these statuses, ordered by ``seq`` (a run with a loop has thousands of rows: nothing reads "the first page" to
        find a waiting one)."""

    @abstractmethod
    async def prune_runs(self, before: str, batch_size: int = PRUNE_BATCH_SIZE) -> int:
        """Deletes finished runs completed before ``before``, and their steps, ``batch_size`` runs per transaction; how many runs."""

    # -- custom actions (contract section 7a) -----------------------------------------------------------------------------

    @abstractmethod
    async def list_actions(self, q: Optional[str] = None, paging: Optional[PageRequest] = None) -> dict[str, Any]:
        """``{items, total}`` ordered by name; ``q`` matches the name and the title."""

    @abstractmethod
    async def all_actions(self) -> list[Record]:
        """Every action (the registry loads them at start and when the stamp moved)."""

    @abstractmethod
    async def get_action(self, id_or_name: str) -> Optional[Record]: ...

    @abstractmethod
    async def insert_action(self, action: Record) -> None:
        """Raises :class:`FlowNameTakenError` when the name is taken."""

    @abstractmethod
    async def update_action(self, action: Record, expected_revision: int) -> bool:
        """Writes the action when its revision is still ``expected_revision`` and sets it to ``expected_revision + 1``; False when it moved or is gone."""

    @abstractmethod
    async def delete_action(self, action_id: str) -> None: ...

    @abstractmethod
    async def action_stamp(self) -> dict[str, Any]:
        """One query: ``{count, latest}``: how many actions there are and the latest ``updatedAt`` (another instance's change moves it)."""

    # -- signals, tasks for people (contract section 7c) ----------------------------------------------------------------------

    @abstractmethod
    async def signal_run(self, run_id: str, node_id: str, visit: int, result: Record, wake_at: str) -> str:
        """Delivers a result to a run that waits for a signal at ``node_id`` and ``visit``: the result goes into its token and the run is due at
        ``wake_at``.  ``"delivered"``; ``"not_waiting"`` when the run is not parked there (or is gone, or got a result already)."""

    @abstractmethod
    async def insert_task(self, task: Record) -> bool:
        """False when a task of that run, node and visit exists already (a step runs once per visit)."""

    @abstractmethod
    async def get_task(self, task_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def get_task_by_visit(self, run_id: str, node_id: str, visit: int) -> Optional[Record]: ...

    @abstractmethod
    async def list_tasks(self, status: Optional[list[str]] = None, flow: Optional[str] = None, run: Optional[str] = None, mine: Optional[Record] = None,
                         paging: Optional[PageRequest] = None, now: Optional[str] = None) -> dict[str, Any]:
        """Newest first.  With ``now``, an ``open`` task whose due time passed counts as ``expired`` (reads never write: the sweep and the actions do the transition).  ``mine`` is ``{userId, keys: [{kind, value}]}``: tasks whose actors hold one of the keys, plus those the user claimed."""

    @abstractmethod
    async def count_tasks(self, mine: Record, now: Optional[str] = None) -> Record:
        """``{open, claimedByMe, claimedByOthers}``."""

    @abstractmethod
    async def open_task_permissions(self) -> list[str]:
        """The distinct permissions named by the actors of open tasks."""

    @abstractmethod
    async def claim_task(self, task_id: str, by: Record, at: str) -> bool:
        """Takes an open task nobody else claimed."""

    @abstractmethod
    async def release_task(self, task_id: str, by_id: Optional[str]) -> bool:
        """Gives a claim up: only ``by_id``'s, or any claim when ``by_id`` is None (an administrator)."""

    @abstractmethod
    async def complete_task(self, task_id: str, by: Record, done: Record, at: str) -> bool:
        """Completes an open task that is unclaimed or claimed by ``by`` (``done``: ``{outcome, values, comment}``)."""

    @abstractmethod
    async def close_task(self, task_id: str, status: str, at: str) -> bool:
        """Closes an open task as ``cancelled`` or ``expired``."""

    @abstractmethod
    async def close_tasks_of_run(self, run_id: str, at: str) -> list[Record]:
        """Cancels the open tasks of a run and answers them."""

    @abstractmethod
    async def reassign_task(self, task_id: str, actors: Record) -> bool:
        """Replaces the actors of an open task and drops its claim."""

    @abstractmethod
    async def due_tasks(self, now: str, limit: int) -> list[Record]: ...

    @abstractmethod
    async def remindable_tasks(self, now: str, limit: int) -> list[Record]: ...

    @abstractmethod
    async def clear_remind(self, task_id: str) -> None: ...

    # -- runs waiting for an event (``control.waitForEvent``) -----------------------------------------------------------------

    @abstractmethod
    async def insert_event_wait(self, row: Record) -> None:
        """Records a run waiting for an event (``FlowEventWaits``: ``id, runId, stepId, tokenId, type, matchJson, createdAt``); a second row of the same
        run, step and token replaces the first."""

    @abstractmethod
    async def event_waits_of_types(self, types: Sequence[str]) -> list[Record]:
        """The waits for these event types, all at once."""

    @abstractmethod
    async def event_wait_counts(self, limit: int) -> list[Record]:
        """The waits there are, per flow and awaited type, at most ``limit`` (by flow name, then type): ``{flowId, flowName, type, count}``
        (``GET /events/subscribers``)."""

    @abstractmethod
    async def insert_event_waits(self, rows: Sequence[Record]) -> None:
        """Records the waits of one visit of a step (all rows share the run, step and token): the rows of that visit written before are replaced by
        these.  An empty list writes nothing."""

    @abstractmethod
    async def delete_event_waits(self, *, ids: Optional[Sequence[str]] = None, run_id: Optional[str] = None, step_id: Optional[str] = None,
                                 token_id: Optional[str] = None, created_before: Optional[str] = None) -> int:
        """Deletes waits by id, by run (``step_id`` and ``token_id`` narrow the run's waits to one visit), or older than a time; answers how many went."""

    # -- webhook tokens (one per flow) ---------------------------------------------------------------------------------------

    @abstractmethod
    async def flow_of_hook(self, token: str) -> Optional[str]: ...

    @abstractmethod
    async def hook_of_flow(self, flow_id: str) -> Optional[str]: ...

    @abstractmethod
    async def set_hook(self, flow_id: str, token: str, at: str) -> bool:
        """Gives the flow this token (replacing its old one).  False when the token is taken by another flow."""
