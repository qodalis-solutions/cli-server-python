"""Who reacts to events (contract 26.1 and 26.2): the subscriber shape, the stable key and the list query of ``GET /events/subscribers``.

A subscriber is a plain dict in its wire form: ``kind`` (``flow``, ``flow-wait``, ``job``, ``handler``, ``socket``), ``pattern``, ``source``
(set by the server, never by a plugin) and optionally ``id``, ``title``, ``link``, ``group``, ``count``, ``system`` and ``key``.  What a plugin's
provider returns is a draft: the same without ``source`` and ``key``, plus ``readPermission`` (the permission that lets a caller see ``id``,
``title`` and ``link``; stripped from the answer)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Mapping, Optional, Protocol, Sequence, Union

from .qd_event import qd_event_pattern_matches

#: The plugin service name of the subscribers registry (``builder.plugin_services``); plugins register through their own stamped handle
#: (``set_event_subscribers``, ``context.event_subscribers``).
EVENTS_SUBSCRIBERS_SERVICE = "events.subscribers"

#: The order of the kinds in the list.
EVENT_SUBSCRIBER_KINDS = ("flow", "flow-wait", "job", "handler", "socket")

Subscriber = dict

#: What a flow or job reports through ``QdEventSubscribersRegistrar.count``.
EVENT_SUBSCRIBER_OUTCOMES = ("started", "resumed", "failed")


@dataclass
class QdEventSubscriberDraft:
    """What a provider may return instead of a dict: a subscriber without its source."""

    kind: str
    pattern: str
    id: Optional[str] = None
    title: Optional[str] = None
    link: Optional[str] = None
    group: Optional[str] = None
    count: Optional[int] = None
    system: Optional[bool] = None
    #: The permission that lets a caller see ``id``, ``title`` and ``link`` (the plugin's own read permission).
    read_permission: Optional[str] = None

    def to_dict(self) -> dict:
        out: dict = {"kind": self.kind, "pattern": self.pattern}
        for name in ("id", "title", "link", "group", "count", "system"):
            value = getattr(self, name)
            if value is not None:
                out[name] = value
        if self.read_permission is not None:
            out["readPermission"] = self.read_permission
        return out


QdEventSubscribersProvider = Callable[[], Union[Sequence[Any], Awaitable[Sequence[Any]]]]


class QdEventSubscribersRegistrar(Protocol):
    """A plugin's handle on the subscribers registry (``set_event_subscribers``, ``context.event_subscribers``): the source is the plugin's, set by
    the server.  ``register(group, provider)``: the provider is asked on every request and never cached longer than it.  One that names a ``group``
    replaces that group's ``handler`` entry.  Returns the function that removes it."""

    def register(self, group: Optional[str], provider: QdEventSubscribersProvider) -> Callable[[], None]: ...

    def count(self, id: str, outcome: str, kind: Optional[str] = None) -> None:  # noqa: A002
        """Reports what one flow or job did with an event (contract 27.1): ``started`` (an event started it), ``resumed`` (an event resumed a run of
        the flow that waited), ``failed`` (it could not start or resume).  The server counts it under the key of that flow (``flow~<id>``) or job
        (``job~<id>``), stamped with the plugin's source; ``kind`` is ``flow`` or ``job`` (default from the source: ending in ``flows`` or ``jobs``,
        else ignored).  Counting is cheap (an integer increment): call it without checking whether stats are on."""


#: The ids of the official plugins (contract 32), each server's list names the plugins that server has: ``system`` is honoured for the core and for these, never for a name
#: prefix.  The distribution of an official plugin is ``qodalis-server-plugin-<id>``.
OFFICIAL_PLUGIN_IDS = frozenset({
    "admin", "ai", "ai-anthropic", "ai-ollama", "ai-openai", "audit", "aws", "cache-redis", "config-redis", "content", "data-explorer", "data-explorer-elasticsearch", "data-explorer-mongo",
    "data-explorer-mssql", "data-explorer-mysql", "data-explorer-postgres", "data-explorer-redis", "data-explorer-sql", "databases", "docker", "docs",
    "events-database", "events-rabbitmq", "filesystem", "filesystem-json", "filesystem-s3", "filesystem-sqlite", "flows", "identity", "identity-github",
    "jobs", "logs-seq", "messaging", "messaging-fcm", "messaging-resend", "messaging-smtp", "messaging-telegram", "portal", "public-api", "reports", "reports-pdf",
    "reports-xlsx", "secrets-aws", "secrets-azure", "secrets-hashicorp", "site", "tasks", "users", "weather",
})
_OFFICIAL_DISTRIBUTION_PREFIX = "qodalis-server-plugin-"


