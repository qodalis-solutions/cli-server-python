"""``admin plugins deps [id]``: the dependencies of a plugin (what it requires, each with its status, and what requires
it), or every plugin with dependencies and a summary of the problems.  The same output as the Node server."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

from qodalis_cli_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliCommandRefusal,
    CliProcessCommand,
    get_positionals,
)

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


def _status_of(e: dict[str, Any]) -> str:
    """``ok (1.3.0)``, ``ok: smtp``, ``missing: needs contacts: not installed``."""
    if e["status"] != "ok":
        return f"{e['status']}: {e['message']}" if e.get("message") else e["status"]
    if e["kind"] == "capability":
        return f"ok: {e['to']}"
    return f"ok ({e['version']})" if e.get("version") else "ok"


def _dependents(graph: dict[str, Any], node_id: str) -> list[str]:
    return list(dict.fromkeys(e["from"] for e in graph["edges"] if e["to"] == node_id and e["kind"] != "optional"))


class AdminPluginsDepsProcessor(CliCommandProcessor):
    command = "deps"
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

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        graph = self._graph()
        words = get_positionals(command)
        # An error (more than one id, an unknown plugin): exit code 1 and the error style
        if len(words) > 1:
            return CliCommandRefusal("Error: name one plugin: admin plugins deps [id]")
        as_json = _flag(command, "json")
        if not words:
            return self._all(graph, as_json)
        text = self._one(graph, words[0], as_json)
        return CliCommandRefusal(f"Error: unknown plugin: {words[0]} (admin plugins deps lists them)") if text is None else text

    @staticmethod
    def _one(graph: dict[str, Any], plugin_id: str, as_json: bool) -> str | None:
        """``None`` for an unknown plugin."""
        node = next((n for n in graph["nodes"] if n["id"] == plugin_id or n.get("package") == plugin_id), None)
        if node is None or node["status"] == "missing":
            return None
        out = [e for e in graph["edges"] if e["from"] == node["id"]]
        dependents = _dependents(graph, node["id"])
        if as_json:
            return _json({"node": node, "dependencies": out, "dependents": dependents})
        version = f" {node['version']}" if node.get("version") else ""
        lines = [f"{node['id']}{version} ({node['status']}, {node.get('source') or '-'})"]
        width = max([0, *(len(_wanted(e)) for e in out)])
        for kind, title in (("requires", "Requires"), ("capability", "Capabilities"), ("optional", "Optional")):
            edges = [e for e in out if e["kind"] == kind]
            if not edges:
                continue
            lines.append(f"{title}:")
            lines.extend(f"  {_wanted(e).ljust(width)}  {_status_of(e)}" for e in edges)
        if not out:
            lines.append("Requires nothing.")
        lines.append(f"Required by: {', '.join(dependents) if dependents else 'none'}")
        return "\n".join(lines)

    @staticmethod
    def _all(graph: dict[str, Any], as_json: bool) -> str:
        from .admin_command import format_table

        if as_json:
            return _json(graph)
        involved = [
            n for n in graph["nodes"]
            if n["status"] != "missing"
            and any(e["from"] == n["id"] or (e["to"] == n["id"] and e["kind"] != "optional") for e in graph["edges"])
        ]
        if not involved:
            return "No plugin declares dependencies."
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
        problems = [n for n in involved if n["status"] == "needs-dependencies"]
        if problems:
            summary = [f"{len(problems)} plugin(s) need other plugins:"]
            for n in problems:
                bad = [e for e in graph["edges"] if e["from"] == n["id"] and e["kind"] != "optional" and e["status"] != "ok"]
                problem = ", ".join(f"{_wanted(e)} ({e['status']})" for e in bad)
                summary.append(f"  {n['id']}: {problem or 'a dependency did not load'}")
        else:
            summary = ["No dependency problems."]
        return "\n".join([format_table(["Plugin", "Version", "Status", "Requires", "Required by"], rows), *summary])
