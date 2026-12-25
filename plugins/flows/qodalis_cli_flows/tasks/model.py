"""Tasks for people (contract section 7c): the record, the outcomes and their rules.  A task is a plain dict with the keys of
:data:`..store` (``id, runId, flowId, flowName, nodeId, visit, title, description, form, outcomes, actors, status, claimedBy, ...``)."""

from __future__ import annotations

import re
from typing import Any

from qodalis_cli_server_abstractions.definitions import actors_empty, validate_actors, validate_parameters

from ..model import parse_duration

__all__ = ["DEFAULT_OUTCOMES", "MAX_OUTCOMES", "MAX_TASK_DURATION_MS", "OUTCOME_NAME_PATTERN", "OUTCOME_STYLES", "RESERVED_OUTCOMES", "outcomes_of", "task_ports", "validate_task_config"]

DEFAULT_OUTCOMES = [{"name": "approve", "title": "Approve", "style": "primary"}, {"name": "reject", "title": "Reject", "style": "danger"}]
OUTCOME_NAME_PATTERN = re.compile(r"[a-z][a-zA-Z0-9_]{0,39}\Z")
#: Names an outcome may not take: they are ports of the step besides the outcomes.
RESERVED_OUTCOMES = frozenset(["timeout", "error"])
OUTCOME_STYLES = ("default", "primary", "success", "warning", "danger")
MAX_OUTCOMES = 10
MAX_TASK_DURATION_MS = 30 * 86_400_000


def outcomes_of(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The outcomes of a step's config: the written list, else approve and reject."""
    return config["outcomes"] if isinstance(config.get("outcomes"), list) and config["outcomes"] else [dict(o) for o in DEFAULT_OUTCOMES]


def task_ports(config: dict[str, Any]) -> list[str]:
    """The ports of a task step: one per outcome, ``timeout`` when ``due`` is set."""
    ports = [o["name"] for o in outcomes_of(config) if isinstance(o, dict) and isinstance(o.get("name"), str) and o["name"]]
    return [*ports, "timeout"] if config.get("due") not in (None, "") else ports


def validate_task_config(config: dict[str, Any]) -> list[dict[str, str]]:
    """The problems of the settings of a ``human.task`` node (as written: templates are checked when rendered)."""
    out: list[dict[str, str]] = []

    def add(code: str, field: str, message: str) -> None:
        out.append({"code": code, "field": field, "message": message})

    if "actors" not in config:
        add("missing_field", "actors", "a task needs actors: users, groups or a permission")
    else:
        for i in validate_actors(config["actors"], "actors"):
            add(i["code"], i["field"], i["message"])
        if isinstance(config["actors"], dict) and actors_empty(config["actors"]):
            add("missing_field", "actors", "a task needs actors: users, groups or a permission")
    for i in validate_parameters(config.get("form"), "form"):
        add(i["code"], i["field"], i["message"])
    outcomes = config.get("outcomes")
    if outcomes is not None:
        if not isinstance(outcomes, list) or not 0 < len(outcomes) <= MAX_OUTCOMES:
            add("invalid_field", "outcomes", f"outcomes must be a list of 1 to {MAX_OUTCOMES} outcomes")
        else:
            seen: set[str] = set()
            for i, o in enumerate(outcomes):
                if not isinstance(o, dict) or not isinstance(o.get("name"), str) or not OUTCOME_NAME_PATTERN.match(o["name"]):
                    add("invalid_field", f"outcomes.{i}.name", "an outcome name must match ^[a-z][a-zA-Z0-9_]{0,39}$")
                    continue
                if o["name"] in RESERVED_OUTCOMES:
                    add("invalid_field", f"outcomes.{i}.name", f"{o['name']} cannot be an outcome name (it is a port or a key of a step)")
                elif o["name"] in seen:
                    add("invalid_field", f"outcomes.{i}.name", f"the outcome {o['name']} is used twice")
                seen.add(o["name"])
                if o.get("title") is not None and (not isinstance(o["title"], str) or len(o["title"]) > 100):
                    add("invalid_field", f"outcomes.{i}.title", "title must be text of at most 100 characters")
                if o.get("style") is not None and str(o["style"]) not in OUTCOME_STYLES:
                    add("invalid_field", f"outcomes.{i}.style", "style must be default, primary, success, warning or danger")
    for key in ("due", "remind"):
        v = config.get(key)
        if v is None or v == "":
            continue
        # The format of the duration is the generic check's; here only the limit
        if isinstance(v, str) and "{{" not in v and (parse_duration(v) or 0) > MAX_TASK_DURATION_MS:
            add("invalid_field", key, f"{key} is at most 30 days")
    return out
