"""Elasticsearch: the read-only check, the indices a request names, masked fields read under another key."""

from __future__ import annotations

import re
from typing import Any

from qodalis_cli_server_abstractions.data_explorer_js import (
    JS_NOT_WS_CLASS,
    JS_WS_CLASS,
    decode_uri_component,
    js_trim,
)

from .jsjson import JsonError, js_keys, parse_json
from .limits import (
    MAX_MASK_WALK_DEPTH,
    decode_json_escapes,
    is_plain_object,
    masked_column_message,
    masked_refusal,
)
from .patterns import PatternSet, column_patterns, field_mask_hit, field_path_error, has_wildcard

#: The Elasticsearch endpoints that return values of fields as text or by their own query language, which the mask of result keys does not read.
ES_MASK_REFUSED_SEGMENTS = frozenset({"_sql", "_xpack", "_eql", "_esql", "_terms_enum", "_termvectors", "_mtermvectors", "_graph"})
#: Body keys whose whole value is refused on a source with masks: new fields built by scripts.
ES_SCRIPT_KEYS = frozenset({"script_fields", "runtime_mappings"})
#: Body keys holding a field name or a list of them (strings, or documents with a ``field``): ``field`` (aggregations,
#: ``collapse``, ``exists``), ``fields``, ``docvalue_fields``, ``stored_fields`` and ``default_field``.
ES_FIELD_LIST_KEYS = frozenset({"field", "fields", "docvalue_fields", "stored_fields", "default_field"})
#: The ``_source`` filter: its names are exact or masked in the result by key, so only a wildcard is refused there.
ES_SOURCE_FILTER_KEYS = frozenset({"_source", "includes", "excludes"})
#: URL parameters that name fields, as a comma separated list (``sort`` items may end in ``:asc`` or ``:desc``, in any case).
ES_FIELD_PARAMETERS = frozenset({"sort", "docvalue_fields", "stored_fields", "fields"})
#: URL parameters of the ``_source`` filter.
ES_SOURCE_PARAMETERS = frozenset({"_source", "_source_includes", "_source_excludes", "_source_include", "_source_exclude"})
#: URL parameters that name the default field of a query string ``q``.
ES_DEFAULT_FIELD_PARAMETERS = frozenset({"df", "default_field"})

_WS_STAR = re.compile(JS_WS_CLASS + "*")


def es_script_key(key: str) -> bool:
    """Whether a body key holds script code: ``script``, ``source``, ``inline`` and every ``*_script``."""
    return key == "script" or key == "source" or key == "inline" or key.endswith("_script")


_SCRIPT_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]*")


def script_mask_hit(text: str, patterns: PatternSet) -> str | None:
    """The first name in a script's text (identifiers and dotted names, also inside quotes) that is a masked field."""
    for word in _SCRIPT_WORD.findall(text):
        hit = field_mask_hit(word, patterns)
        if hit:
            return hit
    return None


def es_field_error(field: str, patterns: PatternSet) -> str | None:
    """Why a field name written in a request is refused on a source with masks or drops: it holds a wildcard (the request
    must name fields exactly, so the name can be checked exactly: ``fields: ["c*"]`` covers ``contact.email`` without
    saying so), or it is (or goes through) a masked field, or it is longer than the policy reads."""
    if has_wildcard(field):
        return masked_refusal("a wildcard field name (name the fields exactly)")
    return field_path_error(field, patterns)


