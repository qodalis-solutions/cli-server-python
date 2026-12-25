"""The YAML reader (contract section 8, "Reading").  PyYAML's event stream gives the node tree with positions; scalars are resolved
here (YAML 1.2 core, by the contract's rules), anchors, aliases, tags, merge keys and duplicate keys are refused, and every fault carries
the line and column of the key, value or token the contract names."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import yaml

from ..model import FLOW_NAME_PATTERN, NODE_ID_PATTERN, TRIGGER_NODE_ID, canonicalize
from ..validate import FlowValidationContext, validate_definition
from .names import DOCUMENT_KEYS, STEP_RESERVED_KEYS, camel_to_snake, full_type_name, is_built_in_type, snake_to_camel, wiring_keys
from .scalars import resolve_plain

MAX_YAML_BYTES = 256 * 1024
RESERVED = ("steps", "runs", "schema", "yaml", "import", "sources")

Pos = tuple[int, int]


@dataclass
class YNode:
    kind: str  # scalar | map | seq | alias
    start: Pos
    index: int = 0
    value: str = ""
    style: Optional[str] = None
    tag: Optional[str] = None
    anchor: Optional[str] = None
    items: list[Any] = field(default_factory=list)  # seq: [YNode]; map: [(YNode key, YNode value)]
    flow: bool = False

    @property
    def plain(self) -> bool:
        return self.kind == "scalar" and self.style in (None, "")


@dataclass
class _NodeSource:
    start: Pos
    id_key: Pos
    id_value: Optional[Pos] = None
    type_key: Optional[Pos] = None
    keys: dict[str, Pos] = field(default_factory=dict)
    with_keys: dict[str, Pos] = field(default_factory=dict)
    retry_keys: dict[str, Pos] = field(default_factory=dict)


@dataclass
class _Entry:
    key: str
    key_node: YNode
    value: YNode


class _Skip(Exception):
    """A document that cannot be read (its error is reported)."""


def _mark(mark: Any) -> Pos:
    return (mark.line + 1, mark.column + 1)


def _build(events: Any, first: Any) -> YNode:
    """One node of the event stream: ``first`` is its start event."""
    if isinstance(first, yaml.AliasEvent):
        return YNode("alias", _mark(first.start_mark), first.start_mark.index, anchor=first.anchor)
    if isinstance(first, yaml.ScalarEvent):
        return YNode("scalar", _mark(first.start_mark), first.start_mark.index, first.value, first.style, first.tag, first.anchor)
    if isinstance(first, yaml.SequenceStartEvent):
        node = YNode("seq", _mark(first.start_mark), first.start_mark.index, tag=first.tag, anchor=first.anchor, flow=bool(first.flow_style))
        event = next(events)
        while not isinstance(event, yaml.SequenceEndEvent):
            node.items.append(_build(events, event))
            event = next(events)
        return node
    if isinstance(first, yaml.MappingStartEvent):
        node = YNode("map", _mark(first.start_mark), first.start_mark.index, tag=first.tag, anchor=first.anchor, flow=bool(first.flow_style))
        event = next(events)
        while not isinstance(event, yaml.MappingEndEvent):
            key = _build(events, event)
            value = _build(events, next(events))
            node.items.append((key, value))
            event = next(events)
        return node
    raise yaml.YAMLError("unexpected event")


class Reader:
    def __init__(self, registry: Any, options: dict[str, Any]) -> None:
        self.registry = registry
        self.options = options
        self.errors: list[dict[str, Any]] = []
        self.text = ""

    # -- reading -------------------------------------------------------------------------------------------------------

    def read(self, source: str) -> list[dict[str, Any]]:
        flows: list[dict[str, Any]] = []
        if len(source.encode("utf-8")) > MAX_YAML_BYTES:
            self.error((1, 1), "too_large", f"a text is at most {MAX_YAML_BYTES // 1024} KB")
            return flows
        self.text = source[1:] if source.startswith("﻿") else source
        events = yaml.parse(self.text, Loader=yaml.SafeLoader)
        root: Optional[YNode] = None
        in_document = False
        try:
            while True:
                try:
                    event = next(events)
                except StopIteration:
                    break
                if isinstance(event, yaml.DocumentStartEvent):
                    in_document, root = True, None
                elif isinstance(event, yaml.DocumentEndEvent):
                    in_document = False
                    if root is not None:
                        flow = self.read_root(root)
                        if flow:
                            flows.append(flow)
                    root = None
                elif in_document and not isinstance(event, (yaml.StreamStartEvent, yaml.StreamEndEvent)):
                    root = _build(events, event)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
            problem = str(getattr(exc, "problem", None) or exc).split("\n")[0]
            self.error(_mark(mark) if mark is not None else (1, 1), "yaml_syntax", problem)
        return flows

    def read_root(self, root: YNode) -> Optional[dict[str, Any]]:
        if root.kind == "scalar" and root.plain and root.value == "" and root.anchor is None and root.tag is None:
            return None  # an empty document
        before = len(self.errors)
        self.scan(root)
        if len(self.errors) > before:
            return None
        return self.read_document(root)

    # -- errors and positions ------------------------------------------------------------------------------------------

    def error(self, at: Pos, code: str, message: str, field_: Optional[str] = None) -> None:
        err: dict[str, Any] = {"line": at[0], "column": at[1], "code": code}
        if field_ is not None:
            err["field"] = field_
        err["message"] = message
        self.errors.append(err)

    def pos_at_index(self, index: int) -> Pos:
        line = self.text.count("\n", 0, index) + 1
        column = index - (self.text.rfind("\n", 0, index) + 1) + 1
        return (line, column)

    def at(self, node: Optional[YNode]) -> Pos:
        return node.start if node is not None else (1, 1)

    # -- the tree ------------------------------------------------------------------------------------------------------

    def property_tokens(self, node: YNode) -> list[tuple[int, bool]]:
        """The anchor and tag tokens written before a node, as (offset, is_anchor), found from its start."""
        out: list[tuple[int, bool]] = []
        i = node.index
        text = self.text
        while i < len(text) and text[i] in "&!":
            start = i
            while i < len(text) and not text[i].isspace():
                i += 1
            out.append((start, text[start] == "&"))
            while i < len(text) and text[i].isspace():
                i += 1
        return out

    def key_text(self, key: YNode) -> str:
        return key.value

    def scan(self, node: Optional[YNode]) -> None:
        """Anchors, aliases, tags, merge keys and duplicate keys: the faults that make a document unreadable by contract."""
        if node is None:
            return
        if node.kind == "alias":
            self.error(node.start, "yaml_unsupported", "aliases are not supported")
            return
        if node.anchor or node.tag:
            for offset, is_anchor in self.property_tokens(node):
                if is_anchor and node.anchor:
                    self.error(self.pos_at_index(offset), "yaml_unsupported", "anchors are not supported")
                elif not is_anchor and node.tag:
                    self.error(self.pos_at_index(offset), "yaml_unsupported", "tags are not supported")
        if node.kind == "map":
            seen: set[str] = set()
            for key, value in node.items:
                if key.kind == "scalar" and key.plain and key.value == "<<":
                    self.error(key.start, "yaml_unsupported", "merge keys are not supported")
                elif key.kind == "scalar":
                    text = self.key_text(key)
                    if text in seen:
                        self.error(key.start, "yaml_duplicate_key", f"the key {text} is written twice")
                    seen.add(text)
                self.scan(key)
                self.scan(value)
        elif node.kind == "seq":
            for item in node.items:
                self.scan(item)

    def entries(self, node: YNode) -> list[_Entry]:
        out: list[_Entry] = []
        for key, value in node.items:
            if key.kind != "scalar":
                self.error(key.start, "invalid_type", "a key must be text")
                continue
            out.append(_Entry(self.key_text(key), key, value))
        return out

    def scalar_value(self, node: YNode) -> tuple[bool, Any]:
        """A scalar's value by the reading rule; ``(False, None)`` (with an error) for ``.inf`` and ``.nan``."""
        if not node.plain:
            return True, node.value
        kind, value = resolve_plain(node.value)
        if kind == "invalid":
            self.error(node.start, "invalid_type", ".inf and .nan are not allowed")
            return False, None
        return True, value

    def to_js(self, node: Optional[YNode]) -> Any:
        """Any value as JSON data; ``None`` when a fault was reported."""
        if node is None:
            return None
        if node.kind == "scalar":
            ok, value = self.scalar_value(node)
            return value if ok else None
        if node.kind == "seq":
            return [self.to_js(item) for item in node.items]
        if node.kind == "map":
            return {e.key: self.to_js(e.value) for e in self.entries(node)}
        self.error(node.start, "invalid_type", "this value cannot be read")
        return None

    def text_(self, node: Optional[YNode], what: str) -> Optional[str]:
        """A text value: a scalar that is a string (quoted or not, by the reading rule); else ``invalid_type``."""
        if node is None or node.kind != "scalar":
            self.error(self.at(node), "invalid_type", f"{what} must be text")
            return None
        ok, value = self.scalar_value(node)
        if not ok:
            return None
        if not isinstance(value, str):
            self.error(node.start, "invalid_type", f"{what} must be text")
            return None
        return value

    def first_key(self, node: YNode) -> Pos:
        return node.items[0][0].start if node.items else node.start

    # -- a document ----------------------------------------------------------------------------------------------------

    def read_document(self, root: YNode) -> Optional[dict[str, Any]]:
        if root.kind != "map":
            self.error(root.start, "invalid_type", "a flow is a map")
            return None
        start = len(self.errors)
        entries = self.entries(root)
        keys = {e.key for e in entries}
        stored = "definition" in keys and not ({"trigger", "steps"} & keys)
        allowed = ["name", "title", "description", "enabled", "definition"] if stored else list(DOCUMENT_KEYS)
        for e in entries:
            if e.key not in allowed:
                self.error(e.key_node.start, "unknown_key", f"{e.key} is not a key of a flow")

        def get(key: str) -> Optional[_Entry]:
            return next((e for e in entries if e.key == key), None)

        doc_start = self.first_key(root)
        defaults = self.options.get("defaults") or {}
        name: Optional[str] = defaults.get("name")
        title: Optional[str] = defaults.get("title")
        description: Optional[str] = None
        enabled: Optional[bool] = None
        name_entry = get("name")
        if name_entry:
            value = self.text_(name_entry.value, "name")
            if value is not None:
                name = value
                if not FLOW_NAME_PATTERN.match(value) or value in RESERVED:
                    self.error(name_entry.value.start, "invalid_field",
                               f"{value} is not a valid flow name (lower case letters, digits and -, starting with a letter, at most 60; not {', '.join(RESERVED)})", "name")
        elif name is None:
            self.error(doc_start, "missing_field", "name is required", "name")
        title_entry = get("title")
        if title_entry:
            read = self.text_(title_entry.value, "title")
            title = read if read is not None else title
        description_entry = get("description")
        if description_entry:
            description = self.text_(description_entry.value, "description")
        enabled_entry = get("enabled")
        if enabled_entry:
            if enabled_entry.value.kind == "scalar":
                ok, value = self.scalar_value(enabled_entry.value)
            else:
                ok, value = False, None
            if ok and isinstance(value, bool):
                enabled = value
            elif not (enabled_entry.value.kind == "scalar" and not ok):
                self.error(enabled_entry.value.start, "invalid_type", "enabled must be true or false")

        if stored:
            built = self.read_stored(get("definition"))  # type: ignore[arg-type]
        else:
            built = self.read_flow(root, entries, doc_start)
        if len(self.errors) > start or built is None or name is None:
            return None

        definition = canonicalize(built["definition"], self.registry)
        has_permission = self.options.get("has_permission")
        context = FlowValidationContext(has_permission=lambda p: has_permission(p) if has_permission else True, command_permissions=self.options.get("command_permissions"))
        issues = validate_definition(definition, self.registry, context)
        warnings: list[dict[str, Any]] = []
        for issue in issues:
            if issue.get("severity") == "error":
                self.error(self.issue_position(issue, built, definition, doc_start), issue["code"], issue["message"], issue.get("field"))
            else:
                warnings.append(issue)
        if len(self.errors) > start:
            return None
        flow: dict[str, Any] = {"name": name, "title": title if title is not None else name}
        if description:
            flow["description"] = description
        if enabled is not None:
            flow["enabled"] = enabled
        flow["definition"] = definition
        flow["line"] = doc_start[0]
        flow["issues"] = warnings
        return flow

    def read_stored(self, entry: _Entry) -> Optional[dict[str, Any]]:
        value = self.to_js(entry.value)
        key_pos = entry.key_node.start
        if not isinstance(value, dict) or not isinstance(value.get("nodes"), list) or not isinstance(value.get("edges"), list):
            self.error(entry.value.start, "invalid_type", "definition must hold the lists nodes and edges")
            return None
        return {"definition": value, "sources": {}, "keys": {}, "limits_keys": {}, "ids": {}, "stored": key_pos}

    # -- the flow body -------------------------------------------------------------------------------------------------

    def read_flow(self, root: YNode, entries: list[_Entry], doc_start: Pos) -> dict[str, Any]:
        def get(key: str) -> Optional[_Entry]:
            return next((e for e in entries if e.key == key), None)

        keys = {e.key: e.key_node.start for e in entries}
        definition: dict[str, Any] = {"schema": 1, "nodes": [], "edges": []}
        sources: dict[str, _NodeSource] = {}
        ids: dict[str, list[Pos]] = {}

        permissions = get("permissions")
        if permissions:
            value = self.to_js(permissions.value)
            if not isinstance(value, list):
                self.error(permissions.value.start, "invalid_type", "permissions must be a list")
            else:
                definition["permissions"] = value
        variables = get("variables")
        if variables:
            if variables.value.kind != "map":
                self.error(variables.value.start, "invalid_type", "variables must be a map")
            else:
                definition["variables"] = self.to_js(variables.value)
        limits_keys: dict[str, Pos] = {}
        limits = get("limits")
        if limits:
            if limits.value.kind != "map":
                self.error(limits.value.start, "invalid_type", "limits must be a map")
            else:
                out: dict[str, Any] = {}
                for e in self.entries(limits.value):
                    if e.key not in ("max_concurrent_runs", "overlap", "max_queued"):
                        self.error(e.key_node.start, "unknown_key", f"{e.key} is not a limit")
                        continue
                    limits_keys[snake_to_camel(e.key)] = e.key_node.start
                    out[snake_to_camel(e.key)] = self.to_js(e.value)
                definition["limits"] = out

        # The steps' ids first, so every wiring target can be checked
        step_list: list[dict[str, Any]] = []
        steps_entry = get("steps")
        if steps_entry and not self.is_null(steps_entry.value):
            if steps_entry.value.kind != "seq":
                self.error(steps_entry.value.start, "invalid_type", "steps must be a list")
            else:
                for item in steps_entry.value.items:
                    if item.kind != "map":
                        self.error(item.start, "invalid_type", "a step is a map")
                        continue
                    step_list.append({"map": item, "id": None})
        known: set[str] = set()
        for step in step_list:
            id_entry = next((e for e in self.entries(step["map"]) if e.key == "id"), None)
            if id_entry and id_entry.value.kind == "scalar":
                ok, value = self.scalar_value(id_entry.value)
                if ok and isinstance(value, str):
                    step["id"] = value
                    known.add(value)

        trigger = get("trigger")
        if not trigger:
            self.error(doc_start, "missing_field", "trigger is required", "trigger")
        elif trigger.value.kind != "map":
            self.error(trigger.value.start, "invalid_type", "trigger must be a map")
        else:
            read = self.read_trigger(trigger.value, known, step_list[0]["id"] if step_list else None, definition["edges"])
            if read:
                definition["nodes"].append(read[0])
                sources[TRIGGER_NODE_ID] = read[1]
        used: set[str] = set()
        for index, step in enumerate(step_list):
            following = step_list[index + 1]["id"] if index + 1 < len(step_list) else None
            read = self.read_step(step["map"], known, following, definition["edges"], used)
            if not read:
                continue
            node, source = read
            definition["nodes"].append(node)
            sources.setdefault(node["id"], source)
            ids.setdefault(node["id"], []).append(source.id_value or source.id_key)

        layout = get("layout")
        if layout:
            if layout.value.kind != "map":
                self.error(layout.value.start, "invalid_type", "layout must be a map")
            else:
                node_ids = {TRIGGER_NODE_ID, *known}
                for e in self.entries(layout.value):
                    if e.key not in node_ids:
                        self.error(e.key_node.start, "unknown_node", f"layout names {e.key}, which is not a step")
                        continue
                    point = self.to_js(e.value)
                    valid = isinstance(point, list) and len(point) == 2 and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in point)
                    if not valid:
                        self.error(e.value.start, "invalid_type", f"the position of {e.key} is [x, y]")
                        continue
                    node = next((n for n in definition["nodes"] if n["id"] == e.key), None)
                    if node is not None:
                        node["position"] = {"x": point[0], "y": point[1]}
        return {"definition": definition, "sources": sources, "keys": keys, "limits_keys": limits_keys, "ids": ids}

    @staticmethod
    def is_null(node: Optional[YNode]) -> bool:
        return node is None or (node.kind == "scalar" and node.plain and node.value in ("", "null", "Null", "NULL", "~") and node.anchor is None)

    def target(self, node: YNode, known: set[str], what: str, allow_end: bool = True) -> Any:
        """The edge a wiring value makes: a step id or ``end`` (no edge, ``None``); ``False`` after a reported fault."""
        suffix = " or end" if allow_end else ""
        if node.kind != "scalar":
            self.error(node.start, "invalid_type", f"{what} must be a step id{suffix}")
            return False
        ok, value = self.scalar_value(node)
        if not ok:
            return False
        if not isinstance(value, str):
            self.error(node.start, "invalid_type", f"{what} must be a step id{suffix}")
            return False
        if allow_end and value == "end":
            return None
        if value not in known:
            self.error(node.start, "unknown_node", f"{what} names {value}, which is not a step")
            return False
        return value

    def new_source(self, node: YNode, entries: list[_Entry]) -> _NodeSource:
        first = self.first_key(node)
        return _NodeSource(start=first, id_key=first, keys={e.key: e.key_node.start for e in entries})

    def properties(self, step_type: str) -> list[str]:
        step = self.registry.get(step_type)
        props = (step.config_schema or {}).get("properties") if step is not None else None
        return list(props.keys()) if isinstance(props, dict) else []

    @staticmethod
    def property_of(properties: list[str], key: str, lenient: bool) -> Optional[str]:
        for p in properties:
            if camel_to_snake(p) == key:
                return p
        return snake_to_camel(key) if lenient else None

    def read_trigger(self, node: YNode, known: set[str], first: Optional[str], edges: list[dict[str, Any]]) -> Optional[tuple[dict[str, Any], _NodeSource]]:
        start = len(self.errors)
        entries = self.entries(node)
        source = self.new_source(node, entries)
        type_entry = next((e for e in entries if e.key == "type"), None)
        if not type_entry:
            self.error(self.first_key(node), "missing_field", "trigger.type is required", "trigger.type")
            return None
        written = self.text_(type_entry.value, "type")
        if written is None:
            return None
        step_type = full_type_name(written, True)
        source.type_key = type_entry.key_node.start
        built_in = is_built_in_type(step_type)
        properties = self.properties(step_type)
        config: dict[str, Any] = {}
        nxt: Any = None
        has_next = False
        name: Optional[str] = None
        for e in entries:
            if e.key == "type":
                continue
            if e.key == "name":
                name = self.text_(e.value, "name")
                continue
            if e.key == "next":
                has_next = True
                nxt = self.target(e.value, known, "next")
                continue
            known_type = self.registry.has(step_type)
            prop = self.property_of(properties, e.key, not known_type) if (built_in or not known_type) else None
            if prop is None:
                self.error(e.key_node.start, "unknown_key", f"{e.key} is not a setting of {written}")
                continue
            config[prop] = self.to_js(e.value)
        if len(self.errors) > start:
            return None
        out: dict[str, Any] = {"id": TRIGGER_NODE_ID, "type": step_type, "config": config}
        if name is not None:
            out["name"] = name
        to = first if not has_next else (nxt if nxt else None)
        if to:
            edges.append({"id": "", "from": TRIGGER_NODE_ID, "to": to, "port": "out"})
        return out, source

    def read_step(self, node: YNode, known: set[str], following: Optional[str], edges: list[dict[str, Any]], used: set[str]) -> Optional[tuple[dict[str, Any], _NodeSource]]:
        start = len(self.errors)
        entries = self.entries(node)
        source = self.new_source(node, entries)
        id_entry = next((e for e in entries if e.key == "id"), None)
        type_entry = next((e for e in entries if e.key == "type"), None)
        if not id_entry:
            self.error(self.first_key(node), "missing_field", "a step needs an id", "id")
        if not type_entry:
            self.error(self.first_key(node), "missing_field", "a step needs a type", "type")
        if not id_entry or not type_entry:
            return None
        step_id = self.text_(id_entry.value, "id")
        written = self.text_(type_entry.value, "type")
        if step_id is None or written is None:
            return None
        source.id_key = id_entry.key_node.start
        source.id_value = id_entry.value.start
        source.type_key = type_entry.key_node.start
        if step_id in ("end", TRIGGER_NODE_ID) or not NODE_ID_PATTERN.match(step_id):
            message = (f"{step_id} cannot be the id of a step" if step_id in ("end", TRIGGER_NODE_ID)
                       else f"{step_id} is not a valid step id (lower case letters, digits and _, starting with a letter, at most 40)")
            self.error(id_entry.value.start, "invalid_id", message, "id")
            return None
        used.add(step_id)
        step_type = full_type_name(written)
        built_in = is_built_in_type(step_type)
        properties = self.properties(step_type)
        wiring = wiring_keys(step_type)
        config: dict[str, Any] = {}
        policy: dict[str, Any] = {}
        step_edges: list[tuple[str, Optional[str]]] = []
        name: Optional[str] = None
        explicit_next: Any = None
        has_next = False
        on_error_target: Optional[str] = None
        for e in entries:
            key = e.key
            if key in ("id", "type"):
                continue
            if key == "name":
                name = self.text_(e.value, "name")
                continue
            if key == "with":
                if e.value.kind != "map":
                    self.error(e.value.start, "invalid_type", "with must be a map")
                    continue
                for w in self.entries(e.value):
                    source.with_keys[w.key] = w.key_node.start
                    config[w.key] = self.to_js(w.value)
                continue
            if key == "retry":
                if e.value.kind != "map":
                    self.error(e.value.start, "invalid_type", "retry must be a map")
                    continue
                for r in self.entries(e.value):
                    member = {"times": "retries", "delay": "retryDelay", "strategy": "retryStrategy"}.get(r.key)
                    if member is None:
                        self.error(r.key_node.start, "unknown_key", f"{r.key} is not a retry setting (times, delay, strategy)")
                        continue
                    source.retry_keys[r.key] = r.key_node.start
                    policy[member] = self.to_js(r.value)
                continue
            if key == "timeout":
                policy["timeout"] = self.to_js(e.value)
                continue
            if key in STEP_RESERVED_KEYS and key not in ("cases", "default"):
                if key not in wiring:
                    self.error(e.key_node.start, "unknown_key", f"{key} is not a key of {written}")
                    continue
                if key == "next":
                    has_next = True
                    explicit_next = self.target(e.value, known, "next")
                elif key in ("then", "else"):
                    to = self.target(e.value, known, key)
                    if to is not False:
                        step_edges.append(("true" if key == "then" else "false", to))
                elif key == "on_error":
                    ok, value = self.scalar_value(e.value) if e.value.kind == "scalar" else (False, None)
                    if ok and value in ("continue", "fail") and isinstance(value, str):
                        policy["onError"] = value
                    else:
                        to = self.target(e.value, known, "on_error", False)
                        if isinstance(to, str):
                            on_error_target = to
                            policy["onError"] = "branch"
                continue
            if key == "cases" and step_type == "control.switch":
                if e.value.kind != "map":
                    self.error(e.value.start, "invalid_type", "cases must be a map of case: step")
                    continue
                cases: list[str] = []
                for c in self.entries(e.value):
                    cases.append(c.key)
                    to = self.target(c.value, known, f"case {c.key}")
                    if to is not False:
                        step_edges.append((f"case:{c.key}", to))
                config["cases"] = cases
                continue
            if key == "default" and step_type == "control.switch":
                to = self.target(e.value, known, "default")
                if to is not False:
                    step_edges.append(("default", to))
                continue
            prop = self.property_of(properties, key, False) if built_in else None
            if prop is None:
                self.error(e.key_node.start, "unknown_key", f"{key} is not a setting of {written}{'' if built_in else ' (settings of this step go under with)'}")
                continue
            config[prop] = self.to_js(e.value)
        if len(self.errors) > start:
            return None
        if "next" in wiring:
            to = (explicit_next or None) if has_next else following
            if to:
                step_edges.append(("out", to))
        if on_error_target:
            step_edges.append(("error", on_error_target))
        for port, to in step_edges:
            if to:
                edges.append({"id": "", "from": step_id, "to": to, "port": port})
        out: dict[str, Any] = {"id": step_id, "type": step_type, "config": config}
        if name is not None:
            out["name"] = name
        if policy:
            out["policy"] = policy
        return out, source

    # -- issue positions -----------------------------------------------------------------------------------------------

    def issue_position(self, issue: dict[str, Any], built: dict[str, Any], definition: dict[str, Any], doc_start: Pos) -> Pos:
        whole: Pos = built.get("stored") or (1, 1)
        node_id = issue.get("nodeId")
        if node_id is None and issue.get("edgeId") is not None:
            edge = next((e for e in definition["edges"] if e["id"] == issue["edgeId"]), None)
            node_id = edge["from"] if edge else None
        field_ = issue.get("field")
        if node_id is None:
            if field_ is None:
                return whole
            if field_ in ("permissions", "variables"):
                return built["keys"].get(field_, whole)
            if field_.startswith("limits."):
                return built["limits_keys"].get(field_[7:]) or built["keys"].get("limits") or whole
            return whole
        source: Optional[_NodeSource] = built["sources"].get(node_id)
        if source is None:
            return built.get("stored") or doc_start
        if issue["code"] == "duplicate_id":
            all_ = built["ids"].get(node_id)
            if all_ and len(all_) > 1:
                return all_[-1]
        if issue["code"] == "unknown_type" and source.type_key:
            return source.type_key
        if field_ is None:
            return source.id_key
        if field_ == "permissions":
            return built["keys"].get("permissions") or source.id_key
        if field_ == "name":
            return source.keys.get("name") or source.id_key
        if field_.startswith("policy."):
            member = field_[7:]
            retry = {"retries": "times", "retryDelay": "delay", "retryStrategy": "strategy"}
            if member in retry:
                return source.retry_keys.get(retry[member]) or source.id_key
            if member == "timeout":
                return source.keys.get("timeout") or source.id_key
            if member == "onError":
                return source.keys.get("on_error") or source.id_key
        top = field_.split(".")[0]
        return source.keys.get(camel_to_snake(top)) or source.with_keys.get(top) or source.id_key


def read_flow_yaml(text: str, registry: Any, options: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Reads YAML (or JSON) into flows: ``{"flows": [{name, title, description?, enabled?, definition, line, issues}], "errors": [...]}`` with
    line and column in each error.  A document with errors has no entry in ``flows``.  ``options``: ``has_permission(name)``,
    ``command_permissions(command)``, ``defaults`` (``{name?, title?}`` for the code view of one flow)."""
    reader = Reader(registry, options or {})
    flows = reader.read(text)
    return {"flows": flows, "errors": reader.errors}
