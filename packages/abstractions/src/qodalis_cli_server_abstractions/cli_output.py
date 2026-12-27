"""Server command output v2: blocks, plain formatting, the downgrade to v1 and
the :class:`CliOutput` a processor writes to (``handle_output``).

Blocks are plain ``dict`` objects in their wire form (camelCase keys, optional
fields left out, never ``None``). Spec: web-cli
``docs/superpowers/specs/2026-12-03-server-output-v2-design.md``.
"""

from __future__ import annotations

import abc
import inspect
import json
import math
import re
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Sequence, Union

#: The output version this package writes (``GET /capabilities``'s ``outputVersion``).
OUTPUT_VERSION = 2

Tone = Literal["success", "error", "warning", "info", "muted", "accent"]
IconName = Literal[
    "check", "cross", "warn", "info", "dot", "arrow", "folder", "file", "db", "user",
    "clock", "lock", "key", "plug", "server", "star", "play", "pause", "stop", "refresh",
]
ColumnType = Literal[
    "text", "status", "number", "bytes", "duration", "datetime", "bool", "link", "code", "tags",
]
CalloutTone = Literal["tip", "info", "warning", "danger", "success"]
PromptKind = Literal["confirm", "select", "multiselect", "input", "password"]

#: A block in its wire form, e.g. ``{"type": "heading", "text": "Jobs", "level": 2}``.
CliOutputBlock = dict[str, Any]

_RIGHT_ALIGNED = {"number", "bytes", "duration"}
_BYTE_UNITS = ("B", "KB", "MB", "GB", "TB")
_CALLOUT_STYLES = {"tip": "info", "info": "info", "warning": "warning", "danger": "error", "success": "success"}


# ---------------------------------------------------------------------------
# Plain formatting (spec section 2, "Typed columns")
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def json_number(value: int | float) -> str:
    """A number as JavaScript's ``String(n)`` / ``JSON.stringify`` writes it:
    ``42`` (also for ``42.0``), ``1234.5``, ``1e+21``, ``1e-7``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if math.isnan(value) or math.isinf(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if "e" in text:
        mantissa, exponent = text.split("e")
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        sign = "-" if exponent.startswith("-") else "+"
        return f"{mantissa}e{sign}{exponent.lstrip('+-').lstrip('0') or '0'}"
    return text


def js_string(value: Any) -> str:
    """``String(value)`` as JavaScript writes it (the fallback for a cell of
    the wrong type)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if _is_number(value):
        return json_number(value)
    if isinstance(value, (list, tuple)):
        return ",".join("" if v is None else js_string(v) for v in value)
    if isinstance(value, Mapping):
        return "[object Object]"
    return str(value)


def format_bytes(value: int | float) -> str:
    """``512 B``, ``1.0 KB``, ``1.5 MB`` (base 1024, one decimal truncated)."""
    if value < 1024:
        return f"{json_number(value)} B"
    size = float(value)
    unit = 0
    while size >= 1024 and unit < len(_BYTE_UNITS) - 1:
        size /= 1024
        unit += 1
    tenths = math.floor(size * 10)
    return f"{tenths // 10}.{tenths % 10} {_BYTE_UNITS[unit]}"


def format_duration(ms: int | float) -> str:
    """``250 ms``, ``1.5 s``, ``12 s``, ``5m 3s``, ``2h 5m``, ``3d 4h``."""
    if ms < 1000:
        return f"{math.floor(ms)} ms"
    if ms < 60_000:
        tenths = math.floor(ms / 100)
        return f"{tenths // 10} s" if tenths % 10 == 0 else f"{tenths // 10}.{tenths % 10} s"
    if ms < 3_600_000:
        return f"{math.floor(ms / 60_000)}m {math.floor((ms % 60_000) / 1000)}s"
    if ms < 86_400_000:
        return f"{math.floor(ms / 3_600_000)}h {math.floor((ms % 3_600_000) / 60_000)}m"
    return f"{math.floor(ms / 86_400_000)}d {math.floor((ms % 86_400_000) / 3_600_000)}h"


