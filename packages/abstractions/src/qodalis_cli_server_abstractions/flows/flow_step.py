"""The step contract of the flows plugin (contract section 7), in the abstractions so a plugin that adds steps does not
depend on the flows package: a step type is a registry entry (:class:`FlowStepType`); a plugin shares its steps as the plugin
service ``flows.steps:<pluginId>`` (a list, or a function returning one)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Union

from ..cli_caller import CliCaller
from ..events.cli_event import CliEvent

#: A JSON Schema subset (section 7 of the flows contract): ``type``, ``properties``, ``required``, ``enum``, ``format``, ranges.
FlowJsonSchema = dict[str, Any]


@dataclass
class FlowContext:
    """What expressions and templates read while a flow runs (``trigger``, ``steps``, ``vars``, ``run``, ``flow``, ``secrets``)."""

    trigger: Any = None
    #: ``steps[nodeId]`` is ``{"output": ..., "error": {"code", "message"}}`` (members as they exist).
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)
    #: ``{"id", "correlationId", "hops"?, "startedAt"?, "error"?}``; ``error`` is ``{"step", "code", "message"}``: the last step failure that led to an
    #: error branch (it stays until another step fails).
    run: dict[str, Any] = field(default_factory=dict)
    #: ``{"id", "name", "version"}``
    flow: dict[str, Any] = field(default_factory=dict)
    #: Only while a step's config is rendered.
    secrets: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        """The context as the object expressions read (``secrets`` only when set)."""
        out: dict[str, Any] = {"trigger": self.trigger, "steps": self.steps, "vars": self.vars, "run": self.run, "flow": self.flow}
        if self.secrets is not None:
            out["secrets"] = self.secrets
        return out


@dataclass
class FlowStepContext:
    #: The node's config, templates already rendered and checked against the schema.
    config: dict[str, Any]
    context: FlowContext
    #: ``<runId>:<nodeId>:<visit>``: the same on a retry or a resume.
    idempotency_key: str
    #: Set when the run is cancelled or the step times out.
    cancellation_event: asyncio.Event
    caller: CliCaller
    logger: Any
    #: The engine clock.
    now: Callable[[], datetime]
    #: ``{"id", "name", "version"}``
    flow: dict[str, Any]
    run_id: str
    node_id: str
    #: The node's config as written, before the templates were rendered (a step that needs to know whether a setting was a template).
    raw_config: Optional[dict[str, Any]] = None
    #: For a ``control.loop``: whether the token came back from the loop's own body (else the loop starts over with the items rendered now).
    from_body: Optional[bool] = None
    #: The visit of the node this run is on (``idempotency_key`` ends with it).
    visit: Optional[int] = None
    #: The policy timeout of the node in milliseconds (a step that makes a call passes it on).
    timeout_ms: Optional[int] = None
    #: ``secrets.<NAME>`` as a step reads them while it runs (a custom action renders its own templates); values read are masked in the stored run.
    secrets: Optional[dict[str, Any]] = None
    #: True in a debug run (a step that keeps results in the cache reads them there but never stores).
    debug: bool = False
    #: Event waits of this visit; present when the host has them (the flows plugin).
    events: Optional["FlowStepEvents"] = None


@dataclass
class FlowStepPort:
    """The step finished: the token continues through ``port``; ``vars`` are merged into the run's variables."""

    port: str
    output: Any = None
    vars: Optional[dict[str, Any]] = None


@dataclass
class FlowStepWait:
    """The step waits: the run resumes at ``until`` (an ISO time).  With ``signal=True`` it also resumes when ``FlowsService.signal`` delivers a
    result (the node then completes by the result's port) and, if ``until`` passes first, by the port ``timeout`` with the output
    ``{"timedOut": True}``; without ``until`` a signal wait lasts until the signal (or the run's end).  ``note`` is shown as the output of the
    waiting step row (what the run waits for)."""

    until: Optional[str] = None
    signal: bool = False
    note: Any = None


@dataclass
class FlowStepEnd:
    """The step ends the run: ``completed`` with an output, or ``failed`` with an error ``{code, message}``."""

    end: str
    output: Any = None
    error: Optional[dict[str, str]] = None


FlowStepResult = Union[FlowStepPort, FlowStepWait, FlowStepEnd]


