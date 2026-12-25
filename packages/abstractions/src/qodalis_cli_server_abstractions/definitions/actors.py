"""Actors: who may act (contract section 7c).  ``users`` (ids or names), ``groups`` (the roles of the users plugin) and ``permission`` (anyone who
holds it), in any combination.  Dependency-free; the permission matcher is the server's."""

from __future__ import annotations

import re
from typing import Any, Optional

from ..config.config_types import has_cli_permission

__all__ = ["actor_keys", "actors_empty", "actors_match", "validate_actors"]

_PERMISSION = re.compile(r"[A-Za-z0-9_.:*-]{1,100}\Z")


def _lower(text: str) -> str:
    return text.strip().lower()


def actors_empty(actors: Optional[dict]) -> bool:
    """True when ``actors`` names nobody at all."""
    return not actors or (not actors.get("users") and not actors.get("groups") and not actors.get("permission"))


def actors_match(actors: Optional[dict], who: dict) -> bool:
    """Does the candidate (``userId``, ``userName``, ``groups``, ``permissions``) match the actors?  Users and groups compare without case; an
    empty actor list matches nobody."""
    if not actors:
        return False
    names = [_lower(n) for n in (who.get("userId"), who.get("userName")) if isinstance(n, str) and n != ""]
    if any(_lower(u) in names for u in actors.get("users") or []):
        return True
    groups = [_lower(g) for g in who.get("groups") or []]
    if any(_lower(g) in groups for g in actors.get("groups") or []):
        return True
    return bool(actors.get("permission")) and has_cli_permission(who.get("permissions"), actors["permission"])


def actor_keys(actors: dict) -> list[dict[str, str]]:
    """The keys the actors are indexed by (``user``, ``group``, ``permission`` and the lower-cased value)."""
    out: list[dict[str, str]] = []
    for u in actors.get("users") or []:
        out.append({"kind": "user", "value": _lower(u)})
    for g in actors.get("groups") or []:
        out.append({"kind": "group", "value": _lower(g)})
    if actors.get("permission"):
        out.append({"kind": "permission", "value": actors["permission"].strip()})
    return list({f"{k['kind']}:{k['value']}": k for k in out}.values())


def validate_actors(actors: Any, field: str = "actors", *, absent: bool = False) -> list[dict]:
    """The problems of an actors value (templates are texts here: they are checked once rendered)."""

    def issue(code: str, at: str, message: str) -> dict:
        return {"code": code, "field": at, "message": message, "severity": "error"}

    if absent or actors is None:
        return []
    if not isinstance(actors, dict):
        return [issue("invalid_field", field, f"{field} must be an object {{ users, groups, permission }}")]
    out: list[dict] = []
    for key in actors:
        if key not in ("users", "groups", "permission"):
            out.append(issue("invalid_field", f"{field}.{key}", f"{key} is not part of actors (users, groups, permission)"))
    for key in ("users", "groups"):
        if key in actors:
            lst = actors[key]
            if not isinstance(lst, list) or len(lst) > 100 or any(not isinstance(x, str) or x.strip() == "" or len(x) > 200 for x in lst):
                out.append(issue("invalid_field", f"{field}.{key}", f"{key} must be a list of at most 100 names"))
    if "permission" in actors:
        p = actors["permission"]
        if not (isinstance(p, str) and ("{{" in p or _PERMISSION.match(p))):
            out.append(issue("invalid_field", f"{field}.permission", "permission must be a permission name"))
    return out
