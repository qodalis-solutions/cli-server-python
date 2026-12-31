"""``site texts list|set|rm`` (the Node plugin's ``commands/texts.ts``): the named texts of a site that any text field can show with a binding."""

from __future__ import annotations

from typing import Optional

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SitePermissions
from ..service import SiteService
from .helpers import Ctx, command, confirmed, group, json_out_param, need, paging, paging_params, print_list, resolve_site, yes_param


def texts_group(service: SiteService) -> ICliCommandProcessor:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site texts list <site>"))
        print_list(c, await service.list_texts(site["id"], paging(c)[1], c.caller), "No texts.", [col.code("Name"), col.text("Value")], lambda t: [t["name"], t["value"]])

    async def set_run(c: Ctx) -> None:
        usage = "site texts set <site> <name> <value>"
        site = await resolve_site(c, need(c, 0, usage))
        name = need(c, 1, usage)
        done = await service.set_text(site["id"], name, {"value": " ".join(c.plain[2:])}, c.caller)
        c.out.success(f'Text "{name}" set.' if done["changed"] else "No change.")

    async def rm_run(c: Ctx) -> Optional[int]:
        usage = "site texts rm <site> <name>"
        site = await resolve_site(c, need(c, 0, usage))
        name = need(c, 1, usage)
        if not confirmed(c, f'delete the text "{name}"'):
            return 1
        await service.delete_text(site["id"], name, c.caller, force=any(k == "force" and val in ("1", "true") for k, val in c.pairs))
        c.out.success(f'Text "{name}" removed.')
        return None

    return group("texts", "Named texts of a site: list, set, rm", [
        command(service, command="list", description="Lists the named texts of a site", usage="site texts list <site> [--page n --size n] [--json]", example="site texts list shop",
                permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="set", description="Sets a named text (needs site:edit)", usage="site texts set <site> <name> <value...>",
                example='site texts set shop announcement "Closed on Monday"', permission=SitePermissions.EDIT, run=set_run),
        command(service, command="rm", description="Removes a named text", usage="site texts rm <site> <name> [force=1] --yes", example="site texts rm shop announcement --yes",
                permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
    ])