def es_mask_walk(value: Any, key: str | None, patterns: PatternSet, depth: int, in_aggs: bool, in_script: bool) -> str | None:
    """Walk a parsed Elasticsearch body for a masked field named in a place that returns its values under another key."""
    if depth > MAX_MASK_WALK_DEPTH:
        return masked_refusal("a request nested this deeply")
    if isinstance(value, str):
        if in_script:
            hit = script_mask_hit(value, patterns)
            return masked_column_message(hit) if hit else masked_refusal("a script (it can build a field name)")
        if key is not None and (key in ES_FIELD_LIST_KEYS or key == "sort"):
            return es_field_error(value[1:] if value[:1] in ("+", "-") else value, patterns)
        if key is not None and key in ES_SOURCE_FILTER_KEYS and has_wildcard(value):
            return masked_refusal("a wildcard field name (name the fields exactly)")
        return None
    if isinstance(value, list):
        for item in value:
            error = es_mask_walk(item, key, patterns, depth + 1, in_aggs, in_script)
            if error:
                return error
        return None
    if not isinstance(value, dict):
        return None
    for k in js_keys(value):
        v = value[k]
        if k in ES_SCRIPT_KEYS:
            return masked_refusal(k)
        # A key under `sort` is a field name (exact); under an aggregation any key may be one
        if (key == "sort" or in_aggs) and not k.startswith("_"):
            error = es_field_error(k, patterns) if key == "sort" else field_path_error(k, patterns)
            if error:
                return error
        # highlight: { fields: { email: {} } } (or a list of such documents)
        if k == "highlight" and is_plain_object(v):
            fields = v.get("fields")
            documents = fields if isinstance(fields, list) else [fields]
            for document in documents:
                for name in list(document) if is_plain_object(document) else []:
                    error = es_field_error(name, patterns)
                    if error:
                        return error
        error = es_mask_walk(v, k, patterns, depth + 1, in_aggs or k == "aggs" or k == "aggregations", in_script or es_script_key(k))
        if error:
            return error
    return None


def es_body_documents(body: str) -> list[Any] | None:
    """The JSON documents of an Elasticsearch body (one, or one per line for ``_msearch``); ``None`` when a line is not JSON."""
    try:
        return [parse_json(body)]
    except JsonError:
        pass  # newline-delimited
    documents: list[Any] = []
    try:
        for line in body.split("\n"):
            if js_trim(line):
                documents.append(parse_json(line))
    except JsonError:
        return None
    return documents


def es_mask_error(options: Any, query: str) -> str | None:
    """Why an Elasticsearch request is refused on a source with ``mask_columns`` or ``drop_columns``: it names a masked field
    where its values come back under another key, or in a language the mask does not read.  Read from the parsed JSON
    body (a body that is not valid JSON is refused): the string value of a ``field`` key (aggregations, ``collapse``) and
    ``fields``, ``docvalue_fields``, ``stored_fields``, ``sort`` (also as URL parameters), a key under ``highlight`` or
    ``aggs``/``aggregations``, every ``script_fields`` and ``runtime_mappings``, and any ``script`` or ``source`` text (a
    script can build the name of a field: ``doc['em' + 'ail']``); the SQL, EQL and terms endpoints (``_sql``, ``_eql``,
    ``_terms_enum``, ``_termvectors``, ...)."""
    patterns = column_patterns(options).all
    if not patterns.size:
        return None
    line = es_request_line(query)
    if line.undecodable:
        return masked_refusal("an encoded path")
    segment = next((s for s in line.path.split("/") if s.lower() in ES_MASK_REFUSED_SEGMENTS), None)
    if segment:
        return masked_refusal(segment)
    query_string: str | None = None
    default_field = False
    for name, text in line.parameters:
        if name == "source":
            error = es_body_error(text, patterns)
            if error:
                return error
        elif name in ES_FIELD_PARAMETERS:
            for item in text.split(","):
                error = es_parameter_field_error(item, name == "sort", patterns)
                if error:
                    return error
        elif name in ES_SOURCE_PARAMETERS:
            if any(has_wildcard(item) for item in text.split(",")):
                return masked_refusal("a wildcard field name (name the fields exactly)")
        elif name == "q":
            query_string = text
        elif name in ES_DEFAULT_FIELD_PARAMETERS:
            error = es_field_error(text, patterns)
            # The default field decides which field a bare `q` searches: a masked one refuses every `q`
            if error:
                default_field = True
    if query_string is not None:
        error = (
            masked_refusal("a query string `q` with a masked or wildcard default field (df)")
            if default_field
            else es_query_string_error(query_string, patterns)
        )
        if error:
            return error
    body = js_trim("\n".join(js_trim(query).split("\n")[1:]))
    return es_body_error(body, patterns) if body else None