def format_cell(type: str | None, value: Any) -> str:
    """A raw cell value of a typed column (or a typed key-value entry) as
    plain text: what a v1 client and MCP see. ``None`` is an empty cell; a
    value of the wrong JSON type is written as ``String(value)``."""
    if value is None:
        return ""
    if type in ("number",) and _is_number(value):
        return json_number(value)
    if type == "bytes" and _is_number(value):
        return format_bytes(value)
    if type == "duration" and _is_number(value):
        return format_duration(value)
    if type == "bool" and isinstance(value, bool):
        return "yes" if value else "no"
    if type == "link":
        if isinstance(value, Mapping) and isinstance(value.get("url"), str):
            text = value.get("text")
            return f"{text} ({value['url']})" if isinstance(text, str) and text else value["url"]
        return js_string(value)
    if type == "tags" and isinstance(value, (list, tuple)):
        return ", ".join(js_string(v) for v in value)
    return js_string(value)


# ---------------------------------------------------------------------------
# Downgrade to v1 (spec section 5)
# ---------------------------------------------------------------------------


def _text(value: str, style: str | None = None) -> CliOutputBlock:
    block: CliOutputBlock = {"type": "text", "value": value}
    if style:
        block["style"] = style
    return block


def _tree_lines(nodes: Iterable[Mapping[str, Any]], depth: int, lines: list[str]) -> None:
    for node in nodes or []:
        lines.append("  " * depth + js_string(node.get("label")))
        _tree_lines(node.get("children") or [], depth + 1, lines)


def downgrade_output(block: Mapping[str, Any]) -> list[CliOutputBlock]:
    """The v1 blocks for one block (``[]`` for a block a v1 client does not
    show, such as a running ``progress``). v1 blocks come back without their
    ``id``; the id rules (first version only) are :class:`CliV1Sequencer`'s."""
    kind = block.get("type")
    if kind == "text":
        return [_text(js_string(block.get("value")), block.get("style"))]
    if kind == "table":
        columns = block.get("columns")
        rows = block.get("rows") or []
        if isinstance(columns, list) and columns:
            types = [c.get("type") if isinstance(c, Mapping) else None for c in columns]
            plain_rows = [
                [format_cell(t, row[i] if isinstance(row, (list, tuple)) and i < len(row) else None)
                 for i, t in enumerate(types)]
                for row in rows
            ]
            headers = [js_string(c.get("title")) if isinstance(c, Mapping) else "" for c in columns]
        else:
            plain_rows = [list(row) for row in rows]
            headers = list(block.get("headers") or [])
        table: CliOutputBlock = {"type": "table", "headers": headers, "rows": plain_rows}
        if block.get("page") is not None:
            table["page"] = block["page"]
        return [table]
    if kind == "list":
        result: CliOutputBlock = {"type": "list", "items": list(block.get("items") or [])}
        if block.get("ordered") is not None:
            result["ordered"] = block["ordered"]
        return [result]
    if kind == "json":
        return [{"type": "json", "value": block.get("value")}]
    if kind == "key-value":
        entries = []
        for entry in block.get("entries") or []:
            value = entry.get("value")
            plain = format_cell(entry["type"], value) if entry.get("type") else js_string(value)
            entries.append({"key": js_string(entry.get("key")), "value": plain})
        return [{"type": "key-value", "entries": entries}]
    if kind == "heading":
        return [_text(js_string(block.get("text")))]
    if kind == "panel":
        out: list[CliOutputBlock] = []
        if block.get("title"):
            out.append(_text(js_string(block["title"])))
        for inner in block.get("blocks") or []:
            out.extend(downgrade_output(inner))
        return out
    if kind == "badges":
        return [_text(" · ".join(js_string(i.get("label")) for i in block.get("items") or []))]
    if kind == "tree":
        lines: list[str] = []
        _tree_lines(block.get("nodes") or [], 0, lines)
        return [_text("\n".join(lines))]
    if kind == "progress":
        if block.get("done") is True and block.get("label"):
            return [_text(js_string(block["label"]), "error" if block.get("tone") == "error" else "success")]
        return []
    if kind in ("code", "diff"):
        value = js_string(block.get("value"))
        return [_text(f"{block['title']}\n{value}" if block.get("title") else value)]
    if kind == "chart":
        unit = js_string(block.get("unit")) if block.get("unit") else ""
        if block.get("kind") == "bar":
            return [{
                "type": "key-value",
                "entries": [
                    {"key": js_string(i.get("label")), "value": js_string(i.get("value")) + unit}
                    for i in block.get("items") or []
                ],
            }]
        prefix = f"{block['title']}: " if block.get("title") else ""
        return [_text(prefix + ", ".join(js_string(v) + unit for v in block.get("values") or []))]
    if kind == "callout":
        value = js_string(block.get("value"))
        text = f"{block['title']}: {value}" if block.get("title") else value
        return [_text(text, _CALLOUT_STYLES.get(str(block.get("tone")), "info"))]
    if kind == "link":
        url = js_string(block.get("url"))
        return [_text(f"{block['text']}: {url}" if block.get("text") else url)]
    if kind == "actions":
        return [{
            "type": "list",
            "items": [f"{js_string(i.get('label'))}: {js_string(i.get('command'))}" for i in block.get("items") or []],
        }]
    if kind == "session":
        return [_text(f"Interactive session: {js_string(block['title'])}" if block.get("title") else "Interactive session")]
    return []


