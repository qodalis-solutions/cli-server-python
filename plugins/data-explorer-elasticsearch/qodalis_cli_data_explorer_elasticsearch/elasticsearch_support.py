"""Pure helpers of the Elasticsearch data explorer provider: reading a request line, flattening a mapping, turning a search
response into rows, and reading an error answer.  Nothing here talks to a cluster."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote

from qodalis_cli_server_abstractions import (
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerField,
    access_levels_of,
)

#: The most documents a ``from``/``size`` search reaches (``index.max_result_window``).
MAX_RESULT_WINDOW = 10000

ALLOWED_METHODS = ["GET", "POST", "PUT", "DELETE", "HEAD"]


@dataclass
class ElasticsearchRequest:
    """A request line and its optional JSON body, read."""

    method: str
    #: The path as written (no query string, no fragment).
    path: str
    querystring: dict[str, str] = field(default_factory=dict)
    body: Any = None


def parse_request(query: str) -> ElasticsearchRequest:
    """Reads ``VERB /path?x=y`` (or a bare path) plus an optional JSON body, the form the explorer has always accepted.
    Python reads an integer of any size exactly, so a ``long`` above 2^53 in the body stays whole."""
    trimmed = query.strip()
    lines = trimmed.split("\n")
    first_line = lines[0].strip()
    body_text = "\n".join(lines[1:]).strip()
    body = json.loads(body_text) if body_text else None

    # Convenience shortcut: bare path without verb (starts with _ or /)
    if first_line.startswith("_") or first_line.startswith("/"):
        method = "GET"
        target = first_line if first_line.startswith("/") else f"/{first_line}"
    else:
        space = first_line.find(" ")
        if space == -1:
            raise ValueError(f'Invalid query format. Expected "VERB /path" or a bare path starting with "_" or "/". Got: {first_line}')
        method = first_line[:space].upper()
        target = first_line[space + 1:].strip()
        if not target.startswith("/"):
            target = f"/{target}"
        if method not in ALLOWED_METHODS:
            raise ValueError(f"Unsupported HTTP method: {method}. Allowed: {', '.join(ALLOWED_METHODS)}")

    hash_at = target.find("#")
    no_fragment = target if hash_at < 0 else target[:hash_at]
    mark = no_fragment.find("?")
    path = no_fragment if mark < 0 else no_fragment[:mark]
    # A ``.`` or ``..`` segment (also written ``%2e%2e``) has no use in a request and could name another endpoint than the one the checks read
    for segment in path.split("/"):
        text = segment
        for _ in range(3):
            decoded = unquote(text)
            if decoded == text:
                break
            text = decoded
        if text in (".", ".."):
            raise ValueError('Invalid query format: the path holds a "." or ".." segment')
    querystring = dict(parse_qsl(no_fragment[mark + 1:], keep_blank_values=True)) if mark >= 0 else {}
    return ElasticsearchRequest(method=method, path=path, querystring=querystring, body=body)


def segments_of(path: str) -> list[str]:
    """The segments of a path."""
    return [s for s in path.split("/") if s]


def is_cat_path(path: str) -> bool:
    """Whether a path is a ``_cat`` endpoint."""
    return "/_cat/" in path or path == "/_cat"


def is_search_path(path: str) -> bool:
    """Whether a path is a search (its answer holds ``hits.hits``): ``_search``, and the scroll and template forms of it."""
    segments = segments_of(path)
    if "_search" not in segments:
        return False
    at = len(segments) - 1 - segments[::-1].index("_search")
    return at == len(segments) - 1 or (at == len(segments) - 2 and segments[at + 1] in ("scroll", "template"))


def is_plain_search_path(path: str) -> bool:
    """Whether a path is exactly ``[/<indices>]/_search``: the request whose size and timeout the provider may set."""
    segments = segments_of(path)
    return bool(segments) and segments[-1] == "_search" and all(not s.startswith("_") or s == "_all" for s in segments[:-1])


def index_part_of(path: str) -> str:
    """The index part of a ``_search`` path as written (``/a,b``), or an empty text for a cluster-wide search."""
    segments = segments_of(path)
    return "/" + "/".join(segments[:-1]) if len(segments) > 1 else ""


def flatten_mapping(properties: dict[str, Any] | None, prefix: str = "") -> list[DataExplorerField]:
    """Flattens mapping properties with dots (objects and nested alike); a multi-field is ``name.sub``."""
    fields: list[DataExplorerField] = []
    for key, value in (properties or {}).items():
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict) and value.get("properties"):
            fields.extend(flatten_mapping(value["properties"], name))
            continue
        value = value if isinstance(value, dict) else {}
        fields.append(DataExplorerField(name=name, type=value.get("type") or "object", nullable=True))
        for sub, definition in (value.get("fields") or {}).items():
            fields.append(DataExplorerField(name=f"{name}.{sub}", type=(definition or {}).get("type") or "object", nullable=True))
    return fields


def properties_of(answer: Any, index: str) -> dict[str, Any]:
    """The mapping properties of an index answer: the entry named ``index``, else the only entry."""
    data = answer if isinstance(answer, dict) else {}
    entry = data.get(index)
    if entry is None:
        entry = next(iter(data.values()), None)
    mappings = entry.get("mappings") if isinstance(entry, dict) else None
    return (mappings.get("properties") or {}) if isinstance(mappings, dict) else {}


def hits_to_table(hits: list[dict[str, Any]], columns: list[str] | None = None) -> tuple[list[str], list[list[Any]]]:
    """Hits as a table: ``_id``, ``_index``, ``_score``, then the keys of ``_source`` in the order first seen, then ``fields``,
    ``highlight`` and ``sort`` when some hit has them (a key of ``_source`` of the same name wins).  When ``columns`` is given
    the rows are laid out on those columns (a later chunk of an export keeps the header of the first)."""
    layout = columns
    if layout is None:
        seen = {"_id", "_index", "_score"}
        sources: list[str] = []
        for hit in hits:
            for key in (hit.get("_source") or {}):
                if key not in seen:
                    seen.add(key)
                    sources.append(key)
        extras = [name for name in ("fields", "highlight", "sort") if name not in seen and any(name in hit for hit in hits)]
        layout = ["_id", "_index", "_score", *sources, *extras]
    rows: list[list[Any]] = []
    for hit in hits:
        source = hit.get("_source") or {}
        row: list[Any] = []
        for column in layout:
            if column in ("_id", "_index", "_score"):
                row.append(hit.get(column))
            elif column in source:
                row.append(source[column])
            elif column in ("fields", "highlight", "sort"):
                row.append(hit.get(column))
            else:
                row.append(None)
        rows.append(row)
    return layout, rows


class EngineError(Exception):
    """A failed request, carrying the engine's reason as its message (so every caller shows it) and its status."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def engine_message(status: int, body: Any, fallback: str = "request failed") -> str:
    """The text of a failed answer: ``Elasticsearch answered <status>: <reason> (<type>)``."""
    engine = body.get("error") if isinstance(body, dict) else None
    if isinstance(engine, str):
        reason: Any = engine
    elif isinstance(engine, dict):
        reason = engine.get("reason") or engine.get("type") or fallback
    else:
        reason = fallback
    kind = f" ({engine['type']})" if isinstance(engine, dict) and engine.get("reason") and engine.get("type") else ""
    return f"Elasticsearch answered {status}: {reason}{kind}"


