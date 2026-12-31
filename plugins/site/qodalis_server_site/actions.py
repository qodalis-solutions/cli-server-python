"""Buttons that start a flow: the actions of a site, their recipes, the checked and counted public press, the automations list, test runs.

A port of the Node plugin's ``actions.ts`` (with the changes of its reviews 2 and 3).  The server does not render: the engine's build of the buttons is the
client's job; the server stores and validates the actions (``site.actions``, the engine's rules in :mod:`site_actions`) and answers the press.

The public press (``POST /api/qd/site/public/sites/{siteId}/actions/{actionId}``) is a security boundary: an unknown, switched-off or unbound action is 404, a site
in maintenance or never published takes no press (503), and every other refusal is counted (in memory, written to the action's counter row at most once a second)
and answers one generic body.  Limits are per process, in memory, bounded, and fail closed."""

from __future__ import annotations

import json
import math
import re
import secrets
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlsplit

from qodalis_server_abstractions.js_compat import js_number_to_string

from .action_recipes import (
    build_recipe_flow, check_params, event_label, event_recipe, human_schedule, is_event_recipe, plain_text, recipe_catalogue, recipe_ids, recipe_sentence, unmet_needs,
)
from .model import LIMITS, RevisionConflictError, SITE_PUBLIC_PREFIX, SiteError, SitePermissions, Record, new_id, to_iso
from .site_actions import validate_site_actions
from .site_texts import UNSET, js_trim, utf16_length

Json = dict[str, Any]

#: The event a press publishes; flows start from it with an ordinary event trigger.
SITE_ACTION_PRESSED_EVENT = "site:action-pressed"

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
DEFAULT_PER_VISITOR = 10
DEFAULT_PER_SITE = 1000
#: A press sooner than this after the page opened is a script, not a person (``_t`` is sent by the forms script; without it the time is not checked).
MIN_PRESS_MS = 600
#: What a person may raise an action's limits to (per hour): beyond it a button is a relay.
MAX_PER_VISITOR = 100
MAX_PER_SITE = 10_000
DEFAULT_SUCCESS = "Done."
DEFAULT_FAILURE = "That did not work. Please try again later."
#: How long the counters of a press are kept.
PRESS_KEEP_DAYS = 90
#: The most visitor keys kept per action and hour; past it new visitors share one overflow bucket (fail closed).
MAX_VISITOR_KEYS = 10_000
#: The most actions the limiter keeps an entry for (one per action that was pressed in the last hours; entries of an older hour are dropped past it).
MAX_LIMITED_ACTIONS = 20_000
#: The wider (IPv6 /48) bucket allows this many times the per-visitor limit.
WIDE_FACTOR = 10

_PAGE_PATH = re.compile(r"/[A-Za-z0-9._~\-/%]*", re.ASCII)
_NUMBER = re.compile(r"-?\d{1,15}(\.\d{1,6})?", re.ASCII)
_CONTROLS = re.compile("[\\u0000-\\u001f\\u007f\\u2028\\u2029]+")
_MAPPED = re.compile(r"::ffff:(\d+\.\d+\.\d+\.\d+)", re.IGNORECASE)
_HEX_PREFIX = re.compile(r"[0-9a-fA-F]+")
_JS_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", re.ASCII)


@dataclass
class _Caller:
    """A caller as the flows and tasks plugins know one (``can``, the person's id and name, nothing else)."""

    can: Callable[[str], bool]
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    permissions: Optional[list] = None
    groups: Optional[list] = None
    token_id: Optional[str] = None
    flow: Optional[dict] = None


SYSTEM_FLOWS = _Caller(can=lambda _p: True, user_id="system", user_name="system")


def _flows_caller(caller: Any) -> _Caller:
    return _Caller(can=lambda p: bool(caller.can(p)), user_id=caller.user_id, user_name=caller.name)


def _iso(ms: float) -> str:
    from datetime import datetime, timezone

    return to_iso(datetime.fromtimestamp(ms / 1000, tz=timezone.utc))  # type: ignore[return-value]


def _one_line(value: str) -> str:
    """A value as one line of text: control characters (CR, LF, NUL, ...) are removed, so it can be put in a subject or a header."""
    return js_trim(_CONTROLS.sub(" ", value))


def _js_number(value: Any) -> float:
    """``Number(value)`` of a posted value."""
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list):
        return _js_number(value[0]) if len(value) == 1 else 0.0 if not value else math.nan
    if not isinstance(value, str):
        return math.nan
    text = js_trim(value)
    if text == "":
        return 0.0
    if _JS_NUMBER.fullmatch(text):
        return float(text)
    if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
        return float(int(text, 16))
    if re.fullmatch(r"0[bB][01]+", text):
        return float(int(text[2:], 2))
    if re.fullmatch(r"0[oO][0-7]+", text):
        return float(int(text[2:], 8))
    if text in ("Infinity", "+Infinity"):
        return math.inf
    if text == "-Infinity":
        return -math.inf
    return math.nan


def _parse_hex(group: str) -> int:
    """``parseInt(group || '0', 16) || 0``."""
    found = _HEX_PREFIX.match(group or "0")
    return int(found.group(0), 16) if found else 0


def _v6_prefix(ip: Optional[str], bits: int) -> Optional[str]:
    if not ip:
        return ip
    mapped = _MAPPED.fullmatch(ip)
    if mapped:
        return mapped.group(1)
    if ":" not in ip:
        return ip
    head = ip.split("%")[0]
    left, _, right = head.partition("::")
    groups = left.split(":") if left else []
    tail = right.split(":") if right else []
    if "::" in head:
        full = [*groups, *(["0"] * max(0, 8 - len(groups) - len(tail))), *tail]
    else:
        full = groups
    numbers = [_parse_hex(g) for g in full]
    keep = [(g & 0xFF00 if bits == 56 and i == 3 else g) for i, g in enumerate(numbers[: 3 if bits == 48 else 4])]
    return ":".join(format(g, "x") for g in keep) + f"::/{bits}"


def ip_key(ip: Optional[str]) -> Optional[str]:
    """The address a limit counts: an IPv6 address by its /56 (one person holds billions of /64s), an IPv4-mapped one as IPv4."""
    return _v6_prefix(ip, 56)


def ip_wide_key(ip: Optional[str]) -> Optional[str]:
    """The wider bucket of an IPv6 address (its /48, what a home or an office is given); None for IPv4 (no second bucket)."""
    return _v6_prefix(ip, 48) if ip and ":" in ip and not _MAPPED.fullmatch(ip) else None


class _Window:
    __slots__ = ("start", "site", "visitors", "wide", "overflow")

    def __init__(self, start: int) -> None:
        self.start = start
        self.site = 0
        self.visitors: dict[str, int] = {}
        self.wide: dict[str, int] = {}
        self.overflow = 0