class CliV1Sequencer:
    """Applies the id rules for a v1 client to blocks written in order: only
    the first version of an id is sent, ``progress`` only once ``done``."""

    def __init__(self) -> None:
        self._seen: set[str] = set()

    def push(self, block: Mapping[str, Any]) -> list[CliOutputBlock]:
        block_id = block.get("id")
        if isinstance(block_id, str):
            if block_id in self._seen:
                return []
            if block.get("type") == "progress" and block.get("done") is not True:
                return []
            self._seen.add(block_id)
        return downgrade_output(block)


def downgrade_sequence(blocks: Iterable[Mapping[str, Any]]) -> list[CliOutputBlock]:
    """What a v1 client receives for v2 blocks written in this order."""
    sequencer = CliV1Sequencer()
    return [v1 for block in blocks for v1 in sequencer.push(block)]


def collect_blocks(blocks: Iterable[Mapping[str, Any]]) -> list[CliOutputBlock]:
    """The blocks of a non-streamed response: the last version of each id, at
    the position of the first."""
    out: list[CliOutputBlock] = []
    index: dict[str, int] = {}
    for block in blocks:
        block_id = block.get("id")
        if isinstance(block_id, str) and block_id in index:
            out[index[block_id]] = dict(block)
            continue
        if isinstance(block_id, str):
            index[block_id] = len(out)
        out.append(dict(block))
    return out


def limit_table_rows(block: CliOutputBlock, max_rows: int) -> CliOutputBlock:
    """A table without a page longer than ``max_rows`` cut to its first rows
    (``rowCommands`` too), with a page marked truncated; other blocks as they are."""
    if max_rows <= 0 or block.get("type") != "table" or block.get("page") is not None:
        return block
    rows = block.get("rows") or []
    if len(rows) <= max_rows:
        return block
    limited = {
        **block,
        "rows": rows[:max_rows],
        "page": {"skip": 0, "take": max_rows, "total": len(rows), "hasMore": True, "truncated": True},
    }
    if isinstance(block.get("rowCommands"), list):
        limited["rowCommands"] = block["rowCommands"][:max_rows]
    return limited


def describe_page(page: Mapping[str, Any], row_count: int) -> str:
    """The line under a paged table: which rows these are (1-based), and the
    ``skip`` for the next ones."""
    total = page.get("total")
    of_total = f" of {total}" if total is not None else ""
    skip = int(page.get("skip") or 0)
    if page.get("truncated") is True:
        return (
            f"(first {row_count}{of_total} rows; "
            "the command does not page, narrow it down to see the rest)"
        )
    if row_count == 0:
        return f"(no rows at skip={skip}{of_total})"
    next_text = f"; next: skip={skip + row_count}" if page.get("hasMore") else ""
    return f"(rows {skip + 1}-{skip + row_count}{of_total}{next_text})"


def render_plain_text(blocks: Iterable[Mapping[str, Any]]) -> str:
    """v1 blocks as plain text (the text method derived from the output
    method, MCP): text as is, tables as ``a | b`` lines, lists one item per
    line, json pretty-printed, key-value as ``key: value``."""
    lines: list[str] = []
    for out in blocks:
        kind = out.get("type")
        if kind == "text":
            lines.append(js_string(out.get("value")))
        elif kind == "table":
            lines.append(" | ".join(js_string(h) for h in out.get("headers") or []))
            rows = out.get("rows") or []
            lines.extend(" | ".join(js_string(c) for c in row) for row in rows)
            if isinstance(out.get("page"), Mapping):
                lines.append(describe_page(out["page"], len(rows)))
        elif kind == "list":
            lines.extend(js_string(item) for item in out.get("items") or [])
        elif kind == "json":
            lines.append(json.dumps(out.get("value"), indent=2, ensure_ascii=False, default=str))
        elif kind == "key-value":
            lines.extend(f"{e.get('key')}: {e.get('value')}" for e in out.get("entries") or [])
        else:
            lines.append(json.dumps(out, ensure_ascii=False, default=str))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Helpers: columns, spans, icons
