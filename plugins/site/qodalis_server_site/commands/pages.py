"""``site pages ...`` (the Node plugin's ``commands/pages.ts``)."""

from __future__ import annotations

import re
from typing import Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    CLIENT_RENDER, KeySpec, Ctx, Json, arg, command, confirmed, given_object, group, in_site, json_out_param, keys_help, need, paging, paging_params, print_json, print_list,
    q_param, read_pairs, require_structured, resolve_page, resolve_site, revision_of, revision_param, structured, unchanged, yes_param,
)

STATUS_TONES = {"published": "success", "changed": "info", "draft": "warning", "new": "warning", "read": "muted", "spam": "error", "approved": "success"}
PAGE_BODY_KEYS = ["title", "slug", "layout", "document", "seo", "inSitemap", "header", "footer", "kind", "itemCollection"]
PAGE_KEYS: KeySpec = {
    "title": ("title", "text"), "slug": ("slug", "text"), "layout": ("layout", "text"), "kind": ("kind", "text"), "collection": ("itemCollection", "nullable"),
    "in-sitemap": ("inSitemap", "bool"), "header": ("header", "text"), "footer": ("footer", "text"),
    "seo-title": ("seo.title", "text"), "seo-description": ("seo.description", "text"), "seo-canonical": ("seo.canonicalUrl", "text"),
    "seo-noindex": ("seo.noindex", "bool"), "seo-image": ("seo.ogImageMediaId", "nullable"),
}
CREATE_KEYS: KeySpec = {**PAGE_KEYS, "parent": ("parentId", "nullable"), "template": ("template", "text")}


def page_resolvers(c: Ctx, site_id: str) -> dict:
    s = c.service

    async def parent(value: str) -> Optional[str]:
        if value in ("", "none"):
            return None
        return (await resolve_page(c, value if ":" in value else f"{site_id}:{value}"))["id"]

    return {"seo-image": in_site(c, site_id, "file", lambda i, q: s.list_media(i, q), lambda i: s.get_media(i)), "parent": parent}


async def target(c: Ctx, usage: str) -> Json:
    return await resolve_page(c, need(c, 0, usage))


def show_page(c: Ctx, p: Json) -> None:
    if c.wants_json:
        return print_json(c, p)
    c.out.key_value({
        "Id": p["id"], "Title": p["title"], "Path": p["path"], "State": p["state"], "Layout": p["layout"], "Kind": p["kind"], "Revision": p["revision"],
        "Published revision": p["publishedRevision"] if p["publishedRevision"] is not None else "-", "In sitemap": "true" if p["inSitemap"] else "false", "Header": p["header"], "Footer": p["footer"],
        "SEO title": p["seo"]["title"] or "-", "SEO description": p["seo"]["description"] or "-", "Updated": f"{p['updatedAt']} by {p['updatedBy']}", "Blocks": len(p["document"].get("blocks") or []),
    })


