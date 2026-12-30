"""Custom actions (contract section 7a): stored definitions that become the step types ``custom.<name>``.  The registry holds them; a change registers or
removes the type at once, another instance's change is found by a cheap stamp every 30 seconds."""

from __future__ import annotations

import asyncio
import copy
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions import QdEventAudience, FlowContext, FlowStepContext, FlowStepError, QdCaller, qd_event_bus_with_source
from qodalis_server_abstractions.paging import PagingError, parse_page_required

from ..errors import FlowsError
from ..secrets import SecretMasker
from ..steps.check_config import check_rendered_config
from ..store import FlowNameTakenError, FlowsStore, PageRequest, Record
from .model import ACTION_PREFIX, DEFAULT_ACTION_GROUP, canonicalize_action, required_permissions_of, type_of_action, validate_action
from .step import ACTION_TEST_RUN_PREFIX, ActionStepDeps, create_action_step

__all__ = ["FlowActionsService", "REFRESH_SECONDS"]

REFRESH_SECONDS = 30.0
TEST_TIMEOUT_MS = 60_000


class FlowActionsService:
    def __init__(self, store: FlowsStore, registry: Any, event_bus: Any, steps: ActionStepDeps, audit: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
                 secrets: Any = None, logger: Any = None, clock: Optional[Callable[[], datetime]] = None, may_run: Optional[Callable[[Any, str], Awaitable[Optional[bool]]]] = None) -> None:
        self.store, self.registry, self.steps, self.audit_log, self.secrets, self.logger = store, registry, steps, audit, secrets, logger
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.may_run = may_run
        self.bus = qd_event_bus_with_source(event_bus, "flows")
        self.code: dict[str, dict[str, Any]] = {}
        self.loaded: dict[str, int] = {}
        self._stamp: Optional[dict[str, Any]] = None
        self._task: Optional["asyncio.Task[None]"] = None

    # -- lifecycle ----------------------------------------------------------------------------------------------------------

    def add_code(self, definition: Any) -> None:
        """Actions written in code (``add_action``): validated now (a bad one raises), registered by :meth:`start`."""
        issues = validate_action(definition)
        if issues:
            first = issues[0]
            raise ValueError(f"flows: the action {definition.get('name') if isinstance(definition, dict) else '?'} is not valid: {first['field'] + ': ' if first['field'] else ''}{first['message']}")
        definition = canonicalize_action(definition)
        if definition["name"] in self.code:
            raise ValueError(f"flows: the action {definition['name']} is added twice")
        self.code[definition["name"]] = definition

    async def start(self, refresh_seconds: float = REFRESH_SECONDS) -> None:
        """Registers the code actions and those of the store, and starts the 30-second refresh."""
        for definition in self.code.values():
            self.registry.register(create_action_step(definition, self.steps), "custom")
        await self._reload()
        if refresh_seconds > 0:
            async def loop() -> None:
                while True:
                    await asyncio.sleep(refresh_seconds)
                    try:
                        await self.refresh()
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.warning("flows: refreshing actions: %s", err)

            self._task = asyncio.ensure_future(loop())

    def dispose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def refresh(self) -> bool:
        """Looks at the stamp (one statement) and reloads the actions only when it moved."""
        stamp = await self.store.action_stamp()
        if self._stamp and stamp["count"] == self._stamp["count"] and stamp["latest"] == self._stamp["latest"]:
            return False
        await self._reload()
        return True

    async def _reload(self) -> None:
        stamp = await self.store.action_stamp()
        present: set[str] = set()
        for record in await self.store.all_actions():
            present.add(record["name"])
            if record["name"] in self.code:
                continue
            if self.loaded.get(record["name"]) == record["revision"] and self.registry.get(type_of_action(record["name"])):
                continue
            self._register_record(record)
        for name in list(self.loaded):
            if name in present:
                continue
            del self.loaded[name]
            self.registry.unregister(type_of_action(name))
        self._stamp = stamp

    def _register_record(self, record: Record) -> None:
        issues = validate_action(record["definition"])
        if issues:
            if self.logger is not None:
                self.logger.warning("flows: the stored action %s is not valid and is left out: %s", record["name"], issues[0]["message"])
            self.registry.unregister(type_of_action(record["name"]))
            self.loaded[record["name"]] = record["revision"]
            return
        self.registry.register(create_action_step(record["definition"], self.steps), "custom")
        self.loaded[record["name"]] = record["revision"]

    # -- helpers ------------------------------------------------------------------------------------------------------------

    def _now(self) -> str:
        moment = self.clock().astimezone(timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"

    @staticmethod
    def _check_permissions(caller: Any, definition: dict[str, Any]) -> None:
        """Whoever saves an action holds every permission it lists: editing an action never does more than its editor may."""
        lacking = [p for p in definition.get("permissions") or [] if not caller.can(p)]
        if lacking:
            raise FlowsError.permission_escalation(lacking)

    async def _check_definition(self, caller: Any, definition: dict[str, Any]) -> None:
        """What every save of a definition checks, new or replacing: the saver holds its permissions and may start the flow an action of kind flow runs."""
        self._check_permissions(caller, definition)
        await self._check_runner(caller, definition)

    async def _check_runner(self, caller: Any, definition: dict[str, Any]) -> None:
        """An action of kind flow starts its flow as the flow's caller: the saver must be allowed to start it themselves."""
        flow = definition["run"].get("flow") if definition["run"].get("type") == "flow" else None
        if not isinstance(flow, str) or not flow or "{{" in flow:
            return
        if self.may_run is not None and (await self.may_run(caller, flow)) is False:
            raise FlowsError.runner_escalation(flow)

    @staticmethod
    def _require(caller: Any, permission: str) -> None:
        if not caller.can(permission):
            raise FlowsError.forbidden(permission)

    @staticmethod
    def _actor(caller: Any) -> str:
        return caller.user_name or caller.user_id or "system"

    async def _audit(self, event: str, caller: Any, target: str, details: str, properties: Optional[dict[str, Any]] = None) -> None:
        if self.audit_log is None:
            return
        try:
            who = self._actor(caller)
            entry: dict[str, Any] = {"event": event, "username": who, "actor": who, "target": target, "details": details}
            if properties:
                entry["properties"] = properties
            await self.audit_log(entry)
        except Exception as err:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("flows: audit failed: %s", err)

    async def _emit(self, event_type: str, data: dict[str, Any]) -> None:
        await self.bus.publish(event_type, data, QdEventAudience(permission="flows:read"))
        # Every copy reads the actions again at once (contract 35.7); a failed publish leaves it to the 30 second check
        if event_type.startswith("flow:action-"):
            try:
                await self.bus.publish("flows:actions-changed", {"name": data.get("name")})
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _paging(query: dict[str, Any]) -> tuple[int, int]:
        try:
            page, size = parse_page_required(query)
        except PagingError as err:
            raise FlowsError.invalid_field(err.field, str(err)) from None
        return (page - 1) * size, size

    @staticmethod
    def _code_view(definition: dict[str, Any]) -> Record:
        return {"id": f"code:{definition['name']}", "name": definition["name"], "type": type_of_action(definition["name"]), "title": definition.get("title") or definition["name"],
                "group": definition.get("group") or DEFAULT_ACTION_GROUP, "origin": "code", "revision": 1, "definition": copy.deepcopy(definition), "issues": []}

    @staticmethod
    def _view(record: Record) -> Record:
        return {"id": record["id"], "name": record["name"], "type": type_of_action(record["name"]), "title": record["title"], "group": record["group"], "origin": "ui",
                "revision": record["revision"], "definition": copy.deepcopy(record["definition"]), "createdAt": record["createdAt"], "updatedAt": record["updatedAt"],
                "updatedBy": record.get("updatedBy"), "issues": []}

    async def _find(self, id_or_name: str) -> tuple[Record, Optional[Record]]:
        bare = id_or_name[5:] if id_or_name.startswith("code:") else id_or_name
        code = self.code.get(bare)
        if code is not None:
            return self._code_view(code), None
        record = await self.store.get_action(id_or_name)
        if record is None:
            raise FlowsError.not_found("action")
        return self._view(record), record

    @staticmethod
    def _definition_of(body: Any) -> dict[str, Any]:
        raw = body.get("definition") if isinstance(body, dict) else None
        if not isinstance(raw, dict):
            raise FlowsError.invalid_field("definition", "definition must be an object")
        issues = validate_action(raw)
        if issues:
            raise FlowsError.invalid_definition(issues)
        return canonicalize_action(raw)

    # -- API ----------------------------------------------------------------------------------------------------------------

    async def list(self, caller: Any, query: Optional[dict[str, Any]] = None) -> Record:
        query = query or {}
        self._require(caller, "flows:read")
        skip, size = self._paging(query)
        q = query["q"].strip().lower() if isinstance(query.get("q"), str) else ""
        from_code = [self._code_view(d) for d in self.code.values() if not q or q in d["name"] or q in (d.get("title") or "").lower()]
        stored = await self.store.list_actions(q, PageRequest(1, 10 ** 9, 0))
        rows = sorted([*from_code, *[self._view(r) for r in stored["items"] if r["name"] not in self.code]], key=lambda a: a["name"])
        return {"items": rows[skip:skip + size], "total": len(rows)}

    async def get(self, caller: Any, id_or_name: str) -> Record:
        self._require(caller, "flows:read")
        return (await self._find(id_or_name))[0]

    async def validate(self, caller: Any, body: Any) -> Record:
        self._require(caller, "flows:read")
        return {"issues": validate_action(body.get("definition") if isinstance(body, dict) else None)}

    async def check_save(self, caller: Any, body: Any) -> Record:
        """What a save checks before it writes, whether it creates the action or replaces it: the permission, the definition, the permissions the saver must hold,
        the flow an action of kind flow starts, a name a code action holds.  ``definition`` is the action as it would be saved, ``current`` the one stored now
        (``None`` for a new one).  Writes nothing."""
        self._require(caller, "flows:edit")
        definition = self._definition_of(body)
        await self._check_definition(caller, definition)
        if definition["name"] in self.code:
            raise FlowsError.code_action()
        try:
            current = (await self._find(definition["name"]))[0]
        except FlowsError as err:
            if err.code != "not_found":
                raise
            current = None
        return {"definition": definition, "current": current}

    async def create(self, caller: Any, body: Any) -> Record:
        self._require(caller, "flows:edit")
        definition = self._definition_of(body)
        await self._check_definition(caller, definition)
        if definition["name"] in self.code:
            raise FlowsError.action_name_taken(definition["name"])
        now, who = self._now(), self._actor(caller)
        record: Record = {"id": str(uuid.uuid4()), "name": definition["name"], "title": definition.get("title") or definition["name"], "group": definition.get("group") or DEFAULT_ACTION_GROUP,
                          "definition": definition, "revision": 1, "createdAt": now, "createdBy": who, "updatedAt": now, "updatedBy": who}
        try:
            await self.store.insert_action(record)
        except FlowNameTakenError:
            raise FlowsError.action_name_taken(definition["name"]) from None
        self._register_record(record)
        self._stamp = await self.store.action_stamp()
        await self._audit("flows.action.create", caller, f"action:{definition['name']}", f"Created the custom action {definition['name']}", {"name": definition["name"]})
        await self._emit("flow:action-created", {"name": definition["name"], "type": type_of_action(definition["name"])})
        return self._view(record)

    async def update(self, caller: Any, id_or_name: str, body: Any) -> Record:
        self._require(caller, "flows:edit")
        current, record = await self._find(id_or_name)
        if current["origin"] == "code":
            raise FlowsError.code_action()
        expected = body.get("expectedRevision") if isinstance(body, dict) else None
        if not isinstance(expected, int) or isinstance(expected, bool) or expected < 1:
            raise FlowsError.invalid_field("expectedRevision", "expectedRevision must be the revision you loaded")
        definition = self._definition_of(body)
        if definition["name"] != current["name"]:
            raise FlowsError.invalid_field("name", "the name of an action cannot change")
        await self._check_definition(caller, definition)
        assert record is not None
        updated = {**record, "title": definition.get("title") or definition["name"], "group": definition.get("group") or DEFAULT_ACTION_GROUP, "definition": definition,
                   "updatedAt": self._now(), "updatedBy": self._actor(caller)}
        if not await self.store.update_action(updated, expected):
            latest = await self.store.get_action(current["id"])
            if latest is None:
                raise FlowsError.not_found("action")
            raise FlowsError.action_conflict(latest["revision"])
        saved = {**updated, "revision": expected + 1}
        self._register_record(saved)
        self._stamp = await self.store.action_stamp()
        await self._audit("flows.action.update", caller, f"action:{definition['name']}", f"Updated the custom action {definition['name']}", {"name": definition["name"], "revision": saved["revision"]})
        await self._emit("flow:action-updated", {"name": definition["name"], "type": type_of_action(definition["name"]), "revision": saved["revision"]})
        return self._view(saved)

    async def remove(self, caller: Any, id_or_name: str, force: bool = False) -> None:
        self._require(caller, "flows:edit")
        current, _record = await self._find(id_or_name)
        if current["origin"] == "code":
            raise FlowsError.code_action()
        users = await self.used_by(type_of_action(current["name"]))
        if users and not force:
            raise FlowsError.in_use(users)
        await self.store.delete_action(current["id"])
        self.loaded.pop(current["name"], None)
        self.registry.unregister(type_of_action(current["name"]))
        self._stamp = await self.store.action_stamp()
        used = f" (used by {', '.join(users)})" if users else ""
        await self._audit("flows.action.delete", caller, f"action:{current['name']}", f"Deleted the custom action {current['name']}{used}", {"name": current["name"], "force": bool(force), "usedBy": users})
        await self._emit("flow:action-deleted", {"name": current["name"], "type": type_of_action(current["name"])})

    async def used_by(self, step_type: str) -> list[str]:
        """The names of the flows whose draft or a published version uses the step type."""
        names: set[str] = set()
        page = 1
        while True:
            flows = await self.store.list_flows(paging=PageRequest.of(page, 100))
            for row in flows["items"]:
                flow = await self.store.get_flow(row["id"])
                if flow is None:
                    continue
                if any(n["type"] == step_type for n in flow["draft"]["nodes"]):
                    names.add(flow["name"])
                for v in (await self.store.list_versions(flow["id"], PageRequest.of(1, 1000)))["items"]:
                    full = await self.store.get_version(flow["id"], v["version"])
                    if full and any(n["type"] == step_type for n in full["definition"]["nodes"]):
                        names.add(flow["name"])
            if page * 100 >= flows["total"]:
                break
            page += 1
        return sorted(names)

    async def test(self, caller: Any, id_or_name: str, body: Any) -> Record:
        """Runs the action once as the caller (not stored): needs ``flows:run`` and the permissions of the action's kind.
        ``{status, output?, error?, durationMs}``."""
        self._require(caller, "flows:run")
        found, _ = await self._find(id_or_name)
        for permission in required_permissions_of(found["definition"]):
            self._require(caller, permission)
        # A flow kind starts its flow as a person would: the tester must be one of its runners (a templated name is checked when it starts)
        target = found["definition"]["run"].get("flow") if found["definition"]["run"].get("type") == "flow" else None
        if isinstance(target, str) and target and "{{" not in target and self.may_run is not None and await self.may_run(caller, target) is False:
            raise FlowsError.not_runner()
        values = body.get("input") if isinstance(body, dict) and isinstance(body.get("input"), dict) else {}
        step = self.registry.get(type_of_action(found["name"]))
        if step is None or step.execute is None:
            raise FlowsError.not_found("action")
        started = time.monotonic()

        def duration() -> int:
            return round((time.monotonic() - started) * 1000)

        problems = [i for i in check_rendered_config(step.config_schema, values) if i.get("severity") == "error"]
        if problems:
            return {"status": "failed", "error": {"code": "config_error", "message": problems[0]["message"]}, "durationMs": duration()}
        masker = SecretMasker()
        who = self._actor(caller)
        permissions = list(caller.permissions) if getattr(caller, "permissions", None) is not None else ["*"]
        cancel = asyncio.Event()
        run_id = f"{ACTION_TEST_RUN_PREFIX}{found['name']}"
        ctx = FlowStepContext(
            config=values, context=FlowContext(trigger=None, steps={}, vars={}, run={"id": run_id, "correlationId": str(uuid.uuid4())}, flow={"id": "test", "name": run_id, "version": 0},
                                               ),
            idempotency_key=f"{run_id}:{uuid.uuid4()}", cancellation_event=cancel, timeout_ms=TEST_TIMEOUT_MS, caller=QdCaller(user_id=caller.user_id or who, user_name=who, permissions=permissions),
            logger=self.logger, now=lambda: self.clock(), flow={"id": "test", "name": run_id, "version": 0}, run_id=run_id, node_id="test", secrets=masker.reader(self.secrets))
        result: Record
        try:
            out = await asyncio.wait_for(step.execute(ctx), timeout=TEST_TIMEOUT_MS / 1000)
            result = {"status": "completed", "output": masker.value(getattr(out, "output", None))}
        except asyncio.TimeoutError:
            cancel.set()
            result = {"status": "failed", "error": {"code": "step_error", "message": "the test timed out"}}
        except FlowStepError as err:
            error: Record = {"code": err.code, "message": masker.text(err.message)}
            if err.output is not None:
                error["output"] = masker.value(err.output)
            result = {"status": "failed", "error": error}
        except Exception as err:  # noqa: BLE001
            result = {"status": "failed", "error": {"code": "step_error", "message": masker.text(str(err))}}
        await self._audit("flows.action.test", caller, f"action:{found['name']}", f"Tested the custom action {found['name']}: {result['status']}", {"name": found["name"], "status": result["status"]})
        return {**result, "durationMs": duration()}
