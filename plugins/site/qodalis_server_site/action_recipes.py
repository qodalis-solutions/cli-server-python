"""The recipes of "Buttons that start a flow": plain choices ("Email me", "Create a task") that make a flow, so nobody has to know what an event or a trigger is.

A port of the Node plugin's ``action-recipes.ts``.  A recipe is a catalogue entry (what it asks, what it needs installed) and a builder of the flow's definition.
The flows plugin keeps ``{recipe, params, hash}`` on the flow it made, while its draft is what the builder made; the Console edits such a flow through the
recipe's own small form.  Targets are dicts: ``{kind: 'action', siteId, actionId, actionName}``, ``{kind: 'form', siteId, formId, formName}`` and
``{kind: 'event', siteId, recipe, event, formId?, formName?}``."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Optional

from .site_texts import UNSET, js_trim, utf16_length, utf16_slice

Json = dict[str, Any]
Target = dict[str, Any]

#: JavaScript's ``\s``.
_WS = "\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff"
_EMAIL = re.compile("[^" + _WS + "@{}<>,;]+@[^" + _WS + "@{}<>,;]+\\.[^" + _WS + "@{}<>,;]+")
_HTTPS = re.compile("https://[^" + _WS + "]+")
_PLACEHOLDER = re.compile(r"\{\{\s*([^}]*?)\s*\}\}")
_BRACES = re.compile(r"\{\{|\}\}")
_LINE_BREAKS = re.compile("[\\r\\n\\u2028\\u2029]+")


def _where(target: Target) -> str:
    """The part of a template that names what happened, for the text of an email, a task or a call."""
    if target["kind"] == "action":
        return 'The button "{{ trigger.data.actionName }}" was pressed{{ trigger.data.pagePath ? " on " + trigger.data.pagePath : "" }}.'
    if target["kind"] == "form":
        return 'The form "{{ trigger.data.formName }}" was submitted on {{ trigger.data.pagePath }}.'
    return event_recipe(target["recipe"])["text"]  # type: ignore[index]


#: The recipes for what happens on the site itself: which event, its audience permission, the filter besides the site, the text and the label the Flows tab shows.
EVENT_RECIPES: list[Json] = [
    {"id": "entry-approved", "label": "An entry is approved", "description": "When an entry of a form (a guestbook, a review) is approved.", "icon": "check",
     "event": "site:submission-status-changed", "permission": "site:forms", "filter": "data.status == 'approved'", "forms": True,
     "text": 'An entry of the form "{{ trigger.data.formName }}" was approved (submission {{ trigger.data.submissionId }}).'},
    {"id": "page-not-found", "label": "A page is not found", "description": "When a visitor asks for an address the site does not have (sampled).", "icon": "search",
     "event": "site:page-not-found", "permission": "site:read", "filter": "", "forms": False,
     "text": "A visitor asked for {{ trigger.data.path }}, which the site does not have."},
    {"id": "publish-failed", "label": "Publishing fails", "description": "When a publish did not work and nothing went live.", "icon": "alert",
     "event": "site:publish-failed", "permission": "site:read", "filter": "", "forms": False, "text": "Publishing failed: {{ trigger.data.error }}"},
]
EFFECTS = ["email-me", "notify-me", "create-task"]


def _field(name: str, label: str, type_: str, required: bool, default: Optional[str] = None, options: Optional[list[str]] = None, help_: Optional[str] = None) -> Json:
    out: Json = {"name": name, "label": label, "type": type_, "required": required}
    if default is not None:
        out["default"] = default
    if options is not None:
        out["options"] = options
    if help_ is not None:
        out["help"] = help_
    return out


def _step(type_: str, config: Json) -> Json:
    return {"type": type_, "config": config}


def _email_steps(p: dict, t: Target) -> list[Json]:
    return [_step("messaging.send", {"channel": "email", "to": p.get("to"), "subject": p.get("subject") or "Something happened on your site", "body": _where(t)})]


def _notify_steps(p: dict, t: Target) -> list[Json]:
    title = "{{ trigger.data.actionName }}" if t["kind"] == "action" else "Form: {{ trigger.data.formName }}" if t["kind"] == "form" else event_recipe(t["recipe"])["label"]  # type: ignore[index]
    return [_step("action.notify", {"severity": "info", "title": title, "message": p.get("message") or _where(t), "requiredPermission": "admin:access"})]


def _task_steps(p: dict, t: Target) -> list[Json]:
    return [_step("tasks.create", {"project": p.get("project"), "title": p.get("title"), "description": _where(t), "priority": "medium"})]


def _call_steps(p: dict, _t: Target) -> list[Json]:
    return [_step("action.http", {"url": p.get("url"), "method": p.get("method") or "POST"})]


def _flow_steps(p: dict, _t: Target) -> list[Json]:
    return [_step("control.subflow", {"flow": p.get("flow"), "wait": False, "input": {"event": "{{ trigger.data }}"}})]


#: id, label, description, icon, for, needs (plugin, step, permission, hint), fields, steps.
RECIPES: list[Json] = [
    {"id": "email-me", "label": "Email me", "description": "Sends an email each time.", "icon": "mail", "for": ["button", "form"],
     "needs": [{"plugin": "messaging", "step": "messaging.send", "permission": "messaging:send", "hint": "Email needs a mail provider: set one up under Messaging."}],
     "fields": [_field("to", "To", "email", True), _field("subject", "Subject", "text", False, "Something happened on your site")], "steps": _email_steps},
    {"id": "notify-me", "label": "Notify me in the Console", "description": "Shows a notification in the Console each time.", "icon": "bell", "for": ["button", "form"],
     "needs": [{"plugin": "flows", "step": "action.notify", "hint": "Notifications are not available on this server."}],
     "fields": [_field("message", "Message", "textarea", False, help_="Default: what happened and on which page.")], "steps": _notify_steps},
    {"id": "create-task", "label": "Create a task", "description": "Adds a task to a project each time.", "icon": "task", "for": ["button", "form"],
     "needs": [{"plugin": "tasks", "step": "tasks.create", "permission": "tasks:use", "hint": "Tasks are not installed. The flow must also be a member of the project (Tasks, project members)."}],
     "fields": [_field("project", "Project", "project", True), _field("title", "Title", "text", True, "Follow up")], "steps": _task_steps},
    {"id": "call-url", "label": "Call a web address", "description": "Sends a request to an address each time.", "icon": "link", "for": ["button", "form"],
     "needs": [{"plugin": "flows", "step": "action.http", "permission": "http:request", "hint": "Calling an address is not configured on this server."}],
     "fields": [_field("url", "Address", "url", True), _field("method", "Method", "select", False, "POST", ["GET", "POST", "PUT", "PATCH", "DELETE"])], "steps": _call_steps},
    {"id": "run-flow", "label": "Run one of my flows", "description": "Starts a flow you already have, handing it what happened.", "icon": "flow", "for": ["button", "form"],
     "needs": [{"plugin": "flows", "step": "control.subflow", "permission": "flows:run", "hint": "Flows are not available on this server."}],
     "fields": [_field("flow", "Flow", "flow", True)], "steps": _flow_steps},
    {"id": "add-row", "label": "Add a row", "description": "Adds a row to a table or a content type of the site.", "icon": "table", "for": ["button", "form"],
     "needs": [{"plugin": "data", "step": "data.insert", "hint": "Adding rows from a flow is not available on this server yet."}],
     "fields": [_field("table", "Table", "table", True), _field("mapping", "Columns", "mapping", True)], "steps": lambda _p, _t: []},
]


def recipe_ids() -> list[str]:
    return [*(r["id"] for r in RECIPES), *(r["id"] for r in EVENT_RECIPES)]


def is_event_recipe(recipe_id: Any) -> bool:
    return any(e["id"] == recipe_id for e in EVENT_RECIPES)


def event_recipe(recipe_id: Any) -> Optional[Json]:
    """The event of an event recipe, whether a form may narrow it and its label."""
    return next((e for e in EVENT_RECIPES if e["id"] == recipe_id), None)


def _event_fields() -> list[Json]:
    """The fields of an event recipe: what to do (``do``) and the values of that effect (each needed only for its effect)."""
    return [
        _field("do", "What to do", "select", True, "notify-me", list(EFFECTS)),
        _field("to", "To", "email", False, help_="For email-me."),
        _field("subject", "Subject", "text", False, help_="For email-me."),
        _field("message", "Message", "textarea", False, help_="For notify-me."),
        _field("project", "Project", "project", False, help_="For create-task."),
        _field("title", "Title", "text", False, help_="For create-task."),
    ]


def recipe_catalogue(env: Json) -> list[Json]:
    """The catalogue as the caller sees it: each need says whether it is installed and, with a permission, whether the caller holds it.  ``env``:
    ``{flows: bool, step: (type) -> bool, can: (permission) -> bool}``."""

    def flows_need() -> Json:
        return {"plugin": "flows", "installed": env["flows"], "permission": "flows:publish", "allowed": bool(env["can"]("flows:publish")),
                "hint": "Flows must be installed, and you need to be allowed to publish flows."}

    events = [{"id": e["id"], "label": e["label"], "description": e["description"], "icon": e["icon"], "for": ["event"], "needs": [flows_need()], "fields": _event_fields()}
              for e in EVENT_RECIPES]
    out: list[Json] = []
    for r in RECIPES:
        needs = [flows_need()]
        for n in r["needs"]:
            installed = bool(env["flows"] and (env["step"](n["step"]) if n.get("step") else True))
            need: Json = {"plugin": n["plugin"], "installed": installed}
            if n.get("permission"):
                need["permission"] = n["permission"]
                need["allowed"] = bool(env["can"](n["permission"]))
            need["hint"] = n["hint"]
            needs.append(need)
        out.append({"id": r["id"], "label": r["label"], "description": r["description"], "icon": r["icon"], "for": list(r["for"]), "fields": [dict(f) for f in r["fields"]], "needs": needs})
    return [*out, *events]


def unmet_needs(recipe: Json) -> list[Json]:
    """The needs a recipe has that are not met for this caller (empty: go ahead)."""
    return [n for n in recipe["needs"] if not n["installed"] or n.get("allowed") is False]


def check_params(recipe_id: str, params: Any = UNSET) -> Json:
    """The values of a recipe's fields as text, checked: ``{values, problems}`` (``problems`` are ``{field, message}``).  Unknown names are refused."""
    given = params if isinstance(params, dict) else {}
    if is_event_recipe(recipe_id):
        effect = given["do"] if isinstance(given.get("do"), str) else "notify-me"
        if effect not in EFFECTS:
            return {"values": {}, "problems": [{"field": "do", "message": f"What to do must be one of {', '.join(EFFECTS)}"}]}
        inner = check_params(effect, {k: v for k, v in given.items() if k != "do"})
        return {"values": {"do": effect, **inner["values"]}, "problems": inner["problems"]}
    spec = next(r for r in RECIPES if r["id"] == recipe_id)
    problems: list[Json] = []
    if params is not UNSET and not isinstance(params, dict):
        problems.append({"field": "params", "message": "params must be an object"})
    for key in given:
        if not any(f["name"] == key for f in spec["fields"]):
            problems.append({"field": key, "message": f"{key} is not a field of this recipe"})
    values: dict[str, str] = {}
    for f in spec["fields"]:
        raw = given.get(f["name"])
        if raw is None or raw == "":
            if f["required"]:
                problems.append({"field": f["name"], "message": f"{f['label']} is required"})
            elif f.get("default") is not None:
                values[f["name"]] = f["default"]
            continue
        if not isinstance(raw, str) and not (f["type"] == "mapping" and isinstance(raw, (dict, list))):
            problems.append({"field": f["name"], "message": f"{f['label']} must be text"})
            continue
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
        # Only subject, message and title are texts a person may write templates in; everything that decides WHERE something goes is typed once, as a literal
        literal = not (f["type"] in ("text", "textarea"))
        if f["type"] == "text":
            text = js_trim(_LINE_BREAKS.sub(" ", text))
        if utf16_length(text) > (2000 if f["type"] == "textarea" else 500):
            problems.append({"field": f["name"], "message": f"{f['label']} is too long"})
        elif literal and _BRACES.search(text):
            problems.append({"field": f["name"], "message": f"{f['label']} must be written out: it cannot hold a {{{{ }}}} placeholder"})
        elif f["type"] == "email":
            addresses = [a for a in (js_trim(x) for x in re.split(r"[,;]", text)) if a]
            if not addresses or len(addresses) > 5 or any(_EMAIL.fullmatch(a) is None for a in addresses):
                problems.append({"field": f["name"], "message": f"{f['label']} must be one to five email addresses"})
            else:
                values[f["name"]] = ", ".join(addresses)
        elif f["type"] == "url" and _HTTPS.fullmatch(text) is None:
            problems.append({"field": f["name"], "message": f"{f['label']} must be an https address"})
        elif f["type"] == "select" and text not in (f.get("options") or []):
            problems.append({"field": f["name"], "message": f"{f['label']} must be one of {', '.join(f['options'])}"})
        else:
            values[f["name"]] = text
    return {"values": values, "problems": problems}


