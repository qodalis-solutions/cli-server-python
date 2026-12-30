"""``site publish``, ``site versions ...``, ``site redirects ...``, ``site export`` and ``site flows ...`` (the Node plugin's ``commands/publish.ts``)."""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..controller import SITE_PREFIX
from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    CLIENT_RENDER, ID_LIKE, Ctx, Json, arg, command, confirmed, group, json_out_param, need, paging, paging_params, print_json, print_list, resolve_page, resolve_site, yes_param,
)


def _split(value: Optional[str]) -> list[str]:
    return [x.strip() for x in value.split(",") if x.strip()] if value else []


def publish_command(service: SiteService) -> ICliCommandProcessor:
    async def run(c: Ctx) -> Optional[int]:
        site = await resolve_site(c, need(c, 0, "site publish <site>"))
        if service.render != "server":
            raise SiteError(CLIENT_RENDER)

        async def ids(value: Optional[str]) -> list[str]:
            out: list[str] = []
            for ref in _split(value):
                out.append((await resolve_page(c, ref if ":" in ref or ID_LIKE.fullmatch(ref) else f"{site['id']}:{ref}"))["id"])
            return out

        publish = await ids(arg(c, "pages"))
        unpublish = await ids(arg(c, "unpublish"))
        if c.args.get("all") is True or c.args.get("all") == "true":
            publish.extend(i for i in await service.pages_to_publish(site["id"]) if i not in publish)
        if unpublish and not confirmed(c, f"take {len(unpublish)} page(s) off the live site"):
            return 1
        note = arg(c, "note")
        version = await service.publish(site["id"], {"publish": publish, "unpublish": unpublish, **({"note": note} if note else {})}, c.caller)
        c.out.success(f"Version {version['number']} is live ({version['fileCount']} files).")
        for w in version.get("warnings") or []:
            c.out.warning(str(w))
        return None

    return command(
        service, command="publish",
        description="Publishes the site again (a new version with the current menus, theme and uploads); --pages publishes pages too, --unpublish takes pages off, --all publishes every draft and changed page",
        usage="site publish <site> [--pages <page>,<page>] [--unpublish <page>,<page>] [--all] [--note <text>]", example='site publish shop --all --note "Spring update"',
        permission=SitePermissions.PUBLISH,
        parameters=[CliCommandParameterDescriptor("pages", "Pages to publish, separated by commas (id or <site>:<path>)", False, "string"),
                    CliCommandParameterDescriptor("unpublish", "Pages to take off, separated by commas", False, "string"),
                    CliCommandParameterDescriptor("all", "Publish every draft and changed page", False, "boolean"),
                    CliCommandParameterDescriptor("note", "A note kept with the version", False, "string"), yes_param],
        run=run)


async def version_target(c: Ctx, ref: str) -> Json:
    if ID_LIKE.fullmatch(ref):
        return await c.service.get_version(ref)
    colon = ref.rfind(":")
    if colon <= 0 or not re.fullmatch(r"\d+", ref[colon + 1:]):
        raise SiteError(f"version not found: {ref} (name a version by its id or as <site>:<number>, like shop:3)", 404)
    site = await resolve_site(c, ref[:colon])
    number = int(ref[colon + 1:])
    for page in range(1, 1000):
        result = await c.service.list_versions(site["id"], {"page": str(page), "size": "100"})
        hit = next((v for v in result["items"] if v["number"] == number), None)
        if hit:
            return hit
        if page * 100 >= result["total"]:
            break
    raise SiteError(f"version not found: {number} of {site['name']}", 404)


def version_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site versions list <site>"))
        print_list(c, await service.list_versions(site["id"], paging(c)[1]), "No versions.",
                   [col.code("Id"), col.number("Number"), col.text("Live"), col.number("Files"), col.datetime("Created"), col.text("Note")],
                   lambda x: [x["id"], x["number"], "live" if x["active"] else "", x["fileCount"], x["createdAt"], x["note"]], lambda x: f"site versions show {x['id']}")

    async def show_run(c: Ctx) -> None:
        v = await service.get_version((await version_target(c, need(c, 0, "site versions show <version>")))["id"])
        if c.wants_json:
            return print_json(c, v)
        c.out.key_value({"Id": v["id"], "Number": v["number"], "Live": "true" if v["active"] else "false", "Files": v["fileCount"],
                         "Created": f"{v['createdAt']} by {v.get('createdBy') or '-'}", "Note": v["note"] or "-", "Site revision": v.get("siteRevision", "-")})

    async def activate_run(c: Ctx) -> Optional[int]:
        v = await version_target(c, need(c, 0, "site versions activate <version> --yes"))
        if not confirmed(c, f"make version {v['number']} the live one"):
            return 1
        done = await service.activate_version(v["id"], c.caller)
        c.out.success(f"Version {done['number']} is live.")
        return None

    async def rm_run(c: Ctx) -> Optional[int]:
        v = await version_target(c, need(c, 0, "site versions rm <version> --yes"))
        if not confirmed(c, f"delete version {v['number']}"):
            return 1
        await service.delete_version(v["id"], c.caller)
        c.out.success(f"Version {v['number']} deleted.")
        return None

    async def export_run(c: Ctx) -> None:
        v = await version_target(c, need(c, 0, "site versions export <version>"))
        service.require(c.caller, SitePermissions.ADMIN)
        c.out.text(f"{SITE_PREFIX}/versions/{v['id']}/export")

    return [
        command(service, command="list", description="Lists the versions of a site, newest first; the live one is marked", usage="site versions list <site> [--page n --size n] [--json]",
                example="site versions list shop", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a version (id or <site>:<number>)", usage="site versions show <version> [--json]", example="site versions show shop:3",
                permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="activate", description="Makes a version the live one (a rollback)", usage="site versions activate <version> --yes", example="site versions activate shop:2 --yes",
                permission=SitePermissions.PUBLISH, parameters=[yes_param], run=activate_run),
        command(service, command="rm", description="Deletes a version that is not the live one (needs site:admin)", usage="site versions rm <version> --yes", example="site versions rm shop:1 --yes",
                permission=SitePermissions.ADMIN, parameters=[yes_param], run=rm_run),
        command(service, command="export", description="Prints the address that downloads a version as a zip (needs site:admin; a terminal does not carry the file)",
                usage="site versions export <version>", example="site versions export shop:3", permission=SitePermissions.ADMIN, run=export_run),
    ]


