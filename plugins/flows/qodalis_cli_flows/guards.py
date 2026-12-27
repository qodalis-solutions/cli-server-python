"""The guards other plugins share (``flows.guards:<pluginId>``, an object or a function returning one).  Guards ask questions flows cannot answer: may
this caller read what the runs of a flow hold, may this caller put a new version live.  A caller that is the system (no user id) is never refused."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import FlowGuards

__all__ = ["FlowGuardSet", "HIDDEN", "guards_from_services", "hide_list_row", "hide_run", "hide_step"]

#: What a hidden answer holds in place of data.
HIDDEN = "[hidden]"


async def _awaited(value: Any) -> Any:
    return await value if asyncio.iscoroutine(value) or isinstance(value, asyncio.Future) else value


def _member(guard: Any, name: str) -> Optional[Callable[..., Any]]:
    """A guard is a :class:`FlowGuards`, or any object or dict with the members (snake_case)."""
    value = guard.get(name) if isinstance(guard, dict) else getattr(guard, name, None)
    return value if callable(value) else None


class FlowGuardSet:
    def __init__(self, source: Callable[[], list[Any]], logger: Any = None) -> None:
        self.source, self.logger = source, logger

    @staticmethod
    def _is_system(caller: Any) -> bool:
        return not getattr(caller, "user_id", None) or caller.user_id == "system"

    def _warn(self, message: str) -> None:
        if self.logger is not None:
            self.logger.warning("%s", message)

    async def hidden(self, caller: Any, flow: dict[str, Any]) -> bool:
        """True when some guard says the caller may not read the data of the flow's runs.  A guard that raises says no."""
        if self._is_system(caller):
            return False
        for guard in self.source():
            check = _member(guard, "can_see_run_data")
            if check is None:
                continue
            try:
                if (await _awaited(check(caller, flow))) is False:
                    return True
            except Exception as err:  # noqa: BLE001
                self._warn(f"flows: a run data guard failed for {flow['name']}, its runs stay hidden: {err}")
                return True
        return False

    async def restricts(self, flow: dict[str, Any]) -> bool:
        """True when the data of the flow's runs may be hidden from someone (so the events of its runs carry no error texts)."""
        for guard in self.source():
            check = _member(guard, "restricts_run_data")
            if check is None:
                continue
            try:
                if await _awaited(check(flow)):
                    return True
            except Exception:  # noqa: BLE001
                return True
        return False

    async def publish_refusal(self, caller: Any, flow: dict[str, Any], definition: dict[str, Any]) -> Optional[dict[str, str]]:
        """The first refusal of a guard for putting ``definition`` of the flow live as ``caller``; a guard that raises refuses."""
        if self._is_system(caller):
            return None
        for guard in self.source():
            check = _member(guard, "can_publish")
            if check is None:
                continue
            try:
                refusal = await _awaited(check(caller, flow, definition))
                if refusal:
                    return refusal
            except Exception as err:  # noqa: BLE001
                self._warn(f"flows: a publish guard failed for {flow['name']}: {err}")
                return {"message": "the flow cannot be put live now"}
        return None

    async def issues(self, flow: dict[str, Any], definition: dict[str, Any]) -> list[dict[str, Any]]:
        """Warnings of the guards for a definition."""
        out: list[dict[str, Any]] = []
        for guard in self.source():
            check = _member(guard, "validate")
            if check is None:
                continue
            try:
                out.extend({**i, "severity": "warning"} for i in await _awaited(check(flow, definition)))
            except Exception as err:  # noqa: BLE001
                self._warn(f"flows: a validation guard failed: {err}")
        return out


def guards_from_services(services: Any, known: tuple[str, ...] = ("tasks",)) -> Callable[[], list[Any]]:
    """The guards in the shared services ``flows.guards:<id>`` (the ``known`` ids are looked up by name, the registry's ``names(prefix)`` adds more)."""
    prefix = "flows.guards:"

    def read() -> list[Any]:
        names = list(dict.fromkeys([*(f"{prefix}{i}" for i in known), *(services.names(prefix) if hasattr(services, "names") else [])]))
        out: list[Any] = []
        for name in names:
            value = services.get(name)
            if value is None:
                continue
            out.append(value() if callable(value) and not isinstance(value, FlowGuards) else value)
        return out

    return read


# ---------------------------------------------------------------------------------------------------------------------
# What a hidden answer leaves out (the shape stays: status, times, step names and error codes remain)


def _hidden_error(error: Any) -> Any:
    return {**error, "message": HIDDEN} if error else None


def _hidden_waiting(waiting: Any) -> Any:
    if not waiting:
        return None
    return {k: v for k, v in waiting.items() if k not in ("ref", "detail", "data")}


def hide_list_row(row: dict[str, Any]) -> dict[str, Any]:
    """A row of the run list without what it says about the run's data."""
    out = {**row, "error": _hidden_error(row.get("error")), "waitRef": None, "waitDetail": None, "waitData": None}
    if row.get("waitingFor"):
        out["waitingFor"] = _hidden_waiting(row["waitingFor"])
    out["dataHidden"] = True
    return out


def hide_run(run: dict[str, Any]) -> dict[str, Any]:
    """A run without its input, trigger payload, step outputs, variables, output and error texts."""
    state = run.get("state") or {}
    steps = {sid: ({"error": {**step["error"], "message": HIDDEN}} if step.get("error") else {}) for sid, step in (state.get("steps") or {}).items()}
    rest = {k: v for k, v in state.items() if k not in ("lastError", "debug")}
    hidden_state = {**rest, "vars": {}, "steps": steps}
    if state.get("lastError"):
        hidden_state["lastError"] = {**state["lastError"], "message": HIDDEN}
    return {**hide_list_row(run), "trigger": None, "input": None, "output": None, "state": hidden_state}


def hide_step(row: dict[str, Any]) -> dict[str, Any]:
    """A step row without input, output, error text and trace."""
    rest = {k: v for k, v in row.items() if k != "trace"}
    return {**rest, "input": None, "output": None, "error": {**row["error"], "message": HIDDEN} if row.get("error") else None, "dataHidden": True}


def run_needs_publish_guard(version: Any, published_version: Optional[int], debug: bool = False) -> bool:
    """Whether starting a run asks ``can_publish`` (spec 19.2): a debug run, the draft and a numbered version that is not the published one do; no version
    and the published number (started unchanged) do not.  Shared vectors: section ``runNeedsPublishGuard``."""
    if debug:
        return True
    if version is None:
        return False
    if version == "draft":
        return True
    return version != published_version


def event_permission_refusal(permission: str) -> dict[str, str]:
    """The last trigger error of a flow whose event needs a permission the flow does not declare (checked before admission)."""
    return {"code": "forbidden", "message": f"the flow is not granted {permission}"}