_WORDS = {"pagePath": "the page", "pageTitle": "the page", "actionName": "the button", "path": "the address", "error": "the error", "formName": "the form",
          "submissionId": "the entry", "siteName": "the site", "status": "the status", "referrer": "the referring page"}
_FIELD_REF = re.compile(r"trigger\.data\.fields\.([A-Za-z0-9_]+)")
_DATA_REF = re.compile(r"trigger\.data\.data\.([A-Za-z0-9_]+)")
_LAST_WORD = re.compile(r"([A-Za-z0-9_]+)\s*$")


def plain_text(text: str) -> str:
    """A text with its ``{{ ... }}`` placeholders written as words ("the page", "the visitor's name"): what a person reads in a sentence."""

    def word(match: "re.Match[str]") -> str:
        expr = match.group(1)
        field = _FIELD_REF.match(expr) or _DATA_REF.match(expr)
        if field:
            return "the " + field.group(1).replace("_", " ")
        last = _LAST_WORD.search(expr)
        return _WORDS.get(last.group(1) if last else "", "something")

    return _PLACEHOLDER.sub(word, text)


EVENT_LABELS = {
    "site:published": "The site is published", "site:page-published": "A page is published", "site:page-saved": "A page is saved",
    "site:page-unpublished": "A page is taken offline", "site:publish-failed": "Publishing fails", "site:page-not-found": "A page is not found",
    "site:media-added": "A file is added", "site:form-submitted": "A form is submitted", "site:submission-status-changed": "An entry changes status",
    "site:action-pressed": "A button is pressed", "site:theme-applied": "A theme is applied", "site:theme-installed": "A theme is installed",
    "site:theme-removed": "A theme is removed", "site:address-changed": "The address of the site changes",
}


