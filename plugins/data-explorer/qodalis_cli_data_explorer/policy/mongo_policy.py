"""MongoDB: the read-only check, the collections a query touches, masked fields read under another name."""

from __future__ import annotations

import re
from typing import Any

from qodalis_cli_server_abstractions import MONGO_READ_OPERATIONS, parse_mongo_query

from .jsjson import js_keys, stringify
from .limits import MAX_MASK_WALK_DEPTH, DataExplorerWriteEstimate, is_plain_object, masked_refusal
from .patterns import PatternSet, column_patterns, field_path_error, field_path_too_long

# ── MongoDB ──────────────────────────────────────────────────────────

MONGO_READ_ONLY_MESSAGE = (
    "Read-only source: only find, findOne, countDocuments, estimatedDocumentCount, distinct and aggregate are allowed"
)


def has_write_stage(value: Any) -> bool:
    """Whether a parsed value has a key ``$out`` or ``$merge`` at any depth."""
    if isinstance(value, list):
        return any(has_write_stage(item) for item in value)
    if not isinstance(value, dict):
        return False
    return any(key == "$out" or key == "$merge" or has_write_stage(v) for key, v in value.items())


#: Operators that run JavaScript on the server (``$where``, ``$function``, ``$accumulator``).  They can burn CPU
#: until ``maxTimeMS``, and code a policy cannot read decides what they touch, so a source that only reads, or
#: that limits the objects or columns it shows, refuses them.
MONGO_SERVER_SCRIPT_OPERATORS: tuple[str, ...] = ("$where", "$function", "$accumulator")


def find_server_script(value: Any) -> str | None:
    """The first server-side JavaScript operator used as a key anywhere in a parsed value."""
    if isinstance(value, list):
        for item in value:
            found = find_server_script(item)
            if found:
                return found
        return None
    if not isinstance(value, dict):
        return None
    for key, v in value.items():
        if key in MONGO_SERVER_SCRIPT_OPERATORS:
            return key
        found = find_server_script(v)
        if found:
            return found
    return None


def mongo_read_only_error(query: str) -> str | None:
    """Why a read-only source refuses a Mongo text, or ``None``."""
    parsed = parse_mongo_query(query)
    if "error" in parsed:
        return parsed["error"]
    if parsed["kind"] == "show":
        return None
    if parsed["operation"] not in MONGO_READ_OPERATIONS:
        return MONGO_READ_ONLY_MESSAGE
    if parsed["operation"] == "aggregate" and has_write_stage(parsed["args"]):
        return "Read-only source: $out and $merge are not allowed"
    script = find_server_script(parsed["args"])
    if script:
        return f"Read-only source: server-side JavaScript ({script}) is not allowed"
    return None


def mongo_outside_error(query: str) -> str | None:
    """Why a Mongo text reaches outside the read: it writes a collection (``$out``, ``$merge``) or runs server-side JavaScript."""
    parsed = parse_mongo_query(query)
    if "error" in parsed or parsed["kind"] == "show":
        return None
    if parsed["operation"] == "aggregate" and has_write_stage(parsed["args"]):
        return "Read-only source: $out and $merge are not allowed"
    script = find_server_script(parsed["args"])
    return f"Read-only source: server-side JavaScript ({script}) is not allowed" if script else None


def stage_collection(stage: str, value: Any, key: str, out: list[str], optional: bool) -> str | None:
    """The collection a stage value names: a string, or a document whose ``key`` is one (``db`` is another database: refused)."""
    if isinstance(value, str):
        out.append(value)
        return None
    if not is_plain_object(value):
        return f"{stage} takes a collection name or a document"
    if "db" in value:
        return f"{stage} of another database is not allowed"
    if key not in value and optional:
        return None
    name = value.get(key)
    if not isinstance(name, str):
        return f"{stage} needs a collection name as a string"
    out.append(name)
    return None


