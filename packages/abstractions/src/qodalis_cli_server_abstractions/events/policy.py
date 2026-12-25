"""Who may receive an event, which fields leave the server, which types may trigger automation (contract 3A.1 and 21)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .cli_event import CliEventAudience, CliEventAudienceSpec, CliEventDeclaration

#: Most events one chain may carry before the bus drops the next (contract 3A.1).
MAX_EVENT_HOPS = 16
#: Data on the wire is at most this many bytes of JSON; a larger one is sent as ``{"truncated": true}``.
MAX_WIRE_DATA_BYTES = 16 * 1024


@dataclass(frozen=True)
class CliNormalizedDeclaration:
    """A declaration as the catalog keeps it: the audience is always a spec and the schema is there unless the type is internal."""

    type: str
    description: str
    group: str
    audience: CliEventAudienceSpec
    history: bool = True
    local: Optional[bool] = None
    triggers: Optional[bool] = None
    publishable: bool = False
    schema: Optional[dict] = None
    sample: Optional[dict] = None


def is_event_audience_spec(value: Any) -> bool:
    """True for a well-formed audience."""
    if value in ("internal", "authenticated"):
        return True
    if not isinstance(value, dict):
        return False
    if any(k not in ("permission", "user") for k in value):
        return False
    permission = value.get("permission")
    if "permission" in value and (not isinstance(permission, str) or not permission):
        return False
    if "user" in value and not isinstance(value["user"], bool):
        return False
    return "permission" in value or value.get("user") is True


def normalize_event_audience(declaration: CliEventDeclaration) -> tuple[CliEventAudienceSpec, bool]:
    """``(audience, deprecated)``: ``audience``, else the old ``permission`` (as ``{"permission"}``), else ``internal`` (deprecated is True for
    that last case and for the old ``permission``: the catalog warns once per plugin)."""
    if declaration.audience is not None:
        if not is_event_audience_spec(declaration.audience):
            raise ValueError(f"invalid audience for event type {declaration.type}")
        return declaration.audience, False
    if declaration.permission:
        return {"permission": declaration.permission}, True
    return "internal", True


def schema_properties(schema: Optional[dict]) -> list[str]:
    """The properties a schema names (empty for none)."""
    props = (schema or {}).get("properties")
    return list(props.keys()) if isinstance(props, dict) else []


def event_fields(*fields: Any) -> dict[str, Any]:
    """A schema naming these top-level fields (the ones of ``data`` that leave the server) with their types:
    ``event_fields({"jobId": "string", "attempt": "integer", "error": {"type": "string", "description": "..."}})``.  Plain names (no type)
    are accepted and typed from the declaration's sample."""
    properties: dict[str, Any] = {}
    for f in fields:
        if isinstance(f, str):
            properties[f] = {}
        else:
            for name, definition in f.items():
                properties[name] = {"type": definition} if isinstance(definition, str) else dict(definition)
    return {"type": "object", "properties": properties}


def _json_type_of(value: Any) -> str:
    if isinstance(value, list):
        return "array"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, dict):
        return "object"
    return "string"


def typed_schema(schema: dict, sample: Optional[dict]) -> dict:
    """``schema`` with a ``type`` on every property that has none, taken from the same field of the sample (a field the sample lacks stays untyped)."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return schema
    typed = {
        key: ({**d, "type": _json_type_of(sample[key])} if isinstance(d, dict) and "type" not in d and sample and key in sample else d)
        for key, d in properties.items()
    }
    return {**schema, "properties": typed}


def schema_from_sample(sample: Optional[dict]) -> dict:
    """A schema naming the top-level keys of a sample: what a declaration without a schema gets."""
    return {"type": "object", "properties": {k: {"type": _json_type_of(v)} for k, v in (sample or {}).items()}}


def _byte_length(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"))


def limit_wire_data(schema: Optional[dict], data: dict) -> dict:
    """The data that may leave the server: only the top-level properties the schema names; a larger than 16 KB result is ``{"truncated": true}``.
    Without a schema no property is named, so nothing leaves."""
    allowed = set(schema_properties(schema))
    out = {k: v for k, v in data.items() if k in allowed}
    return {"truncated": True} if _byte_length(out) > MAX_WIRE_DATA_BYTES else out


def resolve_event_audience(spec: Optional[CliEventAudienceSpec], published: Optional[CliEventAudience] = None) -> CliEventAudience:
    """The audience a bus puts on an event: from the declaration, with the publisher's ``user_id`` for ``{"user": True}``."""
    if spec is None or spec == "internal":
        return CliEventAudience(internal=True)
    spec_is_dict = isinstance(spec, dict)
    p = published
    # The declaration is the outer limit; the publisher's audience can only narrow it (a person must be admitted by both).
    # A narrowing that is present but empty (``user_id=""``, ``user_ids=()``) narrows to nobody (contract 21.1): it never widens.
    narrow_user = p.user_id if (p is not None and p.user_id is not None and not (spec_is_dict and spec.get("user"))) else None
    # A permission the declaration already requires narrows nothing
    narrow_permission = p.permission if (p is not None and p.permission and not (spec_is_dict and spec.get("permission") == p.permission)) else None
    narrow_users = list(p.user_ids) if (p is not None and p.user_ids is not None) else None
    narrow: Optional[dict] = None
    if narrow_user is not None or narrow_users is not None or narrow_permission:
        narrow = {}
        if narrow_user is not None:
            narrow["userId"] = narrow_user
        if narrow_users is not None:
            narrow["userIds"] = narrow_users
        if narrow_permission:
            narrow["permission"] = narrow_permission
    if spec == "authenticated":
        return CliEventAudience(authenticated=True, narrow=narrow)
    user = p.user_id if (spec.get("user") and p is not None and p.user_id) else None
    # ``{"user": True}`` without a user (and no permission) admits nobody
    if not spec.get("permission") and not user:
        return CliEventAudience(internal=True)
    return CliEventAudience(permission=spec.get("permission") or None, user_id=user, narrow=narrow)


