"""The one decision of the vault's access rules (spec 1b.4): may this subject do this action on a secret whose rules come from these levels.  Every path
(routes, commands, scoped views, settings, connections, flows, choices, lists and counts, export) asks :func:`evaluate_secret_access`; nothing else decides."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Union

#: What a rule that lists an action also gives (the ``implies`` table of the fixture).
SECRET_ACTION_IMPLIES: dict[str, list[str]] = {
    "use": ["use"],
    "read": ["read"],
    "reveal": ["read", "reveal"],
    "write": ["use", "read", "write"],
    "admin": ["use", "read", "reveal", "write", "admin"],
}

_RULE_KINDS = ("user", "group", "plugin", "flow", "token")
_RULE_ACTIONS = ("use", "read", "reveal", "write", "admin")
_CONTROL = re.compile(r"[\u0000-\u001f]")


@dataclass
class SecretPerson:
    """A person: a signed-in user, an API token's owner, or an anonymous caller (no ids).  ``admin``: holds the global ``secrets:admin``."""

    admin: bool = False
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    groups: Optional[list[str]] = None
    token_id: Optional[str] = None
    kind: str = field(default="person", init=False)


@dataclass
class SecretMachine:
    """Code that is not a person: a plugin (a setting counts as its provider's plugin, a connection as ``connection:<name>``) or a flow."""

    kind: str
    id: str


SecretSubject = Union[SecretPerson, SecretMachine]


@dataclass
class SecretLevel:
    """One level of the chain a secret's rules come from: the secret itself, then each folder above it."""

    path: str
    rules: list[dict[str, Any]]
    inherit: bool = True


@dataclass
class SecretAccessDecision:
    allowed: bool
    reason: str
    #: The paths of the levels that counted (up to and including the first one with ``inherit`` false).
    effective: list[str] = field(default_factory=list)


def effective_levels(levels: Iterable[SecretLevel]) -> list[SecretLevel]:
    """The levels that count: from the secret up, ending at the first level that does not inherit."""
    out: list[SecretLevel] = []
    for level in levels:
        out.append(level)
        if level.inherit is False:
            break
    return out


def _grants(rule: dict[str, Any], action: str) -> bool:
    return any(action in SECRET_ACTION_IMPLIES.get(a, []) for a in rule.get("actions", []))


def _is_person_rule(rule: dict[str, Any]) -> bool:
    return rule["subject"]["kind"] in ("user", "group", "token")


def _matches_person(rule: dict[str, Any], person: SecretPerson) -> bool:
    kind, id_ = rule["subject"]["kind"], rule["subject"]["id"]
    if kind == "user":
        return (person.user_id is not None and person.user_id == id_) or (person.user_name is not None and person.user_name == id_)
    if kind == "group":
        return id_ in (person.groups or [])
    if kind == "token":
        return person.token_id is not None and person.token_id == id_
    return False


def evaluate_secret_access(levels: Iterable[SecretLevel], subject: SecretSubject, action: str, owner: Optional[str] = None, managed: bool = False) -> SecretAccessDecision:
    """May ``subject`` do ``action`` on a secret whose rules come from ``levels`` (ordered from the secret up)."""
    counted = effective_levels(levels)
    effective = [level.path for level in counted]
    rules = [r for level in counted for r in level.rules]
    if isinstance(subject, SecretPerson):
        if subject.admin:
            return SecretAccessDecision(True, "admin", effective)
        person_rules = [r for r in rules if _is_person_rule(r)]
        if not person_rules or managed:
            return SecretAccessDecision(True, "no_person_rules", effective)
        ok = any(_matches_person(r, subject) and _grants(r, action) for r in person_rules)
        return SecretAccessDecision(ok, "rule" if ok else "denied", effective)
    if managed:
        return SecretAccessDecision(True, "managed", effective)
    if subject.kind == "plugin" and owner is not None and owner == subject.id:
        return SecretAccessDecision(True, "owner", effective)
    if any(r["subject"]["kind"] == subject.kind and r["subject"]["id"] == subject.id and _grants(r, action) for r in rules):
        return SecretAccessDecision(True, "rule", effective)
    if any(level.inherit is False for level in counted):
        return SecretAccessDecision(False, "cut", effective)
    return SecretAccessDecision(True, "baseline", effective)


def subject_of_consumer(consumer: str) -> SecretMachine:
    """The subject a consumer string stands for (``plugin:<id>``, ``flow:<id>``, ``setting:<provider>/<section>/<key>``, ``connection:<name>``)."""
    colon = consumer.find(":")
    kind = consumer if colon < 0 else consumer[:colon]
    rest = "" if colon < 0 else consumer[colon + 1:]
    if kind == "flow":
        return SecretMachine("flow", rest)
    if kind == "plugin":
        return SecretMachine("plugin", rest)
    if kind == "setting":
        return SecretMachine("plugin", rest.split("/")[0])
    if kind == "connection":
        return SecretMachine("plugin", f"connection:{rest}")
    return SecretMachine("plugin", consumer)


def check_secret_rules(value: Any) -> dict[str, Any]:
    """Checks the rules of a write: a list of at most 100 rules, each with a known kind, an id of 1 to 200 characters and known actions.
    Returns ``{"problem": ...}`` or ``{"rules": [...clean rules...]}`` (actions in their canonical order)."""
    if not isinstance(value, list):
        return {"problem": "rules is a list"}
    if len(value) > 100:
        return {"problem": "at most 100 rules"}
    out: list[dict[str, Any]] = []
    for i, raw in enumerate(value):
        subject = raw.get("subject") if isinstance(raw, dict) else None
        kind = subject.get("kind") if isinstance(subject, dict) else None
        id_ = subject.get("id") if isinstance(subject, dict) else None
        actions = raw.get("actions") if isinstance(raw, dict) else None
        if not isinstance(kind, str) or kind not in _RULE_KINDS:
            return {"problem": f"rules.{i}.subject.kind is one of {', '.join(_RULE_KINDS)}"}
        if not isinstance(id_, str) or len(id_) < 1 or len(id_) > 200 or _CONTROL.search(id_):
            return {"problem": f"rules.{i}.subject.id is a name of 1 to 200 characters"}
        if not isinstance(actions, list) or not actions or any(not isinstance(a, str) or a not in _RULE_ACTIONS for a in actions):
            return {"problem": f"rules.{i}.actions lists some of {', '.join(_RULE_ACTIONS)}"}
        out.append({"subject": {"kind": kind, "id": id_}, "actions": [a for a in _RULE_ACTIONS if a in actions]})
    return {"rules": out}