@dataclass
class FlowStepType:
    """A step type of the flow registry: the built-in ones and those plugins add (``<pluginId>.<name>``)."""

    #: ``<group>.<name>``, e.g. ``action.http``, ``messaging.send``.
    type: str
    title: str
    #: ``trigger``, ``control``, ``action`` or a plugin's own heading.
    group: str
    #: The output ports; a function reads the node's config (``control.switch``).
    ports: Union[list[str], Callable[[dict[str, Any]], list[str]]]
    config_schema: FlowJsonSchema
    icon: Optional[str] = None
    description: Optional[str] = None
    output_schema: Optional[FlowJsonSchema] = None
    #: Permissions a flow using the step must grant (``permissions`` of the definition).
    required_permissions: list[str] = field(default_factory=list)
    #: The root ``secrets`` exists while this type's settings are rendered (only the steps that send a value out of the process: http, command, messaging, databases).
    secrets: bool = False
    #: A custom action's own permission list (``None`` for other types).
    action_permissions: Optional[list[str]] = None
    #: False hides the type from new flows (a plugin that is gone, a trigger that needs the jobs plugin).
    available: Optional[Callable[[], bool]] = None
    #: Why the type is not available (shown by the catalog).
    unavailable_reason: Optional[Callable[[], Optional[str]]] = None
    #: Pure: no side effect, so the engine may run it again without a round trip.
    inline: Optional[bool] = None
    #: The step parks the run on events (``FlowStepContext.events``): the run's end drops its waits, and the run page reads "waiting for an
    #: event".  A cycle through such a step is not a busy loop.
    parks_on_events: Optional[bool] = None
    #: Extra checks of a node's config when a flow is validated (after the schema): the problems of the values as written (a field whose text
    #: has a ``{{ }}`` template is for the step to skip).  Returns ``[{"field", "message"}]``; each is reported as ``invalid_field`` on the node.
    check_config: Optional[Callable[[dict[str, Any]], list[dict[str, str]]]] = None
    #: For a step that parks on events with ``events.wait(...)``: judges an event that reached one of its waits (after the wait's ``match`` and
    #: ``filter``).  Returns the signal result that resumes the run (``{"port", "output"?, "vars"?, "error"?}``), or ``None`` to keep waiting.  It
    #: is looked up by the step type when the event arrives, so a wait survives a restart of the server.  May be a coroutine function.
    resolve_wait: Optional[Callable[[CliEvent, "FlowParkedWait"], Any]] = None
    #: For a trigger type (group ``trigger``) a plugin adds: starts runs from events.  The type name may be ``trigger.<name>``.
    event_trigger: Optional["FlowEventTriggerSpec"] = None
    execute: Optional[Callable[[FlowStepContext], Awaitable[FlowStepResult]]] = None


class FlowStepError(Exception):
    """A step fails by raising this (any other exception is the code ``step_error``)."""

    def __init__(self, code: str, message: str, output: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.output = output


@dataclass
class FlowParkedWait:
    """What a parked step stored for an event wait, handed back to ``FlowStepType.resolve_wait``."""

    run_id: str
    node_id: str
    visit: int
    #: ``{"id", "name"}``
    flow: dict[str, str]
    #: The permissions the run's flow holds.
    permissions: list[str]
    #: What the step gave ``events.wait`` as ``data``.
    data: Any = None


@dataclass
class FlowEventWaitSpec:
    """One event a parked step waits for."""

    #: One event type (not a pattern).
    event: str
    #: Equal values of ``event.<path>`` (as the ``match`` of ``control.waitForEvent``), checked before ``resolve_wait``.
    match: Optional[dict[str, Any]] = None
    #: An expression over the event (as the ``filter`` of ``control.waitForEvent``).
    filter: Optional[str] = None


@dataclass
class FlowStepEvents:
    """Event waits for the visit of the step that is running (a step that returns a ``FlowStepWait(signal=True, until=...)`` afterwards).

    ``wait(specs, until=..., data=...)`` registers the waits of this visit, replacing those it registered before.  They are rows of the store, so
    they survive a restart and any copy of the server delivers.  ``clear()`` drops the waits of this visit (the step found its condition true
    after registering them)."""

    wait: Callable[..., Awaitable[None]]
    clear: Callable[[], Awaitable[None]]


@dataclass
class FlowEventTriggerSpec:
    """What a plugin's trigger type says about the events that start its flows."""

    #: The event types (exact, or ``ns:*``) a flow with this trigger config listens to; an empty list: none.
    events: Callable[[dict[str, Any]], list[str]]
    #: ``accept(event, config, flow)`` (``flow`` is ``{"id", "name", "permissions"}``): decides whether one event starts a run of the flow, and with
    #: which input: ``{"input": ...}``, or ``None`` when it does not.  May be a coroutine function and may read a store; a failure starts nothing.
    accept: Callable[[CliEvent, dict[str, Any], dict[str, Any]], Any]
    #: The most events deep (``CliEvent.hops``) that may still start a run: an event as deep or deeper is dropped and logged.  Default: the flows
    #: plugin's limit (8).
    max_hops: Optional[int] = None
    #: A synchronous, pure test of the event against the flow's config, called before the flow is counted or admitted (overlap, queue limits,
    #: depth): an event of another project never uses up the flow's slots.  ``False``: none of this flow's business.  Absent: every event of
    #: ``events`` goes on to admission.  ``matches(event, config, flow)`` with ``flow`` ``{"id", "name"}``.
    matches: Optional[Callable[[CliEvent, dict[str, Any], dict[str, Any]], bool]] = None