# ---------------------------------------------------------------------------


def _compact(**fields: Any) -> dict[str, Any]:
    return {k: v for k, v in fields.items() if v is not None}


def camel_case_key(title: str) -> str:
    """A column title as a row key: ``'Last run'`` -> ``lastRun``."""
    words = [w for w in re.split(r"[^0-9A-Za-z]+", title) if w]
    if not words:
        return ""
    return words[0].lower() + "".join(w[0].upper() + w[1:].lower() for w in words[1:])


class _ColumnHelpers:
    """``col.text('Name')``, ``col.status('State', {'running': 'success'})``, ...
    Without a key, the key is the title in camelCase."""

    @staticmethod
    def _make(type: str, title: str, key: str | None, align: str | None = None,
              tones: Mapping[str, str] | None = None) -> dict[str, Any]:
        column: dict[str, Any] = {"key": key or camel_case_key(title), "title": title, "type": type}
        if align:
            column["align"] = align
        if tones is not None:
            column["tones"] = dict(tones)
        return column

    def text(self, title: str, key: str | None = None, *, align: str | None = None) -> dict[str, Any]:
        return self._make("text", title, key, align)

    def status(self, title: str, tones: Mapping[str, str] | None = None, key: str | None = None) -> dict[str, Any]:
        return self._make("status", title, key, tones=tones or {})

    def number(self, title: str, key: str | None = None, *, align: str | None = None) -> dict[str, Any]:
        return self._make("number", title, key, align)

    def bytes(self, title: str, key: str | None = None, *, align: str | None = None) -> dict[str, Any]:
        return self._make("bytes", title, key, align)

    def duration(self, title: str, key: str | None = None, *, align: str | None = None) -> dict[str, Any]:
        return self._make("duration", title, key, align)

    def datetime(self, title: str, key: str | None = None) -> dict[str, Any]:
        return self._make("datetime", title, key)

    def bool(self, title: str, key: str | None = None) -> dict[str, Any]:
        return self._make("bool", title, key)

    def link(self, title: str, key: str | None = None) -> dict[str, Any]:
        return self._make("link", title, key)

    def code(self, title: str, key: str | None = None) -> dict[str, Any]:
        return self._make("code", title, key)

    def tags(self, title: str, key: str | None = None) -> dict[str, Any]:
        return self._make("tags", title, key)


#: Typed column helpers: ``col.bytes('Size')``.
col = _ColumnHelpers()


def span(
    text: str,
    *,
    tone: str | None = None,
    bold: bool | None = None,
    dim: bool | None = None,
    italic: bool | None = None,
    underline: bool | None = None,
    code: bool | None = None,
    link: str | None = None,
    command: str | None = None,
    icon: str | None = None,
) -> dict[str, Any]:
    """An inline rich-text span (fields not set are left out)."""
    return {"text": text, **_compact(tone=tone, bold=bold, dim=dim, italic=italic, underline=underline,
                                     code=code, link=link, command=command, icon=icon)}


def icon(name: str, tone: str | None = None) -> dict[str, Any]:
    """A span holding only an icon: ``out.rich([icon('check'), span(' done')])``."""
    return {"text": "", "icon": name, **_compact(tone=tone)}


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


class CliPromptUnavailableError(Exception):
    """Raised by a prompt that cannot be asked (not interactive) and has no
    default. Uncaught, it ends the command with exit code 1 and this text."""

    def __init__(self, message: str, flag: str | None = None) -> None:
        self.prompt_message = message
        self.flag = flag
        text = f"This command needs an answer ({message}). Run it in an interactive terminal"
        if flag:
            text += f", or pass --{flag}"
        super().__init__(text)


class CliSessionUnavailableError(Exception):
    """Raised by :meth:`CliOutput.session` when the request cannot open an
    interactive session (an older client, ``/execute`` from a script, MCP, a
    job). Uncaught, it ends the command with exit code 1 and this text."""

    def __init__(self, title: str | None = None) -> None:
        self.title = title
        suffix = f" ({title})" if title else ""
        super().__init__(
            f"This command opens an interactive session{suffix}. Run it in a web CLI terminal, version 2.12 or newer"
        )


