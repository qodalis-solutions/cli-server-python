"""``site actions ...``: the buttons of a site that start a flow (the Node plugin's ``commands/actions.ts``)."""

from __future__ import annotations

from typing import Any

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import Ctx, Json, command, confirmed, group, json_out_param, need, paging, paging_params, print_json, print_list, resolve_page, resolve_site, yes_param

KEYS = ["name", "flow", "confirm", "failure", "message", "page", "enabled", "per-visitor", "per-site", "recipe", "form"]


def pairs_of(c: Ctx, allowed: list[str] = KEYS) -> dict[str, str]:
    """``key=value`` words as an object; a key not in ``allowed`` is refused."""
    out: dict[str, str] = {}
    for key, value in c.pairs:
        if key not in allowed and not key.startswith("param-"):
            raise SiteError(f'unknown setting "{key}"', 400, key, "usage")
        out[key] = value
    return out


def _params(v: dict[str, str]) -> Json:
    return {k[6:]: val for k, val in v.items() if k.startswith("param-")}


async def action_id(service: SiteService, c: Ctx, site_id: str, ref: str) -> str:
    """An action by its id or its exact name (ids are random, the name is what a person remembers)."""
    items = (await service.actions.list(site_id, {"size": 100}, c.caller))["items"]
    found = next((a for a in items if a["id"] == ref), None) or next((a for a in items if a["name"] == ref), None)
    if not found:
        raise SiteError(f'the site has no action "{ref}"', 404, None, "not_found")
    return found["id"]


