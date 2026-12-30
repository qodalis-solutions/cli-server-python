"""``admin plugins show <id>``: one plugin as the Console's plugin page shows it: its command module (enabled or
disabled, commands), how it loaded this start (status, source, settings provider, dependencies) and, installed from
the plugin store, its install record.  The same output as the Node server."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    get_positionals,
)

from ..services.module_registry import ModuleRegistry
from .admin_output import JSON_PARAM, RESTART_ACTION, RESTART_TITLE, json_text, source_text

#: The module of the ``admin`` command: never disabled from the terminal.
_ADMIN_MODULE = "admin"
#: Tones of a module's state.
MODULE_TONES = {"enabled": "success", "disabled": "muted"}


def _requires_text(requires: Any) -> str:
    """``{a: '>=1', b: 'before:*'}`` -> ``a >=1, b before:*``."""
    if isinstance(requires, dict) and requires:
        return ", ".join(f"{k} {r}" for k, r in requires.items())
    return ""


def _state_dict(state: Any) -> dict[str, Any]:
    to_dict = getattr(state, "to_dict", None)
    return to_dict() if callable(to_dict) else dict(state)


@dataclass
class AdminPluginShowDeps:
    """What ``admin plugins show`` reads: the same services as ``GET /plugins/{id}``, ``/plugins/installed`` and the
    plugin store."""

    registry: ModuleRegistry
    #: What this start loaded through the plugin entries (``builder.server_plugins.states()``).
    states: Callable[[], list[Any]]
    dependency_graph: Optional[Callable[[], dict[str, Any]]] = None
    server_marketplace: Any = None
    can_restart: bool = False


class AdminPluginsShowProcessor(CliCommandProcessor):
    command = "show"
    read_only = True
    aliases = ["get"]
    description = "Shows a plugin: version, source, status, commands, dependencies, its settings provider; actions to configure, enable or disable it"
    accepts_value = True
    value_required = True
    parameters = [JSON_PARAM]
    examples = [CliCommandExample("admin plugins show weather", "The weather plugin")]

    def __init__(self, deps: AdminPluginShowDeps) -> None:
        self._deps = deps

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a heading (``<name> <version>``), a key-value (the fields it has), a callout for a plugin that
        needs configuration, other plugins, a restart or failed, and actions Configure, Enable/Disable, Dependencies,
        Restart, Remove. ``--json``: ``{module, plugin, installed}`` (null for each it does not have)."""
        words = get_positionals(command)
        if len(words) != 1:
            out.error("Error: name one plugin: admin plugins show <id>")
            return 1
        plugin_id = words[0]
        key = plugin_id.lower()
        try:
            module: Optional[dict[str, Any]] = self._deps.registry.get(plugin_id)
        except KeyError:
            module = None
        if module is not None and module["id"].lower() != key:
            module = None  # the registry also takes a legacy index: ids only here
        states = list(self._deps.states())
        state = next((s for s in states if s.name.lower() == key or s.package == plugin_id), None)
        if state is None and module is not None:
            state = next((s for s in states if s.name.lower() == module["id"].lower()), None)
        marketplace = self._deps.server_marketplace
        records = marketplace.installed_records() if marketplace is not None else []
        record = next(
            (r for r in records
             if r["name"].lower() == key or r.get("package") == plugin_id or (state is not None and r["name"] == state.name)),
            None,
        )
        installed: Optional[dict[str, Any]] = marketplace.view(record) if record is not None else None
        if module is None and state is None and installed is None:
            out.error(
                f"Error: unknown plugin: {plugin_id} (admin plugins lists the command modules, admin plugins installed "
                "the plugins from the plugin store)"
            )
            return 1
        if (command.args or {}).get("json"):
            out.text(json_text({
                "module": module, "plugin": _state_dict(state) if state is not None else None, "installed": installed,
            }))
            return 0

        inst = installed or {}
        name = state.name if state is not None else (inst.get("name") or module["id"])  # type: ignore[index]
        version = inst.get("version") or (state.version if state is not None else None) or (module or {}).get("version")
        status = inst.get("status") or (state.status if state is not None else None)
        settings = inst.get("settings") or (getattr(state, "settings", None) if state is not None else None)
        missing = inst.get("missing") or (getattr(state, "missing", None) if state is not None else None)
        error = inst.get("error") or (getattr(state, "error", None) if state is not None else None)
        graph = self._deps.dependency_graph() if self._deps.dependency_graph is not None else None
        node = next((n for n in graph["nodes"] if n["id"] == name and n["status"] != "missing"), None) if graph else None
        dependents = inst.get("dependents") or (getattr(state, "dependents", None) if state is not None else None)
        if dependents is None:
            dependents = list(dict.fromkeys(
                e["from"] for e in (graph or {}).get("edges", []) if e["to"] == name and e["kind"] != "optional"
            ))
        requires = _requires_text(inst.get("requires") if installed is not None and "requires" in inst
                                  else (getattr(state, "requires", None) if state is not None else None))

        out.heading(f"{name}{' ' + version if version else ''}", icon="plug")
        entries: list[dict[str, Any]] = []
        if inst.get("title") and inst["title"] != name:
            entries.append({"key": "Title", "value": inst["title"]})
        elif module is not None and module["name"] != name:
            entries.append({"key": "Name", "value": module["name"]})
        if status:
            from .admin_plugin_deps_command import PLUGIN_STATUS_TONES

            entries.append({"key": "Status", "value": status, "type": "status", "tones": PLUGIN_STATUS_TONES})
        source = "marketplace" if installed is not None else (
            state.source if state is not None else ((node or {}).get("source") or "code"))
        entries.append({"key": "Source", "value": source_text(source)})
        package = inst.get("package") or (state.package if state is not None else None)
        if package:
            entries.append({"key": "Package", "value": package})
        if module is not None:
            entries.append({"key": "Module", "value": "enabled" if module["enabled"] else "disabled", "type": "status",
                            "tones": MODULE_TONES})
            entries.append({"key": "Commands", "value": list(module.get("processors") or []), "type": "tags"})
            if module.get("author"):
                entries.append({"key": "Author", "value": module["author"]})
        description = inst.get("description") or (module or {}).get("description")
        if description:
            entries.append({"key": "Description", "value": description})
        entries.append({"key": "Settings", "value": f"config get {settings}" if settings else "none"})
        if requires:
            entries.append({"key": "Requires", "value": requires})
        entries.append({"key": "Required by", "value": ", ".join(dependents) if dependents else "none"})
        if installed is not None:
            entries.append({"key": "Installed", "value": inst.get("installedAt"), "type": "datetime"})
            entries.append({"key": "By", "value": inst.get("installedBy") or "-"})
            if inst.get("loadedVersion") and inst["loadedVersion"] != inst.get("version"):
                entries.append({"key": "Running", "value": inst["loadedVersion"]})
        if error:
            entries.append({"key": "Error", "value": error})
        out.key_value(entries)

        actions: list[dict[str, Any]] = []
        if settings:
            actions.append({"label": "Configure", "command": f"config get {settings}"})
        needs_restart = False
        if status == "needs-configuration":
            from .admin_server_plugins_command import needs_configuration_text

            out.callout("warning", needs_configuration_text(name, settings, missing), title="Needs configuration")
            needs_restart = True
        elif status == "needs-dependencies":
            out.callout(
                "warning",
                f"A plugin it requires is missing, incompatible or did not load: admin plugins deps {name} shows which.",
                title="Needs other plugins",
            )
        elif status == "failed":
            out.callout("danger", error or "The last start could not load it.", title="Failed to load")
        elif status == "pending":
            out.callout("warning", f"Installed or updated: {version} runs after a restart (admin restart, or the Console).",
                        title=RESTART_TITLE)
            needs_restart = True
        elif status == "removed":
            out.callout("warning", "Removed: it runs until the server restarts (admin restart, or the Console).",
                        title=RESTART_TITLE)
            needs_restart = True
        if module is not None and module["id"] != _ADMIN_MODULE:
            actions.append(
                {"label": "Disable", "command": f"admin plugins disable {module['id']}", "tone": "warning"}
                if module["enabled"] else {"label": "Enable", "command": f"admin plugins enable {module['id']}"}
            )
        if node is not None or requires or dependents:
            actions.append({"label": "Dependencies", "command": f"admin plugins deps {name}"})
        if needs_restart and self._deps.can_restart:
            actions.append(dict(RESTART_ACTION))
        if installed is not None and inst.get("status") != "removed":
            actions.append({"label": "Remove", "command": f"admin plugins remove {inst['name']}", "tone": "error"})
        if actions:
            out.actions(actions)
        return 0