@dataclass
class CliEventPrincipal:
    """Who asks: a signed-in principal (``None`` on a server without sign-in)."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None


def audience_allows(audience: CliEventAudience, principal: Optional[CliEventPrincipal], sign_in_required: bool = True) -> bool:
    """Whether a principal may receive an event with this audience.  ``sign_in_required`` is False on a server without any auth provider
    (a development server: the connection is the local administrator and receives everything that is not internal)."""
    if audience.internal:
        return False
    if not sign_in_required and principal is None:
        return True
    if principal is None:
        return False
    n = audience.narrow
    if n is not None:
        user_ids = n.get("userIds")
        admitted = (
            (n.get("userId") and principal.user_id == n["userId"])
            or (user_ids is not None and principal.user_id is not None and principal.user_id in user_ids)
            or (n.get("permission") and principal.can(n["permission"]))
        )
        # Narrowed by the publisher: the person must also be that user or hold that permission
        if not admitted:
            return False
    if audience.authenticated:
        return True
    if audience.user_id and principal.user_id == audience.user_id:
        return True
    return bool(audience.permission) and principal.can(audience.permission)  # type: ignore[arg-type]


def event_triggers(declaration: Any) -> bool:
    """Whether the type may start or resume automation."""
    if declaration is None:
        return True
    triggers = getattr(declaration, "triggers", None)
    return triggers if triggers is not None else not getattr(declaration, "local", None)


def trigger_requirement(declaration: Optional[CliNormalizedDeclaration]) -> dict:
    """The permission a flow or job needs to be triggered by this type, or why it never may be (contract 3A.1 "What automation may read"):
    ``{"ok": True}`` for an undeclared or ``authenticated`` type, ``{"ok": True, "permission"}`` when the audience names one, ``{"ok": False,
    "reason"}`` for ``{"user": True}`` alone, and ``{"permission": "events:admin"}`` for an internal declared type."""
    if declaration is None:
        return {"ok": True}
    a = declaration.audience
    if a == "authenticated":
        return {"ok": True}
    if a == "internal":
        return {"ok": True, "permission": "events:admin"}
    if a.get("permission"):
        return {"ok": True, "permission": a["permission"]}
    return {"ok": False, "reason": "its audience is a single user"}


@dataclass
class CliEventDataIssue:
    """A problem found in an event's ``data`` against its declared schema."""

    field: str
    message: str


def validate_event_data(schema: Optional[dict], data: dict) -> list[CliEventDataIssue]:
    """Checks ``data`` against the top-level properties of a declared schema: each named property that is present has the declared ``type``,
    and every name in ``required`` is present.  A schema without properties checks nothing."""
    issues: list[CliEventDataIssue] = []
    properties = (schema or {}).get("properties") or {}
    for name, spec in properties.items():
        value = data.get(name)
        if value is None:
            continue
        t = spec.get("type") if isinstance(spec, dict) and isinstance(spec.get("type"), str) else None
        if not t:
            continue
        is_num = isinstance(value, (int, float)) and not isinstance(value, bool)
        ok = (
            isinstance(value, str) if t == "string"
            else is_num if t == "number"
            else (isinstance(value, int) and not isinstance(value, bool)) or (isinstance(value, float) and value.is_integer()) if t == "integer"
            else isinstance(value, bool) if t == "boolean"
            else isinstance(value, list) if t == "array"
            else isinstance(value, dict) if t == "object"
            else True
        )
        if not ok:
            article = "an " if t in ("array", "object", "integer") else "a "
            issues.append(CliEventDataIssue(name, f"{name} must be {article}{t}"))
    required = [r for r in ((schema or {}).get("required") or []) if isinstance(r, str)]
    for name in required:
        if data.get(name) is None:
            issues.append(CliEventDataIssue(name, f"{name} is required"))
    return issues


def check_event_trigger(declaration: Optional[CliNormalizedDeclaration], holds: Callable[[str], bool]) -> Optional[dict]:
    """Why an event type may not start or resume a flow or job with these permissions (``holds``), or ``None`` when it may."""
    if declaration is None:
        return None
    if not event_triggers(declaration):
        return {"code": "event_not_triggerable", "message": f"{declaration.type} never starts or resumes automation"}
    need = trigger_requirement(declaration)
    if not need["ok"]:
        return {"code": "event_not_triggerable", "message": f"{declaration.type} never starts or resumes automation: {need['reason']}"}
    permission = need.get("permission")
    if permission and not holds(permission):
        return {"code": "event_permission", "message": f"{declaration.type} carries data only {permission} may read: add {permission} to the permissions"}
    return None