def is_official_source(source: str) -> bool:
    """Whether ``system`` is honoured for this source: the core, and the official plugins by the fixed list ``OFFICIAL_PLUGIN_IDS`` (their distribution
    ``qodalis-server-plugin-<id>``; ``_``, ``.`` and ``-`` are the same in a Python distribution name).  A name that merely starts with
    ``qodalis-server-`` is not official."""
    if source == "core":
        return True
    name = re.sub(r"[-_.]+", "-", source.lower())
    return name[len(_OFFICIAL_DISTRIBUTION_PREFIX):] in OFFICIAL_PLUGIN_IDS if name.startswith(_OFFICIAL_DISTRIBUTION_PREFIX) else False


def _part(text: str) -> str:
    """Percent-encoded like ``encodeURIComponent``, with ``* ~ ! ' ( )`` encoded too."""
    out = []
    for ch in str(text):
        if ch.isascii() and (ch.isalnum() or ch in "-_."):
            out.append(ch)
        else:
            out.extend(f"%{b:02X}" for b in ch.encode("utf-8"))
    return "".join(out)


def event_subscriber_key(s: Mapping[str, Any]) -> Optional[str]:
    """The stable, URL-safe key of a subscriber: a handler its group, else ``<source>~<pattern>``; ``flow~<id>``; ``flow-wait~<flowId>~<type>``;
    ``job~<id>``; ``socket~<pattern>``.  Nothing for a flow or job without an id."""
    kind = s.get("kind")
    if kind in ("flow", "job"):
        return None if s.get("id") is None else f"{kind}~{_part(s['id'])}"
    if kind == "flow-wait":
        return None if s.get("id") is None else f"flow-wait~{_part(s['id'])}~{_part(s['pattern'])}"
    if kind == "socket":
        return f"socket~{_part(s['pattern'])}"
    group = s.get("group")
    return _part(group) if group else f"{_part(s.get('source', ''))}~{_part(s['pattern'])}"


def draft_to_dict(draft: Any) -> dict:
    """A provider's draft (a dict, or a :class:`QdEventSubscriberDraft`) as a dict; ``source`` and ``key`` never come from it."""
    raw = draft.to_dict() if isinstance(draft, QdEventSubscriberDraft) else dict(draft)
    raw.pop("source", None)
    raw.pop("key", None)
    if "read_permission" in raw:
        raw["readPermission"] = raw.pop("read_permission")
    return {k: v for k, v in raw.items() if v is not None}


def query_event_subscribers(
    entries: Iterable[Mapping[str, Any]], query: Mapping[str, Any], can: Callable[[str], bool],
) -> dict:
    """The list of ``GET /events/subscribers`` over entries already collected (contract 26.2).  An entry whose flow or job the caller may not read
    loses ``id``, ``title``, ``link`` and ``key`` first (so nothing hidden can be searched or ordered by); the others get their key, and
    handlers with the same key are listed once, with ``count`` = how many share it (the first one's fields are kept); then ``type`` (the bus's
    matching rule), ``kind`` and ``q`` (pattern, title, id, source, group) filter; the order is kind, pattern, title; then the page."""
    needle = (query.get("q") or "").strip().lower()
    visible: list[dict] = []
    by_key: dict[str, dict] = {}
    shared: dict[str, int] = {}
    for entry in entries:
        rest = {k: v for k, v in entry.items() if k != "readPermission"}
        permission = entry.get("readPermission")
        if permission is not None and not can(permission):
            # Without the right to read the flow or job there is nothing to identify it by
            visible.append({k: v for k, v in rest.items() if k not in ("id", "title", "link", "key")})
            continue
        key = event_subscriber_key(rest)
        if key is not None:
            rest["key"] = key
            # Only handlers share a key; sockets and the waits of a flow keep a ``count`` of their own
            if rest.get("kind") == "handler":
                known = by_key.get(key)
                if known is not None:
                    shared[key] = shared.get(key, known.get("count", 1)) + rest.get("count", 1)
                    continue
                by_key[key] = rest
        visible.append(rest)
    for key, total in shared.items():
        by_key[key]["count"] = total
    rank = {kind: i for i, kind in enumerate(EVENT_SUBSCRIBER_KINDS)}
    wanted_type, wanted_kind = query.get("type"), query.get("kind")

    def hit(s: Mapping[str, Any]) -> bool:
        if wanted_type and not qd_event_pattern_matches(wanted_type, s["pattern"]):
            return False
        if wanted_kind and s["kind"] != wanted_kind:
            return False
        if needle:
            return any(isinstance(s.get(f), str) and needle in s[f].lower() for f in ("pattern", "title", "id", "source", "group"))
        return True

    found = sorted((s for s in visible if hit(s)), key=lambda s: (rank.get(s["kind"], -1), s["pattern"], s.get("title") or ""))
    size, page = int(query["size"]), int(query["page"])
    skip = (page - 1) * size
    return {"items": found[skip:skip + size], "total": len(found)}
