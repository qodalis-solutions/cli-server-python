"""Helpers of the MongoDB provider: query values to driver values and back, field inference, index and plan shaping."""

from __future__ import annotations

import datetime
import json
import re
import uuid
from typing import Any

from ._driver import missing_driver

try:
    from bson import json_util
    from bson.binary import Binary
    from bson.code import Code
    from bson.decimal128 import Decimal128
    from bson.dbref import DBRef
    from bson.int64 import Int64
    from bson.max_key import MaxKey
    from bson.min_key import MinKey
    from bson.objectid import ObjectId
    from bson.regex import Regex
    from bson.timestamp import Timestamp
except ImportError:  # the driver is installed with the plugin's dependencies; the module imports without it
    json_util = missing_driver("json_util", "motor")
    Binary = Code = Decimal128 = DBRef = Int64 = MaxKey = MinKey = ObjectId = Regex = Timestamp = missing_driver("bson", "motor")

from qodalis_cli_server_abstractions import (
    DataExplorerAccessAccount,
    DataExplorerAccessObject,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
    DataExplorerField,
    DataExplorerIndex,
    DataExplorerObject,
    DataExplorerPlanNode,
    access_levels_of,
)

try:
    _CANONICAL = json_util.CANONICAL_JSON_OPTIONS
except ImportError:  # no bson: the helpers raise the "install motor" error when used
    _CANONICAL = None


def to_driver_value(value: Any) -> Any:
    """Turns parsed query data into driver values.  The parser returns plain JSON plus the extended JSON wrappers
    (``{$oid}``, ``{$date}``, ``{$numberLong}``, ``{$numberDecimal}``); the driver's EJSON reader turns them into an
    ``ObjectId``, a ``datetime``, an ``Int64`` and a ``Decimal128``.  Nothing here reads text as code.

    Raises:
        ValueError: A wrapper holds an invalid value (an ObjectId that is not 24 hex digits, a date that is not a date).
    """
    try:
        return json_util.loads(json.dumps(value), json_options=_CANONICAL)
    except Exception as error:  # noqa: BLE001 - reported with the query's own words
        raise ValueError(f"Invalid value in the query: {error}") from error


