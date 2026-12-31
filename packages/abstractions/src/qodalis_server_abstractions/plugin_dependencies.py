"""Plugin dependencies: what a server plugin needs from the others (the same contract on Node, Python and .NET).

A plugin declares four fields, on its entry module's ``plugin`` (:class:`QdPluginEntryInfo`) and/or in the
``qodalis`` block of its package metadata (a field present on the entry wins)::

    plugin = QdPluginEntryInfo(
        id="store", package="qodalis-server-plugin-store",
        requires={"contacts": ">=1.2", "users": "before:*"},
        optional={"search": "*"},
        requires_capability=["messaging.email"],
        provides=["store"],
    )

- ``requires``: hard; the plugin does not load without them. ``before:<range>`` (or
  ``{"range": "*", "order": "before"}``) when the plugin extends the other one and loads before it (users-postgres
  gives users its stores).
- ``optional``: loaded first when present and compatible; never blocks.
- ``requires_capability`` (``requiresCapability`` in JSON): hard; any plugin that ``provides`` it satisfies it.
- ``provides``: capabilities; a plugin always provides its own id.

This module is pure (no I/O, no dependency): versions, ranges, declarations and the resolution of the load order,
ported 1:1 from the Node server's ``plugin-dependencies.ts``.  Dependency states are plain dicts with the JSON keys of
the wire (``kind``, ``id``, ``range``, ``order``, ``status``, ``version``, ``providedBy``, ``message``).  The shared test
vectors (``plugin-dependencies-vectors.json``) check all three servers.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

# ------------------------------------------------------------------------ versions

#: A plugin id or a capability: ``users``, ``data-explorer-postgres``, ``messaging.email``.
QD_PLUGIN_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.ASCII)


def is_valid_plugin_id(value: Any) -> bool:
    """True for a plugin id or capability name."""
    return isinstance(value, str) and QD_PLUGIN_ID_PATTERN.fullmatch(value) is not None


@dataclass(frozen=True)
class QdPluginVersion:
    """A version's parts: ``1.0.0-beta.35`` -> ``(1, 0, 0)`` and ``("beta", "35")``."""

    release: tuple[int, int, int]
    prerelease: tuple[str, ...] = ()


_PRERELEASE_WORDS = {"a": "alpha", "b": "beta", "rc": "rc"}
_LEADING_V = re.compile(r"[vV]\d", re.ASCII)
_PYTHON_VERSION = re.compile(r"(\d+(?:\.\d+)*)(a|b|rc)(\d+)", re.ASCII)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?", re.ASCII)
_DIGITS = re.compile(r"\d+", re.ASCII)


def normalize_plugin_version(version: Any) -> str:
    """A version as every platform writes it, in npm's form: Python's ``1.0.0b35`` -> ``1.0.0-beta.35`` (``a``
    alpha, ``b`` beta, ``rc`` rc), a leading ``v`` dropped, build metadata (``+…``) dropped.  Anything else is
    returned trimmed."""
    v = ("" if version is None else str(version)).strip()
    if _LEADING_V.match(v):
        v = v[1:]
    plus = v.find("+")
    if plus >= 0:
        v = v[:plus]
    python = _PYTHON_VERSION.fullmatch(v)
    if python:
        v = f"{python.group(1)}-{_PRERELEASE_WORDS[python.group(2)]}.{python.group(3)}"
    return v


def parse_plugin_version(version: Any) -> Optional[QdPluginVersion]:
    """The parts of a version (normalized first); ``None`` when it is not ``N.N.N[-prerelease]``."""
    if not isinstance(version, str):
        return None
    m = _VERSION.fullmatch(normalize_plugin_version(version))
    if not m:
        return None
    return QdPluginVersion(
        release=(int(m.group(1)), int(m.group(2)), int(m.group(3))),
        prerelease=tuple(m.group(4).split(".")) if m.group(4) else (),
    )


def _compare_release(a: QdPluginVersion, b: QdPluginVersion) -> int:
    for i in range(3):
        if a.release[i] != b.release[i]:
            return -1 if a.release[i] < b.release[i] else 1
    return 0