def event_label(event: str) -> str:
    """The words for an event of the site (other events: the event's own name)."""
    return EVENT_LABELS.get(event, event)


_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def human_schedule(cron: str) -> str:
    """A cron expression in words for the usual shapes ("Every Monday at 03:00"); anything else: "On a schedule (...)"."""
    f = re.split(r"\s+", js_trim(cron))
    if len(f) == 5:
        m, h, dom, mon, dow = f

        def two(n: str) -> str:
            return n.rjust(2, "0")

        digits = lambda s, n=2: re.fullmatch(r"\d{1,%d}" % n, s, re.ASCII) is not None  # noqa: E731
        if digits(m) and digits(h) and dom == "*" and mon == "*":
            if dow == "*":
                return f"Every day at {two(h)}:{two(m)}"
            if re.fullmatch(r"[0-7]", dow):
                return f"Every {_DAYS[int(dow) % 7]} at {two(h)}:{two(m)}"
        if re.fullmatch(r"\*/\d+", m, re.ASCII) and h == "*" and dom == "*" and mon == "*" and dow == "*":
            return f"Every {m[2:]} minutes"
        if digits(m) and h == "*" and dom == "*" and mon == "*" and dow == "*":
            return "Every hour" if m == "0" else f"Every hour at minute {m}"
    return f"On a schedule ({cron})"


