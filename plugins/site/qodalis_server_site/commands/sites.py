"""``site info``, ``site stats`` and ``site sites ...`` (the Node plugin's ``commands/sites.ts``)."""

from __future__ import annotations

import re
from typing import Any

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    KeySpec, Ctx, _param, Json, MISSING, arg, command, confirmed, given_object, group, in_site, json_out_param, keys_help, need, paging, paging_params, print_json, print_list, q_param,
    read_pairs, resolve_site, revision_of, revision_param, structured, yes_param,
)

SITE_KEYS: KeySpec = {
    "name": ("name", "text"), "title": ("title", "text"), "description": ("description", "text"), "language": ("language", "text"),
    "path": ("pathPrefix", "text"), "hosts": ("hosts", "list"), "base-url": ("baseUrl", "text"), "isolate-host": ("isolateHost", "bool"), "indexable": ("indexable", "bool"),
    "logo": ("logoMediaId", "nullable"), "favicon": ("faviconMediaId", "nullable"), "header": ("header", "nullable"), "footer": ("footer", "nullable"),
    "header-menu": ("headerMenuId", "nullable"), "footer-menu": ("footerMenuId", "nullable"), "footer-text": ("footerText", "text"),
    "media-folder": ("mediaFolder", "text"), "data-collections": ("dataCollections", "list"),
}
CREATE_SPEC: KeySpec = {k: SITE_KEYS[k] for k in ("name", "title", "description", "language", "path", "hosts", "base-url", "indexable")}


async def site_body(c: Ctx, site: Json) -> Json:
    """The ``key=value`` words of a site as a body: ``logo=``, ``favicon=``, ``header=``, ``footer=``, ``header-menu=`` and ``footer-menu=`` name a file, a part or a menu of the site."""
    s = c.service
    media = in_site(c, site["id"], "file", lambda i, q: s.list_media(i, q), lambda i: s.get_media(i))
    return await read_pairs(c, SITE_KEYS, {
        "logo": media, "favicon": media,
        "header": in_site(c, site["id"], "part", lambda i, q: s.list_parts(i, {**q, "kind": "header"}), lambda i: s.get_part(i)),
        "footer": in_site(c, site["id"], "part", lambda i, q: s.list_parts(i, {**q, "kind": "footer"}), lambda i: s.get_part(i)),
        "header-menu": in_site(c, site["id"], "menu", lambda i, q: s.list_menus(i, q), lambda i: s.get_menu(i)),
        "footer-menu": in_site(c, site["id"], "menu", lambda i, q: s.list_menus(i, q), lambda i: s.get_menu(i)),
    })


def address(s: Json) -> str:
    return f"{', '.join(s['hosts']) if s['hosts'] else '(any host)'}{s['pathPrefix'] or '/'}"


def _js(value: Any) -> Any:
    return ("true" if value else "false") if isinstance(value, bool) else value


def show_site(c: Ctx, s: Json) -> None:
    if c.wants_json:
        return print_json(c, s)
    c.out.key_value({
        "Id": s["id"], "Name": s["name"], "Title": s["title"], "Language": s["language"], "Address": address(s), "Base URL": s["baseUrl"] or "-", "Indexable": _js(s["indexable"]),
        "Pages": s["pageCount"], "Revision": s["revision"], "State": (f"live (version {s['activeVersionId']}){', out of date: publish or rebuild' if s.get('rebuildNeeded') else ''}" if s["activeVersionId"] else "not published"),
        "Header part": s["header"] or "-", "Footer part": s["footer"] or "-", "Header menu": s["headerMenuId"] or "-", "Footer menu": s["footerMenuId"] or "-",
        "Keep the Console off the hosts": _js(s.get("isolateHost")), "Media folder": s["mediaFolder"] or "(default)", "Data collections": ", ".join(s["dataCollections"]) or "-",
    })