def pipeline_collections(pipeline: Any, out: list[str]) -> str | None:
    """Walk a pipeline (an array of stages), collecting the collections its stages read or write; an error text for a shape it cannot read."""
    if not isinstance(pipeline, list):
        return "A pipeline is an array of stages"
    for stage in pipeline:
        if not is_plain_object(stage):
            return "A pipeline stage is a document"
        keys = list(stage)
        if len(keys) != 1:
            return "A pipeline stage has exactly one operator"
        name = keys[0]
        value = stage[name]
        error: str | None = None
        if name == "$lookup" or name == "$graphLookup":
            if not is_plain_object(value):
                return f"{name} takes a document"
            if "from" in value:
                if not isinstance(value["from"], str):
                    return f"{name} needs 'from' as a string"
                out.append(value["from"])
            elif name == "$graphLookup":
                return f"{name} needs 'from'"
            if "pipeline" in value:
                error = pipeline_collections(value["pipeline"], out)
        elif name == "$unionWith":
            error = stage_collection(name, value, "coll", out, True)
            if not error and is_plain_object(value) and "pipeline" in value:
                error = pipeline_collections(value["pipeline"], out)
        elif name == "$merge":
            if is_plain_object(value) and "into" in value:
                error = stage_collection(name, value["into"], "coll", out, False)
            else:
                error = stage_collection(name, value, "into", out, False)
        elif name == "$out":
            error = stage_collection(name, value, "coll", out, False)
        elif name == "$facet":
            if not is_plain_object(value):
                return f"{name} takes a document of pipelines"
            for branch in value.values():
                error = pipeline_collections(branch, out)
                if error:
                    break
        if error:
            return error
    return None


def mongo_query_collections(query: dict[str, Any]) -> list[str] | dict[str, str]:
    """The collections a parsed Mongo query touches: its own, and for ``aggregate`` every collection a stage reads or
    writes, found by walking the parsed pipeline (stages, ``$lookup``/``$unionWith`` pipelines and ``$facet`` branches at
    any depth): ``$lookup.from``, ``$graphLookup.from``, ``$unionWith`` (a string or ``.coll``), ``$merge.into`` (a string
    or ``.coll``) and ``$out`` (a string or ``.coll``).  Never read from the text, so a string that looks like a stage
    cannot hide one.  ``{"error": ...}`` when a stage has a shape the policy cannot read, a ``from`` that is not a
    string, or names another database (``db``).

    Args:
        query: The parsed query (``parse_mongo_query``).

    Returns:
        The collection names (the query's own first), or ``{"error": message}``."""
    if query["kind"] == "show":
        return []
    collections = [query["collection"]]
    if query["operation"] == "aggregate":
        args = query["args"]
        error = pipeline_collections(args[0] if args else None, collections)
        if error:
            return {"error": error}
    return collections


def mongo_objects_or_error(query: str) -> list[str] | dict[str, str] | None:
    """The collections of a Mongo text, or an error text; ``None`` when the text is not a query the reader accepts."""
    parsed = parse_mongo_query(query)
    return None if "error" in parsed else mongo_query_collections(parsed)


def mongo_restricted_error(query: str) -> str | None:
    """Why a Mongo text is refused on a source with ``allowed_objects``, ``mask_columns`` or ``drop_columns``: server-side JavaScript."""
    parsed = parse_mongo_query(query)
    if "error" in parsed or parsed["kind"] == "show":
        return None
    script = find_server_script(parsed["args"])
    return f"This source restricts objects or columns: server-side JavaScript ({script}) is not allowed" if script else None


# ── Masked fields renamed (Mongo, Elasticsearch) ─────────────────────

#: Operators that return the whole document, its fields under other names, or a field by a name built at run time, so a
#: masked field leaves under a new key or by a name no text check can read.
MONGO_RENAMING_OPERATORS = frozenset({"$objectToArray", "$replaceRoot", "$replaceWith", "$getField", "$setField", "$unsetField"})
#: Variables that hold the whole document.
MONGO_ROOT_VARIABLES = frozenset({"ROOT", "CURRENT"})
#: Document keys whose string value is a plain field name (no ``$``).
MONGO_FIELD_NAME_KEYS = frozenset({"localField", "foreignField", "connectFromField", "connectToField", "field"})
#: Operators that take a field name as a plain string.
MONGO_FIELD_NAME_OPERATORS = frozenset({"$unset"})
#: Stages whose document keys name the fields they output or group by (a masked key there renames or reads it).
MONGO_KEYED_STAGES = frozenset(
    {"$sort", "$group", "$project", "$addFields", "$set", "$bucket", "$bucketAuto", "$sortByCount", "$setWindowFields", "$fill", "$densify"}
)


