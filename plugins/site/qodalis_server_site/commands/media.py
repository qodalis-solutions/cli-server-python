"""``site media ...`` (the Node plugin's ``commands/media.ts``)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    Ctx, Json, arg, command, confirmed, group, json_out_param, need, paging, paging_params, print_json, print_list, q_param, read_pairs, resolve_named, resolve_site, yes_param,
)
from .parts import usage_text


async def target(c: Ctx, ref: str) -> Json:
    s = c.service
    return await resolve_named(c, ref, "file", lambda i, q: s.list_media(i, q), lambda i: s.get_media(i), lambda m: f"{m['path']} ({m['id']})")


def media_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site media list <site>"))
        q = arg(c, "q")
        result = await service.list_media(site["id"], {**paging(c)[1], **({"q": q} if q else {})})
        print_list(c, result, "No files linked.", [col.code("Id"), col.text("Path"), col.text("Type"), col.number("Bytes"), col.text("Status"), col.text("Alt")],
                   lambda m: [m["id"], m["path"], m["mime"], m["size"], m["status"], m["alt"]], lambda m: f"site media show {m['id']}")

    async def show_run(c: Ctx) -> None:
        media = await target(c, need(c, 0, "site media show <file>"))
        if c.wants_json:
            return print_json(c, media)
        c.out.key_value({"Id": media["id"], "Path": media["path"], "Type": media["mime"], "Bytes": media["size"], "Size": f"{media['width']}x{media['height']}" if media["width"] else "-",
                         "Alt": media["alt"] or "-", "Status": media["status"], "Address": media["url"]})

    async def link_run(c: Ctx) -> None:
        usage = "site media link <site> <path in Files>"
        site = await resolve_site(c, need(c, 0, usage))
        path = need(c, 1, usage)
        body = await read_pairs(c, {"alt": ("alt", "text"), "width": ("width", "int"), "height": ("height", "int")})
        item, created = await service.link_media(site["id"], {"path": path, **body}, c.caller)
        c.out.success(f"{'Linked' if created else 'Already linked'}: {item['path']} ({item['id']}).")

    async def set_run(c: Ctx) -> None:
        media = await target(c, need(c, 0, "site media set <file> alt=<text>"))
        body = await read_pairs(c, {"alt": ("alt", "text")})
        if "alt" not in body:
            raise SiteError("nothing to change: give alt=<text> (the keys are: alt)", 400, None, "usage")
        if body["alt"] == media["alt"]:
            return c.out.info("No change.")
        saved = await service.update_media(media["id"], body, c.caller)
        c.out.success(f"Alt text of {saved['path']} saved.")

    async def usage_run(c: Ctx) -> None:
        media = await target(c, need(c, 0, "site media usage <file>"))
        u = await service.media_usage(media["id"])
        if c.wants_json:
            return print_json(c, u)
        c.out.text(f"{media['path']} is used by: {usage_text(u)}")

    async def rm_run(c: Ctx) -> Optional[int]:
        if not c.plain:
            raise SiteError("usage: site media rm <file>... --yes", 400, None, "usage")
        files = [await target(c, ref) for ref in c.plain]
        if not confirmed(c, f"unlink {len(files)} file(s) from their sites: {', '.join(f['path'] for f in files)}"):
            return 1
        for f in files:
            await service.delete_media(f["id"], c.caller)
        c.out.success(f"Unlinked {len(files)} file(s).")
        return None

    return [
        command(service, command="list", description="Lists the files of Files linked to a site", usage="site media list <site> [--q <text>] [--page n --size n] [--json]", example="site media list shop --q logo",
                permission=SitePermissions.READ, parameters=[q_param("the file name or the alt text"), json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a linked file (id, or <site>:<path in Files> or file name)", usage="site media show <file> [--json]",
                example="site media show shop:/data/site-media/logo.png", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="link", description="Links a file of Files to a site (needs site:edit and files:read); a terminal cannot upload: put the file in Files first; an image needs alt=",
                usage="site media link <site> <path in Files> [alt=<text>] [width=n] [height=n]", example='site media link shop /data/site-media/logo.png alt="Shop logo"',
                permission=SitePermissions.EDIT, run=link_run),
        command(service, command="set", description="Changes the alt text of a linked file (needs site:edit)", usage="site media set <file> alt=<text>",
                example='site media set shop:/data/site-media/logo.png alt="New alt text"', permission=SitePermissions.EDIT, run=set_run),
        command(service, command="usage", description="Shows the pages, parts and site fields that use a linked file", usage="site media usage <file> [--json]",
                example="site media usage shop:/data/site-media/logo.png", permission=SitePermissions.READ, parameters=[json_out_param], run=usage_run),
        command(service, command="rm", description="Unlinks files from a site (the files stay in Files; refused while a page or the site uses them)", usage="site media rm <file>... --yes",
                example="site media rm shop:/data/site-media/old.png --yes", permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
    ]


def media_group(service: SiteService) -> ICliCommandProcessor:
    subs = media_commands(service)
    return group("media", "Files of Files linked to a site: list, show, link, set, usage, rm", subs, fallback=subs[0], example="site media list shop")
