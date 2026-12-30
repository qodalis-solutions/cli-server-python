"""Steps other plugins share as the service ``flows.steps:<pluginId>`` (a list, or a function returning one): collected when flows mounts
and again on ``server:plugins-changed`` (and when the host tells flows another plugin was mounted, whatever the mount order)."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any, Callable, Optional

from qodalis_server_abstractions import FlowStepError, FlowStepType

from .steps.registry import FlowStepRegistry

__all__ = ["PluginSteps", "RESERVED_STEP_PREFIXES", "plugin_steps_from_services", "step_name_problem"]

#: The prefixes the flows plugin owns.
RESERVED_STEP_PREFIXES = ("trigger", "control", "action", "cache")
_PLUGIN_ID = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_STEP_NAME = re.compile(r"^[a-z][a-zA-Z0-9_]{0,39}$")
#: The name of a plugin's step: one to three segments joined by dots (``publish``, ``page.unpublish``, ``data.add``), each as :data:`_STEP_NAME`.
_PLUGIN_STEP_NAME = re.compile(r"^[a-z][a-zA-Z0-9_]{0,39}(\.[a-z][a-zA-Z0-9_]{0,39}){0,2}$")

PluginStepSource = Callable[[], list[dict[str, Any]]]


#: The built-in trigger types: a plugin's trigger type may not take their names.
_BUILT_IN_TRIGGERS = ("trigger.manual", "trigger.event", "trigger.schedule", "trigger.webhook")


def step_name_problem(step_type: str, plugin_id: Optional[str] = None, step: Optional[FlowStepType] = None) -> Optional[str]:
    """The problem of a step type name given by the plugin ``plugin_id`` (``<plugin_id>.<name>``), or ``None``.  With ``step``, a trigger type of a
    plugin (group ``trigger`` with an ``event_trigger``) may be named ``trigger.<name>``, the one use of the reserved prefix ``trigger`` by a plugin."""
    dot = step_type.find(".")
    if dot <= 0:
        return f"the step type {step_type} must be <prefix>.<name>"
    prefix, name = step_type[:dot], step_type[dot + 1:]
    if prefix == "trigger" and step is not None and step.group == "trigger" and step.event_trigger is not None:
        if step_type in _BUILT_IN_TRIGGERS:
            return f"the step type {step_type} is a built-in trigger"
        return None if _STEP_NAME.match(name) else f"the step type {step_type} has an invalid name (a letter, then letters, digits and _, at most 40)"
    if prefix in RESERVED_STEP_PREFIXES:
        return f"the step type {step_type} uses the reserved prefix {prefix}."
    if not _PLUGIN_ID.match(prefix):
        return f"the step type {step_type} has an invalid prefix"
    if not _PLUGIN_STEP_NAME.match(name):
        return f"the step type {step_type} has an invalid name (up to three parts joined by dots, each a letter, then letters, digits and _, at most 40)"
    if plugin_id is not None and prefix != plugin_id:
        return f"the step type {step_type} must start with {plugin_id}."
    return None


def plugin_steps_from_services(services: Any, known: tuple[str, ...] = ("messaging", "jobs")) -> PluginStepSource:
    """A source over a plugin service registry: the services ``flows.steps:<pluginId>`` (``names(prefix)``, when the registry can list,
    adds to ``known``, which are looked up by name).  A value is a list or a function returning one."""
    prefix = "flows.steps:"

    def read() -> list[dict[str, Any]]:
        names = list(dict.fromkeys([*(f"{prefix}{i}" for i in known), *(services.names(prefix) if hasattr(services, "names") else [])]))
        out: list[dict[str, Any]] = []
        for name in names:
            value = services.get(name)
            if value is None:
                continue
            out.append({"plugin": name[len(prefix):], "steps": value() if callable(value) else value})
        return out

    return read


class PluginSteps:
    """A plugin that is gone keeps its types, listed with ``available: False`` ("the plugin <id> is not installed"), so flows that use
    them still read and a run in flight fails the step with ``step_unavailable``."""

    def __init__(self, registry: FlowStepRegistry, source: PluginStepSource, logger: Any = None) -> None:
        self.registry = registry
        self.source = source
        self.logger = logger
        self._explicit = False
        self._contributed: dict[str, dict[str, FlowStepType]] = {}
        self._retired: set[str] = set()

    def set_source(self, source: PluginStepSource) -> None:
        """A source the host chose: it is kept when the server later gives its services."""
        self.source = source
        self._explicit = True

    def use_services(self, services: Any) -> None:
        """The server's plugin services, given when it mounts the plugin: unless the host chose a source, steps are read from them."""
        if not self._explicit:
            self.source = plugin_steps_from_services(services)
        self.collect()

    def plugins_changed(self) -> None:
        """Another plugin was mounted (or removed): collects again."""
        self.collect()

    def collect(self, strict: bool = False) -> None:
        """Reads every plugin's steps.  With ``strict`` (the first collection, at mount) a wrong name raises, naming the plugin."""
        present: set[str] = set()
        for entry in self.source():
            plugin = entry["plugin"]
            present.add(plugin)
            mine = self._contributed.setdefault(plugin, {})
            now: set[str] = set()
            for step in entry.get("steps") or []:
                problem = step_name_problem(step.type, plugin, step)
                if problem:
                    if strict:
                        raise ValueError(f"flows: the plugin {plugin} shares a wrong step type: {problem}")
                    if self.logger:
                        self.logger.warning("flows: the plugin %s shares a wrong step type (%s); it is left out", plugin, problem)
                    continue
                self.registry.register(step, plugin)
                self._retired.discard(step.type)
                mine[step.type] = step
                now.add(step.type)
            # A type the plugin shared before and no longer does is gone with it
            for step_type in list(mine):
                if step_type not in now:
                    self._retire(plugin, step_type, mine)
        for plugin, mine in self._contributed.items():
            if plugin not in present:
                for step_type in list(mine):
                    self._retire(plugin, step_type, mine, forget=False)

    def _retire(self, plugin: str, step_type: str, mine: dict[str, FlowStepType], forget: bool = True) -> None:
        step = mine.get(step_type)
        if step is None or step_type in self._retired:
            return
        self._retired.add(step_type)

        async def gone(ctx: Any) -> Any:
            raise FlowStepError("step_unavailable", f"the plugin {plugin} is not installed")

        self.registry.register(replace(step, available=lambda: False, unavailable_reason=lambda: f"the plugin {plugin} is not installed", execute=gone), plugin)
        if forget:
            del mine[step_type]