def actions_group(service: SiteService) -> ICliCommandProcessor:
    """``site actions list|recipes|add|set|enable|disable|remove|stats|test``: the buttons of a site that start a flow."""
    api = service.actions

    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions list <site>"))
        result = await api.list(site["id"], paging(c)[1], c.caller)
        print_list(c, result, "No actions.", [col.code("Id"), col.text("Name"), col.text("Flow"), col.text("State"), col.text("On"), col.text("Last 7 days"), col.text("Last pressed")],
                   lambda a: [a["id"], a["name"], a["flow"]["name"] or "", a["flow"]["state"], "yes" if a["enabled"] else "no", str(a["stats"]["last7Days"]), a["stats"]["lastAt"] or ""])

    async def recipes_run(c: Ctx) -> None:
        items = api.recipes(c.caller)["items"]
        if c.wants_json:
            return print_json(c, items)

        def ready(r: Json) -> str:
            unmet = next((n for n in r["needs"] if not n["installed"] or n.get("allowed") is False), None)
            return unmet["hint"] if unmet else "yes"

        print_list(c, {"items": items, "total": len(items)}, "No recipes.", [col.code("Id"), col.text("Name"), col.text("Asks"), col.text("Ready")],
                   lambda r: [r["id"], r["label"], ", ".join(f["name"] for f in r["fields"]), ready(r)])

    async def add_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions add <site> …"))
        v = pairs_of(c)
        if v.get("recipe"):
            if not v.get("page"):
                raise SiteError("page=<site>:/path is required for a recipe", 400, "page", "usage")
            page = await resolve_page(c, v["page"])
            body: Json = {"recipe": v["recipe"], "params": _params(v), "target": {"kind": "button", "pageId": page["id"], "blockId": "", "field": ""},
                          **({"name": v["name"]} if v.get("name") else {}), **({"confirm": v["confirm"]} if v.get("confirm") else {}),
                          **({"failure": v["failure"]} if v.get("failure") else {}), **({"success": {"type": "message", "text": v["message"]}} if v.get("message") else {})}
            done = await api.from_recipe(site["id"], body, c.caller)
            c.out.success(f'Action "{done["action"]["name"]}" ({done["action"]["id"]}) made with its flow {done["flow"]["name"]}. '
                          f'Link a button to it with {{ "type": "action", "actionId": "{done["action"]["id"]}" }}.')
            return
        if not v.get("flow"):
            raise SiteError("give recipe=<recipe> or flow=<flow>", 400, None, "usage")
        if not v.get("name"):
            raise SiteError("name=<text> is required", 400, "name", "usage")
        made = await api.create(site["id"], {"name": v["name"], "flowId": v["flow"], "enabled": True, **({"confirm": v["confirm"]} if v.get("confirm") else {}),
                                             **({"failure": v["failure"]} if v.get("failure") else {}), **({"success": {"message": v["message"]}} if v.get("message") else {})}, c.caller)
        c.out.success(f'Action "{v["name"]}" ({made["id"]}) added.')

    async def set_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions set <site> <id> …"))
        ident = await action_id(service, c, site["id"], need(c, 1, "site actions set <site> <id> …"))
        v = pairs_of(c)
        params = _params(v)
        if params:
            await api.edit_recipe(site["id"], ident, {"params": params}, c.caller)
        own = [k for k in v if not k.startswith("param-")]
        if own:
            current = await api.get(site["id"], ident, c.caller)
            action = {k: val for k, val in current.items() if k not in ("flow", "stats")}
            nxt: Json = dict(action)
            if v.get("name"):
                nxt["name"] = v["name"]
            if v.get("flow"):
                nxt["flowId"] = v["flow"]
            if "confirm" in v:
                if v["confirm"]:
                    nxt["confirm"] = v["confirm"]
                else:
                    nxt.pop("confirm", None)
            if "failure" in v:
                if v["failure"]:
                    nxt["failure"] = v["failure"]
                else:
                    nxt.pop("failure", None)
            if "message" in v:
                if v["message"]:
                    nxt["success"] = {"message": v["message"]}
                else:
                    nxt.pop("success", None)
            if v.get("page"):
                nxt["success"] = {"pageId": (await resolve_page(c, v["page"]))["id"]}
            if v.get("per-visitor") or v.get("per-site"):
                nxt["limit"] = {**(action.get("limit") or {}), **({"perVisitor": _number(v["per-visitor"])} if v.get("per-visitor") else {}),
                                **({"perSite": _number(v["per-site"])} if v.get("per-site") else {})}
            if "enabled" in v:
                nxt["enabled"] = v["enabled"] == "true"
            await api.put(site["id"], ident, nxt, c.caller)
        c.out.success(f'Action "{ident}" changed.')

    def toggle(name: str) -> ICliCommandProcessor:
        async def run(c: Ctx) -> None:
            site = await resolve_site(c, need(c, 0, f"site actions {name} <site> <id>"))
            ident = await action_id(service, c, site["id"], need(c, 1, f"site actions {name} <site> <id>"))
            await api.set_enabled(site["id"], ident, {"enabled": name == "enable"}, c.caller)
            c.out.success(f'Action "{ident}" is {"on" if name == "enable" else "off"}.')

        return command(service, command=name, description="Turns an action on (its buttons work and are written enabled)" if name == "enable"
                       else "Turns an action off (its buttons are written disabled; a press answers 404)",
                       usage=f"site actions {name} <site> <id>", example=f"site actions {name} shop callback", permission=SitePermissions.EDIT, run=run)

    async def remove_run(c: Ctx):
        site = await resolve_site(c, need(c, 0, "site actions remove <site> <id>"))
        ident = await action_id(service, c, site["id"], need(c, 1, "site actions remove <site> <id>"))
        if not confirmed(c, f'remove the action "{ident}"'):
            return 1
        await api.remove(site["id"], ident, {"flow": pairs_of(c).get("flow", "")}, c.caller)
        c.out.success(f'Action "{ident}" removed.')

    async def stats_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions stats <site> <id>"))
        a = await api.get(site["id"], await action_id(service, c, site["id"], need(c, 1, "site actions stats <site> <id>")), c.caller)
        if c.wants_json:
            return print_json(c, a["stats"])
        s = a["stats"]
        c.out.text(f"Pressed {s['total']} time(s), {s['last7Days']} in the last 7 days{', last at ' + s['lastAt'] if s.get('lastAt') else ''}.")
        if s.get("lastRefused"):
            c.out.text(f"Last refusal: {s['lastRefused']['reason']} at {s['lastRefused']['at']}.")

    async def test_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions test <site> <id>"))
        done = await api.test(site["id"], await action_id(service, c, site["id"], need(c, 1, "site actions test <site> <id>")), c.caller)
        c.out.success(f"Test run {done['runId']} started.")

    async def usage_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site actions usage <site> <id>"))
        result = await api.usage(site["id"], await action_id(service, c, site["id"], need(c, 1, "site actions usage <site> <id>")), c.caller)
        print_list(c, {"items": result["items"], "total": len(result["items"])}, "No button uses this action.", [col.text("Where"), col.code("Block")],
                   lambda u: [f"part {u['partName']}" if u.get("partId") else f"page {u['pageTitle']}", u["blockId"]])

    subs = [
        command(service, command="list", description="Lists the actions of a site: the flow each starts, its state and how often it was pressed", usage="site actions list <site> [--page n --size n] [--json]",
                example="site actions list shop", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="recipes", description="Lists the ready-made choices for what a button does (and what each needs)", usage="site actions recipes [--json]",
                example="site actions recipes", permission=SitePermissions.READ, parameters=[json_out_param], run=recipes_run),
        command(service, command="add", description="Adds an action: from a recipe (recipe=email-me param-to=… page=<site>:/path) or bound to an existing flow (flow=<name>)",
                usage="site actions add <site> recipe=<recipe> page=<page> [param-<field>=<value>…] [name=…] [confirm=…] [message=…] [failure=…]  |  site actions add <site> flow=<flow> name=…",
                example='site actions add shop recipe=notify-me page=shop:/pricing name="Request a callback" message="We will call you"', permission=SitePermissions.EDIT, run=add_run),
        command(service, command="set", description="Changes an action (name, flow, confirm, message, failure, page, per-visitor, per-site) or the values of its recipe (param-<field>=…)",
                usage="site actions set <site> <id> key=value…", example='site actions set shop callback per-visitor=3 message="Thanks"', permission=SitePermissions.EDIT, run=set_run),
        toggle("enable"), toggle("disable"),
        command(service, command="remove", description="Removes an action no button uses; flow=1 removes the flow too when a recipe made it", usage="site actions remove <site> <id> [flow=1] --yes",
                example="site actions remove shop callback flow=1 --yes", permission=SitePermissions.EDIT, parameters=[yes_param], run=remove_run),
        command(service, command="stats", description="Shows how often an action was pressed and the last refusal", usage="site actions stats <site> <id> [--json]",
                example="site actions stats shop callback", permission=SitePermissions.READ, parameters=[json_out_param], run=stats_run),
        command(service, command="test", description="Runs the action's flow once as a test (not counted, limits not applied)", usage="site actions test <site> <id>",
                example="site actions test shop callback", permission=SitePermissions.EDIT, run=test_run),
        command(service, command="usage", description="Lists the buttons (pages and parts) that use an action", usage="site actions usage <site> <id> [--json]",
                example="site actions usage shop callback", permission=SitePermissions.READ, parameters=[json_out_param], run=usage_run),
    ]
    return group("actions", "Buttons that start a flow: list, recipes, add, set, enable, disable, remove, stats, test, usage", subs)