def _compare_prerelease(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    # A release is higher than its prereleases
    if not a or not b:
        if len(a) == len(b):
            return 0
        return 1 if not a else -1
    for i in range(max(len(a), len(b))):
        if i >= len(a):
            return -1
        if i >= len(b):
            return 1
        x, y = a[i], b[i]
        if x == y:
            continue
        xn = _DIGITS.fullmatch(x) is not None
        yn = _DIGITS.fullmatch(y) is not None
        if xn and yn:
            return -1 if int(x) < int(y) else 1
        if xn != yn:
            return -1 if xn else 1
        return -1 if x < y else 1
    return 0


def _compare_parsed(a: QdPluginVersion, b: QdPluginVersion) -> int:
    """Semver precedence of two parsed versions (-1, 0, 1)."""
    return _compare_release(a, b) or _compare_prerelease(a.prerelease, b.prerelease)


def compare_plugin_versions(a: str, b: str) -> int:
    """Semver precedence of two versions (-1, 0, 1); an unparsable version is lower than any other."""
    x = parse_plugin_version(a)
    y = parse_plugin_version(b)
    if not x or not y:
        return 1 if x else -1 if y else 0
    return _compare_parsed(x, y)


# ------------------------------------------------------------------------ ranges


@dataclass(frozen=True)
class _Bound:
    """One test of a range: ``>=1.2.0``.  With a prerelease tag it compares by semver precedence, else the release
    only."""

    op: str
    version: QdPluginVersion


@dataclass(frozen=True)
class QdPluginVersionRange:
    """A parsed range: every bound must hold (an empty list accepts every version).  ``or_`` holds the alternatives
    after a ``||``: the range is satisfied when this one is or any of them is."""

    any: bool
    bounds: tuple[_Bound, ...] = ()
    or_: tuple["QdPluginVersionRange", ...] = ()


_COMPARATOR = re.compile(
    r"(>=|<=|>|<|=|\^|~)?(\d+)(?:\.(\d+)(?:\.(\d+))?)?(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?", re.ASCII
)


def parse_plugin_version_range(range_: Any) -> Optional[QdPluginVersionRange]:
    """A range: ``*`` or empty (anything), else comparators separated by spaces (all must hold): ``>=1.2``, ``<2``,
    ``^1.2``, ``~1.2``, ``1.2.3`` (exact), ``1.2`` (a prefix: ``>=1.2.0 <1.3.0``); alternatives separated by ``||`` (any one
    may hold: ``^1.0.0-beta.30 || ^3.0.0``; an empty alternative is not a range).  ``None`` when it cannot be read
    (``>=1.x``, ``>=1.0 ||``)."""
    if not isinstance(range_, str):
        return None
    if "||" not in range_:
        return _parse_alternative(range_)
    parts = [None if part.strip() == "" else _parse_alternative(part) for part in range_.split("||")]
    if any(p is None for p in parts):
        return None
    first, *rest = parts
    return QdPluginVersionRange(any=any(p.any for p in parts), bounds=first.bounds, or_=tuple(rest))


def _parse_alternative(range_: str) -> Optional[QdPluginVersionRange]:
    text = range_.strip()
    if text == "" or text == "*":
        return QdPluginVersionRange(any=True)
    bounds: list[_Bound] = []

    def upper(release: tuple[int, int, int]) -> _Bound:
        return _Bound("<", QdPluginVersion(release, ()))

    for token in text.split():
        m = _COMPARATOR.fullmatch(token)
        if not m:
            return None
        op = m.group(1) or ""
        parts = 3 if m.group(4) is not None else 2 if m.group(3) is not None else 1
        major, minor, patch = int(m.group(2)), int(m.group(3) or 0), int(m.group(4) or 0)
        prerelease = tuple(m.group(5).split(".")) if m.group(5) else ()
        low = QdPluginVersion((major, minor, patch), prerelease)
        if op == "^":
            bounds.append(_Bound(">=", low))
            if major > 0 or parts == 1:
                bounds.append(upper((major + 1, 0, 0)))
            elif minor > 0 or parts == 2:
                bounds.append(upper((0, minor + 1, 0)))
            else:
                bounds.append(upper((0, 0, patch + 1)))
        elif op == "~":
            bounds.append(_Bound(">=", low))
            bounds.append(upper((major + 1, 0, 0)) if parts == 1 else upper((major, minor + 1, 0)))
        elif op == "" and parts < 3 and not prerelease:
            # A partial without an operator is a prefix
            bounds.append(_Bound(">=", low))
            bounds.append(upper((major + 1, 0, 0)) if parts == 1 else upper((major, minor + 1, 0)))
        else:
            bounds.append(_Bound(op or "=", low))
    return QdPluginVersionRange(any=False, bounds=tuple(bounds))


def is_valid_plugin_version_range(range_: Any) -> bool:
    """True when the range can be read (:func:`parse_plugin_version_range`)."""
    return parse_plugin_version_range(range_) is not None


def _holds(bound: _Bound, version: QdPluginVersion) -> bool:
    # Without a prerelease tag a bound compares the release only: 1.0.0-beta.35 satisfies >=1.0
    c = _compare_parsed(version, bound.version) if bound.version.prerelease else _compare_release(version, bound.version)
    if bound.op == ">=":
        return c >= 0
    if bound.op == ">":
        return c > 0
    if bound.op == "<=":
        return c <= 0
    if bound.op == "<":
        return c < 0
    return c == 0


def satisfies_plugin_version_range(version: Optional[str], range_: "str | QdPluginVersionRange") -> bool:
    """True when ``version`` is in ``range_`` (both normalized: ``1.0.0b35`` satisfies ``>=1.0``).  An unparsable
    version satisfies only ``*`` (and an empty range); a range that cannot be read accepts nothing."""
    parsed = range_ if isinstance(range_, QdPluginVersionRange) else parse_plugin_version_range(range_)
    if not parsed:
        return False
    if parsed.any:
        return True
    v = parse_plugin_version(version)
    if v is None:
        return False
    return all(_holds(b, v) for b in parsed.bounds) or any(satisfies_plugin_version_range(version, alt) for alt in parsed.or_)


# ------------------------------------------------------------------------ declarations

#: The value kept for a declaration that cannot be read (it resolves as ``invalid``).
_INVALID = "invalid"
_BEFORE = "before:"

#: The four fields, by JSON name, with their Python attribute names.
_FIELDS = {
    "requires": ("requires",),
    "optional": ("optional",),
    "requiresCapability": ("requiresCapability", "requires_capability"),
    "provides": ("provides",),
}


def _requirement_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        range_ = value.get("range")
        order = value.get("order")
        if range_ is not None and not isinstance(range_, str):
            return _INVALID
        if order is not None and order not in ("before", "after"):
            return _INVALID
        r = (range_.strip() or "*") if isinstance(range_, str) else "*"
        return f"{_BEFORE}{r}" if order == "before" else r
    return _INVALID


def _record_of(value: Any, text: Callable[[Any], str]) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): text(v) for key, v in value.items()}