def site_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        _, query = paging(c)
        q = arg(c, "q")
        result = await service.list_sites({**query, **({"q": q} if q else {})})
        print_list(c, result, "No sites.", [col.code("Id"), col.text("Name"), col.text("Address"), col.text("Hosts"), col.number("Pages"), col.text("State")],
                   lambda s: [s["id"], s["name"], s["url"], ", ".join(s["hosts"]), s["pageCount"], "live" if s["activeVersionId"] else "not published"], lambda s: f"site sites show {s['id']}")

    async def show_run(c: Ctx) -> None:
        show_site(c, await resolve_site(c, need(c, 0, "site sites show <site>")))

    async def create_run(c: Ctx) -> None:
        body = {**given_object(await structured(c)), **await read_pairs(c, CREATE_SPEC)}
        if c.plain and body.get("name") is None:
            body["name"] = c.plain[0]
        site = await service.create_site(body, c.caller)
        c.out.success(f'Site "{site["name"]}" created ({site["id"]}) at {address(site)}; its home page is {site["homePageId"]}.')

    async def set_run(c: Ctx) -> int | None:
        site = await resolve_site(c, need(c, 0, "site sites set <site> key=value..."))
        given = await structured(c)
        if given is not MISSING and not isinstance(given, dict):
            raise SiteError("the value must be a JSON object", 400, "json")
        body: Json = {**(given if given is not MISSING else {}), **await site_body(c, site)}
        if not body:
            raise SiteError(f"nothing to change: give key=value words ({', '.join(SITE_KEYS)}) or --json", 400, None, "usage")
        revision = revision_of(c, body)
        if revision is not None:
            body["revision"] = revision
        else:
            body.pop("revision", None)
        import json as _json

        moves = [k for k in ("pathPrefix", "hosts", "baseUrl") if k in body and _json.dumps(body[k]) != _json.dumps(site[k])]
        if site["activeVersionId"] and moves and not confirmed(c, f'move the live site "{site["name"]}" to a new address ({", ".join(moves)}); a live site is built again with it'):
            return 1
        result = await service.update_site(site["id"], body, c.caller)
        if result["revision"] == site["revision"]:
            c.out.info("No change.")
            return None
        c.out.success(f'Site "{result["name"]}" changed (revision {result["revision"]}).')
        if result.get("rebuilt"):
            c.out.info(f"The live site was built again at the new address: version {(result.get('version') or {}).get('number')} is live.")
        elif result.get("rebuildNeeded"):
            c.out.warning("The live site is built by the Console or `site-engine publish`: build and upload it again for the new address.")
        return None

    async def rm_run(c: Ctx) -> int | None:
        site = await resolve_site(c, need(c, 0, "site sites rm <site> --yes"))
        if not confirmed(c, f'delete the site "{site["name"]}" with its {site["pageCount"]} page(s), versions and links'):
            return 1
        disabled = await service.delete_site(site["id"], c.caller)
        c.out.success(f'Site "{site["name"]}" deleted{f"; {disabled} flow(s) of it were disabled" if disabled else ""}.')
        return None

    async def check_run(c: Ctx) -> int:
        spec: KeySpec = {"path": SITE_KEYS["path"], "hosts": SITE_KEYS["hosts"], "site": ("site", "text")}
        body = await read_pairs(c, spec)
        if body.get("site") is not None:
            body["siteId"] = (await resolve_site(c, body["site"]))["id"]
            del body["site"]
        result = await service.check_site_address(body, "http://localhost")
        if c.wants_json:
            print_json(c, result)
            return 0
        for a in result["addresses"]:
            c.out.text(f"{a['url']}: {a['state']}{' (taken by ' + a['takenBy']['name'] + ')' if a.get('takenBy') else ''}")
        for e in result["errors"]:
            c.out.error(f"{e['field']}: {e['message']}")
        for n in result["notes"]:
            c.out.info("The root address goes to the Console on this server." if n == "console_root_redirect" else n)
        return 0 if result["ok"] else 1

    return [
        command(service, command="list", description="Lists the sites: address, pages and whether a version is live", usage="site sites list [--q <text>] [--page n --size n] [--json]",
                example="site sites list --q shop", permission=SitePermissions.READ, parameters=[q_param("the name or address"), json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a site (by id, name or address); with --json what `site sites set --json` accepts", usage="site sites show <site> [--json]",
                example="site sites show shop --json", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="create", description=f"Creates a site with its home page (needs site:admin); {keys_help(CREATE_SPEC)}; or --json/--file",
                usage="site sites create <name> [key=value...] [--json <text> | --file <path>]", example="site sites create Shop path=/shop language=en", permission=SitePermissions.ADMIN,
                input=True, run=create_run),
        command(service, command="set",
                description=f"Changes a site; {keys_help(SITE_KEYS)}; or --json/--file (what show --json prints; theme too); the permission depends on the field (site:design or site:admin)",
                usage="site sites set <site> [key=value...] [--json <text> | --file <path>] [--revision n] [--yes]", example='site sites set shop name="Shop" language=de indexable=false',
                permission=SitePermissions.READ, input=True, parameters=[revision_param, yes_param], run=set_run),
        command(service, command="rm", description="Deletes a site with its pages, versions and links (the files stay in Files; needs site:admin)", usage="site sites rm <site> --yes",
                example="site sites rm shop --yes", permission=SitePermissions.ADMIN, parameters=[yes_param], run=rm_run),
        command(service, command="check-address", description="Checks an address without saving it: whether it is free and served",
                usage="site sites check-address path=<prefix> [hosts=a,b] [site=<site>] [--json]", example="site sites check-address path=/shop hosts=shop.example.com",
                permission=SitePermissions.READ, parameters=[json_out_param], run=check_run),
    ]


def sites_group(service: SiteService) -> ICliCommandProcessor:
    subs = site_commands(service)
    return group("sites", "Sites: list, show, create, set, rm, check-address", subs, fallback=subs[0], example="site sites list")


def info_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def info_run(c: Ctx) -> None:
        info = service.info()
        if c.wants_json:
            return print_json(c, info)
        c.out.key_value({"Engine": f"{info['engine']} {info['engineVersion']}", "Render": info["render"], "Largest upload (bytes)": info["maxUploadBytes"], "File types": ", ".join(info["mediaTypes"])})

    async def stats_run(c: Ctx) -> None:
        stats = await service.stats()
        if c.wants_json:
            return print_json(c, stats)
        c.out.key_value({"Sites": stats["sites"], "Pages": stats["pages"], "New submissions": stats["newSubmissions"]})

    async def maintenance_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site maintenance <site> [on|off]"))
        mode = c.plain[1] if len(c.plain) > 1 else None
        if mode is None:
            m = site.get("maintenance")
            state = {"siteId": site["id"], "maintenance": bool(m), "message": (m or {}).get("message", ""), "retryAfter": ((m or {}).get("retryAfter") or 300) if m else None}
            if c.wants_json:
                return print_json(c, state)
            c.out.text(f"Site \"{site['name']}\" is in maintenance (503, Retry-After {state['retryAfter']}): {state['message'] or 'no message'}" if m
                       else f"Site \"{site['name']}\" is not in maintenance.")
            return None
        if mode not in ("on", "off"):
            raise SiteError("usage: site maintenance <site> [on|off] [--message <text>] [--retry-after <seconds>]", 400, None, "usage")
        retry = arg(c, "retry-after")
        if retry is not None and not re.fullmatch(r"[0-9]{1,6}", retry):
            raise SiteError("--retry-after is a whole number of seconds from 1 to 86400", 400, "retryAfter")
        message = arg(c, "message")
        body: Json = {"on": mode == "on", **({"message": message} if message is not None else {}), **({"retryAfter": int(retry)} if retry is not None else {})}
        done = await c.service.set_maintenance(site["id"], body, c.caller)
        if c.wants_json:
            return print_json(c, done)
        c.out.success(f"Site \"{site['name']}\" is in maintenance (503, Retry-After {done['retryAfter']})." if mode == "on" else f"Site \"{site['name']}\" is out of maintenance.")
        return None

    async def address_run(c: Ctx) -> int | None:
        site = await resolve_site(c, need(c, 0, "site address <site> [--isolate-host on|off]"))
        mode = arg(c, "isolate-host")
        if mode is not None:
            if mode not in ("on", "off"):
                raise SiteError("usage: site address <site> --isolate-host on|off", 400, "isolateHost", "usage")
            # no request host here: a command can always turn it on or off (the person is not on the site's address)
            site = await c.service.update_site(site["id"], {"isolateHost": mode == "on"}, c.caller)
        state = {"siteId": site["id"], "pathPrefix": site["pathPrefix"], "hosts": site["hosts"], "baseUrl": site["baseUrl"], "isolateHost": site["isolateHost"],
                 "sharesConsoleAddress": site["sharesConsoleAddress"], "scriptsShareConsole": site["scriptsShareConsole"]}
        if c.wants_json:
            print_json(c, state)
            return None
        if mode is not None:
            c.out.success(f'The Console is {"kept off" if site["isolateHost"] else "served again on"} the hosts of site "{site["name"]}".')
        c.out.key_value({"Address": address(site), "Base URL": site["baseUrl"] or "-", "Keep the Console off the hosts": _js(site["isolateHost"]),
                         "Shares the Console's address": _js(site["sharesConsoleAddress"]), "Scripts share the Console's address": _js(site["scriptsShareConsole"])})
        return None

    return [
        command(service, command="address", description="Shows the address of one site, or keeps the Qodalis Console off its hosts (--isolate-host on: the hosts answer only the site and its public routes; needs site:admin and a host)",
                usage="site address <site> [--isolate-host on|off] [--json]", example="site address shop --isolate-host on", permission=SitePermissions.READ,
                parameters=[_param("isolate-host", "on: the hosts of the site answer only the site and its public routes; off: they serve the Console again"), json_out_param], run=address_run),
        command(service, command="maintenance", description="Shows or changes the maintenance of one site: while on, every address of it answers 503 (needs site:admin to turn it on or off)",
                usage="site maintenance <site> [on|off] [--message <text>] [--retry-after <seconds>] [--json]",
                example='site maintenance shop on --message "Back at noon" --retry-after 3600', permission=SitePermissions.READ,
                parameters=[_param("message", "The text of the maintenance page (up to 300 characters; with on)"),
                            _param("retry-after", "Seconds the 503 asks clients to wait, 1 to 86400 (default 300; with on)"), json_out_param], run=maintenance_run),
        command(service, command="info", description="The engine, the render mode and the file types uploads accept", usage="site info [--json]", example="site info",
                permission=SitePermissions.READ, parameters=[json_out_param], run=info_run),
        command(service, command="stats", description="How many sites and pages there are and how many submissions are new", usage="site stats [--json]", example="site stats",
                permission=SitePermissions.READ, parameters=[json_out_param], run=stats_run),
    ]