#: Asks one prompt (its wire form without ``streamId``) and returns
#: ``{"value": ...}`` or ``{"cancelled": True}`` (cancelled, timed out, aborted).
CliPromptHandler = Callable[[dict[str, Any]], Awaitable[Mapping[str, Any]]]

_UNSET: Any = object()


def _flag_set(args: Mapping[str, Any] | None, flag: str | None) -> bool:
    if not flag or not args:
        return False
    value = args.get(flag)
    return value is True or value == "true"


def _options(options: Sequence[Any]) -> list[dict[str, str]]:
    result = []
    for option in options:
        if isinstance(option, Mapping):
            label = js_string(option.get("label", option.get("value")))
            result.append({"label": label, "value": js_string(option.get("value", label))})
        else:
            result.append({"label": js_string(option), "value": js_string(option)})
    return result


# ---------------------------------------------------------------------------
# CliOutput
# ---------------------------------------------------------------------------


class CliProgress:
    """A live progress block (``out.progress(...)``)."""

    def __init__(self, output: CliOutput, block_id: str, label: str | None, total: int | float | None,
                 value: int | float | None = None) -> None:
        self._output = output
        self.id = block_id
        self._label = label
        self._total = total
        self._value = value
        self._ended = False

    def _send(self, done: bool = False, tone: str | None = None) -> None:
        self._output.emit(_compact(type="progress", id=self.id, label=self._label, value=self._value,
                                   total=self._total, done=True if done else None, tone=tone))

    def update(self, value: int | float, label: str | None = None) -> None:
        """Moves the bar to ``value`` (of ``total``), optionally with a new label."""
        if self._ended:
            return
        self._value = value
        if label is not None:
            self._label = label
        self._send()

    def done(self, label: str | None = None) -> None:
        """Ends the progress (a v1 client sees the label as a success text)."""
        self._end(label, None)

    def fail(self, label: str | None = None) -> None:
        """Ends the progress as failed (a v1 client sees the label as an error text)."""
        self._end(label, "error")

    def _end(self, label: str | None, tone: str | None) -> None:
        if self._ended:
            return
        self._ended = True
        if label is not None:
            self._label = label
        if tone is None and self._total is not None:
            self._value = self._total
        self._send(done=True, tone=tone)