def compact_json(value: Any, maximum: int = 300) -> str:
    """A value as compact JSON (extended JSON for driver types), cut to ``maximum`` characters."""
    try:
        text = json_util.dumps(value, json_options=json_util.RELAXED_JSON_OPTIONS, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        text = str(value)
    return text[:maximum] + "..." if len(text) > maximum else text


def bson_type_of(value: Any) -> str:
    """The BSON type name of a value as the driver gave it (``int``, ``long``, ``double``, ``decimal``, ``string``,
    ``bool``, ``date``, ``objectId``, ``object``, ``array``, ``binData``, ``null``, ...)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, Int64):
        return "long"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "double"
    # bson.Code is a str subclass: it is JavaScript, not a string
    if isinstance(value, Code):
        return "javascript"
    if isinstance(value, str):
        return "string"
    if isinstance(value, datetime.datetime):
        return "date"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, Decimal128):
        return "decimal"
    if isinstance(value, ObjectId):
        return "objectId"
    if isinstance(value, (Binary, bytes, bytearray, uuid.UUID)):
        return "binData"
    if isinstance(value, (Regex, re.Pattern)):
        return "regex"
    if isinstance(value, Timestamp):
        return "timestamp"
    if isinstance(value, Code):
        return "javascript"
    if isinstance(value, MinKey):
        return "minKey"
    if isinstance(value, MaxKey):
        return "maxKey"
    return "object"


def infer_fields(docs: list[dict[str, Any]]) -> list[DataExplorerField]:
    """Infers fields from sampled documents: the union of top-level keys in first-seen order, nested object keys
    flattened one level with dots (``address.city``).  A field's ``type`` is the sorted, ``|``-joined set of BSON type
    names seen; it is nullable when it was missing or null in any sampled document; ``_id`` is the primary key."""
    stats: dict[str, dict[str, Any]] = {}

    def record(name: str, value: Any) -> str:
        entry = stats.get(name)
        if entry is None:
            entry = {"types": set(), "present": 0}
            stats[name] = entry
        kind = bson_type_of(value)
        entry["types"].add(kind)
        if kind != "null":
            entry["present"] += 1
        return kind

    for doc in docs:
        seen: set[str] = set()

        def note(name: str, value: Any) -> str:
            # a field counts once per document even when a key repeats through flattening
            kind = record(name, value)
            if name in seen:
                stats[name]["present"] -= 1
            seen.add(name)
            return kind

        for key, value in doc.items():
            kind = note(key, value)
            if kind == "object" and isinstance(value, dict):
                for inner, inner_value in value.items():
                    note(f"{key}.{inner}", inner_value)
    out: list[DataExplorerField] = []
    for name, entry in stats.items():
        item = DataExplorerField(name=name, type="|".join(sorted(entry["types"])), nullable=entry["present"] < len(docs))
        if name == "_id":
            item.key = "primary"
        out.append(item)
    return out


def projection_of(fields: list[str]) -> dict[str, int]:
    """The projection of a browse over the given field names.  MongoDB refuses a projection in which one path is a prefix of
    another (``Path collision at address.city`` for ``address`` and ``address.city``), and ``infer_fields`` lists both a
    sub-document and its members.  Only the paths without a listed ancestor are projected: the sub-document stands for its
    members, and the engine applies ``drop_columns`` and ``mask_columns`` to the documents it gets back.  The ``_id`` is left
    out unless it is asked for."""
    unique = list(dict.fromkeys(fields))
    kept = [f for f in unique if not any(other != f and f.startswith(other + ".") for other in unique)]
    projection: dict[str, int] = {f: 1 for f in kept}
    if "_id" not in kept:
        projection["_id"] = 0
    return projection


def describe_index(index: dict[str, Any]) -> DataExplorerIndex:
    """Maps a ``listIndexes`` entry: fields in key order; ``type`` is text, 2dsphere, hashed, ttl or partial when it applies."""
    key = index.get("key") or {}
    values = list(key.values())
    fields = list(key.keys())
    kind: str | None = None
    if "text" in values:
        kind = "text"
        weights = index.get("weights")
        if weights:
            fields = list(weights.keys())
    elif "2dsphere" in values:
        kind = "2dsphere"
    elif "hashed" in values:
        kind = "hashed"
    elif index.get("expireAfterSeconds") is not None:
        kind = "ttl"
    elif index.get("partialFilterExpression") is not None:
        kind = "partial"
    name = str(index.get("name"))
    return DataExplorerIndex(name=name, fields=fields, unique=index.get("unique") is True or name == "_id_", primary=name == "_id_", type=kind)


def _stage_node(stage: dict[str, Any], depth: int) -> DataExplorerPlanNode:
    """The plan of a ``find`` explain or one stage of an aggregate's, as a tree."""
    node = stage.get("queryPlan") if isinstance(stage.get("queryPlan"), dict) else stage
    children: list[DataExplorerPlanNode] = []
    if depth < 64:
        if isinstance(node.get("inputStage"), dict):
            children.append(_stage_node(node["inputStage"], depth + 1))
        if isinstance(node.get("inputStages"), list):
            children.extend(_stage_node(i, depth + 1) for i in node["inputStages"] if isinstance(i, dict))
        if isinstance(node.get("shards"), list):
            for shard in node["shards"]:
                winning = shard.get("winningPlan") if isinstance(shard, dict) else None
                children.append(DataExplorerPlanNode(
                    label=str(shard.get("shardName", "shard")) if isinstance(shard, dict) else "shard",
                    children=[_stage_node(winning, depth + 1)] if isinstance(winning, dict) else [],
                ))
    detail = node.get("indexName") if node.get("indexName") is not None else (compact_json(node["filter"]) if node.get("filter") else None)
    return DataExplorerPlanNode(label=str(node.get("stage", "STAGE")), detail=None if detail is None else str(detail), children=children)


def _pipeline_node(stages: list[dict[str, Any]]) -> DataExplorerPlanNode:
    """A node per pipeline stage: the last stage is the root and every earlier stage is its child, so rows flow up."""
    node: DataExplorerPlanNode | None = None
    for stage in stages:
        name = next(iter(stage), None)
        value = stage.get(name) if name is not None else None
        winning = value.get("queryPlanner", {}).get("winningPlan") if isinstance(value, dict) else None
        if name == "$cursor" and isinstance(winning, dict):
            following = DataExplorerPlanNode(label="$cursor", children=[_stage_node(winning, 0)])
        else:
            following = DataExplorerPlanNode(
                label=name if name is not None else "stage", detail=compact_json(value) if value is not None else None, children=[],
            )
        if node is not None:
            following.children.append(node)
        node = following
    return node or DataExplorerPlanNode(label="AGGREGATE", children=[])


def plan_of(raw: dict[str, Any]) -> DataExplorerPlanNode:
    """Maps the driver's ``queryPlanner`` explain to a plan tree.  Stage nodes use the stage name as label, the index name
    or the filter as detail and ``inputStage``, ``inputStages`` and ``shards`` as children.  An aggregate whose explain has
    ``stages`` gets a node per stage."""
    if isinstance(raw.get("stages"), list):
        return _pipeline_node(raw["stages"])
    winning = (raw.get("queryPlanner") or {}).get("winningPlan") if isinstance(raw.get("queryPlanner"), dict) else None
    if isinstance(winning, dict):
        return _stage_node(winning, 0)
    if isinstance(raw.get("shards"), dict):
        return DataExplorerPlanNode(
            label="SHARDS",
            children=[DataExplorerPlanNode(label=name, children=[plan_of(shard)]) for name, shard in raw["shards"].items() if isinstance(shard, dict)],
        )
    return DataExplorerPlanNode(label="PLAN", children=[])


_MAX_PLAIN_DEPTH = 64
_REGEX_FLAGS = ((re.IGNORECASE, "i"), (re.MULTILINE, "m"), (re.DOTALL, "s"), (re.VERBOSE, "x"))


def to_plain_value(value: Any, depth: int = 0) -> Any:
    """Turns a value the driver read into one the data explorer's value rules can carry.  A 64-bit integer becomes an
    ``int`` (the engine sends it as a number inside the safe range and as an exact decimal string outside it), a
    ``Decimal128`` its text, an ``ObjectId`` its 24 hex digits, a UUID its text, other binary data ``bytes``, a
    ``Timestamp`` ``{"$timestamp": {"t", "i"}}``, ``MinKey`` and ``MaxKey`` ``{"$minKey": 1}`` and ``{"$maxKey": 1}``, a
    regular expression ``{"$regex", "$options"}`` and code ``{"$code", "$scope"?}``.  Documents and arrays are converted
    inside, a new value is returned and the input is not changed."""
    if isinstance(value, Code):
        # ``Code`` is a ``str``: it is checked before the plain strings
        out: dict[str, Any] = {"$code": str(value)}
        if value.scope:
            out["$scope"] = to_plain_value(value.scope, depth + 1)
        return out
    if value is None or isinstance(value, (str, bool, float, datetime.datetime, datetime.date)):
        return value
    if isinstance(value, Int64):
        return int(value)
    if isinstance(value, int):
        return value
    if depth > _MAX_PLAIN_DEPTH:
        return value
    if isinstance(value, (list, tuple)):
        return [to_plain_value(item, depth + 1) for item in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, Decimal128):
        return str(value)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Binary):
        if value.subtype == 4 and len(value) >= 16:
            return str(uuid.UUID(bytes=bytes(value)[:16]))
        return bytes(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, Timestamp):
        return {"$timestamp": {"t": value.time, "i": value.inc}}
    if isinstance(value, MinKey):
        return {"$minKey": 1}
    if isinstance(value, MaxKey):
        return {"$maxKey": 1}
    if isinstance(value, re.Pattern):
        return {"$regex": value.pattern, "$options": "".join(letter for flag, letter in _REGEX_FLAGS if value.flags & flag)}
    if isinstance(value, Regex):
        pattern = value.pattern.decode("utf-8", "replace") if isinstance(value.pattern, bytes) else value.pattern
        options = "".join(letter for flag, letter in _REGEX_FLAGS if isinstance(value.flags, int) and value.flags & flag)
        return {"$regex": pattern, "$options": options}
    if isinstance(value, DBRef):
        return to_plain_value(value.as_doc(), depth + 1)
    if isinstance(value, dict):
        return {str(k): to_plain_value(v, depth + 1) for k, v in value.items()}
    return str(value)