_SIGN = re.compile(r"[+-]")
_SORT_DIRECTION = re.compile(r":[A-Za-z]*\Z")


def es_parameter_field_error(item: str, sort: bool, patterns: PatternSet) -> str | None:
    """Why one item of a field list parameter is refused: a sign (``-email``) and, for ``sort``, a direction (``email:asc``, in any
    case: Elasticsearch takes ``:ASC`` and ``:Desc`` too) are not part of the field name."""
    # `+email` arrives as ` email` (a `+` in a URL is a space)
    unsigned = js_trim(item)
    if unsigned[:1] in ("+", "-") and unsigned:
        unsigned = unsigned[1:]
    unsigned = js_trim(unsigned)
    field = _SORT_DIRECTION.sub("", unsigned, count=1) if sort else unsigned
    error = es_field_error(field, patterns)
    if error:
        return error
    return None if field == unsigned else es_field_error(unsigned, patterns)


_QUERY_STRING_WORD = re.compile(r"[A-Za-z0-9_.@*?\-]+")


def es_query_string_error(text: str, patterns: PatternSet) -> str | None:
    """Why a query string ``q`` is refused on a source with masks: it names a masked field (``email:foo``, ``_exists_:email``,
    ``contact.email:x``) or writes a wildcard where a field goes (``em*:foo``).  Read word by word in one pass: a word followed
    by a colon is a field; ``_exists_`` and ``_missing_`` take the next word as one."""
    previous_is_exists = False
    for match in _QUERY_STRING_WORD.finditer(text):
        j = _WS_STAR.match(text, match.end()).end()  # type: ignore[union-attr]
        field = j < len(text) and text[j] == ":"
        if field or previous_is_exists:
            error = es_field_error(match.group(), patterns)
            if error:
                return error
        previous_is_exists = field and (match.group() == "_exists_" or match.group() == "_missing_")
    return None


def es_body_error(body: str, patterns: PatternSet) -> str | None:
    """Why a body is refused on a source with masks: it is no JSON, or one of its documents names a masked field."""
    documents = es_body_documents(body)
    if documents is None:
        return masked_refusal("a body that is not JSON")
    for document in documents:
        error = es_mask_walk(document, None, patterns, 0, False, False)
        if error:
            return error
    return None


# ── Elasticsearch ────────────────────────────────────────────────────

#: POST endpoints that only read, after the index names.
ES_READ_POST = re.compile(r"([^\n\r  ]*)/(_search|_count|_msearch|_mget|_field_caps|_validate/query)\Z")


def decode_repeatedly(text: str) -> str | None:
    """Percent-decode a text again and again (at most 3 times); ``None`` when it still holds a ``%`` after that, or is no valid encoding."""
    current = text
    n = 0
    while n < 3 and "%" in current:
        try:
            current = decode_uri_component(current)
        except ValueError:
            return None
        n += 1
    return None if "%" in current else current


def es_parameters(raw_query: str) -> list[tuple[str, str]]:
    """The URL parameters of a request line, decoded as written (a parameter that does not decode is kept as it is)."""

    def decode(text: str) -> str:
        try:
            return decode_uri_component(text.replace("+", " "))
        except ValueError:
            return text

    pairs = [p for p in raw_query.split("&") if p][:256]
    out: list[tuple[str, str]] = []
    for pair in pairs:
        eq = pair.find("=")
        out.append((decode(pair), "") if eq < 0 else (decode(pair[:eq]), decode(pair[eq + 1:])))
    return out


_REQUEST_LINE = re.compile("(GET|POST|PUT|DELETE|HEAD|PATCH)" + JS_WS_CLASS + "+(" + JS_NOT_WS_CLASS + "+)", re.IGNORECASE | re.ASCII)
_SLASHES = re.compile(r"[\\/]")


