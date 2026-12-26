"""The step contract of the flows plugin (contract section 7), in the abstractions so a plugin that adds steps does not
depend on the flows package: a step type is a registry entry (:class:`FlowStepType`); a plugin shares its steps as the plugin
service ``flows.steps:<pluginId>`` (a list, or a function returning one)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Union

from ..cli_caller import CliCaller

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
    execute: Optional[Callable[[FlowStepContext], Awaitable[FlowStepResult]]] = None


class FlowStepError(Exception):
    """A step fails by raising this (any other exception is the code ``step_error``)."""

    def __init__(self, code: str, message: str, output: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.output = output