def json_safe(value: Any) -> Any:
    """A driver document (an explain answer) as plain JSON, extended JSON for the types JSON cannot carry."""
    return json.loads(json_util.dumps(value, json_options=json_util.RELAXED_JSON_OPTIONS))


# ── Access ──────────────────────────────────────────────────────────

#: Actions that read documents, and actions that change them (MongoDB's own names).
_READ_ACTIONS = ["find"]
_WRITE_ACTIONS = ["insert", "update", "remove"]
_DDL_ACTIONS = ["createCollection", "dropCollection", "createIndex", "dropIndex", "collMod", "dropDatabase", "renameCollectionSameDB"]
_ADMIN_ACTIONS = ["createUser", "dropUser", "grantRole", "revokeRole", "createRole", "dropRole", "shutdown", "anyAction"]
#: The most privilege documents kept as ``grants``.
MAX_GRANT_DOCUMENTS = 200


def _covers(resource: dict[str, Any], database: str, collection: str | None = None) -> bool:
    """Whether a privilege's resource covers a collection of the database (``{db: '', collection: ''}`` is any, ``{db, collection: ''}``
    the whole database)."""
    if resource.get("anyResource") is True:
        return True
    if resource.get("cluster") is True:
        return False
    db = str(resource.get("db") or "")
    coll = str(resource.get("collection") or "")
    if db != "" and db != database:
        return False
    return coll == "" if collection is None else coll == "" or coll == collection


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def access_of(
    status: dict[str, Any] | None,
    version: str | None,
    database: str,
    objects: list[DataExplorerObject],
    notes: list[str],
) -> DataExplorerAccessResult:
    """The access answer from ``connectionStatus`` (with ``showPrivileges: true``).  How the summary is decided:

    - no authenticated user: the connection is anonymous and (the server answered it) the server asks for no sign-in, so
      everything is allowed: read ``all``, write ``all``, ddl ``yes``, admin ``yes``, account ``(no authentication)``.
    - read: the action ``find`` on the collection (from a privilege on that collection, on the whole database or on any
      resource), all, some or none of the listed collections; write: ``insert``, ``update`` and ``remove`` (all of them:
      ``all``, any: ``some``); ddl: ``createCollection``, ``createIndex``, ``dropCollection``, ``dropIndex``, ``collMod`` or
      ``dropDatabase`` on the database; admin: a cluster or any-resource privilege with ``createUser``, ``grantRole``,
      ``shutdown``, ``anyAction``.
    - superuser: the role ``root``, or ``anyAction`` on any resource.

    Collection actions are reported as MongoDB spells them (``find``, ``insert``, ``update``, ``remove``, ``createIndex``, ...)."""
    server = DataExplorerAccessServer(product="MongoDB", version=version or "")
    if status is None:
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name="(unknown)", database=database),
            server=server,
            summary=DataExplorerAccessSummary(read="unknown", write="unknown", ddl="unknown", admin="unknown"),
            objects=[],
            notes=notes,
        )
    info = status.get("authInfo") or {}
    users = info.get("authenticatedUsers") or []
    if not users:
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name="(no authentication)", database=database, superuser=True),
            server=server,
            summary=DataExplorerAccessSummary(read="all", write="all", ddl="yes", admin="yes"),
            objects=[DataExplorerAccessObject(object=o.name, privileges=[*_READ_ACTIONS, *_WRITE_ACTIONS, *_DDL_ACTIONS]) for o in objects],
            notes=[*notes, "The connection is not authenticated: the server does not ask for a sign-in, so it may do everything."],
        )
    privileges = info.get("authenticatedUserPrivileges") or []
    role_docs = info.get("authenticatedUserRoles") or []
    roles = [f"{r['role']}@{r['db']}" for r in role_docs]

    def actions_on(collection: str | None) -> dict[str, None]:
        # in the order the server lists them, each action once
        return dict.fromkeys(a for p in privileges if _covers(p.get("resource") or {}, database, collection) for a in p.get("actions") or [])

    database_actions = actions_on(None)
    items = [DataExplorerAccessObject(object=o.name, privileges=list(actions_on(o.name))) for o in objects]
    # The summary reasons with select/insert/update/delete: find reads, remove deletes
    canonical = [
        DataExplorerAccessObject(object=o.object, privileges=["select" if a == "find" else "delete" if a == "remove" else a for a in o.privileges])
        for o in items
    ]
    any_action = any((p.get("resource") or {}).get("anyResource") is True and "anyAction" in (p.get("actions") or []) for p in privileges)
    superuser = any_action or any(r.get("role") == "root" for r in role_docs)
    levels = access_levels_of(canonical, {"read": "all", "write": "all"} if superuser else {"read": "unknown", "write": "unknown"})
    cluster_actions = {
        a for p in privileges if (p.get("resource") or {}).get("cluster") is True or (p.get("resource") or {}).get("anyResource") is True
        for a in p.get("actions") or []
    }
    ddl = "yes" if superuser or any(a in database_actions for a in _DDL_ACTIONS) else "no"
    admin = "yes" if superuser or any(a in cluster_actions for a in _ADMIN_ACTIONS) else "no"
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(name=", ".join(str(u["user"]) for u in users), database=database, superuser=superuser),
        roles=roles,
        server=server,
        summary=DataExplorerAccessSummary(read=levels["read"], write=levels["write"], ddl=ddl, admin=admin),  # type: ignore[arg-type]
        objects=items,
        grants=[*(_json({"user": u["user"], "db": u["db"]}) for u in users), *(_json(p) for p in privileges[:MAX_GRANT_DOCUMENTS])],
        notes=notes,
    )
