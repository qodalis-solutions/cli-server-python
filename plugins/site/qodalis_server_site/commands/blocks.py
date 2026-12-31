"""``site blocks list|disable|enable`` (the Node plugin's ``commands/blocks.ts``): the block packs that other plugins registered (``site.blocks``) and the switch
that turns one off."""

from __future__ import annotations

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SitePermissions
from ..service import SiteService
from .helpers import Ctx, command, group, json_out_param, need, paging, paging_params, print_json


def blocks_group(service: SiteService) -> ICliCommandProcessor:
    async def list_run(c: Ctx) -> None:
        page, query = paging(c)
        result = service.list_block_packs(query)
        if c.wants_json:
            return print_json(c, result)
        if not result["items"]:
            return c.out.info("No block packs: no plugin has added blocks.")
        rows = [[p["id"], p["plugin"], b["type"], b["name"], "yes" if p["scripts"] else "no", "off" if p["disabled"] else "on"] for p in result["items"] for b in p["blocks"]]
        c.out.table(rows, [col.code("Pack"), col.code("Plugin"), col.code("Block"), col.text("Name"), col.text("Script"), col.text("State")], page=page, total=result["total"])

    def toggle(name: str) -> ICliCommandProcessor:
        off = name == "disable"

        async def run(c: Ctx) -> None:
            pack_id = need(c, 0, f"site blocks {name} <pack>")
            await service.set_block_pack_disabled(pack_id, off, c.caller)
            c.out.success(f'Block pack "{pack_id}" switched {"off" if off else "on"}.')

        return command(
            service, command=name,
            description=("Switches a block pack off: its blocks become placeholders and its scripts stop running (needs site:admin)" if off else "Switches a block pack on again (needs site:admin)"),
            usage=f"site blocks {name} <pack>", example=f"site blocks {name} weather", permission=SitePermissions.ADMIN, run=run)

    list_command = command(service, command="list", description="Lists the block packs that other plugins added to the builder and their blocks", usage="site blocks list [--page n --size n] [--json]",
                           example="site blocks list", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run)
    return group("blocks", "Blocks from other plugins: list, disable, enable", [list_command, toggle("disable"), toggle("enable")])
