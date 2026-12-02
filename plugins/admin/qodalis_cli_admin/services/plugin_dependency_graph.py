"""The plugins' dependency graph (``GET /api/v1/qcli/plugins/dependencies``, ``admin plugins deps``) and the installed
list with every plugin's id (``GET /api/v1/qcli/plugins/installed``).  The same JSON as the Node server:

- a node: ``{ id, package, version, status, source, provides }`` (``source``: ``code``, ``marketplace`` or ``host``,
  a package installed without an entry); a dependency nobody has is ``{ id, status: "missing", provides: [] }``;
- an edge: ``{ from, to, kind, capability?, range?, order?, status, version?, message? }``: ``from`` needs ``to``
  (``kind: "capability"``: through ``capability``, one edge per provider)."""

from __future__ import annotations

from typing import Any, Iterable

from qodalis_cli_server_abstractions.plugin_dependencies import plugin_id_of_package


def _norm(name: str) -> str:
    return name.lower().replace("_", "-").replace(".", "-")


def plugin_dependency_graph(states: Iterable[Any], installed: Iterable[Any]) -> dict[str, list[dict[str, Any]]]:
    """The dependency graph of this start: a node per plugin the server loaded through its entry (code or
    marketplace) and per host package, an edge per declared dependency with its status; a dependency nobody has is a
    ``missing`` node."""
    states = list(states)
    nodes: dict[str, dict[str, Any]] = {}
    for s in states:
        if s.name in nodes:
            continue
        nodes[s.name] = {
            "id": s.name, "package": s.package, "version": s.version, "status": s.status, "source": s.source,
            "provides": [s.name, *(p for p in s.provides or [] if p != s.name)],
        }
    entry_packages = {_norm(s.package) for s in states}
    for p in installed:
        if getattr(p, "source", None) == "marketplace" or _norm(p.id) in entry_packages:
            continue
        pid = plugin_id_of_package(p.id)
        if pid not in nodes:
            nodes[pid] = {
                "id": pid, "package": p.id, "version": getattr(p, "version", None), "status": "loaded", "source": "host",
                "provides": [pid],
            }

    def missing(pid: str) -> None:
        if pid not in nodes:
            nodes[pid] = {"id": pid, "status": "missing", "provides": []}

    edges: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in states:
        if s.name in seen:
            continue
        seen.add(s.name)
        for d in s.dependencies or []:
            common: dict[str, Any] = {"status": d["status"]}
            if d.get("version"):
                common["version"] = d["version"]
            if d["status"] != "ok" and d.get("message"):
                common["message"] = d["message"]
            if d["kind"] == "capability":
                providers = d.get("providedBy") or [d["id"]]
                for to in providers:
                    if not d.get("providedBy"):
                        missing(to)
                    edges.append({"from": s.name, "to": to, "kind": "capability", "capability": d["id"], **common})
                continue
            missing(d["id"])
            edge: dict[str, Any] = {"from": s.name, "to": d["id"], "kind": d["kind"]}
            if d.get("range"):
                edge["range"] = d["range"]
            if d.get("order"):
                edge["order"] = d["order"]
            edges.append({**edge, **common})
    return {"nodes": list(nodes.values()), "edges": edges}


def installed_plugins_with_ids(installed: Iterable[Any], states: Iterable[Any]) -> list[dict[str, Any]]:
    """The installed plugins as ``GET /api/v1/qcli/plugins/installed`` serves them: every package with its
    ``pluginId`` (a host package's derived from its name) and, for a host package, the plugins of this start that
    hard-require it."""
    states = list(states)
    out: list[dict[str, Any]] = []
    for p in installed:
        item = p.to_dict()
        plugin_id = item.get("pluginId") or plugin_id_of_package(p.id)
        item["pluginId"] = plugin_id
        if not item.get("dependents"):
            dependents: list[str] = []
            for s in states:
                for d in s.dependencies or []:
                    if d["kind"] == "optional":
                        continue
                    hit = plugin_id in (d.get("providedBy") or []) if d["kind"] == "capability" else d["id"] == plugin_id
                    if hit and s.name != plugin_id and s.name not in dependents:
                        dependents.append(s.name)
                        break
            if dependents:
                item["dependents"] = dependents
        out.append(item)
    return out


__all__ = ["installed_plugins_with_ids", "plugin_dependency_graph"]