class CliOutput(abc.ABC):
    """What ``handle_output(command, out)`` writes to.

    Each block is sent when it is written on ``/execute/stream`` and collected
    on the other paths. With ``version`` 1 the output applies the downgrade
    itself, so a command is written once for every client.
    """

    def __init__(
        self,
        version: int = OUTPUT_VERSION,
        interactive: bool = False,
        args: Mapping[str, Any] | None = None,
        prompt_handler: CliPromptHandler | None = None,
        max_table_rows: int = 0,
        sessions: bool = False,
    ) -> None:
        self.version = 2 if version >= 2 else 1
        #: Whether the client can open interactive sessions (see :meth:`session`).
        self.sessions = sessions is True
        self.interactive = bool(interactive and prompt_handler is not None)
        self._args = dict(args or {})
        self._prompt_handler = prompt_handler if self.interactive else None
        self._max_table_rows = max_table_rows
        self._v1 = CliV1Sequencer()
        self._progress_count = 0
        self._prompt_count = 0

    # -- sending ------------------------------------------------------------

    @abc.abstractmethod
    def _deliver(self, block: CliOutputBlock) -> None:
        """Sends or stores one block in the form the client gets."""

    def emit(self, block: Mapping[str, Any]) -> None:
        """Sends a raw block (any type, v1 or v2)."""
        written = limit_table_rows(dict(block), self._max_table_rows)
        if self.version >= 2:
            self._deliver(written)
            return
        for v1 in self._v1.push(written):
            self._deliver(v1)

    def update(self, block_id: str, block: Mapping[str, Any]) -> None:
        """Re-sends a block under ``block_id``: it replaces the earlier one."""
        rest = {k: v for k, v in block.items() if k not in ("type", "id")}
        self.emit({"type": block.get("type"), "id": block_id, **rest})

    # -- text ---------------------------------------------------------------

    def text(self, value: str, style: str | None = None) -> None:
        self.emit(_text(value, style))

    def rich(self, spans: Sequence[Mapping[str, Any]], *, style: str | None = None, id: str | None = None) -> None:
        """Text made of spans; ``value`` is their texts joined."""
        span_list = [dict(s) for s in spans]
        block: CliOutputBlock = {"type": "text"}
        if id:
            block["id"] = id
        block.update(_text("".join(js_string(s.get("text")) for s in span_list), style))
        block["spans"] = span_list
        self.emit(block)

    def success(self, value: str) -> None:
        self.text(value, "success")

    def error(self, value: str) -> None:
        self.text(value, "error")

    def info(self, value: str) -> None:
        self.text(value, "info")

    def warning(self, value: str) -> None:
        self.text(value, "warning")

    # -- blocks -------------------------------------------------------------

    def heading(self, text: str, *, level: int | None = None, icon: str | None = None) -> None:
        self.emit(_compact(type="heading", text=text, level=level, icon=icon))

    def table(
        self,
        rows: Sequence[Mapping[str, Any] | Sequence[Any]],
        columns: Sequence[Mapping[str, Any]],
        *,
        page: Any = None,
        total: int | None = None,
        has_more: bool | None = None,
        row_command: Callable[[Any], str | None] | Sequence[str | None] | None = None,
        interactive: bool | None = None,
        id: str | None = None,
    ) -> None:
        """A typed table. ``rows`` are mappings (cells read by column ``key``)
        or sequences; ``page`` is a ``CliPageRequest`` (or ``{skip, take}``) for
        a paged list, with ``total`` / ``has_more`` as ``write_paged_table``."""
        cols = [
            _compact(key=c.get("key") or camel_case_key(js_string(c.get("title"))), title=c.get("title"),
                     type=c.get("type"), align=c.get("align"),
                     tones=dict(c["tones"]) if c.get("tones") is not None else None)
            for c in columns
        ]
        raw_rows: list[list[Any]] = [
            [row.get(c["key"]) for c in cols] if isinstance(row, Mapping) else [*row] for row in rows
        ]
        block: CliOutputBlock = {"type": "table"}
        if id:
            block["id"] = id
        block["headers"] = [js_string(c.get("title")) for c in cols]
        block["rows"] = raw_rows
        if page is not None:
            skip = page["skip"] if isinstance(page, Mapping) else page.skip
            take = page["take"] if isinstance(page, Mapping) else page.take
            if has_more is None:
                has_more = total is not None and skip + len(raw_rows) < total
            block["page"] = _compact(skip=skip, take=take, total=total, hasMore=bool(has_more))
        block["columns"] = cols
        if row_command is not None:
            commands: list[str | None] = []
            for i, row in enumerate(rows):
                if callable(row_command):
                    command = row_command(row)
                else:
                    command = row_command[i] if i < len(row_command) else None
                commands.append(command)
            block["rowCommands"] = commands
        if interactive:
            block["interactive"] = True
        self.emit(block)

    def list(self, items: Sequence[str], ordered: bool = False) -> None:
        block: CliOutputBlock = {"type": "list", "items": [js_string(i) for i in items]}
        if ordered:
            block["ordered"] = True
        self.emit(block)

    def json(self, value: Any) -> None:
        self.emit({"type": "json", "value": value})

    def key_value(self, entries: Mapping[str, Any] | Sequence[Any]) -> None:
        """Entries as a mapping (``{"Uptime": {"value": 7500000, "type":
        "duration"}, "Version": "1.0.0"}``) or a sequence of ``(key, value)``
        pairs or ``{key, value, type?, tones?}`` mappings."""
        pairs: list[tuple[str, Any]]
        if isinstance(entries, Mapping):
            pairs = list(entries.items())
        else:
            pairs = []
            for entry in entries:
                if isinstance(entry, Mapping):
                    pairs.append((entry["key"], {k: v for k, v in entry.items() if k != "key"}))
                else:
                    pairs.append((entry[0], entry[1]))
        out = []
        for key, value in pairs:
            item: dict[str, Any] = {"key": js_string(key)}
            if isinstance(value, Mapping) and "value" in value:
                item["value"] = value["value"]
                if value.get("type"):
                    item["type"] = value["type"]
                    if value.get("tones") is not None:
                        item["tones"] = dict(value["tones"])
                else:
                    item["value"] = js_string(value["value"])
            else:
                item["value"] = js_string(value)
            out.append(item)
        self.emit({"type": "key-value", "entries": out})

    def panel(self, title: str | None, build: Callable[[CliOutput], Any], *, tone: str | None = None) -> None:
        """A titled box: ``build(inner)`` writes the blocks inside it."""
        inner = CliCollectingOutput(version=OUTPUT_VERSION)
        result = build(inner)
        if inspect.isawaitable(result):
            raise TypeError("panel(): build must be synchronous")
        blocks = [b for b in inner.blocks if b.get("type") != "panel"]
        self.emit(_compact(type="panel", title=title, tone=tone, blocks=blocks))

    def badges(self, items: Sequence[Mapping[str, Any] | str]) -> None:
        self.emit({"type": "badges", "items": [
            {"label": i} if isinstance(i, str) else dict(i) for i in items
        ]})

    def tree(self, nodes: Sequence[Mapping[str, Any]]) -> None:
        self.emit({"type": "tree", "nodes": [dict(n) for n in nodes]})

    def code(self, value: str, *, language: str | None = None, title: str | None = None) -> None:
        self.emit(_compact(type="code", value=value, language=language, title=title))

    def diff(self, value: str, *, title: str | None = None) -> None:
        self.emit(_compact(type="diff", value=value, title=title))

    def sparkline(self, values: Sequence[int | float], *, title: str | None = None, unit: str | None = None) -> None:
        self.emit(_compact(type="chart", kind="sparkline", title=title, unit=unit, values=list(values)))

    def bar(self, items: Sequence[Mapping[str, Any]], *, title: str | None = None, unit: str | None = None) -> None:
        self.emit(_compact(type="chart", kind="bar", title=title, unit=unit, items=[dict(i) for i in items]))

    def callout(self, tone: str, value: str, *, title: str | None = None,
                spans: Sequence[Mapping[str, Any]] | None = None) -> None:
        self.emit(_compact(type="callout", tone=tone, title=title, value=value,
                           spans=[dict(s) for s in spans] if spans else None))

    def link(self, url: str, text: str | None = None) -> None:
        self.emit(_compact(type="link", text=text, url=url))

    def session(self, path: str, params: Mapping[str, str] | None = None, title: str | None = None) -> None:
        """Asks the client to open an interactive session on one of this
        server's WebSockets (``path`` starts with ``/ws/``; ``params`` are added
        to its query) once the blocks before it are shown. Write it last and
        return 0. Raises :class:`CliSessionUnavailableError` when
        :attr:`sessions` is false."""
        if not self.sessions:
            raise CliSessionUnavailableError(title)
        self.emit(_compact(type="session", path=path, params=dict(params) if params else None, title=title))

    def actions(self, items: Sequence[Mapping[str, Any]]) -> None:
        """Follow-up commands: ``[{"label": "Restart", "command": "admin restart"}]``."""
        self.emit({"type": "actions", "items": [dict(i) for i in items]})

    # -- live ---------------------------------------------------------------

    def progress(self, label: str | None = None, *, total: int | float | None = None,
                 value: int | float | None = None, id: str | None = None) -> CliProgress:
        """Starts a progress (a spinner, or a bar with ``total``); ids default
        to ``progress-1``, ``progress-2``, ..."""
        self._progress_count += 1
        handle = CliProgress(self, id or f"progress-{self._progress_count}", label, total, value)
        handle._send()
        return handle

    # -- prompts ------------------------------------------------------------

    async def _ask(self, kind: str, message: str, default: Any, flag: str | None,
                   **extra: Any) -> tuple[bool, Any]:
        """(answered, value): asks when interactive, else the default or
        :class:`CliPromptUnavailableError`."""
        if self._prompt_handler is not None:
            self._prompt_count += 1
            prompt = {"id": f"p{self._prompt_count}", "kind": kind, "message": message}
            if default is not _UNSET and default is not None:
                prompt["default"] = default
            prompt.update(_compact(**extra))
            answer = await self._prompt_handler(prompt)
            if not answer or answer.get("cancelled") or "value" not in answer:
                return False, None
            return True, answer.get("value")
        if default is not _UNSET and default is not None:
            return True, default
        raise CliPromptUnavailableError(message, flag)

    async def confirm(self, message: str, *, default: bool | None = None, flag: str | None = "yes") -> bool:
        """``True`` without asking when the command line has ``--<flag>``;
        ``False`` when cancelled or timed out."""
        if _flag_set(self._args, flag):
            return True
        answered, value = await self._ask("confirm", message, default if default is not None else _UNSET, flag)
        return answered and value is True

    async def select(self, message: str, options: Sequence[Any], *, default: str | None = None) -> str | None:
        answered, value = await self._ask("select", message, default if default is not None else _UNSET, None,
                                          options=_options(options))
        return value if answered and isinstance(value, str) else None

    async def multi_select(self, message: str, options: Sequence[Any], *,
                           default: Sequence[str] | None = None) -> list[str] | None:
        answered, value = await self._ask("multiselect", message,
                                          list(default) if default is not None else _UNSET, None,
                                          options=_options(options))
        if not answered or not isinstance(value, (list, tuple)):
            return None
        return [v for v in value if isinstance(v, str)]

    async def input(self, message: str, *, default: str | None = None, placeholder: str | None = None) -> str | None:
        answered, value = await self._ask("input", message, default if default is not None else _UNSET, None,
                                          placeholder=placeholder)
        return value if answered and isinstance(value, str) else None

    async def password(self, message: str) -> str | None:
        answered, value = await self._ask("password", message, _UNSET, None)
        return value if answered and isinstance(value, str) else None


