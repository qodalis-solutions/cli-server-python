"""``site scripts list|presets|add|set|enable|disable|remove`` (the Node plugin's ``commands/scripts.ts``): the owner's own scripts of a site (changing them needs
``site:scripts``).  A change is not live until the site is published (from the Console: this server does not render)."""

from __future__ import annotations

import re
from typing import Any, Optional

from qodalis_server_abstractions import ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import Ctx, command, confirmed, group, json_out_param, need, print_json, print_list, resolve_site, yes_param

KEYS = ("name", "kind", "preset", "src", "code", "placement", "consent", "enabled")
#: ``value.<name>=`` (a preset's value) and ``attr.<name>=`` (an attribute): the words of a line that the shared reader of ``key=value`` pairs leaves among the targets.
_DOTTED = re.compile(r"(value|attr)\.([A-Za-z0-9_-]+)=(.*)", re.S)
_PAGES = re.compile(r"(only|except):(.*)", re.S)


def _words(c: Ctx) -> list[tuple[str, str]]:
    """The ``key=value`` words of the line in order, with ``value.<name>=`` and ``attr.<name>=`` (they have a dot, so the shared reader keeps them as targets)."""
    out = list(c.pairs)
    for word in c.plain[2:]:
        m = _DOTTED.fullmatch(word)
        if m:
            out.append((f"{m.group(1)}.{m.group(2)}", m.group(3)))
    return out


def changes(c: Ctx, base: dict) -> dict:
    """Builds the changes of a script from ``key=value`` words: the known keys, ``value.<name>=`` for a preset's values, ``attr.<name>=`` for attributes,
    ``pages=all|only:id,id|except:id,id``."""
    out: dict[str, Any] = dict(base)
    for key, value in _words(c):
        if key in KEYS:
            out[key] = (value == "true") if key == "enabled" else value
        elif key.startswith("value."):
            out["values"] = {**(out.get("values") or {}), key[6:]: value}
        elif key.startswith("attr."):
            out["attributes"] = {**(out.get("attributes") or {}), key[5:]: True if value == "true" else value}
        elif key == "pages":
            if value == "all":
                out["pages"] = "all"
            else:
                m = _PAGES.fullmatch(value)
                if not m:
                    raise SiteError("pages must be all, only:<id,id> or except:<id,id>", 400, "pages", "usage")
                out["pages"] = {m.group(1): [x for x in m.group(2).split(",") if x]}
        else:
            raise SiteError(f'unknown setting "{key}"', 400, key, "usage")
    return out