def _js_text(value: Any) -> str:
    """``String(value ?? '')`` of a stored recipe value."""
    return "" if value is None else str(value)


_MASKED_SENTENCES = {"email-me": "send an email", "notify-me": "notify me in the Console", "create-task": "create a task", "call-url": "call an address", "run-flow": "run a flow"}


def recipe_sentence(recipe_id: str, params: dict, masked: bool = False) -> str:
    """The sentence the Flows tab shows for what the recipe does.  ``masked``: for someone who may not read flows, the sentence says what is done and not to
    whom or where (no address, project, task title or flow name)."""
    if is_event_recipe(recipe_id):
        return recipe_sentence(_js_text(params["do"] if params.get("do") is not None else "notify-me"), params, masked)
    if masked:
        return _MASKED_SENTENCES.get(recipe_id, recipe_id)

    def p(name: str) -> str:
        return plain_text(_js_text(params.get(name)))

    if recipe_id == "email-me":
        return f"email {p('to')}"
    if recipe_id == "notify-me":
        return "notify me in the Console"
    if recipe_id == "create-task":
        return f'create a task "{p("title")}" in {p("project")}'
    if recipe_id == "call-url":
        return f"{p('method') or 'POST'} {p('url')}"
    if recipe_id == "run-flow":
        return f"run the flow {p('flow')}"
    return recipe_id