class CliCollectingOutput(CliOutput):
    """Collects the blocks (``/execute``, MCP, jobs): the last version of each
    id, at the position of the first."""

    def __init__(self, version: int = OUTPUT_VERSION, interactive: bool = False,
                 args: Mapping[str, Any] | None = None, max_table_rows: int = 0,
                 sessions: bool = False) -> None:
        super().__init__(version, False, args, None, max_table_rows, sessions)
        self._blocks: list[CliOutputBlock] = []
        self._index: dict[str, int] = {}

    def _deliver(self, block: CliOutputBlock) -> None:
        block_id = block.get("id")
        if isinstance(block_id, str):
            if block_id in self._index:
                self._blocks[self._index[block_id]] = block
                return
            self._index[block_id] = len(self._blocks)
        self._blocks.append(block)

    @property
    def blocks(self) -> list[CliOutputBlock]:
        """The blocks written so far, in the form the client gets."""
        return list(self._blocks)


class CliStreamingOutput(CliOutput):
    """Sends each block as it is written (``/execute/stream``)."""

    def __init__(self, send: Callable[[CliOutputBlock], None], version: int = OUTPUT_VERSION,
                 interactive: bool = False, args: Mapping[str, Any] | None = None,
                 prompt_handler: CliPromptHandler | None = None, max_table_rows: int = 0,
                 sessions: bool = False) -> None:
        super().__init__(version, interactive, args, prompt_handler, max_table_rows, sessions)
        self._send = send

    def _deliver(self, block: CliOutputBlock) -> None:
        self._send(block)