class EsRequestLine:
    """The parts of the request line of an Elasticsearch query."""

    __slots__ = ("verb", "path", "undecodable", "parameters")

    def __init__(self, verb: str, path: str, undecodable: bool, parameters: list[tuple[str, str]]) -> None:
        self.verb = verb
        self.path = path
        self.undecodable = undecodable
        self.parameters = parameters


def es_request_line(query: str) -> EsRequestLine:
    """The verb, the path with each segment's percent-encoding decoded (Elasticsearch decodes the path: ``/orders%2Csecret/_search``
    searches two indices, ``/logs/%5Fdoc/x`` indexes a document) and the URL parameters.  The path is cut at ``?`` or ``#`` (the
    HTTP client drops the fragment).  ``undecodable`` when a segment still holds a ``%`` after 3 rounds, is not a valid
    encoding, or holds a ``/`` or ``\\`` once decoded (an encoded slash would change the segments)."""
    first = js_trim(js_trim(query).split("\n")[0])
    m = _REQUEST_LINE.match(first)
    verb = m.group(1).upper() if m else "GET"
    raw = m.group(2) if m else first
    full = raw if raw.startswith("/") else f"/{raw}"
    hash_at = full.find("#")
    no_fragment = full if hash_at < 0 else full[:hash_at]
    mark = no_fragment.find("?")
    raw_path = no_fragment if mark < 0 else no_fragment[:mark]
    # A leading and a trailing slash are no segment; an empty one (`//`), `.` and `..` (also written `%2e%2e`) are refused
    parts = raw_path.split("/")
    if parts and parts[0] == "":
        parts.pop(0)
    if parts and parts[-1] == "":
        parts.pop()
    segments = [decode_repeatedly(segment) for segment in parts]
    undecodable = any(
        segment is None or _SLASHES.search(segment) is not None or segment == "" or segment == "." or segment == ".."
        for segment in segments
    )
    return EsRequestLine(
        verb,
        raw_path if undecodable else "/" + "/".join(s for s in segments if s is not None),
        undecodable,
        [] if mark < 0 else es_parameters(no_fragment[mark + 1:]),
    )


def es_read_only_error(query: str) -> str | None:
    """Why a read-only source refuses an Elasticsearch request, or ``None``."""
    line = es_request_line(query)
    verb, path = line.verb, line.path
    if line.undecodable:
        return f"Read-only source: {verb} {path} is not allowed (the path holds an encoding that cannot be read)"
    if verb == "GET" or verb == "HEAD":
        return None
    m = ES_READ_POST.match(path)
    # Only index names before the endpoint: `/logs/_doc/_search` indexes a document
    if verb == "POST" and m and all(not s.startswith("_") or s == "_all" for s in m.group(1).split("/") if s):
        return None
    return f"Read-only source: {verb} {path} is not allowed"


_BODY_INDEX = re.compile('"_?index"' + JS_WS_CLASS + "*:")
_INDEX_FORBIDDEN = re.compile(r"[\\/:]")


def es_objects(query: str) -> list[str] | None:
    """The indices a request names: the first path segment, percent-decoded and split at ``,``, each part matched as it
    stands (so ``orders*`` is covered by an allowed ``orders*`` and ``*``, ``_all``, ``<logs-{now/d}>``, ``-secret`` and an empty
    part, which no allowed pattern covers literally, are refused).  ``None`` (refused) for a request that names no
    index (a cluster-wide ``/_search``), an index with a ``/`` or ``\\`` after decoding, an undecodable path, or a body that
    names indices itself."""
    line = es_request_line(query)
    if line.undecodable:
        return None
    first = next((s for s in line.path.split("/") if s), None)
    if not first or first.startswith("_"):
        return None
    # `_msearch` headers, `_mget` docs and terms lookups name indices in the body
    body = decode_json_escapes("\n".join(js_trim(query).split("\n")[1:]))
    if _BODY_INDEX.search(body):
        return None
    parts = first.split(",")
    # `cluster:index` (cross-cluster search) and `index::failures` name an index of another cluster or its failure store: no pattern covers them
    return None if any(p == "" or _INDEX_FORBIDDEN.search(p) for p in parts) else parts