def _list_of(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for v in value:
        item = v.strip() if isinstance(v, str) else _INVALID
        if item not in out:
            out.append(item)
    return out


def _source_field(source: Any, name: str) -> Any:
    """A field of a declaration: a dict (JSON keys, or the Python names) or an object (``QdPluginEntryInfo``)."""
    for key in _FIELDS[name]:
        if isinstance(source, dict):
            value = source.get(key)
        else:
            value = getattr(source, key, None)
        if value is not None:
            return value
    return None


def normalize_plugin_dependencies(*sources: Any) -> dict[str, Any]:
    """The four fields normalized (never raises), as ``{"requires", "optional", "requiresCapability", "provides"}``.
    Several sources merge field by field, a later one winning (``normalize_plugin_dependencies(manifest,
    entry_info)``: the entry's ``plugin`` wins over the package's ``qodalis`` block).  Values that cannot be read are
    kept as ``invalid`` so they show as an ``invalid`` dependency; ``provides`` keeps valid names only."""

    def pick(name: str) -> Any:
        found = None
        for s in sources:
            if s is None:
                continue
            value = _source_field(s, name)
            if value is not None:
                found = value
        return found

    return {
        "requires": _record_of(pick("requires"), _requirement_text),
        "optional": _record_of(pick("optional"), lambda v: v.strip() if isinstance(v, str) else _INVALID),
        "requiresCapability": _list_of(pick("requiresCapability")),
        "provides": [p for p in _list_of(pick("provides")) if is_valid_plugin_id(p)],
    }


#: What a plugin may declare it does beyond its own server (``capabilities`` in its entry's ``plugin`` or the ``qodalis`` block of its package metadata): a
#: closed list with the text shown to the administrator before the plugin is installed and on its row.  A plugin that uses one of these without declaring it
#: is refused where the host checks (the site plugin refuses a block pack with scripts from a plugin without ``visitor-scripts``).  An unknown value is ignored.
QD_PLUGIN_CAPABILITIES: dict[str, str] = {
    "site-blocks": "adds blocks to the site builder",
    "visitor-scripts": "runs scripts for the visitors of your sites",
    "public-routes": "answers anonymous requests",
    "outbound-http": "calls other servers",
}


def is_plugin_capability(value: Any) -> bool:
    """True when a value is one of :data:`QD_PLUGIN_CAPABILITIES`."""
    return isinstance(value, str) and value in QD_PLUGIN_CAPABILITIES


def normalize_plugin_capabilities(*sources: Any) -> list[str]:
    """The declared capabilities (known values only, sorted, no repeats), from the same sources as :func:`normalize_plugin_dependencies` (a later one
    winning).  Separate from it: the dependency contract (and its shared vectors) has four fields."""
    found: Any = None
    for s in sources:
        if s is None:
            continue
        value = s.get("capabilities") if isinstance(s, dict) else getattr(s, "capabilities", None)
        if value is not None:
            found = value
    return sorted({c for c in _list_of(found) if is_plugin_capability(c)})


def plugin_capability_fields(capabilities: Optional[Iterable[str]]) -> dict[str, Any]:
    """The declared capabilities as the fields of a state or a record (absent when none)."""
    items = list(capabilities or [])
    return {"capabilities": items} if items else {}


def has_plugin_dependencies(d: Optional[dict[str, Any]]) -> bool:
    """True when a plugin declares anything."""
    return bool(d) and bool(d.get("requires") or d.get("optional") or d.get("requiresCapability") or d.get("provides"))


def plugin_dependency_fields(d: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The declared fields only (for a state or a record: absent when empty)."""
    if not d:
        return {}
    out: dict[str, Any] = {}
    if d.get("requires"):
        out["requires"] = dict(d["requires"])
    if d.get("optional"):
        out["optional"] = dict(d["optional"])
    if d.get("requiresCapability"):
        out["requiresCapability"] = list(d["requiresCapability"])
    if d.get("provides"):
        out["provides"] = list(d["provides"])
    return out


@dataclass
class QdPluginDependencyEntry:
    """One declared dependency, parsed."""

    #: ``requires``, ``optional`` or ``capability``.
    kind: str
    #: The plugin id or the capability.
    id: str
    #: Without the ``before:`` prefix (``*`` for a capability).
    range: str
    #: ``before`` or ``None``.
    order: Optional[str] = None
    #: Why it cannot be read (it resolves as ``invalid``).
    invalid: Optional[str] = None


def plugin_dependency_entries(self_id: str, d: dict[str, Any]) -> list[QdPluginDependencyEntry]:
    """The dependencies of a plugin, in declaration order: requires, then capabilities, then optional."""
    out: list[QdPluginDependencyEntry] = []

    def plugin(kind: str, id_: str, value: str) -> None:
        before = kind == "requires" and value.startswith(_BEFORE)
        range_ = (value[len(_BEFORE):] if before else value).strip() or "*"
        entry = QdPluginDependencyEntry(kind=kind, id=id_, range=range_, order="before" if before else None)
        if not is_valid_plugin_id(id_):
            entry.invalid = f"invalid plugin id: {id_}"
        elif id_ == self_id:
            entry.invalid = "a plugin cannot require itself"
        elif value == _INVALID or not is_valid_plugin_version_range(range_):
            entry.invalid = f"invalid range: {value}"
        out.append(entry)

    for id_, value in (d.get("requires") or {}).items():
        plugin("requires", id_, value)
    for cap in d.get("requiresCapability") or []:
        out.append(QdPluginDependencyEntry(
            kind="capability", id=cap, range="*",
            invalid=None if is_valid_plugin_id(cap) else f"invalid capability: {cap}",
        ))
    for id_, value in (d.get("optional") or {}).items():
        plugin("optional", id_, value)
    return out


_PACKAGE_PREFIXES = ("qodalis-server-plugin-", "server-plugin-", "qodalis.server.plugin.")


def plugin_id_of_package(pkg: str) -> str:
    """The id a host package counts as (a package the host installed without an entry: ``mount_plugin``,
    ``add_module``): the name without its scope and the ``server-plugin-`` / ``qodalis-server-plugin-`` /
    ``Qodalis.Server.Plugin.`` prefix, lower-cased, dots to dashes (``@qodalis/server-plugin-users`` -> ``users``,
    ``Qodalis.Server.Plugin.Users.Postgres`` -> ``users-postgres``)."""
    name = pkg[pkg.rfind("/") + 1:] if "/" in pkg else pkg
    for prefix in _PACKAGE_PREFIXES:
        if name.lower().startswith(prefix) and len(name) > len(prefix):
            name = name[len(prefix):]
            break
    return name.lower().replace(".", "-")


# ------------------------------------------------------------------------ resolution

#: How a dependency of a plugin is doing.
QD_PLUGIN_DEPENDENCY_STATUSES = ("ok", "missing", "incompatible", "not-loaded", "cycle", "invalid")


@dataclass
class QdPluginResolved:
    """What :func:`resolve_plugin_dependencies` found for one plugin (by its index in the input)."""

    id: str
    #: The minimum of its own order and the effective order of what must load after it.
    effective_order: float
    #: Not attempted: a hard dependency is not ``ok`` (``needs-dependencies``).
    blocked: bool
    #: Every declared dependency with its static status (dicts with the JSON keys).
    dependencies: list[dict[str, Any]] = field(default_factory=list)
    #: Ids of the plugins that hard-require it (by id or through a capability it provides).
    dependents: list[str] = field(default_factory=list)


@dataclass
class QdPluginResolution:
    """The load order and the static status of every dependency."""

    #: Ids in load order (only the plugins attempted).
    order: list[str]
    #: The same, as indexes into the input (ids may repeat).
    indexes: list[int]
    #: Per input index.
    plugins: list[QdPluginResolved]
    #: Id -> effective order.
    effective_order: dict[str, float]
    #: Id -> its hard dependencies that are not ``ok`` (the plugins not attempted).
    blocked: dict[str, list[dict[str, Any]]]


#: The default load order (``QD_PLUGIN_LOAD_ORDER.DEFAULT``).
_DEFAULT_ORDER = 50


def _named(id_: str, range_: Optional[str]) -> str:
    """``contacts >=1.2`` (no range for ``*``)."""
    return f"{id_} {range_}" if range_ and range_ != "*" else id_


def plugin_dependency_message(d: dict[str, Any]) -> str:
    """The one line for people of a dependency that is not ok."""
    capability = d.get("kind") == "capability"
    what = f"a plugin that provides {d.get('id')}" if capability else _named(d.get("id", ""), d.get("range"))
    status = d.get("status")
    if status == "missing":
        return f"needs {what}: none is installed" if capability else f"needs {what}: not installed"
    if status == "incompatible":
        return f"needs {what}: {d.get('version') or 'an unknown version'} is installed"
    if status == "cycle":
        return f"needs {what}, which needs it too (a cycle)"
    if status == "not-loaded":
        return f"needs {what}: it did not load"
    if status == "invalid":
        return f"invalid dependency: {d.get('id')}"
    return f"{what}: ok"


def blocking_plugin_dependencies(dependencies: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The dependencies that block a plugin: its hard ones (requires, capabilities) that are not ``ok``; never an
    optional one."""
    return [d for d in dependencies if d.get("kind") != "optional" and d.get("status") != "ok"]


def plugin_dependency_problems(dependencies: Iterable[dict[str, Any]]) -> str:
    """``contacts (missing), messaging >=1.2 (found 1.1.0)``: the problems that block a plugin in one line (logs, the
    command); optional dependencies are never listed."""
    parts = []
    for d in blocking_plugin_dependencies(dependencies):
        what = f"found {d.get('version') or 'unknown'}" if d.get("status") == "incompatible" else d.get("status")
        parts.append(f"{_named(d.get('id', ''), d.get('range'))} ({what})")
    return ", ".join(parts)


def _state(entry: QdPluginDependencyEntry, status: str, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"kind": entry.kind, "id": entry.id}
    if entry.kind != "capability":
        d["range"] = entry.range
    if entry.order:
        d["order"] = entry.order
    d["status"] = status
    d.update(extra)
    if status != "ok" and not d.get("message"):
        d["message"] = entry.invalid if status == "invalid" and entry.invalid else plugin_dependency_message(d)
    return d


def _node(p: Any, key: str, default: Any = None) -> Any:
    """A field of a graph node (a dict with the JSON keys, or an object)."""
    if isinstance(p, dict):
        return p.get(key, default)
    return getattr(p, key, default)


def resolve_plugin_dependencies(plugins: list[Any], host: Iterable[Any] = ()) -> QdPluginResolution:
    """The load order of plugins with their dependencies (section 3 of the design).

    ``plugins`` are graph nodes: dicts (``{"id", "version", "order", "source", "requires", "optional",
    "requiresCapability", "provides"}``) or objects with those attributes; ``host`` are the packages the host
    installed without an entry (``{"id", "version"}``): loaded plugins that provide only their id.

    1. index the plugins and the host's packages (id -> plugin, capability -> providers);
    2. check every dependency statically: ``missing``, ``incompatible``, ``invalid`` (a hard one blocks the plugin);
    3. cycles over the hard edges: every member is blocked with ``cycle``; an optional edge that would close one is
       ignored;
    4. effective order: the minimum of a plugin's own order and the effective order of what must load after it;
    5. a stable topological sort: by effective order, code before marketplace, then input order, repeatedly taking
       the first plugin whose predecessors are placed.  Without declarations this is exactly the order by ``order``.

    A plugin that requires a blocked one is not blocked here: it becomes ``not-loaded`` at load time
    (:func:`plugin_dependencies_at_load`)."""
    plugins = list(plugins)
    n = len(plugins)
    ids: list[str] = [_node(p, "id") for p in plugins]
    orders: list[float] = []
    for p in plugins:
        o = _node(p, "order")
        finite = isinstance(o, (int, float)) and not isinstance(o, bool) and math.isfinite(o)
        orders.append(o if finite else _DEFAULT_ORDER)
    index: dict[str, int] = {}
    for i, id_ in enumerate(ids):
        index.setdefault(id_, i)
    host_by_id: dict[str, Any] = {}
    for h in host:
        hid = _node(h, "id")
        if hid not in index and hid not in host_by_id:
            host_by_id[hid] = h
    declared = [normalize_plugin_dependencies(p) for p in plugins]
    # capability -> provider ids (plugins in input order, then host packages)
    providers: dict[str, list[str]] = {}

    def provide(cap: str, id_: str) -> None:
        lst = providers.setdefault(cap, [])
        if id_ not in lst:
            lst.append(id_)

    for i in range(n):
        for cap in [ids[i], *declared[i]["provides"]]:
            provide(cap, ids[i])
    for hid in host_by_id:
        provide(hid, hid)

    # 2. Static check; the hard edges (from -> to: `from` loads first) between plugins (the host's are loaded already)
    entries = [plugin_dependency_entries(ids[i], declared[i]) for i in range(n)]
    deps: list[list[dict[str, Any]]] = []
    hard: list[list[tuple[int, int, int]]] = [[] for _ in range(n)]
    optional_edges: list[tuple[int, int]] = []
    for i in range(n):
        lst: list[dict[str, Any]] = []
        for k, e in enumerate(entries[i]):
            if e.invalid:
                lst.append(_state(e, "invalid"))
                continue
            if e.kind == "capability":
                by = [x for x in providers.get(e.id, []) if x != ids[i]]
                if not by:
                    lst.append(_state(e, "missing"))
                    continue
                lst.append(_state(e, "ok", providedBy=by))
                for pid in by:
                    j = index.get(pid)
                    if j is not None:
                        hard[i].append((j, i, k))
                continue
            j = index.get(e.id)
            if j is None and e.id not in host_by_id:
                lst.append(_state(e, "missing"))
                continue
            found = _node(plugins[j], "version") if j is not None else _node(host_by_id[e.id], "version")
            version = {"version": normalize_plugin_version(found)} if found is not None else {}
            if not satisfies_plugin_version_range(found, e.range):
                lst.append(_state(e, "incompatible", **version))
                continue
            lst.append(_state(e, "ok", **version))
            if j is None:
                continue
            if e.kind == "optional":
                optional_edges.append((j, i))
            elif e.order == "before":
                hard[i].append((i, j, k))
            else:
                hard[i].append((j, i, k))
        deps.append(lst)

    # 3. Cycles (strongly connected components of the hard edges)
    succ: list[list[int]] = [[] for _ in range(n)]
    for lst_edges in hard:
        for frm, to, _ in lst_edges:
            if to not in succ[frm]:
                succ[frm].append(to)
    component = _strongly_connected(n, succ)
    for i in range(n):
        for frm, to, k in hard[i]:
            other = to if frm == i else frm
            if other != i and component[other] == component[i]:
                d = deps[i][k]
                if d["status"] == "ok":
                    cyc = {**d, "status": "cycle"}
                    deps[i][k] = {**cyc, "message": plugin_dependency_message(cyc)}
    blocked = [any(d["kind"] != "optional" and d["status"] != "ok" for d in lst) for lst in deps]

    # The ordering graph of the plugins attempted: hard edges, then the optional edges that close no cycle
    after: list[list[int]] = [[] for _ in range(n)]
    before: list[list[int]] = [[] for _ in range(n)]

    def link(frm: int, to: int) -> None:
        if to in after[frm]:
            return
        after[frm].append(to)
        before[to].append(frm)

    for lst_edges in hard:
        for frm, to, _ in lst_edges:
            if not blocked[frm] and not blocked[to]:
                link(frm, to)
    for frm, to in optional_edges:
        if not blocked[frm] and not blocked[to] and not _reaches(after, to, frm):
            link(frm, to)

    # 4. Effective order
    effective = list(orders)
    done = [False] * n

    def visit(i: int) -> float:
        if done[i]:
            return effective[i]
        done[i] = True
        for j in after[i]:
            effective[i] = min(effective[i], visit(j))
        return effective[i]

    for i in range(n):
        visit(i)

    # 5. Stable topological sort
    def rank(i: int) -> int:
        return 1 if _node(plugins[i], "source") == "marketplace" else 0

    queue = sorted((i for i in range(n) if not blocked[i]), key=lambda i: (effective[i], rank(i), i))
    placed = [False] * n
    indexes: list[int] = []
    while queue:
        k = next((x for x, i in enumerate(queue) if all(placed[j] for j in before[i])), -1)
        # Cannot happen (cycles are blocked); kept total: the first one
        if k < 0:
            k = 0
        i = queue.pop(k)
        placed[i] = True
        indexes.append(i)

    # Dependents: who hard-requires a plugin (by id, or a capability it provides)
    dependents: list[list[str]] = [[] for _ in range(n)]
    for i in range(n):
        for d in deps[i]:
            if d["kind"] == "optional":
                continue
            targets = (d.get("providedBy") or []) if d["kind"] == "capability" else [d["id"]]
            for tid in targets:
                j = index.get(tid)
                if j is not None and j != i and ids[i] not in dependents[j]:
                    dependents[j].append(ids[i])

    resolved = [
        QdPluginResolved(id=ids[i], effective_order=effective[i], blocked=blocked[i], dependencies=deps[i],
                          dependents=dependents[i])
        for i in range(n)
    ]
    effective_order: dict[str, float] = {}
    blocked_by_id: dict[str, list[dict[str, Any]]] = {}
    for r in resolved:
        effective_order.setdefault(r.id, r.effective_order)
        if r.blocked and r.id not in blocked_by_id:
            blocked_by_id[r.id] = [d for d in r.dependencies if d["kind"] != "optional" and d["status"] != "ok"]
    return QdPluginResolution(
        order=[ids[i] for i in indexes], indexes=indexes, plugins=resolved, effective_order=effective_order,
        blocked=blocked_by_id,
    )


def _reaches(edges: list[list[int]], frm: int, to: int) -> bool:
    """True when ``to`` is reachable from ``frm``."""
    seen = {frm}
    stack = [frm]
    while stack:
        i = stack.pop()
        if i == to:
            return True
        for j in edges[i]:
            if j not in seen:
                seen.add(j)
                stack.append(j)
    return False


def _strongly_connected(n: int, succ: list[list[int]]) -> list[int]:
    """Tarjan's strongly connected components (iterative): the component id of each node."""
    index_of = [-1] * n
    low = [0] * n
    on_stack = [False] * n
    component = [-1] * n
    stack: list[int] = []
    counter = 0
    components = 0
    for root in range(n):
        if index_of[root] >= 0:
            continue
        work: list[list[int]] = [[root, 0]]
        index_of[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack[root] = True
        while work:
            top = work[-1]
            node = top[0]
            if top[1] < len(succ[node]):
                w = succ[node][top[1]]
                top[1] += 1
                if index_of[w] < 0:
                    index_of[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack[w] = True
                    work.append([w, 0])
                elif on_stack[w]:
                    low[node] = min(low[node], index_of[w])
                continue
            if low[node] == index_of[node]:
                while True:
                    w = stack.pop()
                    on_stack[w] = False
                    component[w] = components
                    if w == node:
                        break
                components += 1
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return component


def plugin_dependencies_at_load(
    dependencies: Iterable[dict[str, Any]],
    is_loaded: Callable[[str], bool],
    is_host: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """The dependencies of a plugin about to load (step 6): a hard dependency ``ok`` statically must be loaded by
    now (a host package always is); one that is not (failed, needs configuration or dependencies, skipped) becomes
    ``not-loaded``.  A ``before`` dependency loads after the plugin and a capability needs one loaded provider.
    ``is_loaded(id)`` tells whether a plugin of this start is loaded (false for one not attempted yet)."""
    out: list[dict[str, Any]] = []
    for d in dependencies:
        if d.get("status") != "ok" or d.get("kind") == "optional" or d.get("order") == "before":
            out.append(d)
            continue
        targets = (d.get("providedBy") or []) if d.get("kind") == "capability" else [d.get("id")]
        if any(is_host(t) or is_loaded(t) for t in targets):
            out.append(d)
            continue
        not_loaded = {**d, "status": "not-loaded"}
        out.append({**not_loaded, "message": plugin_dependency_message(not_loaded)})
    return out


__all__ = [
    "QD_PLUGIN_CAPABILITIES",
    "QD_PLUGIN_DEPENDENCY_STATUSES",
    "QD_PLUGIN_ID_PATTERN",
    "QdPluginDependencyEntry",
    "QdPluginResolution",
    "QdPluginResolved",
    "QdPluginVersion",
    "QdPluginVersionRange",
    "blocking_plugin_dependencies",
    "compare_plugin_versions",
    "has_plugin_dependencies",
    "is_plugin_capability",
    "is_valid_plugin_id",
    "is_valid_plugin_version_range",
    "normalize_plugin_capabilities",
    "normalize_plugin_dependencies",
    "normalize_plugin_version",
    "parse_plugin_version",
    "parse_plugin_version_range",
    "plugin_capability_fields",
    "plugin_dependencies_at_load",
    "plugin_dependency_entries",
    "plugin_dependency_fields",
    "plugin_dependency_message",
    "plugin_dependency_problems",
    "plugin_id_of_package",
    "resolve_plugin_dependencies",
    "satisfies_plugin_version_range",
]
