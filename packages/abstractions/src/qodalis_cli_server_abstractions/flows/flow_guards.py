"""What a plugin may check about flows that the flows plugin cannot know: shared as the service ``flows.guards:<pluginId>``.  The tasks plugin
uses it so a flow that is a member of a private project does not hand that project's tasks to whoever may read runs, or put new behaviour live
under a membership someone else granted."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Protocol, Union


class FlowGuardCaller(Protocol):
    """Who asks, as the guards see them.  A caller without ``user_id`` (or ``"system"``) is the system (a job, a custom action, the host's code)."""

    user_id: Optional[str]
    user_name: Optional[str]
    permissions: Optional[list[str]]

    def can(self, permission: str) -> bool: ...


@dataclass
class FlowGuards:
    """The guards of one plugin; every member is optional and may be a plain function or a coroutine function.  ``flow`` is ``{"id", "name"}``.

    ``can_see_run_data(caller, flow)``: whether ``caller`` may read what runs of ``flow`` hold (input, step inputs and outputs, variables, error
    messages, traces).  False hides all of it in every answer, which then says ``dataHidden: true``; status, times, step names and error codes stay.
    One guard saying no is enough; ``flows:admin`` does not bypass it.

    ``restricts_run_data(flow)``: true when what runs of ``flow`` hold may be hidden from someone (the events of its runs then carry no error text).

    ``can_publish(caller, flow, definition)``: whether ``caller`` may put a new version of ``flow`` live (publish, enable, run its draft).  A
    ``{"message"}`` refuses (403 ``forbidden``), ``None`` allows.  ``definition`` is the dict ``{"permissions"?}`` of the version.

    ``validate(flow, definition)``: warnings ``[{"nodeId"?, "field"?, "code", "message"}]`` for a definition; ``flow`` is ``{}`` while it is created."""

    can_see_run_data: Optional[Callable[[Any, dict[str, Any]], Union[bool, Awaitable[bool]]]] = None
    restricts_run_data: Optional[Callable[[dict[str, Any]], Union[bool, Awaitable[bool]]]] = None
    can_publish: Optional[Callable[[Any, dict[str, Any], Optional[dict[str, Any]]], Any]] = None
    validate: Optional[Callable[[dict[str, Any], dict[str, Any]], Any]] = None


class FlowsWaitsPort(Protocol):
    """The part of the shared service ``flows`` the tasks plugin uses besides names: it ends the waits of a flow that lost its place in a project."""

    async def fail_event_waits(self, flow_id: str, step_type: str, error: dict[str, str], filter: Optional[Callable[[dict[str, Any]], bool]] = None) -> int: ...
