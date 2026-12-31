"""Site actions: buttons that start a flow (``site.actions``) and the ``action`` link target of a link field.

A port of ``src/site-actions.ts`` of ``@qodalis/site-engine`` (validation, the link as the engine reads it, the
placeholders of an exported theme), proven by the engine's vectors (``site-actions/validation.json`` and
``links.json``). The server decides with these functions what it accepts, so they are as strict as the engine's.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from .site_texts import UNSET, has_lone_surrogate, js_trim, utf16_length

MAX_SITE_ACTIONS = 50
_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
_FLOW_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}", re.ASCII)
_PAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,31}", re.ASCII)
_ROW_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
_CONTROL = re.compile(r"[\u0000-\u001f\u007f]")

# Names the form of an action already uses (a control named like a property of the form takes the property over in a
# browser: every name of a form, an element or a node that is all lower case).
RESERVED_ACTION_FIELDS = (
    "website", "_page", "_block", "_t", "_consent", "_action",
    "action", "method", "target", "enctype", "encoding", "elements", "length", "name", "id", "submit", "reset",
    "autocomplete", "novalidate",
    "title", "lang", "dir", "hidden", "style", "slot", "part", "children", "attributes", "dataset", "inert", "popover",
    "translate", "draggable", "spellcheck", "nonce", "autofocus",
    "click", "focus", "blur", "remove", "append", "prepend", "before", "after", "closest", "matches", "contains",
    "normalize", "animate",
)


def _text(value: Any, maximum: int, minimum: int = 1) -> bool:
    """Text of ``minimum`` (after trimming, as JavaScript's ``trim``) to ``maximum`` code points, without control
    characters and lone surrogates."""
    return (
        isinstance(value, str)
        and len(js_trim(value)) >= minimum
        and len(value) <= maximum
        and _CONTROL.search(value) is None
        and not has_lone_surrogate(value)
    )


def _is_integer(value: Any, low: int, high: int) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        if isinstance(value, float) and (value != value or not value.is_integer()):
            return False
        return low <= value <= high
    except (OverflowError, ValueError):
        return False


def _json_length(value: Any) -> int:
    """The length of ``JSON.stringify(value)`` in UTF-16 units (a lone surrogate is a 6 character escape there); a
    value that cannot be written counts as over any limit."""
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, RecursionError, OverflowError):
        return 1 << 30
    lone = sum(1 for c in text if "\ud800" <= c <= "\udfff")
    return utf16_length(text) + 5 * lone  # a lone surrogate is 1 unit in the text and 6 as JSON


def validate_site_actions(actions: Any = UNSET, page_ids: Optional[Iterable[str]] = None) -> list:
    """Checks ``site.actions``. ``page_ids``: the site's pages (a ``success`` page must be one of them; None: not
    checked). Errors ``{path, code, message}``, paths like ``actions[1].fields[0].name``. Codes: ``invalid_type``,
    ``too_many_actions``, ``invalid_action``, ``invalid_action_id``, ``duplicate_action_id``, ``invalid_action_name``,
    ``invalid_flow_id``, ``invalid_input``, ``input_too_large``, ``too_many_fields``, ``invalid_field_name``,
    ``duplicate_field_name``, ``invalid_field_type``, ``invalid_field_length``, ``invalid_confirm``, ``invalid_success``,
    ``unknown_page``, ``invalid_failure``, ``invalid_limit``. An absent list (``UNSET``, the default) is valid; ``None``
    is not a list."""
    errors: list = []

    def add(path: str, code: str, message: str) -> None:
        errors.append({"path": path, "code": code, "message": message})

    if actions is UNSET:
        return errors
    if not isinstance(actions, list):
        add("actions", "invalid_type", "actions must be a list.")
        return errors
    if len(actions) > MAX_SITE_ACTIONS:
        add("actions", "too_many_actions", "A site has at most %d actions." % MAX_SITE_ACTIONS)
    known_pages = set(page_ids) if page_ids is not None else None
    seen: set = set()
    for i, raw in enumerate(actions[: MAX_SITE_ACTIONS + 1]):
        at = "actions[%d]" % i
        if not isinstance(raw, dict):
            add(at, "invalid_action", "An action must be an object.")
            continue

        def has(key: str, raw: dict = raw) -> bool:
            return raw.get(key) is not None

        action_id = raw.get("id")
        if not isinstance(action_id, str) or not _ID.fullmatch(action_id):
            add(at + ".id", "invalid_action_id", "The id has 1 to 32 characters of A-Z, a-z, 0-9, _ and -.")
        elif action_id in seen:
            add(at + ".id", "duplicate_action_id", "The id %s is used twice." % action_id)
        else:
            seen.add(action_id)
        if not _text(raw.get("name"), 80):
            add(at + ".name", "invalid_action_name", "The name has 1 to 80 characters.")
        if not isinstance(raw.get("enabled"), bool):
            add(at + ".enabled", "invalid_type", "enabled must be true or false.")
        if has("flowId") and (not isinstance(raw["flowId"], str) or not _FLOW_ID.fullmatch(raw["flowId"])):
            add(at + ".flowId", "invalid_flow_id", "flowId is the id of a flow (1 to 64 characters).")
        if has("input"):
            if not isinstance(raw["input"], dict):
                add(at + ".input", "invalid_input", "input is an object of fixed values.")
            elif _json_length(raw["input"]) > 4096:
                add(at + ".input", "input_too_large", "input is at most 4 KB.")
        if has("fields"):
            fields = raw["fields"]
            if not isinstance(fields, list):
                add(at + ".fields", "invalid_type", "fields must be a list.")
            else:
                if len(fields) > 10:
                    add(at + ".fields", "too_many_fields", "An action has at most 10 fields.")
                names: set = set()
                for j, field in enumerate(fields[:11]):
                    fp = "%s.fields[%d]" % (at, j)
                    if not isinstance(field, dict):
                        add(fp, "invalid_type", "A field must be an object.")
                        continue
                    name = field.get("name")
                    if not isinstance(name, str) or not _FIELD_NAME.fullmatch(name) or name in RESERVED_ACTION_FIELDS:
                        add(fp + ".name", "invalid_field_name",
                            "A field name is a-z, 0-9 and _, starting with a letter (1 to 32 characters), and not one the form uses.")
                    elif name in names:
                        add(fp + ".name", "duplicate_field_name", "The field %s is listed twice." % name)
                    else:
                        names.add(name)
                    if field.get("type") not in ("text", "number") or not isinstance(field.get("type"), str):
                        add(fp + ".type", "invalid_field_type", "type is \"text\" or \"number\".")
                    if not _is_integer(field.get("maxLength"), 1, 500):
                        add(fp + ".maxLength", "invalid_field_length", "maxLength is a whole number from 1 to 500.")
        if has("confirm") and not _text(raw["confirm"], 200):
            add(at + ".confirm", "invalid_confirm", "confirm is a question of 1 to 200 characters.")
        if has("success"):
            success = raw["success"]
            if isinstance(success, dict) and len(success) == 1 and "message" in success and _text(success["message"], 300):
                pass  # a message
            elif (
                isinstance(success, dict)
                and len(success) == 1
                and "pageId" in success
                and isinstance(success["pageId"], str)
                and _PAGE_ID.fullmatch(success["pageId"])
            ):
                if known_pages is not None and success["pageId"] not in known_pages:
                    add(at + ".success", "unknown_page", "The page %s does not exist." % success["pageId"])
            else:
                add(at + ".success", "invalid_success",
                    "success is { \"message\": text } or { \"pageId\": a page of the site }.")
        if has("failure") and not _text(raw["failure"], 300):
            add(at + ".failure", "invalid_failure", "failure is a message of 1 to 300 characters.")
        if has("limit"):
            limit = raw["limit"]

            def ok(key: str, maximum: int, limit: Any = limit) -> bool:
                return key not in limit or _is_integer(limit[key], 1, maximum)

            if (
                not isinstance(limit, dict)
                or not ok("perVisitor", 1000)
                or not ok("perSite", 100000)
                or any(k not in ("perVisitor", "perSite") for k in limit)
            ):
                add(at + ".limit", "invalid_limit",
                    "limit is { perVisitor: 1 to 1000, perSite: 1 to 100000 } (runs per hour).")
    return errors


def usable_site_actions(actions: Any) -> dict:
    """The valid actions of a list (an invalid one is dropped), at most 50, as the build uses them: ``{"actions":
    [...], "problems": [...]}``."""
    if not isinstance(actions, list):
        return {"actions": [], "problems": []}
    out: list = []
    problems: list = []
    for i, raw in enumerate(actions[:MAX_SITE_ACTIONS]):
        errs = [e for e in validate_site_actions([raw]) if e["code"] != "unknown_page"]
        if not errs and not any(a["id"] == raw["id"] for a in out):
            out.append(raw)
        else:
            code = errs[0]["code"] if errs else "duplicate_action_id"
            problems.append("site_action_invalid: actions[%d] is skipped (%s)" % (i, code))
    if len(actions) > MAX_SITE_ACTIONS:
        problems.append("site_action_invalid: only the first %d actions are used" % MAX_SITE_ACTIONS)
    return {"actions": out, "problems": problems}


def action_value_ok(name: Any, value: Any) -> bool:
    """Whether ``value`` is a good value for the action field ``name``: text of at most 500 characters (UTF-16 units,
    as the engine counts them) without control characters, or ``{"from": "row", "field": <name>}`` (nothing else in
    it)."""
    if not isinstance(name, str) or not _FIELD_NAME.fullmatch(name) or name in RESERVED_ACTION_FIELDS:
        return False
    if isinstance(value, str):
        return utf16_length(value) <= 500 and _CONTROL.search(value) is None
    return (
        isinstance(value, dict)
        and len(value) == 2
        and value.get("from") == "row"
        and isinstance(value.get("field"), str)
        and _ROW_FIELD.fullmatch(value["field"]) is not None
    )


def action_link(value: Any) -> Optional[dict]:
    """The link as a value the engine reads, or None: ``{"type": "action", "actionId", "values"?}`` (``values`` keeps
    only the entries ``action_value_ok`` accepts and is left out when none is left) or ``{"type": "action",
    "placeholder": <name>}``."""
    if not isinstance(value, dict) or value.get("type") != "action":
        return None
    action_id = value.get("actionId")
    if isinstance(action_id, str) and _ID.fullmatch(action_id):
        values: dict = {}
        raw_values = value.get("values")
        if isinstance(raw_values, dict):
            for key, item in raw_values.items():
                if not action_value_ok(key, item):
                    continue
                values[key] = {"from": "row", "field": item["field"]} if isinstance(item, dict) else item
        link = {"type": "action", "actionId": action_id}
        if values:
            link["values"] = values
        return link
    placeholder = value.get("placeholder")
    if isinstance(placeholder, str) and _text(placeholder, 80):
        return {"type": "action", "placeholder": placeholder}
    return None


def placeholder_action_links(doc: Any, actions: list) -> Any:
    """A copy of a document (or any JSON) in which every action link ``{"type": "action", "actionId"}`` is a
    placeholder ``{"type": "action", "placeholder": <the action's name>}``: what an exported theme carries (no flow, no
    id of the site). An action link of an unknown id becomes the placeholder "Action". The input is not changed."""
    names = {a.get("id"): a.get("name") for a in actions if isinstance(a, dict)}

    def walk(item: Any, depth: int) -> Any:
        if depth > 40:
            return item
        if isinstance(item, list):
            return [walk(x, depth + 1) for x in item]
        if isinstance(item, dict):
            if item.get("type") == "action" and isinstance(item.get("actionId"), str):
                name = names.get(item["actionId"])
                return {"type": "action", "placeholder": name if _text(name, 80) else "Action"}
            return {key: walk(child, depth + 1) for key, child in item.items()}
        return item

    return walk(doc, 0)
