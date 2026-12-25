"""The YAML core shared by the readers and writers of definitions (flows, jobs): scalar rules, the reader base with positions and the
byte-exact writer, written once so every document kind reads and writes the same way (contract section 8).  PyYAML (injected by the
plugins that read YAML: the abstractions do not depend on it) gives the event stream the reader base turns into a node tree."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Tuple

from ..js_compat import is_number, js_number_to_string, ordered_keys

__all__ = [
    "Ordered", "PlainValue", "Pos", "YEntry", "YNode", "YamlTreeReader", "camel_to_snake", "double_quoted", "emit_yaml_map", "emit_yaml_seq", "is_control",
    "needs_quotes", "resolve_plain", "snake_to_camel", "write_yaml_documents", "yaml_scalar_text",
]

_NULLS = {"null", "Null", "NULL", "~", ""}
_TRUES = {"true", "True", "TRUE"}
_FALSES = {"false", "False", "FALSE"}
_DECIMAL = re.compile(r"[-+]?[0-9]+")
_OCTAL = re.compile(r"0o[0-7]+")
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_FLOAT = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?")
_INF_NAN = re.compile(r"[-+]?\.(inf|Inf|INF)|\.(nan|NaN|NAN)")

#: ``(kind, value)``: kind is ``null``, ``boolean``, ``number``, ``string`` or ``invalid`` (``.inf`` and ``.nan``).
PlainValue = Tuple[str, Any]


def _number(text: str, value: float) -> Any:  # noqa: ARG001
    """A JavaScript number: a whole value within the exact range of a double is an ``int``."""
    if value == value and abs(value) != float("inf") and value == int(value) and abs(value) <= 2 ** 53:
        return int(value)
    return value


def resolve_plain(text: str) -> PlainValue:
    """Resolves an unquoted scalar: null, booleans, integers (decimal, ``0o``, ``0x``), floats; ``.inf`` and ``.nan`` are invalid;
    everything else is a string."""
    if text in _NULLS:
        return ("null", None)
    if text in _TRUES:
        return ("boolean", True)
    if text in _FALSES:
        return ("boolean", False)
    if _DECIMAL.fullmatch(text):
        return ("number", _number(text, float(text)))
    if _OCTAL.fullmatch(text):
        return ("number", _number(text, float(int(text[2:], 8))))
    if _HEX.fullmatch(text):
        return ("number", _number(text, float(int(text[2:], 16))))
    if _INF_NAN.fullmatch(text):
        return ("invalid", None)
    if _FLOAT.fullmatch(text):
        return ("number", _number(text, float(text)))
    return ("string", text)


_KEYWORDS = {"null", "~", "true", "false", "yes", "no", "on", "off"}
_STARTS = "-?:,[]{}#&*!|>'\"%@`"
# Any of the spellings the writer quotes although the reader takes them as strings: 0X1F, 0O17, signed .inf, .NaN in any case
_NUMBER_LOOKALIKE = re.compile(r"0[xX][0-9a-fA-F]+|0[oO][0-7]+|[-+]?\.(inf|nan)", re.IGNORECASE)
_FLOW_SPECIALS = re.compile(r"[,\[\]{}]")


def is_control(c: str) -> bool:
    """A control character the writer escapes (below U+0020, U+007F to U+009F, U+2028, U+2029, U+FEFF)."""
    code = ord(c)
    return code < 0x20 or 0x7F <= code <= 0x9F or code in (0x2028, 0x2029, 0xFEFF)


def _has_control(s: str) -> bool:
    return any(is_control(c) for c in s)


def needs_quotes(s: str, in_flow_list: bool = False) -> bool:
    """True when a string must be double-quoted: it would not read back as the same string, or is awkward to read plain (rule 5)."""
    if s == "":
        return True
    if s.startswith(" ") or s.endswith(" "):
        return True
    if s[0] in _STARTS:
        return True
    if ": " in s or " #" in s or s.endswith(":"):
        return True
    if _has_control(s):
        return True
    if s.lower() in _KEYWORDS:
        return True
    if resolve_plain(s)[0] != "string" or _NUMBER_LOOKALIKE.fullmatch(s):
        return True
    if in_flow_list and _FLOW_SPECIALS.search(s):
        return True
    return False


def double_quoted(s: str) -> str:
    """A string in double quotes: ``\\\\``, ``\\"``, ``\\n``, ``\\r``, ``\\t`` and ``\\uXXXX`` (lower-case hexadecimal) for the other control characters."""
    out = ['"']
    for c in s:
        if c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif is_control(c):
            out.append("\\u%04x" % ord(c))
        else:
            out.append(c)
    out.append('"')
    return "".join(out)