def mongo_path_of(text: str) -> str | dict[str, bool] | None:
    """``$field.path``, ``$$ROOT.path``, ``$$var.path`` as the field path it reads; ``{"root": True}`` for the bare
    whole-document variables; ``None`` for a string that is no path."""
    if not text.startswith("$"):
        return None
    if not text.startswith("$$"):
        return text[1:]
    dot = text.find(".")
    variable = text[2:] if dot < 0 else text[2:dot]
    if variable in MONGO_ROOT_VARIABLES:
        return {"root": True} if dot < 0 else text[dot + 1:]
    return None if dot < 0 else text[dot + 1:]


def mongo_field_walk(value: Any, patterns: PatternSet, depth: int, plain_name: bool = False) -> str | None:
    """Walk a parsed Mongo value for strings that read a masked field (``'$email'``, ``'$$ROOT'``, a plain field name
    where one is expected) and for the renaming operators."""
    if depth > MAX_MASK_WALK_DEPTH:
        return masked_refusal("a query nested this deeply")
    if isinstance(value, str):
        if plain_name:
            return field_path_error(value[1:] if value.startswith("$") else value, patterns)
        path = mongo_path_of(value)
        if path is None:
            return None
        if not isinstance(path, str):
            return masked_refusal(f"{value} (it holds every field)")
        return field_path_error(path, patterns)
    if isinstance(value, list):
        for item in value:
            error = mongo_field_walk(item, patterns, depth + 1, plain_name)
            if error:
                return error
        return None
    if not isinstance(value, dict):
        return None
    for key in js_keys(value):
        v = value[key]
        if key in MONGO_RENAMING_OPERATORS:
            return masked_refusal(key)
        # `{$literal: '$email'}` is the text, not the field
        if key == "$literal":
            continue
        error = mongo_field_walk(
            v, patterns, depth + 1, (isinstance(v, (str, list))) and (key in MONGO_FIELD_NAME_KEYS or key in MONGO_FIELD_NAME_OPERATORS)
        )
        if error:
            return error
    return None


def mongo_masked_key(value: Any, patterns: PatternSet, depth: int, plain_pick: bool) -> str | None:
    """A key of a stage document that names a masked field (``{$group: {_id: null, email: {...}}}``), at any depth, keys that are operators left out."""
    if depth > MAX_MASK_WALK_DEPTH:
        return masked_refusal("a query nested this deeply")
    if isinstance(value, list):
        for item in value:
            error = mongo_masked_key(item, patterns, depth + 1, False)
            if error:
                return error
        return None
    if not isinstance(value, dict):
        return None
    for key in js_keys(value):
        v = value[key]
        if not key.startswith("$"):
            # `$project: {email: 1}` only keeps the field under its own name: masked in the result like `SELECT email`
            pick = plain_pick and isinstance(v, (int, float, bool))
            refused = field_path_error(key, patterns)
            if refused and not (pick and not field_path_too_long(key)):
                return refused
        error = mongo_masked_key(v, patterns, depth + 1, False)
        if error:
            return error
    return None


