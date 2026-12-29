"""The template renderer of the messaging plugin: ``{{ name }}``, ``{{ a.b }}``, ``{{{ raw }}}``,
``{{#if x}}...{{else}}...{{/if}}``, ``{{#each xs}}...{{ this.y }}...{{/each}}`` and the filters ``number:2``,
``date:'yyyy-MM-dd'``, ``upper`` and ``lower``. No code runs. Same syntax and results as the Node and .NET servers
(the shared vectors file pins them). Only dict keys are read, never attributes or methods."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, List, Optional, Tuple, Union

from .model import MessagingError

MAX_DEPTH = 20
MAX_ITERATIONS = 10_000
MAX_OUTPUT = 1_000_000


class TemplateSyntaxError(Exception):
    """A template that does not compile: ``position`` is the 0-based index of the ``{{`` of the offending tag."""

    def __init__(self, message: str, position: int) -> None:
        super().__init__(f"{message} (at {position})")
        self.message = message
        self.position = position


class TemplateLimitError(ValueError):
    """A render that would run away (too many each-iterations or too much output)."""


@dataclass
class _Text:
    value: str


@dataclass
class _Var:
    path: str
    raw: bool
    filter: Optional[Tuple[str, Union[str, int, None]]] = None


@dataclass
class _If:
    path: str
    yes: List[Any] = field(default_factory=list)
    no: List[Any] = field(default_factory=list)


@dataclass
class _Each:
    path: str
    body: List[Any] = field(default_factory=list)


@dataclass
class Compiled:
    nodes: List[Any]


_FILTERS = {"number", "date", "upper", "lower"}
_PATH = re.compile(r"[A-Za-z_]\w*(\.[A-Za-z_]\w*)*|this(\.[A-Za-z_]\w*)*", re.ASCII)
_BLOCK = re.compile(r"#(\w+)\s+(.+)", re.ASCII | re.DOTALL)
_QUOTED_S = re.compile(r"'(.*)'", re.DOTALL)
_QUOTED_D = re.compile(r'"(.*)"', re.DOTALL)
_INT = re.compile(r"-?\d+", re.ASCII)


def _parse_var(inner: str, raw: bool, pos: int) -> _Var:
    bar = inner.find("|")
    path = (inner if bar < 0 else inner[:bar]).strip()
    if not _PATH.fullmatch(path):
        raise TemplateSyntaxError(f'invalid expression "{path}"', pos)
    if bar < 0:
        return _Var(path, raw)
    spec = inner[bar + 1:].strip()
    colon = spec.find(":")
    name = (spec if colon < 0 else spec[:colon]).strip()
    if name not in _FILTERS:
        raise TemplateSyntaxError(f'unknown filter "{name}"', pos)
    arg: Union[str, int, None] = None
    if colon >= 0:
        a = spec[colon + 1:].strip()
        quoted = _QUOTED_S.fullmatch(a) or _QUOTED_D.fullmatch(a)
        if quoted:
            arg = quoted.group(1)
        elif _INT.fullmatch(a):
            arg = int(a)
        else:
            raise TemplateSyntaxError(f'invalid filter argument "{a}"', pos)
    if name == "number" and (not isinstance(arg, int) or arg < 0 or arg > 20):
        raise TemplateSyntaxError("the number filter needs a number of decimals (0-20)", pos)
    if name == "date" and not isinstance(arg, str):
        raise TemplateSyntaxError("the date filter needs a format, for example date:'yyyy-MM-dd'", pos)
    if name in ("upper", "lower") and arg is not None:
        raise TemplateSyntaxError(f"the {name} filter takes no argument", pos)
    return _Var(path, raw, (name, arg))


def compile_template(source: str) -> Compiled:
    """Compiles a template; raises :class:`TemplateSyntaxError` with the position of the offending tag."""
    root: List[Any] = []
    # frame: [kind, pos, node, parent list, in_else]
    stack: List[list] = []
    current = root
    i = 0
    n = len(source)
    while i < n:
        open_ = source.find("{{", i)
        if open_ < 0:
            if source[i:]:
                current.append(_Text(source[i:]))
            break
        if open_ > i:
            current.append(_Text(source[i:open_]))
        triple = source.startswith("{{{", open_)
        w = 3 if triple else 2
        close = source.find("}}}" if triple else "}}", open_ + w)
        if close < 0:
            raise TemplateSyntaxError("unclosed tag", open_)
        inner = source[open_ + w:close].strip()
        i = close + w
        if not triple and inner.startswith("#"):
            m = _BLOCK.fullmatch(inner)
            kind = m.group(1) if m else None
            if not m or kind not in ("if", "each"):
                raise TemplateSyntaxError(f'unknown block "{inner}"', open_)
            path = m.group(2).strip()
            if not _PATH.fullmatch(path):
                raise TemplateSyntaxError(f'invalid expression "{path}"', open_)
            if len(stack) >= MAX_DEPTH:
                raise TemplateSyntaxError(f"blocks are nested deeper than {MAX_DEPTH}", open_)
            node: Any = _If(path) if kind == "if" else _Each(path)
            current.append(node)
            stack.append([kind, open_, node, current, False])
            current = node.yes if kind == "if" else node.body
        elif not triple and inner == "else":
            top = stack[-1] if stack else None
            if top is None or top[0] != "if" or top[4]:
                raise TemplateSyntaxError("{{else}} outside {{#if}}", open_)
            top[4] = True
            current = top[2].no
        elif not triple and inner.startswith("/"):
            name = inner[1:].strip()
            if not stack:
                raise TemplateSyntaxError(f"unexpected {{{{/{name}}}}}", open_)
            top = stack[-1]
            if top[0] != name:
                raise TemplateSyntaxError(f"{{{{/{name}}}}} closes {{{{#{top[0]}}}}}", open_)
            stack.pop()
            current = top[3]
        else:
            current.append(_parse_var(inner, triple, open_))
    if stack:
        raise TemplateSyntaxError(f"unclosed {{{{#{stack[-1][0]}}}}}", stack[-1][1])
    return Compiled(root)


_ESCAPES = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}
_ESC_RE = re.compile(r"[&<>\"']")


def _escape_html(s: str) -> str:
    return _ESC_RE.sub(lambda m: _ESCAPES[m.group(0)], s)


_MISSING = object()


def _walk(start: Any, parts: List[str], frm: int) -> Any:
    value = start
    for part in parts[frm:]:
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _resolve(path: str, root: Any, scopes: List[Any]) -> Any:
    parts = path.split(".")
    if parts[0] == "this":
        return _walk(scopes[-1], parts, 1) if scopes else None
    # Inside each: the item first (when it is a dict that has the name), then the outer items, then the data
    for item in reversed(scopes):
        if isinstance(item, dict) and parts[0] in item:
            return _walk(item[parts[0]], parts, 1)
    if isinstance(root, dict) and parts[0] in root:
        return _walk(root[parts[0]], parts, 1)
    return None


def _truthy(v: Any) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return not (v == 0 or v != v)
    if isinstance(v, (str, list, tuple)):
        return len(v) > 0
    return True


def _json_default(v: Any) -> Any:
    if isinstance(v, datetime):
        return _iso(v)
    return str(v)


def _iso(d: datetime) -> str:
    d = d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def _stringify(v: Any) -> str:
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if v in (float("inf"), float("-inf")):
            return "Infinity" if v > 0 else "-Infinity"
        if v == int(v) and abs(v) < 1e21:
            return str(int(v))
        return repr(v)
    if isinstance(v, datetime):
        return _iso(v)
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, separators=(",", ":"), ensure_ascii=False, default=_json_default)
    return str(v)


def _format_number(v: Any, decimals: int) -> str:
    n: Optional[Decimal] = None
    try:
        if isinstance(v, bool):
            n = None
        elif isinstance(v, (int, float)):
            n = Decimal(repr(v)) if isinstance(v, float) else Decimal(v)
        elif isinstance(v, str) and v.strip() != "":
            n = Decimal(v.strip())
    except InvalidOperation:
        n = None
    if n is None or not n.is_finite():
        return _stringify(v)
    # Half away from zero, '.' as the separator, no grouping
    q = n.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
    return format(abs(q) if q == 0 else q, "f")


def _format_date(v: Any, fmt: str, time_zone: Optional[str] = None) -> str:
    d: Optional[datetime] = None
    if isinstance(v, datetime):
        d = v
    elif isinstance(v, str):
        s = v.strip()
        try:
            d = datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith(("Z", "z")) else s)
        except ValueError:
            d = None
    elif isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            d = datetime.fromtimestamp(v / 1000, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            d = None
    if d is None:
        return _stringify(v)
    d = d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
    if time_zone and time_zone != "UTC":
        try:
            from zoneinfo import ZoneInfo

            d = d.astimezone(ZoneInfo(time_zone))
        except Exception:  # noqa: BLE001 - an unknown zone is UTC, never an error
            pass
    tokens = {"yyyy": f"{d.year:04d}", "MM": f"{d.month:02d}", "dd": f"{d.day:02d}",
              "HH": f"{d.hour:02d}", "mm": f"{d.minute:02d}", "ss": f"{d.second:02d}"}
    return re.sub(r"yyyy|MM|dd|HH|mm|ss", lambda m: tokens[m.group(0)], fmt)


def _apply_filter(value: Any, flt: Tuple[str, Union[str, int, None]], time_zone: Optional[str] = None) -> str:
    name, arg = flt
    if name == "number":
        return _format_number(value, int(arg or 0))
    if name == "date":
        return _format_date(value, str(arg), time_zone)
    s = _stringify(value)
    return s.upper() if name == "upper" else s.lower()


class _Out:
    def __init__(self) -> None:
        self.parts: List[str] = []
        self.size = 0
        self.iterations = 0
        self.time_zone: Optional[str] = None

    def push(self, s: str) -> None:
        self.size += len(s)
        if self.size > MAX_OUTPUT:
            raise TemplateLimitError(f"the rendered output is larger than {MAX_OUTPUT} characters")
        self.parts.append(s)


def _run(nodes: List[Any], root: Any, scopes: List[Any], html: bool, out: _Out) -> None:
    for node in nodes:
        if isinstance(node, _Text):
            out.push(node.value)
        elif isinstance(node, _Var):
            value = _resolve(node.path, root, scopes)
            if value is None:
                continue
            s = _apply_filter(value, node.filter, out.time_zone) if node.filter else _stringify(value)
            out.push(_escape_html(s) if html and not node.raw else s)
        elif isinstance(node, _If):
            _run(node.yes if _truthy(_resolve(node.path, root, scopes)) else node.no, root, scopes, html, out)
        else:
            items = _resolve(node.path, root, scopes)
            if isinstance(items, list):
                for item in items:
                    out.iterations += 1
                    if out.iterations > MAX_ITERATIONS:
                        raise TemplateLimitError(f"more than {MAX_ITERATIONS} each iterations")
                    _run(node.body, root, scopes + [item], html, out)


def render_compiled(compiled: Compiled, data: Optional[dict], html: bool = False, time_zone: Optional[str] = None) -> str:
    """Renders a compiled template with ``data``; ``html`` escapes ``{{ }}`` output; ``time_zone`` (IANA, default UTC) is the
    zone the ``date`` filter formats in."""
    out = _Out()
    out.time_zone = time_zone
    _run(compiled.nodes, data if data is not None else {}, [], html, out)
    return "".join(out.parts)


def render_template(source: str, data: Optional[dict], html: bool = False, time_zone: Optional[str] = None) -> str:
    return render_compiled(compile_template(source), data, html, time_zone)


def line_column(source: str, position: int) -> Tuple[int, int]:
    """1-based line and column of a 0-based offset."""
    position = max(0, min(position, len(source)))
    before = source[:position]
    line = before.count("\n") + 1
    return line, position - (before.rfind("\n") + 1) + 1


def check_template(source: str, field: str) -> None:
    """Compiles ``source``; a syntax error becomes a 400 :class:`MessagingError` naming ``field``, position, line, column."""
    try:
        compile_template(source)
    except TemplateSyntaxError as err:
        line, column = line_column(source, err.position)
        raise MessagingError(err.message, 400, field, err.position, line, column) from err