def _quote(s: str) -> str:
    return "'" + s.replace("'", "\\'") + "'"


def build_recipe_flow(recipe_id: str, values: dict, target: Target) -> Json:
    """The flow a recipe makes: a trigger on the event of the button (or form), the recipe's steps, an end.  The permissions are the event's audience and the steps'."""
    event = event_recipe(recipe_id) if target["kind"] == "event" else None
    spec = next(r for r in RECIPES if r["id"] == (values.get("do") if event else recipe_id))
    kind = target["kind"]
    if kind == "event":
        parts = [f"data.siteId == {_quote(target['siteId'])}", *([event["filter"]] if event["filter"] else []),  # type: ignore[index]
                 *([f"data.formId == {_quote(target['formId'])}"] if target.get("formId") else [])]
        filter_ = " && ".join(parts)
    elif kind == "action":
        filter_ = f"data.siteId == {_quote(target['siteId'])} && data.actionId == {_quote(target['actionId'])}"
    else:
        filter_ = f"data.siteId == {_quote(target['siteId'])} && data.formId == {_quote(target['formId'])}"
    trigger = {"id": "trigger", "type": "trigger.event",
               "config": {"event": target["event"] if kind == "event" else "site:action-pressed" if kind == "action" else "site:form-submitted", "filter": filter_}}
    steps = [{"id": f"step{i + 1}", "type": s["type"], "config": s["config"]} for i, s in enumerate(spec["steps"](values, target))]
    nodes = [trigger, *steps, {"id": "done", "type": "control.end", "config": {}}]
    edges = [{"id": f"e{i}", "from": n["id"], "to": nodes[i + 1]["id"], "port": "out"} for i, n in enumerate(nodes[:-1])]
    permissions = [event["permission"] if event else "site:edit" if kind == "action" else "site:forms", *(n["permission"] for n in spec["needs"] if n.get("permission"))]
    unique = list(dict.fromkeys(permissions))
    head = (event["label"] + (f" ({target['formName']})" if kind == "event" and target.get("formName") else "")) if event else target["actionName"] if kind == "action" else target["formName"]
    return {"definition": {"schema": 1, "nodes": nodes, "edges": edges, "permissions": unique, "scope": {"plugin": "site", "id": target["siteId"]}},
            "title": utf16_slice(f"{head}: {recipe_sentence(recipe_id, values)}", 200)}