def automations_group(service: SiteService) -> ICliCommandProcessor:
    """``site automations list|set|remove|test``: everything a site does by itself (buttons, forms, events and schedules with their flows)."""
    api = service.actions

    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site automations list <site>"))
        query: Json = {**paging(c)[1]}
        for key, value in c.pairs:
            if key in ("kind", "form", "action"):
                query["formId" if key == "form" else "actionId" if key == "action" else key] = value
            else:
                raise SiteError(f'unknown setting "{key}"', 400, key, "usage")
        result = await api.automations(site["id"], query, c.caller)
        print_list(c, result, "Nothing yet.", [col.code("Id"), col.text("Kind"), col.text("When"), col.text("Then"), col.text("On"), col.text("Last 7 days")],
                   lambda r: [r["id"], r["kind"], (r.get("when") or {}).get("label"), (r.get("then") or {}).get("text"), "yes" if r["enabled"] else "no", (r.get("stats") or {}).get("last7Days")])

    async def set_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site automations set <site> <id> …"))
        ident = need(c, 1, "site automations set <site> <id> …")
        params: dict[str, str] = {}
        for key, value in c.pairs:
            if not key.startswith("param-"):
                raise SiteError(f'unknown setting "{key}"', 400, key, "usage")
            params[key[6:]] = value
        if not params:
            raise SiteError("site automations set <site> <id> param-<field>=...", 400, None, "usage")
        await api.edit_automation_recipe(site["id"], ident, {"params": params}, c.caller)
        c.out.success(f'Automation "{ident}" changed.')

    async def remove_run(c: Ctx):
        site = await resolve_site(c, need(c, 0, "site automations remove <site> <id>"))
        ident = need(c, 1, "site automations remove <site> <id>")
        if not confirmed(c, f'remove the automation "{ident}"'):
            return 1
        await api.remove_automation(site["id"], ident, c.caller)
        c.out.success(f'Automation "{ident}" removed.')

    async def test_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site automations test <site> <form> <flow>"))
        form = need(c, 1, "site automations test <site> <form> <flow>")
        flow = need(c, 2, "site automations test <site> <form> <flow>")
        values = {key: value for key, value in c.pairs}
        done = await api.test_form_flow(site["id"], form, flow, {"values": values}, c.caller)
        c.out.success(f"Test run {done['runId']} started.")

    subs = [
        command(service, command="list", description="Lists what a site does by itself: buttons, forms, events and schedules with their flows (what a flow was given is shown with flows:read)",
                usage="site automations list <site> [kind=action|form|event|schedule] [form=<id>] [action=<id>] [--page n --size n] [--json]", example="site automations list shop",
                permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="set", description="Changes the values of a recipe-made flow of the site (param-<field>=...)", usage="site automations set <site> <id> param-<field>=...",
                example='site automations set shop flow:01H... param-message="Hello"', permission=SitePermissions.EDIT, run=set_run),
        command(service, command="remove", description="Removes a flow a recipe made (flow:<id>), or an action with its flows (action:<id>)", usage="site automations remove <site> <id> --yes",
                example="site automations remove shop flow:01H... --yes", permission=SitePermissions.EDIT, parameters=[yes_param], run=remove_run),
        command(service, command="test", description="Runs a flow of the site that a form starts once as a test with sample values (field=value words set some)",
                usage="site automations test <site> <form> <flow> [<field>=<value>...]", example="site automations test shop contact site-abc email=a@b.co",
                permission=SitePermissions.EDIT, run=test_run),
    ]
    return group("automations", "What a site does: list, set, remove, test", subs, fallback=subs[0], example="site automations list shop")


def _number(text: str) -> Any:
    """``Number(text)`` of a limit (a value that is not a number fails the action's own check)."""
    try:
        n = float(text)
    except ValueError:
        return float("nan")
    return int(n) if n.is_integer() else n