class PressLimiter:
    """The hour limits of the public press, in memory.  One entry per action holds that action's site total (never evicted by what visitors do) and its own
    bounded map of visitor keys: when the map is full, a new visitor counts in one shared overflow bucket against the per-visitor limit, so a flood of addresses
    ends in refusals, never in a reset budget.  An IPv6 address counts by its /56 and, in a second and wider bucket, by its /48."""

    def __init__(self) -> None:
        self._entries: dict[str, _Window] = {}

    def hit(self, site_id: str, action_id: str, visitor: Optional[str], wide: Optional[str], limits: Json, now: float) -> str:
        """Counts one press; the outcome says which limit refused it (nothing is counted past a refusal): ``ok``, ``limit_visitor`` or ``limit_site``."""
        start = int(now // HOUR_MS) * HOUR_MS
        key = f"{site_id}:{action_id}"
        w = self._entries.get(key)
        if w is None or w.start != start:
            w = _Window(start)
            self._entries[key] = w
            if len(self._entries) > MAX_LIMITED_ACTIONS:
                for k in [k for k, e in self._entries.items() if e.start != start]:
                    del self._entries[k]
        per_visitor, per_site = limits["perVisitor"], limits["perSite"]
        if visitor is not None:
            if per_visitor < 1:
                return "limit_visitor"
            if visitor in w.visitors or len(w.visitors) < MAX_VISITOR_KEYS:
                if w.visitors.get(visitor, 0) >= per_visitor:
                    return "limit_visitor"
            elif w.overflow >= per_visitor:
                return "limit_visitor"
            if wide is not None and w.wide.get(wide, 0) >= per_visitor * WIDE_FACTOR:
                return "limit_visitor"
        if w.site >= per_site:
            return "limit_site"
        w.site += 1
        if visitor is not None:
            if visitor in w.visitors or len(w.visitors) < MAX_VISITOR_KEYS:
                w.visitors[visitor] = w.visitors.get(visitor, 0) + 1
            else:
                w.overflow += 1
            if wide is not None and (wide in w.wide or len(w.wide) < MAX_VISITOR_KEYS):
                w.wide[wide] = w.wide.get(wide, 0) + 1
        return "ok"


def _blocks_of(blocks: Any):
    """Every block of a document, depth first (``id``, ``settings``)."""
    if not isinstance(blocks, list):
        return
    for b in blocks:
        if isinstance(b, dict):
            yield {"id": b.get("id"), "settings": b.get("settings")}
            yield from _blocks_of(b.get("children"))


def _dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def _split_host(host: str) -> Optional[tuple]:
    """``new URL("http://" + host)``: the host name (lower case, IPv6 in brackets) and the port as text (``""`` for none or the default of http), or ``None``."""
    try:
        parts = urlsplit("http://" + host)
        name = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if not name:
        return None
    return (f"[{name}]" if ":" in name else name), ("" if port is None or port == 80 else str(port))


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_of(value: str) -> str:
    """``new URL(value).origin`` for an http(s) address: scheme, host and port (the default port left out), lower case; ``""`` for anything else."""
    try:
        parts = urlsplit(js_trim(value))
        scheme = parts.scheme.lower()
        name = parts.hostname
        port = parts.port
    except ValueError:
        return ""
    if scheme not in _DEFAULT_PORTS or not name:
        return ""
    host = f"[{name}]" if ":" in name else name
    return f"{scheme}://{host}" + ("" if port is None or port == _DEFAULT_PORTS[scheme] else f":{port}")


def _query_number(query: Any, name: str, default: int) -> int:
    """``Number(query[name]) || default`` of a paging value."""
    raw = query.get(name) if query is not None else None
    if raw is None:
        return default
    n = _js_number(raw)
    return int(n) if n == n and not math.isinf(n) and n != 0 else default


class SiteActions:
    """The actions of a site: the things its buttons start, their flows made from recipes, the public press, the counters."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self.limiter = PressLimiter()
        self._warned_forwarded = False
        #: Refusals not yet written to the counter rows: per action, flushed at most once a second.
        self._refusals: dict[str, Json] = {}

    # ------------------------------------------------------------------ plumbing

    @property
    def store(self) -> Any:
        return self.service.store

    def _now_ms(self) -> int:
        return int(self.service._now().timestamp() * 1000)

    def _port(self) -> Any:
        provider = self.service.options.flows
        flows = provider() if provider else None
        return flows if flows is not None and callable(getattr(flows, "get", None)) and callable(getattr(flows, "create", None)) else None

    def _tasks(self) -> Any:
        provider = getattr(self.service.options, "tasks", None)
        tasks = provider() if provider else None
        return tasks if tasks is not None and callable(getattr(tasks, "get_members", None)) and callable(getattr(tasks, "set_members", None)) else None

    def _flows_or_raise(self) -> Any:
        flows = self._port()
        if flows is None:
            raise SiteError("the flows plugin is not installed", 409, None, "flows_missing")
        return flows

    @property
    def available(self) -> bool:
        """``site.flows`` of the bundle: whether the host can start a flow (without it the engine leaves the buttons out)."""
        return self._port() is not None

    def _require(self, caller: Any, permission: str) -> None:
        self.service.require(caller, permission)

    async def _require_site(self, site_id: str) -> Record:
        return await self.service.require_site(site_id)

    # ------------------------------------------------------------------ refusal counters

    async def _note_refusal(self, site_id: str, action_id: str, reason: str, at: int) -> None:
        key = f"{site_id}\n{action_id}"
        r = self._refusals.get(key)
        if r is None:
            r = {"siteId": site_id, "actionId": action_id, "count": 0, "reason": reason, "at": at, "flushedAt": 0}
            self._refusals[key] = r
        r["count"] += 1
        r["reason"] = reason
        r["at"] = at
        if at - r["flushedAt"] >= 1000:
            await self.flush_refusals(key)

    async def flush_refusals(self, only: Optional[str] = None) -> None:
        """Writes the pending refusals of an action (or of all) to its counter row."""
        for key, r in list(self._refusals.items()):
            if only and key != only:
                continue
            if not r["count"]:
                continue
            count = r["count"]
            r["count"] = 0
            r["flushedAt"] = r["at"]
            try:
                await self.store.add_refusals(r["siteId"], r["actionId"], count, _iso(r["at"]), r["reason"])
            except Exception:
                r["count"] += count
                raise

    # ------------------------------------------------------------------ recipes

    def _environment(self, caller: Any) -> Json:
        flows = self._port()

        def step(type_: str) -> bool:
            kind = getattr(flows, "step_kind", None) if flows is not None else None
            found = kind(type_) if callable(kind) else None
            return bool(found and found.get("available"))

        return {"flows": flows is not None, "step": step, "can": caller.can}

    def recipes(self, caller: Any) -> Json:
        """``GET /action-recipes``."""
        return {"items": recipe_catalogue(self._environment(caller))}

    async def from_recipe(self, site_id: str, body: Any, caller: Any) -> Json:
        """``POST /sites/{id}/actions/from-recipe``."""
        self._require(caller, SitePermissions.EDIT)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        recipe_id = body["recipe"] if isinstance(body.get("recipe"), str) else ""
        catalogue = recipe_catalogue(self._environment(caller))
        recipe = next((r for r in catalogue if r["id"] == recipe_id), None)
        if recipe is None or recipe_id not in recipe_ids():
            raise SiteError(f'there is no recipe "{recipe_id}"', 400, "recipe", "recipe_unknown")
        site = await self._require_site(site_id)
        target = body.get("target") if isinstance(body.get("target"), dict) else None
        if target is None or target.get("kind") not in ("button", "form", "event"):
            raise SiteError('target must be { kind: "button", pageId, blockId, field }, { kind: "form", formId } or { kind: "event", event, formId? }', 400, "target", "invalid_target")
        if target["kind"] not in recipe["for"]:
            raise SiteError(f'the recipe "{recipe_id}" is not for a {target["kind"]}', 400, "target", "invalid_target")
        # an event recipe does what its `do` says: that effect's needs count too
        wanted = body["params"].get("do") if isinstance(body.get("params"), dict) else None
        effect = next((r for r in catalogue if r["id"] == wanted), None) if is_event_recipe(recipe_id) and isinstance(wanted, str) else None
        unmet = [*unmet_needs(recipe), *([n for n in unmet_needs(effect) if n["plugin"] != "flows"] if effect else [])]
        if unmet:
            raise SiteError(f'the recipe "{recipe_id}" needs: {" ".join(n["hint"] for n in unmet)}', 409, None, "recipe_needs", {"needs": unmet})
        checked = check_params(recipe_id, body["params"] if "params" in body else UNSET)
        if checked["problems"]:
            first = checked["problems"][0]
            raise SiteError(first["message"], 400, first["field"], "invalid_params", {"errors": checked["problems"]})
        flows = self._flows_or_raise()
        checked["values"] = await self._resolve_params(recipe_id, checked["values"], caller)
        success = self._read_success(body.get("success"))
        failure = self._read_text(body.get("failure"), "failure", 300)
        confirm = self._read_text(body.get("confirm"), "confirm", 200)

        form: Optional[Record] = None
        if target["kind"] == "button":
            page = await self.store.get_page(target["pageId"]) if isinstance(target.get("pageId"), str) else None
            if not page or page["siteId"] != site["id"]:
                raise SiteError("the page is not a page of this site", 400, "target", "unknown_page")
            name = self._read_text(body.get("name"), "name", 100) or f"Button on {page['title']}"
            recipe_target: Json = {"kind": "action", "siteId": site["id"], "actionId": self._new_action_id(), "actionName": name}
        elif target["kind"] == "event":
            spec = event_recipe(recipe_id)
            assert spec is not None
            if target.get("event") is not None and target["event"] != spec["event"]:
                raise SiteError(f'the recipe "{recipe_id}" is for the event {spec["event"]}', 400, "target", "invalid_target")
            form_id = target.get("formId")
            if form_id is not None and form_id != "":
                if not spec["forms"]:
                    raise SiteError(f'the recipe "{recipe_id}" is not about a form', 400, "target", "invalid_target")
                form = await self.store.get_form(form_id) if isinstance(form_id, str) else None
                if not form or form["siteId"] != site["id"]:
                    raise SiteError("the form is not a form of this site", 400, "target", "unknown_form")
            recipe_target = {"kind": "event", "siteId": site["id"], "recipe": recipe_id, "event": spec["event"], **({"formId": form["id"], "formName": form["name"]} if form else {})}
        else:
            form = await self.store.get_form(target["formId"]) if isinstance(target.get("formId"), str) else None
            if not form or form["siteId"] != site["id"]:
                raise SiteError("the form is not a form of this site", 400, "target", "unknown_form")
            recipe_target = {"kind": "form", "siteId": site["id"], "formId": form["id"], "formName": form["name"]}

        made = build_recipe_flow(recipe_id, checked["values"], recipe_target)
        fc = _flows_caller(caller)
        flow = await self._make_flow(flows, fc, made, recipe_id, checked["values"], recipe_target)
        try:
            await self._grant_project(flow["id"], self._project_of(recipe_id, checked["values"]), caller)
        except BaseException:
            await self._remove_quietly(flows, flow["id"])
            raise
        if recipe_target["kind"] != "action":
            return {"flow": {"id": flow["id"], "name": flow["name"]}}
        try:
            action: Json = {"id": recipe_target["actionId"], "name": recipe_target["actionName"], "enabled": True, "flowId": flow["id"],
                            **({"confirm": confirm} if confirm else {}), **({"success": success} if success else {}), **({"failure": failure} if failure else {})}
            saved = await self._save(site["id"], caller, action, "create")
            return {"action": saved, "flow": {"id": flow["id"], "name": flow["name"]}, "link": {"type": "action", "actionId": action["id"]}}
        except BaseException:
            await self._remove_quietly(flows, flow["id"])
            raise

    @staticmethod
    async def _remove_quietly(flows: Any, flow_id: str) -> None:
        try:
            await flows.remove(SYSTEM_FLOWS, flow_id, force=True)
        except Exception:  # noqa: BLE001
            pass

    async def _resolve_params(self, recipe_id: str, values: dict, caller: Any) -> dict:
        """The values of a recipe as they are kept: ``url`` must be one the HTTP step may call now (the step checks again when it runs), ``flow`` is a flow the
        person may read and is kept as its id.  Raises ``invalid_params`` per field."""
        out = dict(values)
        flows = self._port()

        def bad(field: str, message: str) -> SiteError:
            return SiteError(message, 400, field, "invalid_params", {"errors": [{"field": field, "message": message}]})

        check = getattr(flows, "check_http_target", None) if flows is not None else None
        if out.get("url") and callable(check):
            why = check(out["url"])
            if why:
                raise bad("url", why)
        if recipe_id == "run-flow" and out.get("flow") and flows is not None:
            if not caller.can("flows:read"):
                raise bad("flow", "naming a flow needs flows:read")
            try:
                out["flow"] = (await flows.get(_flows_caller(caller), out["flow"]))["id"]
            except Exception:  # noqa: BLE001
                raise bad("flow", "there is no such flow, or you may not see it") from None
        return out

    @staticmethod
    def _project_of(recipe_id: str, values: dict) -> Optional[str]:
        """The tasks project a recipe's flow writes to, if it makes tasks."""
        return values.get("project") if recipe_id == "create-task" or (is_event_recipe(recipe_id) and values.get("do") == "create-task") else None

    async def _grant_project(self, flow_id: str, project: Optional[str], caller: Any) -> None:
        """A flow that makes tasks must be a member of the project: the recipe adds it, as the person (so only someone who may manage that project's members can),
        and says so in ``recipe_needs`` when they may not.  Nothing to do without the tasks plugin or without a project."""
        tasks = self._tasks()
        if tasks is None or not project:
            return
        tc = _flows_caller(caller)
        try:
            current = (await tasks.get_members(tc, project))["items"]
            if any(m["kind"] == "flow" and m["subjectId"] == flow_id for m in current):
                return
            await tasks.set_members(tc, project, {"members": [*({"kind": m["kind"], "subjectId": m["subjectId"], "role": m["role"]} for m in current),
                                                              {"kind": "flow", "subjectId": flow_id, "role": "member"}]})
        except Exception as err:  # noqa: BLE001
            status = getattr(err, "status", None)
            if status == 404:
                raise SiteError(f'there is no project "{project}" you can use', 400, "project", "invalid_params",
                                {"errors": [{"field": "project", "message": f'There is no project "{project}"'}]}) from None
            message = getattr(err, "message", None) or str(err)
            hint = (f"Only an admin of the project {project} can let a flow add tasks to it: ask one to make this, or to make you an admin." if status == 403
                    else f"The flow could not be added to the project {project}: {message or 'the project refused it'}.")
            need = {"plugin": "tasks", "installed": True, "permission": f"admin of the project {project}", "allowed": False, "hint": hint}
            raise SiteError(hint, 409, None, "recipe_needs", {"needs": [need]}) from None

    async def _move_project(self, flow_id: str, before: Optional[str], after: Optional[str], caller: Any) -> None:
        """The recipe moved to another project (or to none): the flow is a member of the new one and no longer of the old one."""
        await self._grant_project(flow_id, after, caller)
        tasks = self._tasks()
        if tasks is None or not before or before == after:
            return
        everything = _Caller(can=lambda _p: True, user_id=caller.user_id, user_name=caller.name)
        try:
            current = (await tasks.get_members(everything, before))["items"]
            if any(m["kind"] == "flow" and m["subjectId"] == flow_id for m in current):
                await tasks.set_members(everything, before, {"members": [{"kind": m["kind"], "subjectId": m["subjectId"], "role": m["role"]} for m in current
                                                                         if not (m["kind"] == "flow" and m["subjectId"] == flow_id)]})
        except Exception:  # noqa: BLE001
            pass  # the old project is gone or has no admin left: nothing to take the flow out of

    async def _make_flow(self, flows: Any, fc: _Caller, made: Json, recipe_id: str, values: dict, target: Json) -> Json:
        """A flow made by a recipe: created with its marker, published and switched on; taken back when a step fails."""
        if target["kind"] == "action":
            part = target["actionId"]
        elif target["kind"] == "event":
            part = target["recipe"] + ("-" + target["formId"][-6:].lower() if target.get("formId") else "")
        else:
            part = target["formId"][-8:].lower()
        base = re.sub(r"^[^a-z]+", "s", re.sub(r"[^a-z0-9-]", "-", f"site-{part}".lower()))[:52]
        flow: Optional[Json] = None
        for i in range(20):
            if flow:
                break
            name = base if i == 0 else f"{base}-{i + 1}"
            try:
                flow = await flows.create(fc, {"name": name, "title": made["title"], "description": f"Made by the site for {recipe_sentence(recipe_id, values)}",
                                                "definition": made["definition"], "recipe": {"recipe": recipe_id, "params": values}})
            except Exception as err:  # noqa: BLE001
                if getattr(err, "code", None) != "name_taken":
                    raise self._flow_error(err) from None
        if not flow:
            raise SiteError("a name for the flow could not be found", 409, None, "flow_name_taken")
        try:
            await flows.publish(fc, flow["id"], {})
            await flows.set_enabled(fc, flow["id"], True)
        except Exception as err:  # noqa: BLE001
            await self._remove_quietly(flows, flow["id"])
            raise self._flow_error(err) from None
        return flow

    @staticmethod
    def _flow_error(err: BaseException) -> BaseException:
        """A flows error as a site error (its status and code are kept)."""
        status, code = getattr(err, "status", None), getattr(err, "code", None)
        if isinstance(status, int) and isinstance(code, str):
            details = getattr(err, "details", None)
            issues = details.get("issues") if isinstance(details, dict) else None
            return SiteError(getattr(err, "message", None) or "the flow could not be made", status, None, code, {"issues": issues} if issues else None)
        return err

    # ------------------------------------------------------------------ the actions

    @staticmethod
    def _new_action_id() -> str:
        """An action id nobody had and nobody will have: random, never taken from the name (a deleted action's id is never given again).  The name is only the label."""
        return "act-" + secrets.token_hex(6)

    @staticmethod
    def _read_text(value: Any, field: str, maximum: int) -> Optional[str]:
        if value is None or value == "":
            return None
        if not isinstance(value, str) or utf16_length(value) > maximum:
            raise SiteError(f"{field} must be text of at most {maximum} characters", 400, field)
        return value

    @staticmethod
    def _read_success(value: Any) -> Optional[Json]:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise SiteError('success must be { type: "message", text } or { type: "page", pageId }', 400, "success", "invalid_success")
        if value.get("type") == "message" and isinstance(value.get("text"), str):
            return {"message": value["text"]}
        if value.get("type") == "page" and isinstance(value.get("pageId"), str):
            return {"pageId": value["pageId"]}
        if isinstance(value.get("message"), str):
            return {"message": value["message"]}
        if isinstance(value.get("pageId"), str):
            return {"pageId": value["pageId"]}
        raise SiteError('success must be { type: "message", text } or { type: "page", pageId }', 400, "success", "invalid_success")

    async def _flow_of(self, flows: Any, flow_id: str) -> Any:
        """A flow as the site reads it: its recipe marker counts only while the draft is what was published (a draft changed since is not what the recipe made)."""
        f = await flows.get(SYSTEM_FLOWS, flow_id)
        return {k: v for k, v in f.items() if k != "recipe"} if f and f.get("hasDraftChanges") is True else f

    async def _flow_state(self, flows: Any, flow_id: Optional[str], can_read_flows: bool = False) -> Json:
        if not flow_id:
            return {"id": None, "name": None, "title": None, "state": "unbound", "recipe": None}
        if flows is None:
            return {"id": flow_id, "name": None, "title": None, "state": "no_flows", "recipe": None}
        try:
            f = await self._flow_of(flows, flow_id)
            state = "unpublished" if f.get("publishedVersion") is None else "on" if f.get("enabled") else "off"
            # what a recipe was given (addresses, project keys, URLs) is for someone who may read flows; the others see which recipe, with no values
            recipe = f.get("recipe")
            title = recipe_sentence(recipe["recipe"], {}, True) if recipe and not can_read_flows else f["title"]
            shown = None if not recipe else {"id": recipe["recipe"], "params": recipe["params"]} if can_read_flows else {"id": recipe["recipe"], "params": {}, "masked": True}
            return {"id": f["id"], "name": f["name"], "title": title, "state": state, "recipe": shown}
        except Exception:  # noqa: BLE001
            return {"id": flow_id, "name": None, "title": None, "state": "missing", "recipe": None}

    async def _view(self, site: Record, a: Json, flows: Any, can_read_flows: bool = False) -> Json:
        flow = await self._flow_state(flows, a.get("flowId"), can_read_flows)
        stats = await self._stats_of(site["id"], a["id"], _iso(self._now_ms() - 7 * DAY_MS))
        return {**a, "flowId": a.get("flowId"), "flow": flow, "stats": stats}

    async def list(self, site_id: str, query: Any, caller: Any) -> Json:
        """``GET /sites/{id}/actions``: paged, with the state of each flow and the counters.  Needs ``site:read``."""
        self._require(caller, SitePermissions.READ)
        site = await self._require_site(site_id)
        size = min(100, max(1, _query_number(query, "size", 20)))
        page = max(1, _query_number(query, "page", 1))
        every = site.get("actions") or []
        flows = self._port()
        return {"items": [await self._view(site, a, flows, caller.can("flows:read")) for a in every[(page - 1) * size: page * size]], "total": len(every)}

    async def get(self, site_id: str, action_id: str, caller: Any) -> Json:
        self._require(caller, SitePermissions.READ)
        site = await self._require_site(site_id)
        found = next((a for a in site.get("actions") or [] if a["id"] == action_id), None)
        if not found:
            raise SiteError("action not found", 404)
        return await self._view(site, found, self._port(), caller.can("flows:read"))

    async def create(self, site_id: str, body: Any, caller: Any) -> Json:
        """``POST /sites/{id}/actions``: makes an action (not from a recipe) with a new id; ``name`` and optionally ``flowId`` and the other fields.  Needs
        ``site:edit`` (and ``flows:read`` for the flow)."""
        self._require(caller, SitePermissions.EDIT)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        await self._require_site(site_id)
        own = {k: v for k, v in body.items() if k not in ("id", "flow", "stats")}
        action = {**own, "id": self._new_action_id(), "enabled": own["enabled"] if "enabled" in own else True,
                  "flowId": own["flowId"] if own.get("flowId") is not None else None}
        saved = await self._save(site_id, caller, action, "create")
        return await self._view(await self._require_site(site_id), saved, self._port(), caller.can("flows:read"))

    async def put(self, site_id: str, action_id: str, body: Any, caller: Any) -> Json:
        """``PUT /sites/{id}/actions/{actionId}``: replaces an action that exists (404 for another id: ids are never chosen, see :meth:`create`).  Needs ``site:edit``,
        and ``flows:read`` for the flow it names."""
        self._require(caller, SitePermissions.EDIT)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        if "id" in body and body["id"] != action_id:
            raise SiteError("id must be the one in the address", 400, "id", "invalid_action_id")
        site = await self._require_site(site_id)
        existing = next((a for a in site.get("actions") or [] if a["id"] == action_id), None)
        if not existing:
            raise SiteError("action not found (make one with POST /sites/{id}/actions: its id is given by the server)", 404, None, "not_found")
        own = {k: v for k, v in body.items() if k not in ("flow", "stats")}
        action = {**own, "id": action_id, "enabled": existing["enabled"] if "enabled" not in own else own["enabled"],
                  "flowId": (existing.get("flowId")) if "flowId" not in own else own["flowId"]}
        saved = await self._save(site_id, caller, action, "change")
        return await self._view(await self._require_site(site_id), saved, self._port(), caller.can("flows:read"))

    async def _save(self, site_id: str, caller: Any, wanted: Json, how: str) -> Json:
        """Checks and saves one action in the site's list.  Saving an action never builds the site: a published page that shows its button follows at the next publish."""
        action = wanted
        async with self.service._lock_site(site_id):
            site = await self._require_site(site_id)
            page_ids = [p["id"] for p in await self.store.list_pages(site_id)]
            errors = validate_site_actions([action], page_ids)
            if errors:
                raise SiteError(errors[0]["message"], 400, errors[0].get("path"), "invalid_action", {"errors": errors})
            every = site.get("actions") or []
            present = any(a["id"] == action["id"] for a in every)
            limit = action.get("limit") if isinstance(action.get("limit"), dict) else {}
            if (limit.get("perVisitor") or 0) > MAX_PER_VISITOR or (limit.get("perSite") or 0) > MAX_PER_SITE:
                raise SiteError(f"the limits of an action are at most {MAX_PER_VISITOR} per visitor and {MAX_PER_SITE} per site an hour", 400, "limit", "invalid_action")
            if not present and len(every) >= 50:
                raise SiteError("a site has at most 50 actions", 400, "actions", "too_many_actions")
            # a flow may be named by its name: the action keeps its id
            if action.get("flowId") and how != "enabled":
                action = {**action, "flowId": await self._check_flow(action["flowId"], caller)}
            nxt = [action if a["id"] == action["id"] else a for a in every] if present else [*every, action]
            try:
                await self.store.save_site({**site, "actions": nxt, "revision": site["revision"] + 1, "updatedAt": self.service.iso()}, create=False, expected_revision=site["revision"])
            except RevisionConflictError:
                raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
            verb = "made" if how == "create" else ("turned on" if action["enabled"] else "turned off") if how == "enabled" else "changed"
            await self.service.audit("site.action." + how, caller, f"site:{site_id}", f'Action "{action["name"]}" {verb}',
                                     {"siteId": site_id, "actionId": action["id"], "flowId": action.get("flowId"), "enabled": action["enabled"]})
        return action

    async def _check_flow(self, flow_id: str, caller: Any) -> str:
        """The flow an action names must exist and be readable by the caller."""
        flows = self._flows_or_raise()
        if not caller.can("flows:read"):
            raise SiteError("naming a flow needs flows:read", 403, "flowId", "forbidden")
        try:
            return (await flows.get(_flows_caller(caller), flow_id))["id"]
        except Exception:  # noqa: BLE001
            raise SiteError("there is no such flow, or you may not see it", 400, "flowId", "unknown_flow") from None

    async def set_enabled(self, site_id: str, action_id: str, body: Any, caller: Any) -> Json:
        self._require(caller, SitePermissions.EDIT)
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise SiteError("enabled must be true or false", 400, "enabled")
        site = await self._require_site(site_id)
        found = next((a for a in site.get("actions") or [] if a["id"] == action_id), None)
        if not found:
            raise SiteError("action not found", 404)
        if found["enabled"] == body["enabled"]:
            return await self._view(site, found, self._port(), caller.can("flows:read"))
        saved = await self._save(site_id, caller, {**found, "enabled": body["enabled"]}, "enabled")
        return await self._view(await self._require_site(site_id), saved, self._port(), caller.can("flows:read"))

    async def usage(self, site_id: str, action_id: str, caller: Any) -> Json:
        """``GET /sites/{id}/actions/{id}/usage``: the buttons that use the action, in pages and in parts."""
        self._require(caller, SitePermissions.READ)
        site = await self._require_site(site_id)
        if not any(a["id"] == action_id for a in site.get("actions") or []):
            raise SiteError("action not found", 404)
        return {"items": await self._used_by(site, action_id)}

    async def _used_by(self, site: Record, action_id: str) -> list[Json]:
        needle = '"actionId":' + json.dumps(action_id, ensure_ascii=False)
        out: list[Json] = []
        for p in await self.store.list_pages(site["id"]):
            for b in _blocks_of(p["document"].get("blocks")):
                if needle in _dumps(b["settings"]):
                    out.append({"pageId": p["id"], "pageTitle": p["title"], "blockId": b["id"]})
        for part in await self.store.list_parts(site["id"]):
            for b in _blocks_of(part["document"].get("blocks")):
                if needle in _dumps(b["settings"]):
                    out.append({"pageId": None, "pageTitle": None, "partId": part["id"], "partName": part["name"], "blockId": b["id"]})
        return out

    async def _scoped_flows(self, flows: Any, site_id: str) -> list[Json]:
        """Every flow scoped to the site (paged through)."""
        every: list[Json] = []
        page = 1
        while True:
            part = await flows.list(SYSTEM_FLOWS, {"scope": f"site:{site_id}", "size": 100, "page": page})
            every.extend(part["items"])
            if page * 100 >= part["total"] or not part["items"]:
                return every
            page += 1

    async def remove(self, site_id: str, action_id: str, _query: Any, caller: Any) -> None:
        """``DELETE /sites/{id}/actions/{id}``: refused while a button uses it (409 ``in_use``).  The flow a recipe made for it goes with it, and any other flow that
        starts from the action is switched off; what the person may not do is refused (403) before anything changes."""
        self._require(caller, SitePermissions.EDIT)
        flows = self._port()
        first = await self._require_site(site_id)
        found = next((a for a in first.get("actions") or [] if a["id"] == action_id), None)
        if not found:
            raise SiteError("action not found", 404)
        used = await self._used_by(first, action_id)
        if used:
            raise SiteError(f"{len(used)} button(s) still use this action", 409, None, "in_use", {"usedBy": used})
        # the flows that start from this action, whatever their scope: a flow the site's recipe made goes with it, every other one is switched off (an action that is gone
        # starts nothing, and no flow stays on pointing at it).  Nothing changes before everything the person may not do is refused.
        listening: list[Json] = []
        if flows is not None:
            for row in await self._every_flow(flows):
                trigger = row.get("trigger") or {}
                if trigger.get("event") != "site:action-pressed" or f"'{action_id}'" not in (trigger.get("filter") or ""):
                    continue
                scope = await flows.scope_of(row["id"])
                own_flow = bool(scope) and scope.get("plugin") == "site" and scope.get("id") == site_id
                listening.append({"id": row["id"], "name": row["name"], "recipe": own_flow and bool(row.get("recipe")) and row.get("hasDraftChanges") is not True,
                                  "enabled": row.get("enabled") is True})
            if found.get("flowId") and not any(l["id"] == found["flowId"] for l in listening):
                try:
                    own = await self._flow_of(flows, found["flowId"])
                except Exception:  # noqa: BLE001
                    own = None
                scope = await flows.scope_of(own["id"]) if own else None
                if own and own.get("recipe") and scope and scope.get("plugin") == "site" and scope.get("id") == site_id:
                    listening.append({"id": own["id"], "name": own["name"], "recipe": True, "enabled": own.get("enabled") is True})
            if any(l["recipe"] for l in listening) and not caller.can("flows:edit"):
                raise SiteError("removing this action removes its flow, which needs flows:edit", 403, None, "forbidden")
            if any(l["enabled"] for l in listening) and not caller.can("flows:publish"):
                raise SiteError("this action starts flows that must be switched off, which needs flows:publish", 403, None, "forbidden")
        fc = _flows_caller(caller)
        # 1. every flow that is on is switched off, and switched on again if one of them cannot be: the action and its flows stay as they were
        switched_off: list[str] = []

        async def switch_back() -> None:
            for flow_id in reversed(switched_off):
                try:
                    await flows.set_enabled(fc, flow_id, True)
                except Exception as err:  # noqa: BLE001
                    self.service._warn(f"site: switching a flow back on failed: {err}")

        if flows is not None:
            try:
                for l in [x for x in listening if x["enabled"]]:
                    await flows.set_enabled(fc, l["id"], False)
                    switched_off.append(l["id"])
            except BaseException:
                await switch_back()
                raise
        # 2. the action goes (and if that fails the flows are switched on again)
        try:
            async with self.service._lock_site(site_id):
                site = await self._require_site(site_id)
                try:
                    await self.store.save_site({**site, "actions": [a for a in site.get("actions") or [] if a["id"] != action_id], "revision": site["revision"] + 1,
                                                "updatedAt": self.service.iso()}, create=False, expected_revision=site["revision"])
                except RevisionConflictError:
                    raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
                await self.service.audit("site.action.remove", caller, f"site:{site_id}", f'Action "{found["name"]}" removed',
                                         {"siteId": site_id, "actionId": action_id, "flows": [l["name"] for l in listening], "switchedOff": len(switched_off)})
        except BaseException:
            await switch_back()
            raise
        # 3. what cannot be undone any more is only cleaning up: the counters, and the flows the recipe made (a flow that cannot be removed stays, switched off)
        try:
            await self.store.delete_presses(site_id, action_id)
        except Exception as err:  # noqa: BLE001
            self.service._warn(f"site: removing the counters of an action failed: {err}")
        if flows is not None:
            for l in [x for x in listening if x["recipe"]]:
                try:
                    await flows.remove(fc, l["id"], force=True)
                except Exception as err:  # noqa: BLE001
                    self.service._warn(f'site: the flow "{l["name"]}" of a removed action could not be removed and stays switched off: {err}')

    async def _every_flow(self, flows: Any) -> list[Json]:
        """Every flow, whatever its scope (paged through)."""
        every: list[Json] = []
        page = 1
        while True:
            part = await flows.list(SYSTEM_FLOWS, {"size": 100, "page": page})
            every.extend(part["items"])
            if page * 100 >= part["total"] or not part["items"]:
                return every
            page += 1

    # ------------------------------------------------------------------ recipes on an action

    async def edit_recipe(self, site_id: str, action_id: str, body: Any, caller: Any) -> Json:
        """``PUT /sites/{id}/actions/{id}/recipe { params }``: changes a recipe-made flow through the recipe's form; 409 ``recipe_detached`` once it was changed another way."""
        self._require(caller, SitePermissions.EDIT)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        flows = self._flows_or_raise()
        site = await self._require_site(site_id)
        action = next((a for a in site.get("actions") or [] if a["id"] == action_id), None)
        if not action:
            raise SiteError("action not found", 404)
        flow = None
        if action.get("flowId"):
            try:
                flow = await self._flow_of(flows, action["flowId"])
            except Exception:  # noqa: BLE001
                flow = None
        flow_scope = await flows.scope_of(flow["id"]) if flow else None
        if not flow or not flow.get("recipe") or not flow_scope or flow_scope.get("plugin") != "site" or flow_scope.get("id") != site_id:
            raise SiteError("the flow was changed in the flow editor: edit it there", 409, None, "recipe_detached")
        recipe_id = flow["recipe"]["recipe"]
        checked = check_params(recipe_id, body["params"] if "params" in body else UNSET)
        if checked["problems"]:
            first = checked["problems"][0]
            raise SiteError(first["message"], 400, first["field"], "invalid_params", {"errors": checked["problems"]})
        checked["values"] = await self._resolve_params(recipe_id, checked["values"], caller)
        made = build_recipe_flow(recipe_id, checked["values"], {"kind": "action", "siteId": site_id, "actionId": action_id, "actionName": action["name"]})
        fc = _flows_caller(caller)
        try:
            full = await flows.get(fc, flow["id"])
            await flows.save_draft(fc, flow["id"], {"title": made["title"], "definition": made["definition"], "expectedRevision": full["draftRevision"],
                                                    "recipe": {"recipe": recipe_id, "params": checked["values"]}})
            await flows.publish(fc, flow["id"], {})
        except Exception as err:  # noqa: BLE001
            raise self._flow_error(err) from None
        await self._move_project(flow["id"], self._project_of(recipe_id, flow["recipe"].get("params") or {}), self._project_of(recipe_id, checked["values"]), caller)
        await self.service.audit("site.action.recipe", caller, f"site:{site_id}", f'Recipe of action "{action["name"]}" changed', {"siteId": site_id, "actionId": action_id, "flowId": flow["id"]})
        return await self._view(site, action, flows, caller.can("flows:read"))

    async def edit_automation_recipe(self, site_id: str, automation_id: str, body: Any, caller: Any) -> Json:
        """``PUT /sites/{id}/automations/{flow:<id>|action:<id>}/recipe { params }``: the recipe form of anything a recipe made: a button's flow, a form's, an event's.
        409 ``recipe_detached`` once the flow was changed another way.  The flow must be scoped to this site."""
        self._require(caller, SitePermissions.EDIT)
        colon = automation_id.find(":")
        kind = automation_id[:colon] if colon > 0 else ""
        ref = automation_id[colon + 1:] if colon > 0 else automation_id
        if kind == "action":
            return await self.edit_recipe(site_id, ref, body, caller)
        if kind != "flow":
            raise SiteError("automation not found", 404)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        flows = self._flows_or_raise()
        await self._require_site(site_id)
        try:
            flow = await self._flow_of(flows, ref)
        except Exception:  # noqa: BLE001
            flow = None
        scope = await flows.scope_of(flow["id"]) if flow else None
        if not flow or not scope or scope.get("plugin") != "site" or scope.get("id") != site_id:
            raise SiteError("automation not found", 404)
        if not flow.get("recipe"):
            raise SiteError("the flow was changed in the flow editor: edit it there", 409, None, "recipe_detached")
        recipe_id: str = flow["recipe"]["recipe"]
        checked = check_params(recipe_id, body["params"] if "params" in body else UNSET)
        if checked["problems"]:
            first = checked["problems"][0]
            raise SiteError(first["message"], 400, first["field"], "invalid_params", {"errors": checked["problems"]})
        checked["values"] = await self._resolve_params(recipe_id, checked["values"], caller)
        trigger = flow.get("trigger") or {}
        event = trigger.get("event") or ""
        filter_ = trigger.get("filter") or ""
        form = next((f for f in await self.store.list_forms(site_id) if f"'{f['id']}'" in filter_), None)
        if is_event_recipe(recipe_id):
            target: Json = {"kind": "event", "siteId": site_id, "recipe": recipe_id, "event": event, **({"formId": form["id"], "formName": form["name"]} if form else {})}
        elif form:
            target = {"kind": "form", "siteId": site_id, "formId": form["id"], "formName": form["name"]}
        else:
            raise SiteError("this flow is not one a recipe can edit here", 409, None, "recipe_detached")
        made = build_recipe_flow(recipe_id, checked["values"], target)
        fc = _flows_caller(caller)
        try:
            full = await flows.get(fc, flow["id"])
            await flows.save_draft(fc, flow["id"], {"title": made["title"], "definition": made["definition"], "expectedRevision": full["draftRevision"],
                                                    "recipe": {"recipe": recipe_id, "params": checked["values"]}})
            await flows.publish(fc, flow["id"], {})
        except Exception as err:  # noqa: BLE001
            raise self._flow_error(err) from None
        await self._move_project(flow["id"], self._project_of(recipe_id, flow["recipe"].get("params") or {}), self._project_of(recipe_id, checked["values"]), caller)
        await self.service.audit("site.automation.recipe", caller, f"site:{site_id}", f'Recipe of flow "{flow["name"]}" changed', {"siteId": site_id, "flowId": flow["id"]})
        return {"flow": {"id": flow["id"], "name": flow["name"]}, "recipe": {"id": recipe_id, "params": checked["values"]}}

    # ------------------------------------------------------------------ test runs

    async def test(self, site_id: str, action_id: str, caller: Any) -> Json:
        """``POST /sites/{id}/actions/{id}/test``: a test run of the action's flow (payload ``test: true``, not counted, limits not applied).  Needs ``site:edit`` and ``flows:run``."""
        self._require(caller, SitePermissions.EDIT)
        flows = self._flows_or_raise()
        site = await self._require_site(site_id)
        action = next((a for a in site.get("actions") or [] if a["id"] == action_id), None)
        if not action:
            raise SiteError("action not found", 404)
        if not action.get("flowId"):
            raise SiteError("the action has no flow yet", 409, None, "unbound")
        payload = {"siteId": site_id, "siteName": site["name"], "actionId": action_id, "actionName": action["name"], "pageId": None, "pagePath": "",
                   "input": action.get("input") or {}, "fields": {f["name"]: (0 if f["type"] == "number" else "test") for f in action.get("fields") or []},
                   "visitor": {"addressHash": "test", "userAgent": "test", "language": "en"}}
        return await self._start_test(flows, caller, action["flowId"], payload)

    async def test_form_flow(self, site_id: str, form_id: str, flow_id: str, body: Any, caller: Any) -> Json:
        """``POST /sites/{id}/forms/{formId}/flows/{flowId}/test { values? }``: a test run of a flow of this site that a form starts, with sample values."""
        self._require(caller, SitePermissions.EDIT)
        flows = self._flows_or_raise()
        site = await self._require_site(site_id)
        form = await self.store.get_form(form_id)
        if not form or form["siteId"] != site_id:
            raise SiteError("form not found", 404)
        scope = await flows.scope_of(flow_id)
        if not scope or scope.get("plugin") != "site" or scope.get("id") != site_id:
            raise SiteError("the flow does not belong to this site", 404, None, "not_found")
        given = body["values"] if isinstance(body, dict) and isinstance(body.get("values"), dict) else {}
        data: Json = {}
        for f in form["fields"]:
            value = given.get(f["name"])
            if isinstance(value, (str, bool)):
                data[f["name"]] = value
            elif f["type"] == "checkbox":
                data[f["name"]] = True
            elif f["type"] == "email":
                data[f["name"]] = "test@example.com"
            elif f["type"] == "number":
                data[f["name"]] = "1"
            elif f["type"] == "select" and f.get("options"):
                data[f["name"]] = f["options"][0]
            else:
                data[f["name"]] = "test"
        return await self._start_test(flows, caller, flow_id, {"siteId": site_id, "siteName": site["name"], "formId": form_id, "formName": form["name"], "submissionId": "test", "data": data, "pagePath": ""})

    async def _start_test(self, flows: Any, caller: Any, flow_id: str, payload: Json) -> Json:
        try:
            started = await flows.start_run(flow_id, {"input": payload, "test": True}, _flows_caller(caller))
            return {"runId": started["runId"], "status": "queued"}
        except Exception as err:  # noqa: BLE001
            raise self._flow_error(err) from None

    # ------------------------------------------------------------------ everything the site does

    async def automations(self, site_id: str, query: Any, caller: Any) -> Json:
        """``GET /sites/{id}/automations``: what the site does, as the rows of the Flows tab.  Needs ``site:read``."""
        self._require(caller, SitePermissions.READ)
        site = await self._require_site(site_id)
        flows = self._port()
        forms = await self.store.list_forms(site_id)
        size = min(100, max(1, _query_number(query, "size", 20)))
        page_no = max(1, _query_number(query, "page", 1))
        rows: list[Json] = []
        week = _iso(self._now_ms() - 7 * DAY_MS)

        async def last_run(flow: Any) -> Optional[Json]:
            if not flow or not (flow.get("lastRun") or {}).get("id"):
                return None
            error: Any = None
            # the text of an error can hold addresses and provider answers: only someone who may read flows sees it
            if flow["lastRun"]["status"] == "failed" and flows is not None and caller.can("flows:read"):
                try:
                    error = (await flows.run(SYSTEM_FLOWS, flow["lastRun"]["id"])).get("error")
                except Exception:  # noqa: BLE001
                    error = None
            return {"id": flow["lastRun"]["id"], "status": flow["lastRun"]["status"], "error": error}

        used_flows: set[str] = set()
        # what a recipe was given is for someone who may read flows; the others get the sentence without the values
        may_read = bool(caller.can("flows:read"))

        def shown(recipe: Optional[Json]) -> Optional[Json]:
            return {"id": recipe["id"], "params": {}, "masked": True} if recipe and not may_read else recipe

        def sentence(recipe: Optional[Json], fallback: str) -> str:
            return recipe_sentence(recipe["id"], recipe["params"], not may_read) if recipe else plain_text(fallback)

        for a in site.get("actions") or []:
            flow = None
            if a.get("flowId") and flows is not None:
                try:
                    flow = await self._flow_of(flows, a["flowId"])
                except Exception:  # noqa: BLE001
                    flow = None
            if a.get("flowId"):
                used_flows.add(a["flowId"])
            stats = await self._stats_of(site_id, a["id"], week)
            recipe = {"id": flow["recipe"]["recipe"], "params": flow["recipe"]["params"]} if flow and flow.get("recipe") else None
            used = await self._used_by(site, a["id"])
            rows.append({
                "id": f"action:{a['id']}", "kind": "action", "enabled": bool(a["enabled"] and flow and flow.get("enabled") is True),
                "flow": {"id": flow["id"], "name": flow["name"], "title": sentence(recipe, "") if recipe and not may_read else flow["title"]} if flow
                else {"id": a.get("flowId"), "name": None, "title": None},
                "recipe": shown(recipe),
                "when": {"kind": "action", "label": a["name"], "actionId": a["id"], **({"pageId": used[0]["pageId"], "pageTitle": used[0]["pageTitle"]} if used and used[0].get("pageId") else {})},
                "then": {"text": sentence(recipe, (flow or {}).get("title") or "a flow that is not there any more")},
                "usedBy": [{"pageId": u["pageId"], "pageTitle": u["pageTitle"], "blockId": u["blockId"], **({"partId": u["partId"], "partName": u["partName"]} if u.get("partId") else {})} for u in used],
                "stats": {"last7Days": stats["last7Days"], "lastAt": stats["lastAt"], "lastRun": await last_run(flow)},
                "editable": "recipe" if recipe else "flow",
            })
        if flows is not None:
            for raw in await self._scoped_flows(flows, site_id):
                row = {k: v for k, v in raw.items() if k != "recipe"} if raw.get("hasDraftChanges") is True else raw
                if row["id"] in used_flows:
                    continue
                trigger = row.get("trigger") or {}
                event = trigger.get("event")
                filter_ = trigger.get("filter") or ""
                form_id = next((f["id"] for f in forms if f"'{f['id']}'" in filter_), None) if event in ("site:form-submitted", "site:submission-status-changed") else None
                form = next((f for f in forms if f["id"] == form_id), None)
                kind = "form" if form_id and event == "site:form-submitted" else "schedule" if str(trigger.get("type") or "").endswith("schedule") else "event"
                recipe = {"id": row["recipe"]["recipe"], "params": row["recipe"]["params"]} if row.get("recipe") else None
                pressed = next((x for x in site.get("actions") or [] if f"'{x['id']}'" in filter_), None) if event == "site:action-pressed" else None
                if recipe and event_recipe(recipe["id"]):
                    label = event_recipe(recipe["id"])["label"]  # type: ignore[index]
                elif event:
                    label = event_label(event) + (f": {pressed['name']}" if pressed else "")
                else:
                    label = "An event"
                runs = None
                if callable(getattr(flows, "runs", None)):
                    try:
                        runs = await flows.runs(SYSTEM_FLOWS, {"flow": row["id"], "from": week, "size": 1})
                    except Exception:  # noqa: BLE001
                        runs = None
                if kind == "form":
                    when: Json = {"kind": kind, "label": f"{form['name'] if form else 'A form'} is submitted", "formId": form_id, "formName": form["name"] if form else None}
                elif kind == "schedule":
                    when = {"kind": kind, "label": human_schedule(str(trigger.get("cron") or "")), **({"schedule": trigger["cron"]} if trigger.get("cron") is not None else {})}
                else:
                    when = {"kind": kind, "label": label, **({"event": event} if event else {}), **({"formId": form_id, "formName": form["name"] if form else None} if form_id else {}),
                            **({"actionId": pressed["id"]} if pressed else {})}
                rows.append({
                    "id": f"flow:{row['id']}", "kind": kind, "enabled": row.get("enabled") is True,
                    "flow": {"id": row["id"], "name": row["name"], "title": sentence(recipe, "") if recipe and not may_read else row["title"]},
                    "recipe": shown(recipe), "when": when,
                    "then": {"text": sentence(recipe, row["title"])},
                    "usedBy": [],
                    "stats": {"last7Days": runs["total"] if runs else 0, "lastAt": (row.get("lastRun") or {}).get("startedAt"), "lastRun": await last_run(row)},
                    "editable": "recipe" if recipe else "flow",
                })
        form_filter, action_filter, kind_filter = (query.get(k) if query is not None else None for k in ("formId", "actionId", "kind"))
        filtered = [r for r in rows if (not form_filter or r["when"].get("formId") == form_filter) and (not action_filter or r["when"].get("actionId") == action_filter)
                    and (not kind_filter or r["kind"] == kind_filter)]
        return {"items": filtered[(page_no - 1) * size: page_no * size], "total": len(filtered)}

    async def remove_automation(self, site_id: str, automation_id: str, caller: Any) -> None:
        """``DELETE /sites/{id}/automations/{id}`` (``flow:<flowId>`` or ``action:<actionId>``): removes what the site does.  A flow only when it is a flow of this
        site that a recipe made."""
        self._require(caller, SitePermissions.EDIT)
        colon = automation_id.find(":")
        kind = automation_id[:colon] if colon > 0 else ""
        ref = automation_id[colon + 1:] if colon > 0 else automation_id
        if kind == "action":
            return await self.remove(site_id, ref, {"flow": "1"}, caller)
        if kind != "flow":
            raise SiteError("automation not found", 404)
        flows = self._flows_or_raise()
        await self._require_site(site_id)
        try:
            flow = await self._flow_of(flows, ref)
        except Exception:  # noqa: BLE001
            flow = None
        scope = await flows.scope_of(flow["id"]) if flow else None
        if not flow or not scope or scope.get("plugin") != "site" or scope.get("id") != site_id:
            raise SiteError("automation not found", 404)
        if not flow.get("recipe"):
            raise SiteError("only a flow a recipe made can be removed here: remove it in Flows", 409, None, "not_recipe_made")
        current = await self.store.get_site(site_id)
        if any(a.get("flowId") == flow["id"] for a in (current or {}).get("actions") or []):
            raise SiteError("a button starts this flow: remove its action instead", 409, None, "in_use")
        await flows.remove(SYSTEM_FLOWS, flow["id"], force=True)
        await self.service.audit("site.automation.remove", caller, f"site:{site_id}", f'Flow "{flow["name"]}" removed', {"siteId": site_id, "flowId": flow["id"]})

    # ------------------------------------------------------------------ the press (public)

    @staticmethod
    def _messages(a: Json) -> Json:
        success = a.get("success")
        return {"ok": success["message"] if isinstance(success, dict) and "message" in success else DEFAULT_SUCCESS, "failure": a.get("failure") or DEFAULT_FAILURE}

    async def in_maintenance(self, site_id: str) -> Optional[Json]:
        """Whether a site is in maintenance: its public form and action posts answer 503 ``maintenance`` with ``Retry-After``, nothing stored and no flow started."""
        from .service_base import ID_PATTERN

        site = await self.store.get_site(site_id) if ID_PATTERN.fullmatch(site_id or "") else None
        return {"retryAfter": site["maintenance"].get("retryAfter") or 300} if site and site.get("maintenance") is not None else None

    def _page_of_referer(self, site: Record, referer: str) -> str:
        """The engine's action form has no hidden ``_page``: the page is the one the request came from (``Referer``), taken from the site's own addresses only."""
        try:
            parts = urlsplit(referer)
            if not parts.scheme:
                return ""
            raw = parts.path
            if re.search(r"%(?![0-9A-Fa-f]{2})", raw):
                return ""
            segments: list[str] = []
            for seg in raw.split("/")[1:] if raw.startswith("/") else ["", *raw.split("/")]:
                if seg == "..":
                    if segments:
                        segments.pop()
                elif seg != ".":
                    segments.append(seg)
            path = unquote("/" + "/".join(segments), errors="strict").rstrip("/") or "/"
        except (ValueError, UnicodeDecodeError):
            return ""
        prefix = site.get("pathPrefix") or ""
        if not prefix:
            return path
        if path == prefix:
            return "/"
        if path.startswith(prefix + "/"):
            return path[len(prefix):]
        return ""

    async def press(self, site_id: str, action_id: str, body: Json, req: Json) -> Json:
        """``POST /api/qd/site/public/sites/{siteId}/actions/{actionId}``: checks that the action is on, the origin, the honeypot and the time, the fields and the limits,
        then publishes ``site:action-pressed``.  It never waits for the flow and never returns what it makes.  Unknown or switched-off actions are 404; every other refusal
        is an outcome."""
        site = await self.store.get_site(site_id)
        action = next((a for a in (site or {}).get("actions") or [] if a["id"] == action_id), None)
        if not site or not action or not action.get("enabled") or not action.get("flowId"):
            raise SiteError("not found", 404)
        if site.get("maintenance") is not None:
            raise SiteError("the site is in maintenance; try again later", 503, None, "maintenance", {"retryAfter": site["maintenance"].get("retryAfter") or 300})
        text = self._messages(action)
        ip_hash = self.service._hash_ip(ip_key(req.get("ip")))
        if req.get("forwardedUntrusted") and not self._warned_forwarded:
            self._warned_forwarded = True
            self.service._warn("site: presses arrive with X-Forwarded-For but the server does not trust a proxy (trust_proxy): every visitor shares one address and the per-visitor limit applies to all of them")

        def one(name: str) -> Optional[str]:
            value = body.get(name)
            return value if isinstance(value, str) else None

        page = one("_page") or ""
        if not page and req.get("referer"):
            page = self._page_of_referer(site, req["referer"])
        page_path = page if page.startswith("/") and not page.startswith("//") and utf16_length(page) <= LIMITS.MAX_PATH_LENGTH and _PAGE_PATH.fullmatch(page) else ""
        now = self._now_ms()

        # A refusal costs nothing lasting: it moves a counter in memory (written to the action's counter row at most once a second) and answers one generic body
        async def refuse(code: str, status: int, message: str) -> Json:
            await self._note_refusal(site_id, action_id, code, now)
            return {"ok": False, "status": status, "code": "refused", "message": message, "redirect": None, "site": site, "pagePath": page_path}

        # a site in maintenance, or never published, takes no presses
        if site.get("maintenance") is not None or not site.get("activeVersionId"):
            page_path = ""
            return await refuse("unavailable", 503, text["failure"])
        # the page the visitor is sent back to (and the event's page) is a page of this site that is live, else the site's root: never a path the visitor made up
        live_routes: list = []
        if page_path:
            live_routes = ((await self.store.get_version(site["activeVersionId"])) or {}).get("routes") or []
            if not any(r["path"] == page_path for r in live_routes):
                page_path = ""
        # the origin: a browser sends it on a post; it must be one of the site's own origins (scheme, host and port, not the host alone)
        origin = req.get("origin")
        source = origin if origin and origin != "null" else req.get("referer")
        from_origin = _origin_of(source) if source else ""
        if not from_origin or from_origin not in self._allowed_origins(site, req):
            return await refuse("origin", 403, text["failure"])
        website = body.get("website")
        if isinstance(website, str) and js_trim(website) != "":
            # a robot filled the hidden field: it is told it worked
            await self._note_refusal(site_id, action_id, "spam", now)
            return {"ok": True, "status": 200, "code": "ok", "message": text["ok"], "redirect": await self._redirect_of(site, action), "site": site, "pagePath": page_path}
        if "_t" in body:
            t = _js_number(body["_t"])
            if math.isfinite(t) and t < MIN_PRESS_MS:
                return await refuse("too_fast", 429, text["failure"])
        # the fields the action allows, with their type and length; control characters are removed (a value may end up in a subject line)
        fields: Json = {}
        for f in action.get("fields") or []:
            if f["name"] not in body:
                continue
            raw = body[f["name"]]
            if isinstance(raw, str) and raw == "":
                continue
            if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
                return await refuse("invalid_field", 400, text["failure"])
            value = raw if isinstance(raw, str) else js_number_to_string(raw)
            if f["type"] == "number":
                if _NUMBER.fullmatch(js_trim(value)) is None:
                    return await refuse("invalid_field", 400, text["failure"])
                number = float(value)
                fields[f["name"]] = int(number) if number.is_integer() else number
            else:
                clean = _one_line(value)
                if utf16_length(clean) > f["maxLength"]:
                    return await refuse("invalid_field", 400, text["failure"])
                fields[f["name"]] = clean
        # the flow must be there, published and on: asked before the visitor's budget is used, so that a refusal that is the server's fault does not cost a press
        flows = self._port()
        flow = None
        if flows is not None:
            try:
                flow = await self._flow_of(flows, action["flowId"])
            except Exception:  # noqa: BLE001
                flow = None
        if not flow or not flow.get("enabled") or flow.get("publishedVersion") is None:
            return await refuse("flow_unavailable", 503, text["failure"])
        # the limits, in memory (bounded): a visitor address and the site, per hour
        configured = self.service.options
        limit = action.get("limit") or {}

        def limit_of(own: str, option: str, default: int) -> Any:
            if limit.get(own) is not None:
                return limit[own]
            value = getattr(configured, option, None)
            return value if value is not None else default

        limits = {"perVisitor": limit_of("perVisitor", "actions_per_visitor_per_hour", DEFAULT_PER_VISITOR),
                  "perSite": limit_of("perSite", "actions_per_site_per_hour", DEFAULT_PER_SITE)}
        wide_key = ip_wide_key(req.get("ip"))
        wide_hash = self.service._hash_ip(wide_key) if wide_key else None
        counted = self.limiter.hit(site_id, action_id, ip_hash or None, wide_hash or None, limits, now)
        if counted != "ok":
            return await refuse(counted, 429, text["failure"])
        await self.store.add_press({"id": new_id(), "siteId": site_id, "actionId": action_id, "at": _iso(now), "ipHash": ip_hash or None})
        route = next((r for r in live_routes if r["path"] == page_path), None) if page_path else None
        page_id = route["pageId"] if route else None
        page_title = ((await self.store.get_page(page_id)) or {}).get("title") or "" if page_id else ""
        await self.service.emit(SITE_ACTION_PRESSED_EVENT, site, {
            "actionId": action_id, "actionName": action["name"], "pageId": page_id, "pagePath": page_path, "pageTitle": page_title,
            "input": action.get("input") or {}, "fields": fields,
            "visitor": {"addressHash": ip_hash, "userAgent": _one_line(req.get("userAgent") or "")[:200], "language": _one_line((req.get("language") or "").split(",")[0])[:35]},
        })
        return {"ok": True, "status": 200, "code": "ok", "message": text["ok"], "redirect": await self._redirect_of(site, action), "site": site, "pagePath": page_path}

    @staticmethod
    def _allowed_origins(site: Record, req: Json) -> set:
        """The origins a press may come from: the site's hosts with the port the request came to (``https`` always, ``http`` only when the request itself was
        ``http``), the origin of ``baseUrl`` as it is, and for a site that names neither the origin of the host the request came to."""
        asked = _split_host(req.get("host") or "")
        schemes = ["https", *(["http"] if req.get("scheme") == "http" else [])]
        allowed: set = set()
        if site.get("baseUrl"):
            base = _origin_of(site["baseUrl"])
            if base:
                allowed.add(base)
        hosts = [h.lower() for h in site.get("hosts") or []] or ([asked[0]] if asked and not site.get("baseUrl") else [])
        for host in hosts:
            for scheme in schemes:
                made = _origin_of(f"{scheme}://{host}{':' + asked[1] if asked and asked[1] else ''}")
                if made:
                    allowed.add(made)
        return allowed

    async def _redirect_of(self, site: Record, action: Json) -> Optional[str]:
        """Where a visitor goes after: the page the action names, else nowhere (a browser form goes back to the page it was on)."""
        success = action.get("success")
        if not isinstance(success, dict) or "pageId" not in success or not site.get("activeVersionId"):
            return None
        version = await self.store.get_version(site["activeVersionId"])
        route = next((r for r in (version or {}).get("routes") or [] if r["pageId"] == success["pageId"]), None)
        if not route:
            return None
        prefix = site.get("pathPrefix") or ""
        path = (prefix + ("" if route["path"] == "/" and prefix else route["path"])) or "/"
        return path if re.match(r"/(?![/\\])", path) else None

    @staticmethod
    def back_to(outcome: Json) -> str:
        """The path a browser is sent back to after a press (the page it was on, else the site's front page)."""
        prefix = outcome["site"].get("pathPrefix") or ""
        base = prefix + ("" if outcome["pagePath"] == "/" and prefix else outcome["pagePath"])
        return base or "/"

    async def stats(self, site_id: str, action_id: str) -> Json:
        return await self._stats_of(site_id, action_id, _iso(self._now_ms() - 7 * DAY_MS))

    async def _stats_of(self, site_id: str, action_id: str, since: str) -> Json:
        """The counters of an action: its row plus the refusals that were not written yet."""
        base = await self.store.press_stats(site_id, action_id, since)
        pending = self._refusals.get(f"{site_id}\n{action_id}")
        if not pending or not pending["count"]:
            return base
        at = _iso(pending["at"])
        last = base.get("lastRefused")
        return {**base, "refused": base["refused"] + pending["count"],
                "lastRefused": {"at": at, "reason": pending["reason"]} if not last or at >= last["at"] else last}

    @staticmethod
    def route(site_id: str, action_id: str) -> str:
        """The prefix of the press route: where the engine's forms post to."""
        return f"{SITE_PUBLIC_PREFIX}/sites/{site_id}/actions/{action_id}"
