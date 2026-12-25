"""Job definitions as YAML (contract section 17, rules of section 8): the reader, the writer and their keys.  The scalar rules, positions, error
shape and byte-exact writer are the shared core of the abstractions; this file knows the document of a job (snake_case keys, the order below)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions.definitions.definition_yaml import Ordered, YamlTreeReader, camel_to_snake, snake_to_camel, write_yaml_documents

from .model import JOB_DEFINITION_KEYS, canonicalize_job, has_errors, run_keys, validate_job

MAX_YAML_BYTES = 256 * 1024
#: The keys of a document, in the order they are written.
DOCUMENT_ORDER = ("name", "title", "description", "enabled", "schedule", "timeZone", "interval", "onEvent", "filter", "permissions", "params", "run", "retry", "timeout", "overlap",
                  "notifyOnFailure", "group", "tags")
RUN_ORDER = {
    "command": ("type", "commands", "continueOnError"),
    "http": ("type", "method", "url", "headers", "body", "expectStatus"),
    "flow": ("type", "flow", "input", "wait"),
}
RETRY_KEYS = ("times", "delay", "strategy")
#: Values below these keys of ``run`` are data: they keep their keys as written.
RAW_RUN_KEYS = ("input", "headers", "with", "body")

__all__ = ["DOCUMENT_ORDER", "MAX_YAML_BYTES", "has_errors", "read_job_yaml", "write_job_yaml"]

Pos = tuple[int, int]


class _Reader(YamlTreeReader):
    def __init__(self, flows: Any, defer_flows: bool) -> None:
        super().__init__()
        self.flows = flows
        self.defer_flows = defer_flows

    def read(self, source: str) -> list[dict[str, Any]]:
        return self.read_documents(source, MAX_YAML_BYTES)

    @staticmethod
    def _position_of(positions: dict[str, Pos], field: str, fallback: Pos) -> Pos:
        path = field
        while path:
            if path in positions:
                return positions[path]
            path = path[:path.rindex(".")] if "." in path else ""
        return fallback

    def read_document(self, root: Any) -> Optional[dict[str, Any]]:
        if root.kind != "map":
            self.error(self.at(root), "invalid_type", "a job is a map")
            return None
        start = len(self.errors)
        doc_start = self.first_key(root)
        positions: dict[str, Pos] = {}
        definition: dict[str, Any] = {}
        for entry in self.entries(root):
            key = snake_to_camel(entry.key)
            if key not in JOB_DEFINITION_KEYS or camel_to_snake(key) != entry.key:
                self.error(self.at(entry.key_node), "unknown_key", f"{entry.key} is not a key of a job")
                continue
            positions[key] = self.at(entry.value if entry.value is not None else entry.key_node)
            if key == "run":
                definition["run"] = self._read_run(entry.value, positions)
            elif key == "retry":
                definition["retry"] = self._read_retry(entry.value, positions)
            else:
                definition[key] = self.to_js(entry.value)
        if len(self.errors) > start:
            return None
        canonical = canonicalize_job(definition)
        warnings: list[dict[str, Any]] = []
        for issue in validate_job(canonical, self.flows, self.defer_flows):
            if issue["severity"] == "error":
                self.error(self._position_of(positions, issue["field"], doc_start), issue["code"], issue["message"], issue["field"])
            else:
                warnings.append(issue)
        if len(self.errors) > start:
            return None
        return {"name": canonical.get("name"), "definition": canonical, "line": doc_start[0], "issues": warnings}

    def _read_retry(self, node: Any, positions: dict[str, Pos]) -> Any:
        if node is None or node.kind != "map":
            return self.to_js(node)
        out: dict[str, Any] = {}
        for entry in self.entries(node):
            if entry.key not in RETRY_KEYS:
                self.error(self.at(entry.key_node), "unknown_key", f"{entry.key} is not a key of retry")
                continue
            positions[f"retry.{entry.key}"] = self.at(entry.value if entry.value is not None else entry.key_node)
            out[entry.key] = self.to_js(entry.value)
        return out

    def _read_run(self, node: Any, positions: dict[str, Pos]) -> Any:
        if node is None or node.kind != "map":
            return self.to_js(node)
        entries = self.entries(node)
        type_entry = next((e for e in entries if e.key == "type"), None)
        run_type = str(type_entry.value.value) if type_entry is not None and type_entry.value is not None and type_entry.value.kind == "scalar" else None
        allowed = [camel_to_snake(k) for k in run_keys(run_type)] if run_type else None
        out: dict[str, Any] = {}
        for entry in entries:
            key = snake_to_camel(entry.key)
            if allowed is not None and entry.key not in allowed:
                self.error(self.at(entry.key_node), "unknown_key", f"{entry.key} is not a setting of a {run_type} job")
                continue
            positions[f"run.{key}"] = self.at(entry.value if entry.value is not None else entry.key_node)
            # The settings of a step type (``with``), the input of a flow, headers and the body are data
            out[key] = self.to_js(entry.value)
        return out


def read_job_yaml(text: str, flows: Any = None, defer_flows: bool = False) -> dict[str, Any]:
    """Reads YAML (or JSON) into job definitions: ``jobs`` (``{name, definition, line, issues}``) in canonical form and ``errors`` with line and
    column.  A document with errors has no entry in ``jobs``."""
    reader = _Reader(flows, defer_flows)
    jobs = reader.read(text)
    return {"jobs": jobs, "errors": reader.errors}


def _run_map(run: dict[str, Any]) -> Ordered:
    m = Ordered()
    order = RUN_ORDER.get(run.get("type"), ("type", "with"))
    for key in order:
        if key in run and run[key] is not None:
            m[camel_to_snake(key)] = run[key]
    # Keys the order does not know are kept (a definition from an older or newer server), after the known ones
    for key in sorted(run):
        if key not in order and run[key] is not None:
            m[camel_to_snake(key)] = run[key]
    return m


def _document_map(definition: dict[str, Any]) -> Ordered:
    doc = Ordered()
    for key in DOCUMENT_ORDER:
        value = definition.get(key)
        if value is None:
            continue
        if key == "run":
            doc["run"] = _run_map(definition["run"])
        elif key == "retry":
            retry = Ordered()
            for k in RETRY_KEYS:
                if (definition.get("retry") or {}).get(k) is not None:
                    retry[k] = definition["retry"][k]
            if retry:
                doc["retry"] = retry
        elif isinstance(value, list) and not value:
            continue
        else:
            doc[camel_to_snake(key)] = value
    return doc


def write_job_yaml(definitions: list[dict[str, Any]]) -> str:
    """Writes definitions as YAML text, byte for byte the same on every server (several jobs are several documents separated by ``---``)."""
    return write_yaml_documents([_document_map(canonicalize_job(d)) for d in definitions])