# ---------------------------------------------------------------------------
# The processor method
# ---------------------------------------------------------------------------


class ICliOutputCommandProcessor(abc.ABC):
    """Optional interface for processors that write output v2 blocks.
    ``handle_output`` comes first on every path (output, stream, structured,
    text); returning ``None`` means exit code 0.  A processor may declare a third
    parameter ``cancellation_event`` (an ``asyncio.Event``): the server sets it when
    the caller goes away."""

    @abc.abstractmethod
    async def handle_output(self, command: Any, out: CliOutput) -> Union[int, None]:
        ...


def has_output_method(processor: object) -> bool:
    """Whether ``processor`` writes its output with ``handle_output``."""
    return callable(getattr(processor, "handle_output", None))


def _takes_cancellation(handler: Any) -> bool:
    """Whether ``handle_output`` declares the ``cancellation_event`` parameter (``handle_output(command, out,
    cancellation_event=None)``): the event the server sets when the caller goes away or cancels."""
    try:
        return "cancellation_event" in inspect.signature(handler).parameters
    except (TypeError, ValueError):
        return False


async def run_output_method(processor: Any, command: Any, out: CliOutput, cancellation_event: Any = None) -> int:
    """Runs ``handle_output``: its exit code (``None`` = 0).  A processor that declares ``cancellation_event`` is given the
    event the server sets when the caller goes away (the other processors are called as before)."""
    handler = processor.handle_output
    if cancellation_event is not None and _takes_cancellation(handler):
        code = await handler(command, out, cancellation_event)
    else:
        code = await handler(command, out)
    return 0 if code is None else int(code)
