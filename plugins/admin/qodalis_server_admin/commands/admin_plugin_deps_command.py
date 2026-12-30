"""``admin plugins deps [id]``: the dependencies of a plugin (what it requires, each with its status, and what requires
it), or every plugin with dependencies and a summary of the problems.  The same output as the Node server."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    col,
    get_positionals,
)

from .admin_output import source_text

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def _wanted(e: dict[str, Any]) -> str:
    """``contacts >=1.2``, ``users (before)``: what an edge asks for."""
    what = (e.get("capability") or e["to"]) if e["kind"] == "capability" else e["to"]
    rng = f" {e['range']}" if e.get("range") and e["range"] != "*" else ""
    return f"{what}{rng}{' (before)' if e.get('order') == 'before' else ''}"


#: Tones of a plugin's status (``loaded``, ``needs-dependencies``, ...).
PLUGIN_STATUS_TONES = {
    "loaded": "success",
    "pending": "warning",
    "needs-configuration": "warning",
    "needs-dependencies": "warning",
    "failed": "error",
    "skipped": "muted",
    "removed": "muted",
    "disabled": "muted",
}

#: Tones of a dependency's status.
DEPENDENCY_STATUS_TONES = {
    "ok": "success",
    "missing": "error",
    "incompatible": "error",
    "not-loaded": "warning",
    "cycle": "error",
    "invalid": "error",
}


def _detail_of(e: dict[str, Any]) -> str:
    """``1.3.0``, ``smtp`` (the provider of a capability), the message of a problem, or empty."""
    if e["status"] != "ok":
        return e.get("message") or ""
    if e["kind"] == "capability":
        return e["to"]
    return e.get("version") or ""


def _dependents(graph: dict[str, Any], node_id: str) -> list[str]:
    return list(dict.fromkeys(e["from"] for e in graph["edges"] if e["to"] == node_id and e["kind"] != "optional"))


class AdminPluginsDepsProcessor(CliCommandProcessor):
    command = "deps"
    read_only = True
    aliases = ["dependencies"]
    description = (
        "Plugin dependencies: what a plugin requires (with the status of each) and what requires it; without an id, "
        "every plugin with dependencies and the problems"
    )
    accepts_value = True
    parameters = [_JSON]
    examples = [
        CliCommandExample("admin plugins deps", "Every plugin with dependencies, and the problems"),
        CliCommandExample("admin plugins deps users-postgres", "What users-postgres requires and what requires it"),
    ]

    def __init__(self, graph: Callable[[], dict[str, Any]]) -> None:
        self._graph = graph

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Exit code 1 for an error (an unknown plugin, more than one id)."""
        graph = self._graph()
        words = get_positionals(command)
        if len(words) > 1:
            out.error("Error: name one plugin: admin plugins deps [id]")
            return 1
        as_json = _flag(command, "json")
        if not words:
            self._all(graph, as_json, out)
            return 0
        if not self._one(graph, words[0], as_json, out):
            out.error(f"Error: unknown plugin: {words[0]} (admin plugins deps lists them)")
            return 1
        return 0

    @staticmethod
    def _one(graph: dict[str, Any], plugin_id: str, as_json: bool, out: CliOutput) -> bool:
        """Output v2: a heading (the plugin and its version), a key-value Status (status), Source, Required by, and
        a table Dependency, Kind, Status (status), Detail. ``False`` for an unknown plugin."""
        node = next((n for n in graph["nodes"] if n["id"] == plugin_id or n.get("package") == plugin_id), None)
        if node is None or node["status"] == "missing":
            return False
        edges = [e for e in graph["edges"] if e["from"] == node["id"]]
        dependents = _dependents(graph, node["id"])
        if as_json:
            out.text(_json({"node": node, "dependencies": edges, "dependents": dependents}))
            return True
        version = f" {node['version']}" if node.get("version") else ""
        out.heading(f"{node['id']}{version}", icon="plug")
        out.key_value([
            {"key": "Status", "value": node["status"], "type": "status", "tones": PLUGIN_STATUS_TONES},
            {"key": "Source", "value": source_text(node.get("source"))},
            {"key": "Required by", "value": ", ".join(dependents) if dependents else "none"},
        ])
        # Requires, then capabilities, then optional ones
        order = ["requires", "capability", "optional"]
        ordered = sorted(edges, key=lambda e: order.index(e["kind"]) if e["kind"] in order else -1)
        if not ordered:
            out.text("Requires nothing.")
            return True
        out.table(
            [[_wanted(e), e["kind"], e["status"], _detail_of(e)] for e in ordered],
            [col.text("Dependency"), col.text("Kind"), col.status("Status", DEPENDENCY_STATUS_TONES),
             col.text("Detail")],
        )
        return True

    @staticmethod
    def _all(graph: dict[str, Any], as_json: bool, out: CliOutput) -> None:
        """Output v2: a table Plugin, Version, Status (status), Requires, Required by (each row opens ``admin
        plugins deps <id>``), then a callout: warning with one line per plugin that needs others, or success."""
        if as_json:
            out.text(_json(graph))
            return
        involved = [
            n for n in graph["nodes"]
            if n["status"] != "missing"
            and any(e["from"] == n["id"] or (e["to"] == n["id"] and e["kind"] != "optional") for e in graph["edges"])
        ]
        if not involved:
            out.info("No plugin declares dependencies.")
            return
        rows = []
        for n in involved:
            requires = [e for e in graph["edges"] if e["from"] == n["id"] and e["kind"] != "optional"]
            dependents = _dependents(graph, n["id"])
            rows.append([
                n["id"],
                n.get("version") or "-",
                n["status"],
                ", ".join(f"{_wanted(e)}{'' if e['status'] == 'ok' else ' (' + e['status'] + ')'}" for e in requires) if requires else "-",
                ", ".join(dependents) if dependents else "-",
            ])
        out.table(
            rows,
            [col.text("Plugin"), col.text("Version"), col.status("Status", PLUGIN_STATUS_TONES), col.text("Requires"),
             col.text("Required by")],
            row_command=[f"admin plugins deps {n['id']}" for n in involved],
        )
        problems = [n for n in involved if n["status"] == "needs-dependencies"]
        if not problems:
            out.callout("success", "No dependency problems.")
            return
        lines = []
        for n in problems:
            bad = [e for e in graph["edges"] if e["from"] == n["id"] and e["kind"] != "optional" and e["status"] != "ok"]
            problem = ", ".join(f"{_wanted(e)} ({e['status']})" for e in bad)
            lines.append(f"{n['id']}: {problem or 'a dependency did not load'}")
        out.callout("warning", "\n".join(lines), title=f"{len(problems)} plugin(s) need other plugins")