def engine_error(error: BaseException) -> tuple[int | None, str]:
    """The status and the engine's reason of a failed request, when it is one."""
    if isinstance(error, EngineError):
        return error.status, str(error)
    return None, str(error) or type(error).__name__


# ── Access ──────────────────────────────────────────────────────────

#: The index privileges ``_has_privileges`` is asked about, and the cluster privileges.
ACCESS_INDEX_PRIVILEGES = ["read", "write", "create_index", "delete_index", "manage"]
ACCESS_CLUSTER_PRIVILEGES = ["all", "manage", "manage_security", "monitor"]


def security_disabled_status(status: int | None) -> bool:
    """Whether an answer of ``_security/_authenticate`` says the cluster runs without security (status 400, 404 or 405: no such handler)."""
    return status in (400, 404, 405)


def access_of(
    user: dict[str, Any] | None,
    security_disabled: bool,
    version: str | None,
    privileges: dict[str, Any] | None,
    indices: list[Any],
    notes: list[str],
) -> DataExplorerAccessResult:
    """The access answer from ``_security/_authenticate`` and ``_security/user/_has_privileges``.  How the summary is decided:

    - security disabled (the authenticate endpoint does not exist): account ``(security disabled)``, everything is allowed:
      read ``all``, write ``all``, ddl ``yes``, admin ``yes``.
    - read: the index privilege ``read`` on every listed index (``all``), some (``some``) or none (``none``); write: ``write``
      the same way; ddl: ``create_index``, ``delete_index`` or ``manage`` on a listed index, or the cluster privilege
      ``manage`` or ``all``; admin: the cluster privilege ``all``, ``manage`` or ``manage_security``.
    - superuser: the role ``superuser`` or the cluster privilege ``all``.

    Per index the verbs are the privileges the index has (``read``, ``write``, ``create_index``, ``delete_index``, ``manage``).
    With no listed index (or when ``_has_privileges`` failed) read and write are ``all`` for a superuser and ``unknown``
    otherwise."""
    server = DataExplorerAccessServer(product="Elasticsearch", version=version or "")
    if security_disabled:
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name="(security disabled)", superuser=True),
            server=server,
            summary=DataExplorerAccessSummary(read="all", write="all", ddl="yes", admin="yes"),
            objects=[DataExplorerAccessObject(object=i.name, privileges=list(ACCESS_INDEX_PRIVILEGES)) for i in indices],
            notes=[*notes, "Security is not enabled on this cluster: every request is allowed."],
        )
    cluster = (privileges or {}).get("cluster") or {}
    superuser = user is not None and ("superuser" in (user.get("roles") or []) or cluster.get("all") is True)
    objects: list[DataExplorerAccessObject] = []
    if privileges is not None:
        index_answer = privileges.get("index") or {}
        objects = [
            DataExplorerAccessObject(object=i.name, privileges=[p for p in ACCESS_INDEX_PRIVILEGES if (index_answer.get(i.name) or {}).get(p) is True])
            for i in indices
        ]
    canonical = [
        DataExplorerAccessObject(
            object=o.object,
            privileges=[*(["select"] if "read" in o.privileges else []), *(["insert", "update", "delete"] if "write" in o.privileges else [])],
        )
        for o in objects
    ]
    if privileges is not None:
        levels = access_levels_of(canonical, {"read": "all", "write": "all"} if superuser else {"read": "unknown", "write": "unknown"})
    else:
        levels = {"read": "unknown", "write": "unknown"}
    known = user is not None and privileges is not None
    if not known:
        ddl, admin = "unknown", "unknown"
    else:
        object_ddl = any(p in o.privileges for o in objects for p in ("create_index", "delete_index", "manage"))
        ddl = "yes" if superuser or cluster.get("manage") is True or cluster.get("all") is True or object_ddl else "no"
        admin = "yes" if superuser or cluster.get("all") is True or cluster.get("manage") is True or cluster.get("manage_security") is True else "no"
    grants: list[str] | None = None
    if user is not None:
        grants = [_json_text(user), *([_json_text({"cluster": cluster})] if privileges is not None else [])]
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(name=str(user.get("username")) if user and user.get("username") is not None else "(unknown)", superuser=superuser if user else None),
        roles=[str(r) for r in user["roles"]] if user and user.get("roles") else None,
        server=server,
        summary=DataExplorerAccessSummary(read=levels["read"], write=levels["write"], ddl=ddl, admin=admin),  # type: ignore[arg-type]
        objects=objects,
        grants=grants,
        notes=notes,
    )


def _json_text(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)