def mongo_pipeline_mask(pipeline: Any, patterns: PatternSet, depth: int) -> str | None:
    """The stages of a pipeline, and of the pipelines inside ``$facet``, ``$lookup`` and ``$unionWith``: each checked for keys that name a masked field."""
    if depth > MAX_MASK_WALK_DEPTH:
        return masked_refusal("a query nested this deeply")
    if not isinstance(pipeline, list):
        return None
    for stage in pipeline:
        if not is_plain_object(stage):
            continue
        for name in js_keys(stage):
            v = stage[name]
            if name in MONGO_KEYED_STAGES:
                error = mongo_masked_key(v, patterns, depth + 1, name == "$project")
                if error:
                    return error
            elif name == "$facet" and is_plain_object(v):
                for branch in v.values():
                    error = mongo_pipeline_mask(branch, patterns, depth + 1)
                    if error:
                        return error
            elif (name == "$lookup" or name == "$unionWith") and is_plain_object(v):
                error = mongo_pipeline_mask(v.get("pipeline"), patterns, depth + 1)
                if error:
                    return error
    return None


def mongo_mask_error(options: Any, query: str) -> str | None:
    """Why a Mongo text is refused on a source with ``mask_columns`` or ``drop_columns``: it reads a masked field under
    another name than its own, which the mask by result key would not see.  Read from the parsed query: ``distinct`` of a
    masked field; a string ``$path``, ``$$ROOT.path`` or a plain field name (``localField``, ``$getField``) that is or goes
    through a masked field; ``$$ROOT``, ``$$CURRENT``, ``$objectToArray``, ``$replaceRoot``, ``$replaceWith``, which carry
    every field under a new name, and ``$getField``, ``$setField``, ``$unsetField``, which take a field by a name that can
    be built at run time; a key naming a masked field in ``$group``, ``$project``, ``$addFields``, ``$set``, ``$bucket``,
    ``$bucketAuto``, ``$sortByCount``, ``$sort``, ``$setWindowFields``, ``$fill`` and ``$densify``, and a masked field in
    ``.sort()`` (also inside ``$facet``, ``$lookup`` and ``$unionWith`` pipelines).  Keys in a filter
    (``find({email: 'a'})``) and a plain ``{email: 1}`` pick in ``$project`` or a find projection are left alone."""
    patterns = column_patterns(options).all
    if not patterns.size:
        return None
    parsed = parse_mongo_query(query)
    # A text the reader cannot read is no query the policy can check
    if "error" in parsed:
        return masked_refusal(f"a query that cannot be read ({parsed['error']})")
    if parsed["kind"] == "show":
        return None
    args = parsed["args"]
    if parsed["operation"] == "distinct":
        field = args[0] if args else None
        if not isinstance(field, str):
            return masked_refusal("distinct of anything but a field name")
        refused = field_path_error(field, patterns)
        if refused:
            return refused
    # Ordering by a masked field tells its order (`ORDER BY email` is refused for SQL too)
    for key in js_keys(parsed.get("sort") or {}):
        refused = field_path_error(key, patterns)
        if refused:
            return refused
    error = mongo_field_walk(args, patterns, 0)
    if error:
        return error
    return mongo_pipeline_mask(args[0] if args else None, patterns, 0) if parsed["operation"] == "aggregate" else None


MONGO_ESTIMATED_OPERATIONS = frozenset({"updateOne", "updateMany", "deleteOne", "deleteMany"})
_PLAIN_COLLECTION_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def mongo_write_estimate(statement: str) -> DataExplorerWriteEstimate | None:
    """The ``countDocuments`` of the filter of an ``updateOne``, ``updateMany``, ``deleteOne`` or ``deleteMany``, or ``None``."""
    parsed = parse_mongo_query(statement)
    if "error" in parsed or parsed["kind"] != "call" or parsed["operation"] not in MONGO_ESTIMATED_OPERATIONS:
        return None
    args = parsed["args"]
    filter_ = args[0] if args and args[0] is not None else {}
    if not isinstance(filter_, dict):
        return None
    # An update that inserts when nothing matches touches a document the count does not show
    options = args[2] if len(args) > 2 else None
    if parsed["operation"].startswith("update") and is_plain_object(options) and options.get("upsert") is True:
        return None
    name = parsed["collection"]
    collection = f"db.{name}" if _PLAIN_COLLECTION_NAME.match(name) else f"db.getCollection('{name}')"
    return DataExplorerWriteEstimate(name, f"{collection}.countDocuments({stringify(filter_)})")
