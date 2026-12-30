"""``site theme ...`` (the Node plugin's ``commands/theme.ts``); the presets are the engine's ``themePresets`` (``engine_data.json``)."""

from __future__ import annotations

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..engine import theme_presets
from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import Ctx, command, group, json_out_param, need, print_json, require_structured, resolve_site, revision_of, revision_param


def theme_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def show_run(c: Ctx) -> None:
        print_json(c, (await resolve_site(c, need(c, 0, "site theme show <site>")))["theme"])

    async def set_run(c: Ctx) -> None:
        usage = "site theme set <site> --json <theme> | --file <path>"
        site = await resolve_site(c, need(c, 0, usage))
        theme = await require_structured(c, usage)
        revision = revision_of(c, {})
        result = await service.update_site(site["id"], {"theme": theme, **({"revision": revision} if revision is not None else {})}, c.caller)
        if result["revision"] == site["revision"]:
            return c.out.info("No change.")
        c.out.success(f'Theme of "{result["name"]}" saved (revision {result["revision"]}); publish to put it live.')

    async def presets_run(c: Ctx) -> None:
        presets = theme_presets()
        if c.wants_json:
            return print_json(c, [{"id": p["id"], "name": p["name"], "description": p["description"]} for p in presets])
        c.out.table([[p["id"], p["name"], p["description"]] for p in presets], [col.code("Id"), col.text("Name"), col.text("Description")])

    async def apply_run(c: Ctx) -> None:
        usage = "site theme apply-preset <site> <preset>"
        site = await resolve_site(c, need(c, 0, usage))
        ident = need(c, 1, usage)
        presets = theme_presets()
        preset = next((p for p in presets if p["id"] == ident), None)
        if preset is None:
            raise SiteError(f"preset not found: {ident}; the presets are: {', '.join(p['id'] for p in presets)}", 404)
        revision = revision_of(c, {})
        result = await service.update_site(site["id"], {"theme": preset["theme"], **({"revision": revision} if revision is not None else {})}, c.caller)
        if result["revision"] == site["revision"]:
            return c.out.info("No change.")
        c.out.success(f'Theme "{preset["name"]}" applied to "{result["name"]}" (revision {result["revision"]}); publish to put it live.')

    return [
        command(service, command="show", description="Prints the theme of a site (colours, fonts, spacing) as JSON, what `theme set` accepts", usage="site theme show <site>", example="site theme show shop",
                permission=SitePermissions.READ, run=show_run),
        command(service, command="set", description="Replaces the theme of a site with a JSON theme (needs site:design); a theme that does not validate is refused with the reasons",
                usage="site theme set <site> --json <theme> | --file <path> [--revision n]", example="site theme set shop --file /data/theme.json", permission=SitePermissions.READ,
                input=True, parameters=[revision_param], run=set_run),
        command(service, command="presets", description="Lists the ready-made themes", usage="site theme presets [--json]", example="site theme presets", permission=SitePermissions.READ,
                parameters=[json_out_param], run=presets_run),
        command(service, command="apply-preset", description="Replaces the theme of a site with a preset (needs site:design); the site keeps its custom fonts only if the preset names them",
                usage="site theme apply-preset <site> <preset> [--revision n]", example="site theme apply-preset shop midnight", permission=SitePermissions.READ, parameters=[revision_param], run=apply_run),
    ]


def theme_group(service: SiteService) -> ICliCommandProcessor:
    return group("theme", "The theme of a site: show, set, presets, apply-preset", theme_commands(service), example="site theme presets")
