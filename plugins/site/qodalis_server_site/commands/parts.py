"""``site parts ...`` (the Node plugin's ``commands/parts.ts``)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    KeySpec, Ctx, Json, MISSING, arg, command, confirmed, given_object, group, json_out_param, keys_help, need, paging, paging_params, print_json, print_list, q_param, read_pairs,
    require_structured, resolve_named, resolve_site, revision_of, revision_param, structured, unchanged, yes_param,
)

PART_KEYS: KeySpec = {"name": ("name", "text"), "kind": ("kind", "text")}
KINDS = "header, footer, shared, snippet or template"


def _label(p: Json) -> str:
    return f"{p['name']} ({p['kind']}, {p['id']})"


async def resolve_part(c: Ctx, ref: str) -> Json:
    s = c.service
    return await resolve_named(c, ref, "part", lambda i, q: s.list_parts(i, q), lambda i: s.get_part(i), _label)


async def target(c: Ctx, usage: str) -> Json:
    return await resolve_part(c, need(c, 0, usage))


def usage_text(u: Json, pages_with_uses: bool = False) -> str:
    used = [f"site {f}" for f in u["siteFields"]]
    used += [f"page {p['path']} ({', '.join(p['uses'])})" if pages_with_uses else f"page {p['path']}" for p in u["pages"]]
    used += [f"part {p['name']}" for p in u["parts"]]
    return "; ".join(used) or "nothing"


def part_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site parts list <site>"))
        kind, q = arg(c, "kind"), arg(c, "q")
        result = await service.list_parts(site["id"], {**paging(c)[1], **({"kind": kind} if kind else {}), **({"q": q} if q else {})})
        print_list(c, result, "No parts.", [col.code("Id"), col.text("Kind"), col.text("Name"), col.number("Revision"), col.datetime("Updated")],
                   lambda p: [p["id"], p["kind"], p["name"], p["revision"], p["updatedAt"]], lambda p: f"site parts show {p['id']}")

    async def show_run(c: Ctx) -> None:
        import json as _json

        part = await target(c, "site parts show <part>")
        usage = await service.part_usage(part["id"])
        if c.wants_json:
            return print_json(c, {**part, "usage": usage})
        c.out.text(f"{part['name']} ({part['kind']}), revision {part['revision']}, {part['updatedAt']}")
        c.out.text(f"Used by: {usage_text(usage, True)}")
        c.out.text(_json.dumps(part["document"], indent=2, ensure_ascii=False))

    async def create_run(c: Ctx) -> None:
        usage = "site parts create <site> <kind> <name>"
        site = await resolve_site(c, need(c, 0, usage))
        kind, name = need(c, 1, usage), need(c, 2, usage)
        document = await structured(c)
        part = await service.create_part(site["id"], {"kind": kind, "name": name, **({"document": document} if document is not MISSING else {})}, c.caller)
        c.out.success(f'Part "{part["name"]}" ({part["kind"]}) created ({part["id"]}).')

    async def set_run(c: Ctx) -> None:
        part = await target(c, "site parts set <part> name=<name> | --json <text>")
        body = {**given_object(await structured(c)), **await read_pairs(c, {"name": PART_KEYS["name"]})}
        if not body:
            raise SiteError("nothing to change: give name=<name> or --json", 400, None, "usage")
        body["revision"] = revision_of(c, body, part)
        if unchanged(body, part, ["name", "document"]) and body["revision"] == part["revision"]:
            return c.out.info("No change.")
        saved = await service.update_part(part["id"], body, c.caller)
        c.out.success(f'Part "{saved["name"]}" saved (revision {saved["revision"]}).')

    async def cp_run(c: Ctx) -> None:
        copy = await service.duplicate_part((await target(c, "site parts cp <part>"))["id"], c.caller)
        c.out.success(f'Part copied: "{copy["name"]}" ({copy["id"]}).')

    async def rm_run(c: Ctx) -> Optional[int]:
        if not c.plain:
            raise SiteError("usage: site parts rm <part>... --yes", 400, None, "usage")
        parts = [await resolve_part(c, ref) for ref in c.plain]
        if not confirmed(c, f"delete {len(parts)} part(s): {', '.join(p['name'] for p in parts)}"):
            return 1
        for p in parts:
            await service.delete_part(p["id"], c.caller)
        c.out.success(f"Deleted {len(parts)} part(s).")
        return None

    async def usage_run(c: Ctx) -> None:
        part = await target(c, "site parts usage <part>")
        u = await service.part_usage(part["id"])
        if c.wants_json:
            return print_json(c, u)
        c.out.text(f"{part['name']} is used by: {usage_text(u)}")

    async def doc_get_run(c: Ctx) -> None:
        print_json(c, (await target(c, "site parts doc get <part>"))["document"])

    async def doc_set_run(c: Ctx) -> None:
        usage = "site parts doc set <part> --json <text> | --file <path>"
        part = await target(c, usage)
        document = await require_structured(c, usage)
        revision = revision_of(c, {}, part)
        if unchanged({"document": document}, part, ["document"]) and revision == part["revision"]:
            return c.out.info("No change.")
        saved = await service.update_part(part["id"], {"document": document, "revision": revision}, c.caller)
        c.out.success(f'Document of "{saved["name"]}" saved (revision {saved["revision"]}).')

    doc = group("doc", "The document of a part: get, set", [
        command(service, command="get", description="Prints the document of a part as JSON, what `doc set` accepts", usage="site parts doc get <part>", example='site parts doc get shop:"Top bar"',
                permission=SitePermissions.READ, run=doc_get_run),
        command(service, command="set", description="Replaces the document of a part (a header or footer needs site:design)", usage="site parts doc set <part> --json <text> | --file <path> [--revision n]",
                example='site parts doc set shop:"Top bar" --file /data/top.json', permission=SitePermissions.EDIT, input=True, parameters=[revision_param], run=doc_set_run),
    ])
    return [
        command(service, command="list", description="Lists the parts of a site: headers, footers, shared sections, snippets and templates", usage="site parts list <site> [--kind <kind>] [--q <text>] [--page n --size n] [--json]",
                example="site parts list shop --kind shared", permission=SitePermissions.READ,
                parameters=[CliCommandParameterDescriptor("kind", KINDS, False, "string"), q_param("the name"), json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a part (id or <site>:<name>) with its document and where it is used; with --json what `parts set --json` accepts, and the usage",
                usage="site parts show <part> [--json]", example='site parts show shop:"Top bar"', permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="create", description=f"Creates a part of a kind ({KINDS}); a header or footer needs site:design, the others site:edit; the document comes from --json/--file (default: empty)",
                usage="site parts create <site> <kind> <name> [--json <document> | --file <path>]", example='site parts create shop shared "Signup box" --file /data/signup.json',
                permission=SitePermissions.EDIT, input=True, run=create_run),
        command(service, command="set", description=f"Changes a part: name=<new name>, or the whole part with --json/--file (what show --json prints); {keys_help({'name': PART_KEYS['name']})}",
                usage="site parts set <part> [name=<name>] [--json <text> | --file <path>] [--revision n]", example='site parts set shop:"Top bar" name="Main bar"',
                permission=SitePermissions.EDIT, input=True, parameters=[revision_param], run=set_run),
        command(service, command="cp", description='Duplicates a part as "<name> (copy)"', usage="site parts cp <part>", example='site parts cp shop:"Top bar"', permission=SitePermissions.EDIT, run=cp_run),
        command(service, command="rm", description="Deletes parts (a part that is used cannot be deleted)", usage="site parts rm <part>... --yes", example='site parts rm shop:"Signup box" --yes',
                permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
        command(service, command="usage", description="Shows the pages, parts and site fields that use a part", usage="site parts usage <part> [--json]", example='site parts usage shop:"Top bar"',
                permission=SitePermissions.READ, parameters=[json_out_param], run=usage_run),
        doc,
    ]


def parts_group(service: SiteService) -> ICliCommandProcessor:
    subs = part_commands(service)
    return group("parts", "Parts (headers, footers, shared sections, snippets, templates): list, show, create, set, cp, rm, usage, doc", subs, fallback=subs[0], example="site parts list shop")