# ---------------------------------------------------------------------------------------------------------------------------------
# Names

def camel_to_snake(name: str) -> str:
    """``expectStatus`` -> ``expect_status``."""
    return re.sub(r"[A-Z]", lambda m: "_" + m.group(0).lower(), name)


def snake_to_camel(name: str) -> str:
    """``expect_status`` -> ``expectStatus``."""
    return re.sub(r"_([a-z0-9])", lambda m: m.group(1).upper(), name)


# ---------------------------------------------------------------------------------------------------------------------------------
# The reader base

Pos = Tuple[int, int]


@dataclass
class YNode:
    kind: str  # scalar | map | seq | alias
    start: Pos
    index: int = 0
    value: str = ""
    style: Optional[str] = None
    tag: Optional[str] = None
    anchor: Optional[str] = None
    items: list = field(default_factory=list)  # seq: [YNode]; map: [(YNode key, YNode value)]
    flow: bool = False

    @property
    def plain(self) -> bool:
        return self.kind == "scalar" and self.style in (None, "")


@dataclass
class YEntry:
    key: str
    key_node: YNode
    value: YNode


def _mark(mark: Any) -> Pos:
    return (mark.line + 1, mark.column + 1)


def _build(yaml: Any, events: Any, first: Any) -> YNode:
    """One node of the event stream: ``first`` is its start event."""
    if isinstance(first, yaml.AliasEvent):
        return YNode("alias", _mark(first.start_mark), first.start_mark.index, anchor=first.anchor)
    if isinstance(first, yaml.ScalarEvent):
        return YNode("scalar", _mark(first.start_mark), first.start_mark.index, first.value, first.style, first.tag, first.anchor)
    if isinstance(first, yaml.SequenceStartEvent):
        node = YNode("seq", _mark(first.start_mark), first.start_mark.index, tag=first.tag, anchor=first.anchor, flow=bool(first.flow_style))
        event = next(events)
        while not isinstance(event, yaml.SequenceEndEvent):
            node.items.append(_build(yaml, events, event))
            event = next(events)
        return node
    if isinstance(first, yaml.MappingStartEvent):
        node = YNode("map", _mark(first.start_mark), first.start_mark.index, tag=first.tag, anchor=first.anchor, flow=bool(first.flow_style))
        event = next(events)
        while not isinstance(event, yaml.MappingEndEvent):
            key = _build(yaml, events, event)
            value = _build(yaml, events, next(events))
            node.items.append((key, value))
            event = next(events)
        return node
    raise yaml.YAMLError("unexpected event")


class YamlTreeReader:
    """The generic half of a definition reader: YAML 1.2 core scalars, positions of every error, anchors, aliases, tags, merge keys and
    duplicate keys refused.  A reader of one document kind extends it and implements :meth:`read_document`."""

    def __init__(self) -> None:
        self.errors: list[dict[str, Any]] = []
        self.text = ""

    def read_document(self, root: YNode) -> Any:  # pragma: no cover - abstract
        raise NotImplementedError

    def read_documents(self, source: str, max_bytes: int) -> list[Any]:
        """Parses ``source`` (at most ``max_bytes``) and calls :meth:`read_document` with the root of each document that is well formed;
        what it answers (not ``None``) is collected."""
        import yaml

        out: list[Any] = []
        if len(source.encode("utf-8")) > max_bytes:
            self.error((1, 1), "too_large", f"a text is at most {max_bytes // 1024} KB")
            return out
        self.text = source[1:] if source.startswith("\ufeff") else source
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
                        value = self._read_root(root)
                        if value is not None:
                            out.append(value)
                    root = None
                elif in_document and not isinstance(event, (yaml.StreamStartEvent, yaml.StreamEndEvent)):
                    root = _build(yaml, events, event)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
            problem = str(getattr(exc, "problem", None) or exc).split("\n")[0]
            self.error(_mark(mark) if mark is not None else (1, 1), "yaml_syntax", problem)
        return out

    def _read_root(self, root: YNode) -> Any:
        if root.kind == "scalar" and root.plain and root.value == "" and root.anchor is None and root.tag is None:
            return None  # an empty document
        before = len(self.errors)
        self.scan(root)
        if len(self.errors) > before:
            return None
        return self.read_document(root)

    # -- errors and positions --------------------------------------------------------------------------------------------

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

    # -- the tree ----------------------------------------------------------------------------------------------------------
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

    def entries(self, node: YNode) -> list[YEntry]:
        out: list[YEntry] = []
        for key, value in node.items:
            if key.kind != "scalar":
                self.error(key.start, "invalid_type", "a key must be text")
                continue
            out.append(YEntry(self.key_text(key), key, value))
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


