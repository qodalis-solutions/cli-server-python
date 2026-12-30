"""Jobs defined at runtime (contract section 17): the definitions of the Console, API, terminal and files, kept in a store, registered on the scheduler
as ``def:<name>`` and run by :class:`RuntimeJob`."""

from __future__ import annotations

import asyncio
import copy
import datetime
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions import QD_SECRET_REFERENCE_REFUSAL, QdEventAudience, QdEventSubscribeOptions, IQdEventBus, qd_event_pattern_matches, has_qd_permission
from qodalis_server_abstractions.events import QdEventSubscriberDraft, check_event_trigger, event_group_declaration, event_triggers, trigger_requirement
from urllib.parse import quote
from qodalis_server_abstractions.expressions import parse_template, secret_name_read
from qodalis_server_abstractions.definitions import ParameterValuesError, check_parameter_values
from qodalis_server_abstractions.paging import PagingError, parse_page_required

from ..qd_job_execution_context import QdJobExecutionContext
from ..qd_job_scheduler import JOBS_READ, InvalidInputError, InvalidOperationError
from ..interval_parser import parse_interval
from .errors import JobDefinitionError
from .job_yaml import MAX_YAML_BYTES, read_job_yaml, write_job_yaml
from .model import DEFAULT_TIMEOUT, canonicalize_job, has_errors, job_id_of, kind_of, name_of_job_id, validate_job
from .runtime_job import RuntimeJob, RuntimeJobDeps, notify_failure
from .schema import job_kinds, job_yaml_schema

__all__ = ["JOBS_PERMISSIONS", "JobDefinitionsService", "JobsCaller", "SYSTEM_JOBS_CALLER"]

logger = logging.getLogger(__name__)

Record = dict[str, Any]
MAX_DEFINITION_BYTES = 64 * 1024

#: ``jobs:edit`` creates, edits and deletes jobs defined at runtime; ``jobs:manage`` runs and tests them; ``jobs:read`` reads.
JOBS_PERMISSIONS = {"read": "jobs:read", "manage": "jobs:manage", "edit": "jobs:edit"}