def versions_group(service: SiteService) -> ICliCommandProcessor:
    subs = version_commands(service)
    return group("versions", "Site versions: list, show, activate, rm, export", subs, fallback=subs[0], example="site versions list shop")


def redirect_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site redirects list <site>"))
        print_list(c, await service.list_redirects(site["id"], paging(c)[1]), "No redirects.", [col.code("Id"), col.code("From"), col.code("To"), col.text("Kind")],
                   lambda r: [r["id"], r["fromPath"], r["toPath"], "automatic" if r.get("auto") else "manual"])

    async def add_run(c: Ctx) -> None:
        usage = "site redirects add <site> <from> <to>"
        site = await resolve_site(c, need(c, 0, usage))
        r = await service.create_redirect(site["id"], {"fromPath": need(c, 1, usage), "toPath": need(c, 2, usage)}, c.caller)
        c.out.success(f"Redirect {r['fromPath']} -> {r['toPath']} added ({r['id']}).")

    async def rm_run(c: Ctx) -> Optional[int]:
        ident = need(c, 0, "site redirects rm <id> --yes")
        if not confirmed(c, f"delete the redirect {ident}"):
            return 1
        await service.delete_redirect(ident, c.caller)
        c.out.success("Redirect deleted.")
        return None

    return [
        command(service, command="list", description="Lists the redirects of a site", usage="site redirects list <site> [--page n --size n] [--json]", example="site redirects list shop",
                permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="add", description="Adds a redirect (needs site:publish); the new version has it after the next publish", usage="site redirects add <site> <from> <to>",
                example="site redirects add shop /old /about", permission=SitePermissions.PUBLISH, run=add_run),
        command(service, command="rm", description="Deletes a redirect", usage="site redirects rm <id> --yes", example="site redirects rm 01H... --yes",
                permission=SitePermissions.PUBLISH, parameters=[yes_param], run=rm_run),
    ]


def redirects_group(service: SiteService) -> ICliCommandProcessor:
    subs = redirect_commands(service)
    return group("redirects", "Redirects: list, add, rm", subs, fallback=subs[0], example="site redirects list shop")


def export_command(service: SiteService) -> ICliCommandProcessor:
    async def run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site export <site>"))
        if not site["activeVersionId"]:
            raise SiteError("the site has no live version yet")
        c.out.text(f"{SITE_PREFIX}/versions/{site['activeVersionId']}/export")

    return command(service, command="export", description="Prints the address that downloads the live version of a site as a zip", usage="site export <site>", example="site export shop",
                   permission=SitePermissions.ADMIN, run=run)


def flows_group(service: SiteService) -> ICliCommandProcessor:
    async def list_run(c: Ctx) -> None:
        flows = service.options.flows() if service.options.flows else None
        if flows is None or not hasattr(flows, "list"):
            raise SiteError("the flows plugin is not loaded on this server", 503, None, "flows_unavailable")
        site = await resolve_site(c, need(c, 0, "site flows list <site>"))
        # the flows plugin judges the caller by `can`, `user_id` and `user_name` (its own caller type is not imported: the plugin is optional)
        who = SimpleNamespace(can=c.caller.can, user_id=c.caller.user_id, user_name=c.caller.name, permissions=None, groups=None, token=None)
        result = await flows.list(who, {**paging(c)[1], "scope": f"site:{site['id']}"})
        print_list(c, result, "No flows for this site.", [col.code("Name"), col.text("Title"), col.text("Enabled"), col.text("Published")],
                   lambda f: [f["name"], f["title"], "yes" if f["enabled"] else "no", f.get("publishedVersion") or "-"])

    lst = command(service, command="list", description="Lists the flows of the flows plugin that belong to a site (needs flows:read; only with the flows plugin)",
                  usage="site flows list <site> [--page n --size n] [--json]", example="site flows list shop", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run)
    return group("flows", "Flows of a site (flows plugin): list", [lst], fallback=lst, example="site flows list shop")