def scripts_group(service: SiteService) -> ICliCommandProcessor:
    async def save(c: Ctx, site_id: str, scripts: list[dict]) -> dict:
        return await service.update_site(site_id, {"scripts": scripts}, c.caller)

    async def current(c: Ctx, site_id: str) -> list[dict]:
        return (await service.list_scripts(site_id, c.caller))["scripts"]

    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site scripts list <site>"))
        result = await service.list_scripts(site["id"], c.caller)
        if c.wants_json:
            return print_json(c, result)
        print_list(c, {"items": result["scripts"], "total": len(result["scripts"])}, "No scripts.",
                   [col.code("Id"), col.text("Name"), col.text("Kind"), col.text("Placement"), col.text("Consent"), col.text("On")],
                   lambda s: [s["id"], s["name"], s["kind"], s["placement"], s["consent"], "yes" if s["enabled"] else "no"])
        if result["themeScripts"]["reason"] == "site_scripts":
            c.out.warning("The theme's own script is off because the site uses its own scripts; trust the theme to run both.")

    async def presets_run(c: Ctx) -> None:
        items = service.script_presets()["items"]
        if c.wants_json:
            return print_json(c, items)
        print_list(c, {"items": items, "total": len(items)}, "No presets.", [col.code("Id"), col.text("Name"), col.text("Values")],
                   lambda p: [p["id"], p["label"], ", ".join(v["name"] for v in p["values"])])

    async def add_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site scripts add <site> <id> …"))
        script_id = need(c, 1, "site scripts add <site> <id> …")
        scripts = await current(c, site["id"])
        if any(s["id"] == script_id for s in scripts):
            raise SiteError(f'a script "{script_id}" exists: use set', 409, "id", "duplicate")
        made = changes(c, {"id": script_id, "name": script_id, "enabled": True, "placement": "bodyEnd", "pages": "all", "consent": "none"})
        await save(c, site["id"], [*scripts, made])
        c.out.success(f'Script "{script_id}" added (publish the site to send it).')

    async def set_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site scripts set <site> <id> …"))
        script_id = need(c, 1, "site scripts set <site> <id> …")
        scripts = await current(c, site["id"])
        found = next((s for s in scripts if s["id"] == script_id), None)
        if found is None:
            raise SiteError(f'no script "{script_id}"', 404, None, "not_found")
        await save(c, site["id"], [changes(c, s) if s is found else s for s in scripts])
        c.out.success(f'Script "{script_id}" changed (publish the site to send it).')

    def toggle(name: str):
        async def run(c: Ctx) -> None:
            usage = f"site scripts {name} <site> <id>"
            site = await resolve_site(c, need(c, 0, usage))
            script_id = need(c, 1, usage)
            scripts = await current(c, site["id"])
            if not any(s["id"] == script_id for s in scripts):
                raise SiteError(f'no script "{script_id}"', 404, None, "not_found")
            await save(c, site["id"], [{**s, "enabled": name == "enable"} if s["id"] == script_id else s for s in scripts])
            c.out.success(f'Script "{script_id}" is {"on" if name == "enable" else "off"} (publish the site to send it).')

        return command(service, command=name, description="Turns a script on" if name == "enable" else "Turns a script off (the entry stays)",
                       usage=f"site scripts {name} <site> <id>", example=f"site scripts {name} shop stats", permission=SitePermissions.SCRIPTS, run=run)

    async def remove_run(c: Ctx) -> Optional[int]:
        site = await resolve_site(c, need(c, 0, "site scripts remove <site> <id>"))
        script_id = need(c, 1, "site scripts remove <site> <id>")
        if not confirmed(c, f'remove the script "{script_id}"'):
            return 1
        scripts = await current(c, site["id"])
        if not any(s["id"] == script_id for s in scripts):
            raise SiteError(f'no script "{script_id}"', 404, None, "not_found")
        await save(c, site["id"], [s for s in scripts if s["id"] != script_id])
        c.out.success(f'Script "{script_id}" removed.')
        return None

    return group("scripts", "Scripts of a site: list, presets, add, set, enable, disable, remove", [
        command(service, command="list", description="Lists the scripts of a site and whether the theme's own script runs", usage="site scripts list <site> [--json]",
                example="site scripts list shop", permission=SitePermissions.READ, parameters=[json_out_param], run=list_run),
        command(service, command="presets", description="Lists the ready-made scripts (analytics and the like) and the values each asks for", usage="site scripts presets [--json]",
                example="site scripts presets", permission=SitePermissions.READ, parameters=[json_out_param], run=presets_run),
        command(service, command="add", description="Adds a script: kind=preset preset=<id> value.<name>=…, kind=external src=https://…, or kind=code code=…",
                usage="site scripts add <site> <id> name=<text> kind=preset|external|code [preset=… value.x=… src=… code=…] [placement=head|bodyEnd] "
                      "[consent=none|analytics|marketing|preferences] [pages=all|only:ids|except:ids]",
                example='site scripts add shop stats name="Analytics" kind=preset preset=ga4 value.measurementId=G-ABC123DEF4 consent=analytics',
                permission=SitePermissions.SCRIPTS, run=add_run),
        command(service, command="set", description="Changes a script (same key=value words as add)", usage="site scripts set <site> <id> key=value…",
                example="site scripts set shop stats consent=marketing", permission=SitePermissions.SCRIPTS, run=set_run),
        toggle("enable"), toggle("disable"),
        command(service, command="remove", description="Removes a script", usage="site scripts remove <site> <id> --yes", example="site scripts remove shop stats --yes",
                permission=SitePermissions.SCRIPTS, parameters=[yes_param], run=remove_run),
    ])