def page_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site pages list <site>"))
        state, q = arg(c, "state"), arg(c, "q")
        result = await service.list_pages(site["id"], {**paging(c)[1], **({"state": state} if state else {}), **({"q": q} if q else {})})
        print_list(c, result, "No pages.", [col.code("Id"), col.code("Path"), col.text("Title"), col.text("Layout"), col.status("State", STATUS_TONES), col.datetime("Updated")],
                   lambda p: [p["id"], p["path"], p["title"], p["layout"], p["state"], p["updatedAt"]], lambda p: f"site pages show {p['id']}")

    async def show_run(c: Ctx) -> None:
        show_page(c, await target(c, "site pages show <page>"))

    async def create_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site pages create <site> <title>"))
        body = {**given_object(await structured(c)), **await read_pairs(c, CREATE_KEYS, page_resolvers(c, site["id"]))}
        if len(c.plain) > 1 and c.plain[1] and body.get("title") is None:
            body["title"] = c.plain[1]
        page = await service.create_page(site["id"], body, c.caller)
        c.out.success(f'Page "{page["title"]}" created: {page["path"]} ({page["id"]}), a draft.')

    async def set_run(c: Ctx) -> None:
        page = await target(c, "site pages set <page> key=value...")
        body = {**given_object(await structured(c)), **await read_pairs(c, PAGE_KEYS, page_resolvers(c, page["siteId"]))}
        if not body:
            raise SiteError(f"nothing to change: give key=value words ({', '.join(PAGE_KEYS)}) or --json", 400, None, "usage")
        body["revision"] = revision_of(c, body, page)
        if unchanged(body, page, PAGE_BODY_KEYS) and body["revision"] == page["revision"]:
            return c.out.info("No change.")
        saved = await service.update_page(page["id"], body, c.caller)
        c.out.success(f'Page "{saved["title"]}" saved (revision {saved["revision"]}).')

    async def mv_run(c: Ctx) -> None:
        page = await target(c, "site pages mv <page> parent=<page>|none position=n")
        body = await read_pairs(c, {"parent": CREATE_KEYS["parent"], "position": ("position", "int")}, page_resolvers(c, page["siteId"]))
        if "parentId" not in body:
            body["parentId"] = page["parentId"]
        moved = await service.move_page(page["id"], body, c.caller)
        c.out.success(f'Page "{moved["title"]}" is now at {moved["path"]}.')

    async def cp_run(c: Ctx) -> None:
        copy = await service.duplicate_page((await target(c, "site pages cp <page>"))["id"], c.caller)
        c.out.success(f'Page copied: "{copy["title"]}" at {copy["path"]} ({copy["id"]}), a draft.')

    async def rm_run(c: Ctx) -> Optional[int]:
        if not c.plain:
            raise SiteError("usage: site pages rm <page>... --yes", 400, None, "usage")
        pages = [await resolve_page(c, ref) for ref in c.plain]
        if not confirmed(c, f"delete {len(pages)} page(s): {', '.join(p['path'] for p in pages)}"):
            return 1
        for p in pages:
            await service.delete_page(p["id"], c.caller)
        c.out.success(f"Deleted {len(pages)} page(s).")
        return None

    def publishing(name: str, description: str) -> ICliCommandProcessor:
        async def run(c: Ctx) -> Optional[int]:
            if not c.plain:
                raise SiteError(f"usage: site pages {name} <page>...", 400, None, "usage")
            if service.render != "server":
                raise SiteError(CLIENT_RENDER)
            by_site: dict[str, list[str]] = {}
            paths: list[str] = []
            for ref in c.plain:
                page = await resolve_page(c, ref)
                by_site.setdefault(page["siteId"], []).append(page["id"])
                paths.append(page["path"])
            if name == "unpublish" and not confirmed(c, f"take {', '.join(paths)} off the live site"):
                return 1
            note = arg(c, "note")
            for site_id, ids in by_site.items():
                version = await service.publish(site_id, {name: ids, **({"note": note} if note else {})}, c.caller)
                c.out.success(f"{'Published' if name == 'publish' else 'Unpublished'} {len(ids)} page(s): version {version['number']} is live.")
            return None

        suffix = " --yes" if name == "unpublish" else ""
        return command(service, command=name, description=description, usage=f"site pages {name} <page>... [--note <text>]{suffix}", example=f"site pages {name} shop:/about{suffix}",
                       permission=SitePermissions.PUBLISH,
                       parameters=[CliCommandParameterDescriptor("note", "A note kept with the new version", False, "string"), *([yes_param] if name == "unpublish" else [])], run=run)

    async def revisions_run(c: Ctx) -> None:
        page = await target(c, "site pages revisions <page> [<revision>]")
        if len(c.plain) > 1:
            if not re.fullmatch(r"\d+", c.plain[1]):
                raise SiteError("revision must be a whole number", 400, "revision")
            return print_json(c, await service.get_revision(page["id"], int(c.plain[1])))
        result = await service.list_revisions(page["id"], paging(c)[1])
        print_list(c, result, "No revisions.", [col.number("Revision"), col.datetime("Saved"), col.text("By")], lambda r: [r["revision"], r["createdAt"], r["createdBy"]])

    async def restore_run(c: Ctx) -> None:
        usage = "site pages restore <page> <revision>"
        page = await target(c, usage)
        n = need(c, 1, usage)
        if not re.fullmatch(r"\d+", n):
            raise SiteError("revision must be a whole number", 400, "revision")
        restored = await service.restore_revision(page["id"], int(n), c.caller)
        c.out.success(f'Page "{restored["title"]}" restored to revision {n} (saved as revision {restored["revision"]}).')

    async def doc_get_run(c: Ctx) -> None:
        print_json(c, (await target(c, "site pages doc get <page>"))["document"])

    async def doc_set_run(c: Ctx) -> None:
        usage = "site pages doc set <page> --json <text> | --file <path>"
        page = await target(c, usage)
        document = await require_structured(c, usage)
        revision = revision_of(c, {}, page)
        if unchanged({"document": document}, page, ["document"]) and revision == page["revision"]:
            return c.out.info("No change.")
        saved = await service.update_page(page["id"], {"document": document, "revision": revision}, c.caller)
        c.out.success(f'Document of "{saved["title"]}" saved (revision {saved["revision"]}).')

    doc = group("doc", "The document of a page: get, set", [
        command(service, command="get", description="Prints the document (blocks) of a page as JSON, what `doc set` accepts", usage="site pages doc get <page>", example="site pages doc get shop:/about",
                permission=SitePermissions.READ, run=doc_get_run),
        command(service, command="set", description="Replaces the document of a page with a JSON document (needs site:edit); saves a new revision",
                usage="site pages doc set <page> --json <text> | --file <path> [--revision n]", example="site pages doc set shop:/about --file /data/about.json",
                permission=SitePermissions.EDIT, input=True, parameters=[revision_param], run=doc_set_run),
    ])
    return [
        command(service, command="list", description="Lists the pages of a site in tree order: path, state and layout", usage="site pages list <site> [--state draft|published|changed] [--q <text>] [--page n --size n] [--json]",
                example="site pages list shop --state changed", permission=SitePermissions.READ,
                parameters=[CliCommandParameterDescriptor("state", "draft, published or changed", False, "string"), q_param("the title or path"), json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a page (id or <site>:<path>); with --json what `site pages set --json` accepts", usage="site pages show <page> [--json]",
                example="site pages show shop:/about --json", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="create", description=f"Creates a page (needs site:edit); {keys_help(CREATE_KEYS)}; or --json/--file",
                usage="site pages create <site> <title> [key=value...] [--json <text> | --file <path>]", example='site pages create shop "About us" slug=about template=blank',
                permission=SitePermissions.EDIT, input=True, run=create_run),
        command(service, command="set", description=f"Changes a page (needs site:edit); {keys_help(PAGE_KEYS)}; or --json/--file (what show --json prints); a change saves a new revision",
                usage="site pages set <page> [key=value...] [--json <text> | --file <path>] [--revision n]", example='site pages set shop:/about title="About us" seo-title="About"',
                permission=SitePermissions.EDIT, input=True, parameters=[revision_param], run=set_run),
        command(service, command="mv", description="Moves a page under another page (or the top, parent=none) and to a position (needs site:edit)", usage="site pages mv <page> [parent=<page>|none] [position=n]",
                example="site pages mv shop:/about parent=shop:/company position=0", permission=SitePermissions.EDIT, run=mv_run),
        command(service, command="cp", description="Duplicates a page as a draft next to it (needs site:edit)", usage="site pages cp <page>", example="site pages cp shop:/about",
                permission=SitePermissions.EDIT, run=cp_run),
        command(service, command="rm", description="Deletes pages (a published page must be unpublished first; needs site:edit)", usage="site pages rm <page>... --yes",
                example="site pages rm shop:/old --yes", permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
        publishing("publish", "Publishes pages at their current revision (the whole site is built again)"),
        publishing("unpublish", "Takes pages off the site (they become drafts)"),
        command(service, command="revisions", description="Lists the saved revisions of a page, or with a number shows that revision", usage="site pages revisions <page> [<revision>] [--page n --size n] [--json]",
                example="site pages revisions shop:/about", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=revisions_run),
        command(service, command="restore", description="Restores a page to a saved revision; this saves a new revision (needs site:edit)", usage="site pages restore <page> <revision>",
                example="site pages restore shop:/about 3", permission=SitePermissions.EDIT, run=restore_run),
        doc,
    ]


def pages_group(service: SiteService) -> ICliCommandProcessor:
    subs = page_commands(service)
    return group("pages", "Pages: list, show, create, set, mv, cp, rm, publish, unpublish, revisions, restore, doc", subs, fallback=subs[0], example="site pages list shop")