# ---------------------------------------------------------------------------------------------------------------------------------
# The writer core

class Ordered(dict):
    """A map written in the order it was built (the writer's own structure); a plain ``dict`` is data and is written in the key order
    JavaScript gives an object (whole-number keys first, ascending)."""


def _entries(value: dict) -> list[tuple[str, Any]]:
    keys = list(value.keys()) if isinstance(value, Ordered) else ordered_keys(value)
    return [(k, value[k]) for k in keys]


def _is_scalar(value: Any) -> bool:
    return not isinstance(value, (dict, list))


def yaml_scalar_text(value: Any, in_flow: bool = False) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if is_number(value):
        return js_number_to_string(value) if value == value and abs(value) != float("inf") else "null"
    s = str(value)
    return double_quoted(s) if needs_quotes(s, in_flow) else s


def _key_text(key: str) -> str:
    return double_quoted(key) if needs_quotes(key) else key


def _literal_lines(s: str) -> Optional[tuple[str, list[str]]]:
    """A string with newlines as a literal block's lines, or ``None`` when it has to be double-quoted (rule 6)."""
    if "\n" not in s or s.startswith("\n") or s.endswith("\n\n"):
        return None
    if any(c != "\n" and is_control(c) for c in s):
        return None
    keeps = s.endswith("\n")
    lines = (s[:-1] if keeps else s).split("\n")
    if any(line.startswith(" ") or (line != line.rstrip()) for line in lines):
        return None
    return ("|" if keeps else "|-", lines)


def emit_yaml_map(entries: list[tuple[str, Any]], indent: int, out: list[str]) -> None:
    pad = " " * indent
    for key, value in entries:
        k = _key_text(key)
        if isinstance(value, dict):
            children = _entries(value)
            if not children:
                out.append(f"{pad}{k}: {{}}")
            else:
                out.append(f"{pad}{k}:")
                emit_yaml_map(children, indent + 2, out)
        elif isinstance(value, list):
            if not value:
                out.append(f"{pad}{k}: []")
            elif all(_is_scalar(v) for v in value):
                out.append(f"{pad}{k}: [{', '.join(yaml_scalar_text(v, True) for v in value)}]")
            else:
                out.append(f"{pad}{k}:")
                emit_yaml_seq(value, indent + 2, out)
        elif isinstance(value, str) and _literal_lines(value):
            header, lines = _literal_lines(value)  # type: ignore[misc]
            out.append(f"{pad}{k}: {header}")
            for line in lines:
                out.append("" if line == "" else f"{pad}  {line}")
        else:
            out.append(f"{pad}{k}: {yaml_scalar_text(value)}")


def emit_yaml_seq(items: list[Any], indent: int, out: list[str]) -> None:
    pad = " " * indent
    for item in items:
        if isinstance(item, dict):
            children = _entries(item)
            if not children:
                out.append(f"{pad}- {{}}")
                continue
            lines: list[str] = []
            emit_yaml_map(children, indent + 2, lines)
            lines[0] = f"{pad}- {lines[0][indent + 2:]}"
            out.extend(lines)
        elif isinstance(item, list):
            if not item:
                out.append(f"{pad}- []")
            elif all(_is_scalar(v) for v in item):
                out.append(f"{pad}- [{', '.join(yaml_scalar_text(v, True) for v in item)}]")
            else:
                lines = []
                emit_yaml_seq(item, indent + 2, lines)
                lines[0] = f"{pad}- {lines[0][indent + 2:]}"
                out.extend(lines)
        else:
            out.append(f"{pad}- {yaml_scalar_text(item)}")




def write_yaml_documents(documents: list[Any]) -> str:
    """Several documents as YAML text separated by ``---``; each map is written with its keys in the order given."""
    parts = []
    for doc in documents:
        lines: list[str] = []
        emit_yaml_map(_entries(doc), 0, lines)
        parts.append("\n".join(lines) + "\n")
    return "---\n".join(parts)