def _stable_text(value: Any) -> str:
    """A value as text with its keys in order (two values with the same content give the same text)."""
    if isinstance(value, list):
        return "[" + ",".join(_stable_text(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{_stable_text(value[k])}" for k in sorted(value)) + "}"
    if isinstance(value, float) and value == int(value):
        value = int(value)
    return json.dumps(value, ensure_ascii=False)


@dataclass
class JobsCaller:
    """Who is calling: a signed-in user with their permissions, or the system (files, code)."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    permissions: Optional[list[str]] = None
    #: The caller's groups and API token, when known: the rules of the vault judge a person by them.
    groups: Optional[list[str]] = None
    token_id: Optional[str] = None


SYSTEM_JOBS_CALLER = JobsCaller(can=lambda _p: True, user_id="system", user_name="system")


@dataclass
class _Registered:
    job: RuntimeJob
    origin: str
    revision: int
    origin_source: Optional[str] = None
    origin_detail: Optional[str] = None


def _clone(value: Any) -> Any:
    return copy.deepcopy(value)


class JobDefinitionsService:
    def __init__(self, scheduler: Any, store: Any, deps: RuntimeJobDeps, event_bus: Callable[[], Optional[IQdEventBus]],
                 audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None, clock: Optional[Callable[[], datetime.datetime]] = None,
                 events: Optional[Callable[[], Any]] = None, secret_use: Optional[Callable[[JobsCaller, str], bool]] = None) -> None:
        self.scheduler = scheduler
        #: Whether the caller may use the named secret (the rules of the vault, in their own view): a job that newly reads one they may not use is refused.
        self.secret_use = secret_use
        self.store = store
        self.deps = deps
        self.event_bus = event_bus
        #: The server's event catalog (``find(type)``), read per event.
        self.events = events
        #: Starts skipped for lack of a permission (counted, each job and type warned once).
        self.skipped = 0
        self._warned_skips: set[str] = set()
        self._event_locks: dict[str, asyncio.Lock] = {}
        self.audit_log = audit
        self.clock = clock or (lambda: datetime.datetime.now(datetime.UTC))
        self.runtimes: dict[str, _Registered] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        self._subscribed_to: Optional[IQdEventBus] = None
        self._disposed = False
        self._tasks: set[asyncio.Task[Any]] = set()
        # The attempt of the running execution tells the last retry from the earlier ones
        deps.attempt_of = self._attempt_of

    # -- helpers ------------------------------------------------------------------------------------------------------------

    def _now(self) -> str:
        moment = self.clock().astimezone(datetime.UTC)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

    @staticmethod
    def _require(caller: JobsCaller, permission: str) -> None:
        if not caller.can(permission):
            raise JobDefinitionError.forbidden(permission)

    @staticmethod
    def _actor(caller: JobsCaller) -> str:
        return caller.user_name or caller.user_id or "system"

    async def _audit(self, event: str, caller: JobsCaller, name: str, details: str, properties: Optional[Record] = None) -> None:
        if self.audit_log is None:
            return
        try:
            who = self._actor(caller)
            entry: Record = {"event": event, "username": who, "actor": who, "target": f"job:{name}", "details": details}
            if properties:
                entry["properties"] = properties
            await self.audit_log(entry)
        except Exception as err:  # noqa: BLE001 - an audit failure never fails the action
            logger.warning("jobs: audit failed: %s", err)

    async def _publish(self, event_type: str, data: Record) -> None:
        try:
            bus = self.event_bus()
            if bus is not None:
                await bus.publish(event_type, data, QdEventAudience(permission=JOBS_PERMISSIONS["read"]))
        except Exception:  # noqa: BLE001 - an event nobody hears is not a failure
            pass

    @staticmethod
    def _paging(query: Record) -> tuple[int, int]:
        """``(skip, size)``."""
        try:
            page, size = parse_page_required(query)
        except PagingError as err:
            raise JobDefinitionError.invalid_field(err.field, str(err)) from None
        return (page - 1) * size, size

    def _flows(self) -> Any:
        return self.deps.flows()

    @staticmethod
    def _definition_of(raw: Any) -> Record:
        """The definition of a request: an object of a sane size, canonical."""
        if not isinstance(raw, dict):
            raise JobDefinitionError.invalid_field("definition", "definition must be an object (name, run, ...)")
        if len(json.dumps(raw, ensure_ascii=False, default=str).encode("utf-8")) > MAX_DEFINITION_BYTES:
            raise JobDefinitionError.invalid_field("definition", f"a job definition is at most {MAX_DEFINITION_BYTES // 1024} KB")
        return canonicalize_job(raw)

    def _check(self, definition: Record, defer_flows: bool = False) -> list[Record]:
        """Raises 400 ``flows_required`` or ``invalid_definition`` for the errors of a definition; answers the warnings."""
        issues = validate_job(definition, self._flows(), defer_flows)
        needed = next((i for i in issues if i["code"] == "flows_required"), None)
        if needed:
            raise JobDefinitionError.flows_required(needed["message"])
        if has_errors(issues):
            raise JobDefinitionError.invalid_definition([i for i in issues if i["severity"] == "error"])
        return [i for i in issues if i["severity"] != "error"]

    @staticmethod
    def _secrets_read(definition: Record) -> set[str]:
        """The secrets the templates of a job's ``run`` read."""
        names: set[str] = set()

        def walk(value: Any) -> None:
            if isinstance(value, str):
                if "{{" not in value:
                    return
                try:
                    parts, _whole = parse_template(value)
                except Exception:  # noqa: BLE001
                    return  # an unparseable text is reported by validation
                for _text, node in parts:
                    name = secret_name_read(node) if node is not None else None
                    if name is not None:
                        names.add(name)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)

        walk(definition.get("run"))
        return names

    def _check_secret_use(self, caller: JobsCaller, definition: Record, before: Optional[Record] = None) -> None:
        """A person who saves a job may only keep a read of a secret they may not use themselves (the rules of the vault) where it was: every input of the run
        (all of ``run``, which holds the templates) unchanged.  A new, edited, moved or copied read is judged like a new one, by the rules whether or not the
        secret exists.  One message for every refusal."""
        may = self.secret_use
        if may is None or caller is SYSTEM_JOBS_CALLER:
            return
        refused = [name for name in sorted(self._secrets_read(definition)) if not may(caller, name)]
        if not refused:
            return
        if before is not None and _stable_text(before.get("run")) == _stable_text(definition.get("run")):
            return
        raise JobDefinitionError.invalid_field("definition", f"{QD_SECRET_REFERENCE_REFUSAL}: {refused[0]}")

    async def _check_escalation(self, caller: JobsCaller, definition: Record, before: Optional[Record] = None) -> None:
        """A user may not save a job that can do more than they can (files and code are trusted)."""
        self._check_secret_use(caller, definition, before)
        lacking = [p for p in definition.get("permissions") or [] if not caller.can(p)]
        if lacking:
            raise JobDefinitionError.permission_escalation(lacking)
        # A job of kind flow starts its flow without checking the flow's runners at run time: the saver must be one of them
        flow = definition["run"].get("flow") if definition["run"].get("type") == "flow" else None
        flows = self._flows()
        may_run = getattr(flows, "may_run", None) if flows is not None else None
        if isinstance(flow, str) and flow and "{{" not in flow and may_run is not None and (await may_run(caller, flow)) is False:
            raise JobDefinitionError.runner_escalation(flow)

    # -- scheduler registration ---------------------------------------------------------------------------------------------

    @staticmethod
    def _scheduler_options(d: Record) -> Any:
        from qodalis_server_abstractions.jobs import QdJobOptions

        retry = d.get("retry") or {}
        return QdJobOptions(
            id=job_id_of(d["name"]), name=d["name"], description=d.get("description") or d.get("title") or d["name"], group=d.get("group"), tags=list(d.get("tags") or []),
            schedule=d.get("schedule"), time_zone=d.get("timeZone") if d.get("schedule") else None, interval=d.get("interval"), enabled=d.get("enabled") is not False,
            max_retries=retry.get("times") or 0, retry_delay=retry.get("delay") or "5s", retry_strategy=retry.get("strategy") or "exponential",
            timeout=d.get("timeout") or DEFAULT_TIMEOUT, overlap_policy=d.get("overlap") or "skip")

    async def _attempt_of(self, job_id: str) -> Optional[int]:
        reg = self.scheduler.registrations.get(job_id)
        execution_id = reg.current_execution_id if reg else None
        if not execution_id:
            return None
        found = await self.scheduler.storage.get_execution(execution_id)
        return found.retry_attempt if found else None

    async def _register(self, d: Record, origin: str, revision: int, version: Optional[int], source: Optional[dict[str, str]] = None) -> None:
        """(Re)registers a job on the scheduler; its history stays (it is kept by job id)."""
        job_id = job_id_of(d["name"])
        await self.scheduler.unregister(job_id)
        job = RuntimeJob(_clone(d), version, self.deps, job_id)
        self.scheduler.register(job, self._scheduler_options(d))
        registered = _Registered(job, origin, revision, source["id"] if source else None, source["detail"] if source else None)
        self.runtimes[d["name"]] = registered
        reg = self.scheduler.registrations.get(job_id)
        if reg is not None:
            reg.extra = {"origin": origin, "kind": kind_of(d), **({"definitionVersion": version} if version is not None else {})}

    async def _unregister(self, name: str) -> None:
        await self.scheduler.unregister(job_id_of(name))
        self.runtimes.pop(name, None)
        notifications = self.deps.notifications()
        if notifications is not None:
            notifications.resolve(f"jobs:failed:{name}")

    # -- lifecycle ----------------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Loads the stored definitions and registers their jobs."""
        await self.store.ready()
        for record in await self.store.list():
            if self._disposed:
                return
            try:
                await self._register(record["definition"], "ui", record["revision"], record["version"])
            except Exception as err:  # noqa: BLE001
                logger.warning("jobs: the definition %s could not be registered: %s", record["name"], err)

    def set_event_bus(self, bus: Optional[IQdEventBus]) -> None:
        """Subscribes the ``on_event`` jobs to the server's event bus (once per bus)."""
        if bus is None or self._subscribed_to is bus:
            return
        self._stop_listening()
        self._subscribed_to = bus
        try:
            self._unsubscribe = bus.subscribe("*", self._on_event_handler, QdEventSubscribeOptions(group="jobs.events", source="qodalis-server-plugin-jobs", max_attempts=5, **event_group_declaration("jobs.events")))
        except ValueError as err:
            # A second jobs plugin on one bus: the first one acts for the group
            logger.warning("jobs: on_event jobs are not subscribed: %s", err)

    def event_subscribers(self) -> list:
        """What the group ``jobs.events`` does, for ``GET /events/subscribers``: one entry per enabled job with an event trigger (read on every request)."""
        out = []
        for name, registered in self.runtimes.items():
            d = registered.job.definition
            if not d.get("onEvent") or d.get("enabled") is False:
                continue
            jid = job_id_of(name)
            out.append(QdEventSubscriberDraft("job", d["onEvent"], id=jid, title=d.get("title") or name, link=f"/jobs/{quote(jid, safe='')}", read_permission=JOBS_READ))
        return out

    def _stop_listening(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def dispose(self) -> None:
        self._disposed = True
        self._stop_listening()

    async def _on_event_handler(self, event: Any) -> None:
        await self._on_event(event)

    async def _on_event(self, event: Any) -> None:
        """The handler of the group ``jobs.events`` (contract 21.4): returns when the jobs the event starts were handed to the scheduler, and raises when the
        scheduler fails, so the event is delivered again.  A job that cannot start for what it is (already running, gone, bad input) is not a failure.
        After a crash between a job's start and the acknowledgement the job may start twice."""
        failure: Optional[BaseException] = None
        data = event.data if isinstance(event.data, dict) else {}
        job_id_in_event = data.get("jobId")
        if event.type == "job:timed_out" and isinstance(job_id_in_event, str) and job_id_in_event.startswith("def:"):
            registered = self.runtimes.get(name_of_job_id(job_id_in_event))
            d = registered.job.definition if registered else None
            if d and d.get("notifyOnFailure"):
                notify_failure(self.deps.notifications(), d, f"the run exceeded its time limit ({d.get('timeout') or DEFAULT_TIMEOUT})")
        catalog = self.events() if self.events else None
        declared = catalog.find(event.type) if catalog is not None else None
        # contract 3A.1: ``triggers: false`` types and user-only types start nothing
        triggerable = declared is None or (event_triggers(declared) and trigger_requirement(declared)["ok"])
        for name, registered in list(self.runtimes.items()):
            if not triggerable:
                break
            d = registered.job.definition
            jid = job_id_of(name)
            if not d.get("onEvent") or d.get("enabled") is False or not qd_event_pattern_matches(event.type, d["onEvent"]):
                continue
            if job_id_in_event == jid:  # a job does not start itself through its own events
                continue
            # A permission-scoped type (an internal one: events:admin) starts only a job that holds the permission
            held = list(d.get("permissions") or [])
            refused = check_event_trigger(declared, lambda p, held=held: has_qd_permission(held, p))
            if refused:
                self.skipped += 1
                if f"{name}:{event.type}" not in self._warned_skips:
                    self._warned_skips.add(f"{name}:{event.type}")
                    logger.warning("jobs: %s is not started by %s: %s", name, event.type, refused["message"])
                continue
            reg = self.scheduler.registrations.get(jid)
            if reg is None or reg.status != "active":
                continue
            if d.get("filter"):
                flows = self._flows()
                if flows is None:
                    logger.warning("jobs: %s has a filter and the flows plugin is not installed: the event %s is ignored", name, event.type)
                    continue
                try:
                    if not flows.matches(d["filter"], {"event": event.type, "data": data, "id": event.id, "timestamp": event.timestamp, "source": event.source}):
                        continue
                except Exception as err:  # noqa: BLE001
                    logger.warning("jobs: the filter of %s failed on %s: %s", name, event.type, err)
                    continue
            # The event reaches its own run: starts for one job are taken one at a time, each waits until its run took the event
            lock = self._event_locks.setdefault(jid, asyncio.Lock())
            async with lock:
                registered.job.last_event = {"type": event.type, **({"id": event.id} if event.id else {}), "data": data, "timestamp": event.timestamp, "source": event.source}
                try:
                    await self.scheduler.trigger(jid)
                    self._count(jid, "started")
                    for _ in range(200):
                        if registered.job.last_event is None:
                            break
                        await asyncio.sleep(0.01)
                except (KeyError, InvalidOperationError, InvalidInputError) as err:
                    logger.debug("jobs: %s was not started by %s: %s", name, event.type, err)
                except Exception as err:  # noqa: BLE001
                    failure = failure or err
                    self._count(jid, "failed")
                finally:
                    registered.job.last_event = None
        if failure is not None:
            raise failure

    #: Tells the events subscribers service what an event did to a job (contract 27.1): ``count(job_id, "started" | "failed")``; set by the plugin once
    #: it has the server's handle.
    count: Optional[Callable[[str, str], None]] = None

    def _count(self, job_id: str, outcome: str) -> None:
        if self.count is not None:
            try:
                self.count(job_id, outcome)
            except Exception:  # noqa: BLE001 - counting never fails a delivery
                pass

    def _spawn(self, coro: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- views --------------------------------------------------------------------------------------------------------------

    @staticmethod
    def _view_of(record: Record) -> Record:
        d = record["definition"]
        return {"id": job_id_of(record["name"]), "name": record["name"], "origin": "ui", "kind": kind_of(d), "revision": record["revision"], "enabled": d.get("enabled") is not False,
                "definitionVersion": record["version"], "definition": d}

    @staticmethod
    def _file_view(name: str, registered: _Registered) -> Record:
        d = registered.job.definition
        view: Record = {"id": job_id_of(name), "name": name, "origin": "file", "kind": kind_of(d), "revision": registered.revision, "enabled": d.get("enabled") is not False, "definition": d}
        if registered.origin_source:
            view["originSource"] = registered.origin_source
        if registered.origin_detail:
            view["originDetail"] = registered.origin_detail
        return view

    async def _find(self, id_or_name: str) -> tuple[Record, Optional[Record]]:
        """A runtime job by id (``def:<name>``) or name: from the store, or a file job.  ``(view, record)``; a file job has no record."""
        name = name_of_job_id(id_or_name)
        file = self.runtimes.get(name)
        if file is not None and file.origin == "file":
            return self._file_view(name, file), None
        record = await self.store.get(name)
        if record:
            return self._view_of(record), record
        # a job of code with that id: it exists, it is not a runtime job
        if id_or_name in self.scheduler.registrations:
            raise JobDefinitionError.code_job()
        raise JobDefinitionError.not_found()

    # -- reads --------------------------------------------------------------------------------------------------------------

    async def list(self, caller: JobsCaller, query: Optional[Record] = None) -> Record:
        query = query or {}
        self._require(caller, JOBS_PERMISSIONS["read"])
        skip, size = self._paging(query)
        q = query["q"].strip().lower() if isinstance(query.get("q"), str) else ""
        origin = query["origin"] if isinstance(query.get("origin"), str) and query["origin"] else None
        views = [self._view_of(r) for r in await self.store.list()]
        views += [self._file_view(n, r) for n, r in self.runtimes.items() if r.origin == "file"]
        rows = [v for v in views if (not origin or v["origin"] == origin)
                and (not q or any(isinstance(t, str) and q in t.lower() for t in (v["name"], v["definition"].get("title"), v["definition"].get("description"), v["definition"].get("group"))))]
        rows.sort(key=lambda v: v["name"])
        items = []
        for v in rows[skip:skip + size]:
            d = v["definition"]
            item: Record = {"id": v["id"], "name": v["name"]}
            if d.get("title"):
                item["title"] = d["title"]
            if d.get("description"):
                item["description"] = d["description"]
            item.update({"enabled": v["enabled"], "origin": v["origin"], "kind": v["kind"], "revision": v["revision"]})
            if v.get("definitionVersion") is not None:
                item["definitionVersion"] = v["definitionVersion"]
            if d.get("group"):
                item["group"] = d["group"]
            for key in ("originSource", "originDetail"):
                if v.get(key):
                    item[key] = v[key]
            items.append(item)
        return {"items": items, "total": len(rows)}

    async def get(self, caller: JobsCaller, id_or_name: str) -> Record:
        self._require(caller, JOBS_PERMISSIONS["read"])
        return (await self._find(id_or_name))[0]

    async def versions(self, caller: JobsCaller, id_or_name: str, query: Optional[Record] = None) -> Record:
        self._require(caller, JOBS_PERMISSIONS["read"])
        skip, size = self._paging(query or {})
        view, record = await self._find(id_or_name)
        if not record:
            return {"items": [], "total": 0}
        page = await self.store.list_versions(view["name"], skip, size)
        items = []
        for v in page["items"]:
            item: Record = {"version": v["version"], "savedAt": v["savedAt"], "savedBy": v.get("savedBy")}
            if v.get("note"):
                item["note"] = v["note"]
            items.append(item)
        return {"items": items, "total": page["total"]}

    async def version(self, caller: JobsCaller, id_or_name: str, version: int) -> Record:
        self._require(caller, JOBS_PERMISSIONS["read"])
        view, record = await self._find(id_or_name)
        found = await self.store.get_version(view["name"], version) if record and isinstance(version, int) else None
        if not found:
            raise JobDefinitionError.not_found("version")
        out: Record = {"version": found["version"], "savedAt": found["savedAt"], "savedBy": found.get("savedBy")}
        if found.get("note"):
            out["note"] = found["note"]
        out["definition"] = found["definition"]
        return out

    # -- writes -------------------------------------------------------------------------------------------------------------

    async def _save(self, caller: JobsCaller, definition: Record, existing: Optional[Record], note: Optional[str]) -> Record:
        now = self._now()
        by = self._actor(caller)
        version = ((existing or {}).get("version") or 0) + 1
        record: Record = {"name": definition["name"], "definition": definition, "revision": ((existing or {}).get("revision") or 0) + 1, "version": version,
                          "createdAt": existing["createdAt"] if existing else now, "createdBy": existing["createdBy"] if existing else by, "updatedAt": now, "updatedBy": by}
        version_record: Record = {"name": definition["name"], "version": version, "definition": _clone(definition), "savedAt": now, "savedBy": by, "note": note}
        ok = await self.store.update(record, existing["revision"], version_record) if existing else await self.store.insert(record, version_record)
        if not ok:
            if not existing:
                raise JobDefinitionError.name_taken(definition["name"])
            current = await self.store.get(definition["name"])
            raise JobDefinitionError.conflict(current["revision"] if current else existing["revision"])
        await self._register(definition, "ui", record["revision"], record["version"])
        return record

    async def _check_definition(self, caller: JobsCaller, definition: Record, before: Optional[Record] = None) -> list[Record]:
        """What every save of a definition checks, new or replacing: the definition itself (its warnings are answered) and the permissions the saver must hold."""
        warnings = self._check(definition)
        await self._check_escalation(caller, definition, before)
        return warnings

    async def check_save(self, caller: JobsCaller, raw: Any, expected_revision: Optional[int] = None) -> Record:
        """What a save checks before it writes, whether it creates the job or replaces it (as the tool ``jobs_definitions_save`` decides by the name): the
        permission, the definition, the permissions the saver must hold, a free name.  The canonical definition, the warnings and the job as it is saved now
        (``None`` for a new one).  Writes nothing."""
        self._require(caller, JOBS_PERMISSIONS["edit"])
        definition = self._definition_of(raw)
        try:
            _view, record = await self._find(definition["name"])
        except JobDefinitionError as err:
            if err.code != "not_found":
                raise
            return {"definition": definition, "warnings": await self._check_definition(caller, definition), "current": None}
        if not record:
            raise JobDefinitionError.code_job()
        if expected_revision is not None and record["revision"] != expected_revision:
            raise JobDefinitionError.conflict(record["revision"])
        return {"definition": definition, "warnings": await self._check_definition(caller, definition, record["definition"]), "current": record["definition"]}

    async def create(self, caller: JobsCaller, body: Record) -> Record:
        self._require(caller, JOBS_PERMISSIONS["edit"])
        definition = self._definition_of(body.get("definition"))
        await self._check_definition(caller, definition)
        taken = self.runtimes.get(definition["name"])
        if taken is not None and taken.origin == "file":
            raise JobDefinitionError.name_taken(definition["name"])
        record = await self._save(caller, definition, None, None)
        await self._audit("jobs.definition.create", caller, record["name"], f"Created job {record['name']}", {"kind": kind_of(definition)})
        await self._publish("job:created", {"jobId": job_id_of(record["name"]), "name": record["name"], "kind": kind_of(definition)})
        return self._view_of(record)

    async def update(self, caller: JobsCaller, id_or_name: str, body: Record) -> Record:
        self._require(caller, JOBS_PERMISSIONS["edit"])
        expected = body.get("expectedRevision")
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
            raise JobDefinitionError.invalid_field("expectedRevision", "expectedRevision must be the revision you loaded")
        view, record = await self._find(id_or_name)
        if not record:
            raise JobDefinitionError.code_job()
        definition = self._definition_of(body.get("definition"))
        if definition["name"] != record["name"]:
            raise JobDefinitionError.invalid_field("name", "a job cannot be renamed: duplicate it under the new name")
        if record["revision"] != expected:
            raise JobDefinitionError.conflict(record["revision"])
        await self._check_definition(caller, definition, record["definition"])
        saved = await self._save(caller, definition, record, None)
        await self._audit("jobs.definition.update", caller, saved["name"], f"Updated job {saved['name']} (version {saved['version']})", {"version": saved["version"]})
        await self._publish("job:updated", {"jobId": view["id"], "name": saved["name"], "version": saved["version"]})
        return self._view_of(saved)

    async def remove(self, caller: JobsCaller, id_or_name: str) -> None:
        self._require(caller, JOBS_PERMISSIONS["edit"])
        view, record = await self._find(id_or_name)
        if not record:
            raise JobDefinitionError.code_job()
        await self.store.remove(record["name"])
        await self._unregister(record["name"])
        await self._audit("jobs.definition.delete", caller, record["name"], f"Deleted job {record['name']}")
        await self._publish("job:deleted", {"jobId": view["id"], "name": record["name"]})

    async def restore(self, caller: JobsCaller, id_or_name: str, version: int) -> Record:
        self._require(caller, JOBS_PERMISSIONS["edit"])
        _view, record = await self._find(id_or_name)
        if not record:
            raise JobDefinitionError.code_job()
        found = await self.store.get_version(record["name"], version) if isinstance(version, int) and not isinstance(version, bool) else None
        if not found:
            raise JobDefinitionError.not_found("version")
        definition = canonicalize_job(_clone(found["definition"]))
        self._check(definition)
        await self._check_escalation(caller, definition)
        saved = await self._save(caller, definition, record, f"Restored version {version}")
        await self._audit("jobs.definition.restore", caller, saved["name"], f"Restored version {version} of job {saved['name']} as version {saved['version']}",
                          {"restored": version, "version": saved["version"]})
        await self._publish("job:updated", {"jobId": job_id_of(saved["name"]), "name": saved["name"], "version": saved["version"]})
        return self._view_of(saved)

    @staticmethod
    def _check_params(definition: Record, given: Any) -> Record:
        """The values of a trigger or test checked against the job's ``params`` (defaults applied): 400 ``invalid_input`` with the field."""
        if given is not None and not isinstance(given, dict):
            raise JobDefinitionError.invalid_input("params", "params must be an object")
        try:
            return check_parameter_values(definition.get("params"), given)
        except ParameterValuesError as err:
            raise JobDefinitionError.invalid_input(err.field, err.message) from None

    async def test(self, caller: JobsCaller, id_or_name: str, body: Optional[Record] = None) -> Record:
        """Runs the job now, outside its schedule and its history, as itself (``job:<name>``, its permissions), and answers the finished run with its log.
        Ends at the job's timeout (``timed_out``).  Retries and the overlap policy do not apply."""
        self._require(caller, JOBS_PERMISSIONS["manage"])
        view, _record = await self._find(id_or_name)
        definition = view["definition"]
        deps = RuntimeJobDeps(executor=self.deps.executor, flows=self.deps.flows, notifications=lambda: None, http_allowed_hosts=self.deps.http_allowed_hosts, fetch=self.deps.fetch)
        job = RuntimeJob(_clone(definition), view.get("definitionVersion"), deps, view["id"])
        params = self._check_params(definition, (body or {}).get("params"))
        context = QdJobExecutionContext(params)
        if params:
            context.properties["params"] = params
        cancel = asyncio.Event()
        limit = parse_interval(definition.get("timeout") or DEFAULT_TIMEOUT) or 300.0
        timed_out = False
        started = datetime.datetime.now(datetime.UTC)
        status, error = "completed", None
        task = asyncio.ensure_future(job.execute_async(context, cancel))
        try:
            done, _pending = await asyncio.wait({task}, timeout=limit)
            if not done:
                # The time limit: the job gets the cancellation (it cancels what it started) and a moment to end, then it is stopped
                timed_out = True
                cancel.set()
                done, _pending = await asyncio.wait({task}, timeout=5)
                if not done:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            if timed_out:
                status = "timed_out"
            else:
                exc = task.exception() if not task.cancelled() else None
                if task.cancelled() or cancel.is_set():
                    status = "cancelled"
                elif exc is not None:
                    status, error = "failed", str(exc)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if timed_out:
            error = f"the run exceeded its time limit ({definition.get('timeout') or DEFAULT_TIMEOUT})"
        duration = round((datetime.datetime.now(datetime.UTC) - started).total_seconds() * 1000)
        await self._audit("jobs.definition.test", caller, view["name"], f"Test run of job {view['name']}: {status}", {"status": status, "duration": duration})
        out: Record = {"status": status, "duration": duration}
        if error:
            out["error"] = error
        out["logs"] = [{"timestamp": e.timestamp.isoformat() if hasattr(e.timestamp, "isoformat") else str(e.timestamp), "level": e.level, "message": e.message} for e in context.log_entries]
        return out

    # -- YAML ---------------------------------------------------------------------------------------------------------------

    def _read_text(self, text: Any, defer_flows: bool = False) -> Record:
        if not isinstance(text, str):
            raise JobDefinitionError.invalid_field("yaml", "yaml must be text")
        return read_job_yaml(text, self._flows(), defer_flows)

    async def yaml_check(self, caller: JobsCaller, body: Record) -> Record:
        """The reader's result for a text: the jobs it gives and the problems with line and column.  Writes nothing."""
        self._require(caller, JOBS_PERMISSIONS["read"])
        read = self._read_text(body.get("yaml"))
        return {"jobs": [{"name": j["name"], "definition": j["definition"], "line": j["line"], "issues": j["issues"]} for j in read["jobs"]], "errors": read["errors"]}

    async def to_yaml(self, caller: JobsCaller, body: Record) -> Record:
        """YAML text of stored jobs (``ids``, by id or name) or of one definition in the body."""
        self._require(caller, JOBS_PERMISSIONS["read"])
        ids = body.get("ids")
        if ids is not None:
            if not isinstance(ids, list) or not ids or any(not isinstance(i, str) for i in ids):
                raise JobDefinitionError.invalid_field("ids", "ids must be a list of job ids or names")
            return {"yaml": write_job_yaml([(await self._find(i))[0]["definition"] for i in ids])}
        return {"yaml": write_job_yaml([self._definition_of(body.get("definition"))])}

    async def import_yaml(self, caller: JobsCaller, body: Record) -> Record:
        """Imports every job of a text, or none: all are read and checked first; an existing runtime job needs ``overwrite``."""
        self._require(caller, JOBS_PERMISSIONS["edit"])
        overwrite = body.get("overwrite")
        if overwrite is not None and not isinstance(overwrite, bool):
            raise JobDefinitionError.invalid_field("overwrite", "overwrite must be true or false")
        text = body.get("yaml")
        if isinstance(text, str) and len(text.encode("utf-8")) > MAX_YAML_BYTES:
            raise JobDefinitionError(413, "too_large", f"a text is at most {MAX_YAML_BYTES // 1024} KB")
        read = self._read_text(text)
        needed = next((e for e in read["errors"] if e.get("code") == "flows_required"), None)
        if needed:
            raise JobDefinitionError.flows_required(needed["message"])
        if read["errors"]:
            raise JobDefinitionError.invalid_yaml(read["errors"])
        if not read["jobs"]:
            raise JobDefinitionError.invalid_field("yaml", "the text holds no job")
        existing: dict[str, Record] = {}
        seen: set[str] = set()
        for job in read["jobs"]:
            if job["name"] in seen:
                raise JobDefinitionError.name_taken(job["name"])
            seen.add(job["name"])
            await self._check_escalation(caller, job["definition"])
            taken = self.runtimes.get(job["name"])
            if taken is not None and taken.origin == "file":
                raise JobDefinitionError.code_job()
            found = await self.store.get(job["name"])
            if found:
                if overwrite is not True:
                    raise JobDefinitionError.name_taken(job["name"])
                existing[job["name"]] = found
        out = []
        for job in read["jobs"]:
            before = existing.get(job["name"])
            saved = await self._save(caller, job["definition"], before, "Imported from YAML")
            await self._audit("jobs.definition.import", caller, saved["name"], f"{'Replaced' if before else 'Imported'} job {saved['name']} from YAML", {"overwrite": bool(before)})
            await self._publish("job:updated" if before else "job:created", {"jobId": job_id_of(saved["name"]), "name": saved["name"], "kind": kind_of(saved["definition"])})
            out.append(self._view_of(saved))
        return {"definitions": out}

    # -- schema -------------------------------------------------------------------------------------------------------------

    def kinds(self) -> list[Record]:
        """The kinds a job may run on this server (``GET /schema``'s ``kinds``)."""
        flows = self._flows()
        steps = flows.step_catalog(SYSTEM_JOBS_CALLER) if flows is not None and hasattr(flows, "step_catalog") else []
        return job_kinds(flows is not None, steps)

    def schema(self, caller: JobsCaller) -> Record:
        self._require(caller, JOBS_PERMISSIONS["read"])
        kinds = self.kinds()
        return {**job_yaml_schema(kinds), "kinds": kinds}

    # -- files --------------------------------------------------------------------------------------------------------------

    async def has_ui_job(self, name: str) -> bool:
        """The job names of runtime jobs from the Console (a file may not take them)."""
        return await self.store.get(name) is not None

    def file_flows(self) -> Any:
        """The flows port for validating a file job: what needs the flows plugin is not reported while it has not mounted."""
        return self._flows()

    async def apply_file_job(self, definition: Record, source: dict[str, str]) -> None:
        """Creates or replaces the job of a file (trusted: no escalation check)."""
        await self._register(definition, "file", 1, None, source)

    async def remove_file_job(self, name: str) -> None:
        """A file that is gone: the job is unregistered, its history stays."""
        registered = self.runtimes.get(name)
        if registered is not None and registered.origin == "file":
            await self._unregister(name)
