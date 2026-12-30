"""``site menus ...`` (the Node plugin's ``commands/menus.ts``)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    Ctx, Json, MISSING, command, confirmed, given_object, group, json_out_param, need, paging, paging_params, print_json, print_list, read_pairs, require_structured, resolve_named,
    resolve_site, structured, unchanged, yes_param,
)


async def target(c: Ctx, usage: str) -> Json:
    s = c.service
    return await resolve_named(c, need(c, 0, usage), "menu", lambda i, q: s.list_menus(i, q), lambda i: s.get_menu(i))


def count(items: list) -> int:
    return sum(1 + len(i.get("children") or []) for i in items)


def _link(i: Json) -> str:
    link = i["link"]
    return f"{i['label']} -> {'page ' + str(link['pageId']) if link['type'] == 'page' else link['url']}"


def menu_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site menus list <site>"))
        print_list(c, await service.list_menus(site["id"], paging(c)[1]), "No menus.", [col.code("Id"), col.text("Name"), col.number("Items"), col.datetime("Updated")],
                   lambda m: [m["id"], m["name"], count(m["items"]), m["updatedAt"]], lambda m: f"site menus show {m['id']}")

    async def show_run(c: Ctx) -> None:
        menu = await target(c, "site menus show <menu>")
        if c.wants_json:
            return print_json(c, menu)
        c.out.text(f"{menu['name']} ({menu['id']}), {count(menu['items'])} item(s), {menu['updatedAt']}")
        c.out.tree([{"label": _link(i), "children": [{"label": _link(k)} for k in i.get("children") or []]} for i in menu["items"]])

    async def create_run(c: Ctx) -> None:
        usage = "site menus create <site> <name>"
        site = await resolve_site(c, need(c, 0, usage))
        name = need(c, 1, usage)
        given = await structured(c)
        items = given if isinstance(given, list) else (given.get("items") if isinstance(given, dict) else None)
        menu = await service.create_menu(site["id"], {"name": name, **({"items": items} if items is not None else {})}, c.caller)
        c.out.success(f'Menu "{menu["name"]}" created ({menu["id"]}).')

    async def set_run(c: Ctx) -> None:
        menu = await target(c, "site menus set <menu> name=<name> | --json <text>")
        body = {**given_object(await structured(c)), **await read_pairs(c, {"name": ("name", "text")})}
        if not body:
            raise SiteError("nothing to change: give name=<name> or --json", 400, None, "usage")
        if unchanged(body, menu, ["name", "items"]):
            return c.out.info("No change.")
        saved = await service.update_menu(menu["id"], body, c.caller)
        c.out.success(f'Menu "{saved["name"]}" saved.')

    async def rm_run(c: Ctx) -> Optional[int]:
        menu = await target(c, "site menus rm <menu> --yes")
        if not confirmed(c, f'delete the menu "{menu["name"]}"'):
            return 1
        await service.delete_menu(menu["id"], c.caller)
        c.out.success(f'Menu "{menu["name"]}" deleted.')
        return None

    async def items_get_run(c: Ctx) -> None:
        print_json(c, (await target(c, "site menus items get <menu>"))["items"])

    async def items_set_run(c: Ctx) -> None:
        usage = "site menus items set <menu> --json <items> | --file <path>"
        menu = await target(c, usage)
        items = await require_structured(c, usage, "array")
        if unchanged({"items": items}, menu, ["items"]):
            return c.out.info("No change.")
        saved = await service.update_menu(menu["id"], {"items": items}, c.caller)
        c.out.success(f'Menu "{saved["name"]}" has {count(saved["items"])} item(s).')

    items = group("items", "The items of a menu: get, set", [
        command(service, command="get", description="Prints the items of a menu as JSON, what `items set` accepts", usage="site menus items get <menu>", example="site menus items get shop:Main",
                permission=SitePermissions.READ, run=items_get_run),
        command(service, command="set",
                description='Replaces the items of a menu with a JSON list: [{ "label": "Home", "link": { "type": "page", "pageId": "..." } }, { "label": "Docs", "link": { "type": "url", "url": "https://..." }, "children": [...] }]',
                usage="site menus items set <menu> --json <items> | --file <path>", example="site menus items set shop:Main --file /data/main-menu.json", permission=SitePermissions.EDIT,
                input=True, run=items_set_run),
    ])
    return [
        command(service, command="list", description="Lists the menus of a site", usage="site menus list <site> [--page n --size n] [--json]", example="site menus list shop",
                permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a menu (id or <site>:<name>); with --json what `menus set --json` accepts", usage="site menus show <menu> [--json]",
                example="site menus show shop:Main --json", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="create", description="Creates a menu; the items come from --json/--file (a list; default: empty)", usage="site menus create <site> <name> [--json <items> | --file <path>]",
                example="site menus create shop Main --file /data/main-menu.json", permission=SitePermissions.EDIT, input=True, run=create_run),
        command(service, command="set", description="Changes a menu: name=<name>, or the whole menu with --json/--file (what show --json prints); a menu of the site design needs site:design",
                usage="site menus set <menu> [name=<name>] [--json <text> | --file <path>]", example='site menus set shop:Main name="Main menu"', permission=SitePermissions.EDIT, input=True, run=set_run),
        command(service, command="rm", description="Deletes a menu (refused while the site or a block uses it)", usage="site menus rm <menu> --yes", example="site menus rm shop:Footer --yes",
                permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
        items,
    ]


def menus_group(service: SiteService) -> ICliCommandProcessor:
    subs = menu_commands(service)
    return group("menus", "Menus: list, show, create, set, rm, items", subs, fallback=subs[0], example="site menus list shop")
