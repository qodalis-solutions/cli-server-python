"""``site themes ...`` (the Node plugin's ``commands/themes.ts``): the installed themes, put on a site or saved from one.  A preview is the client's: this
server does not render, so ``preview`` answers ``render_on_client`` after the checks of the route."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..controller import SITE_PREFIX
from ..media_files import error_kind
from ..model import SiteError, SitePermissions
from ..themes import MAX_THEME_UPLOAD_BYTES
from ..service import SiteService
from .helpers import Ctx, Json, arg, command, confirmed, group, json_out_param, need, paging, paging_params, print_json, print_list, q_param, resolve_site, yes_param


def _flag(c: Ctx, name: str) -> bool:
    v = c.args.get(name)
    return v is not None and v is not False and v != "false"


def _param(name: str, description: str, kind: str = "string") -> CliCommandParameterDescriptor:
    return CliCommandParameterDescriptor(name, description, False, kind)


async def read_package(c: Ctx, path: str) -> bytes:
    """A package of Files, read with the caller's ``files:read`` (503 when the file service is absent)."""
    files = c.service._file_service()  # type: ignore[attr-defined]
    if files is None:
        raise SiteError("the filesystem plugin is not loaded: install reads the package from a file of Files", 503, None, "files_unavailable")
    if not c.caller.can("files:read"):
        raise SiteError("forbidden: missing permission files:read", 403)
    try:
        stat = await files.stat(path)
        if stat.type != "file":
            raise SiteError(f"{path} is a folder", 400, "file")
        if stat.size > MAX_THEME_UPLOAD_BYTES:
            raise SiteError(f"{path} is larger than {MAX_THEME_UPLOAD_BYTES // 1024 // 1024} MB", 400, "file", "too_large")
        return bytes(await files.read_bytes(path, stat.size))
    except SiteError:
        raise
    except Exception as err:  # noqa: BLE001
        kind = error_kind(err)
        if kind == "not_found":
            raise SiteError(f"file not found: {path}", 404, "file") from None
        if kind == "forbidden":
            raise SiteError(f"forbidden: {path} is outside the folders of Files", 403, "file") from None
        raise


def _note_warnings(c: Ctx, warnings: Any) -> None:
    for w in warnings if isinstance(warnings, list) else []:
        c.out.warning(w if isinstance(w, str) else str(w.get("message", w) if isinstance(w, dict) else w))


def _list_of(c: Ctx, key: str) -> list[str]:
    return [x.strip() for x in (arg(c, key) or "").split(",") if x.strip()]


async def _menu_ids(c: Ctx, site_id: str) -> Json:
    """``--header-menu`` and ``--footer-menu`` as menu ids: a name of one of the site's menus or an id."""
    out: Json = {}
    for flag_name, field in (("header-menu", "headerMenuId"), ("footer-menu", "footerMenuId")):
        given = arg(c, flag_name)
        if not given:
            continue
        menus = (await c.service.list_menus(site_id, {"size": "100"}))["items"]
        found = next((m for m in menus if m["id"] == given or m["name"].lower() == given.lower()), None)
        if found is None:
            raise SiteError(f'the site has no menu "{given}"')
        out[field] = found["id"]
    return out


async def _add_content(c: Ctx, site_id: str, theme_id: str) -> None:
    done = await c.service.add_from_theme(site_id, {"themeId": theme_id, "pages": _list_of(c, "pages"), "sections": _list_of(c, "sections")}, c.caller)
    c.out.success(f"Added {len(done['pages'])} page(s) and {len(done['parts'])} section(s) from the theme {theme_id} as drafts; publish to put them live.")
    _note_warnings(c, done.get("warnings"))


def themes_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        q = arg(c, "q")
        result = await service.list_themes({**paging(c)[1], **({"q": q} if q else {})})
        print_list(c, result, "No themes installed.", [col.code("Id"), col.text("Name"), col.text("Version"), col.text("Source"), col.text("Scripts"), col.text("Used by")],
                   lambda t: [t["id"], t["name"], t["version"], t["source"], ("yes" if t.get("scriptsActive") else "off") if t.get("hasScripts") else "-", t["usedBy"]],
                   lambda t: f"site themes show {t['id']}")

    async def show_run(c: Ctx) -> None:
        t = await service.show_theme(need(c, 0, "site themes show <theme>"))
        if c.wants_json:
            return print_json(c, t)
        scripts = ("yes" if t.get("scriptsActive") else "yes, not run on this server") if t.get("hasScripts") else "no"
        c.out.key_value({"Id": t["id"], "Name": t["name"], "Version": t["version"], "Author": t["author"], "Description": t["description"], "Source": t["source"],
                         "License": t.get("license") or "-", "Scripts": scripts, "Size": f"{t['size']} bytes", "Used by": ", ".join(s["name"] for s in t["sites"]) or "-"})
        k = t["contents"]
        schemes = k["schemes"]
        c.out.text(f"Brings {k['pages']} page(s), {k['sections']} section(s), {k['parts']} part(s), {k['blocks']} block(s) and {len(schemes)} colour scheme(s)"
                   f"{': ' + ', '.join(s['id'] for s in schemes) if schemes else ''}.")

    async def install_run(c: Ctx) -> None:
        if _flag(c, "store"):
            given = need(c, 0, "site themes install <name>[@version] --store")
            at = given.rfind("@")
            name = given[:at] if at > 0 else given
            version = given[at + 1:] if at > 0 else None
            theme, created = await service.install_store_theme({"name": name, **({"version": version} if version else {}), **({"replace": True} if _flag(c, "replace") else {}),
                                                                **({"downgrade": True} if _flag(c, "downgrade") else {})}, c.caller)
            outcome = "installed" if created else f"updated from {theme.get('previousVersion')}"
            trusted_note = "" if theme.get("trusted") else "; its scripts run in the sandbox (site themes trust to change that)" if theme.get("hasScripts") else ""
            c.out.success(f'Theme "{theme["name"]}" {theme["version"]} {outcome} from the Plugin store{trusted_note}.')
            _note_warnings(c, theme.get("warnings"))
            return
        path = need(c, 0, "site themes install <file>")
        data = await read_package(c, path)
        theme, created = await service.upload_theme({"buffer": data}, c.caller, replace=_flag(c, "replace"), downgrade=_flag(c, "downgrade"))
        outcome = "installed" if created else f"updated from {theme.get('previousVersion')}"
        c.out.success(f'Theme "{theme["name"]}" {theme["version"]} {outcome}.')
        _note_warnings(c, theme.get("warnings"))
        for n in theme.get("notes") or []:
            c.out.info(n)

    async def store_run(c: Ctx) -> None:
        q = arg(c, "q") or " ".join(c.plain) or None
        result = await service.list_store_themes({**paging(c)[1], **({"q": q} if q else {})}, c.caller)
        print_list(c, result, "The Plugin store has no themes.", [col.code("Name"), col.text("Title"), col.text("Latest"), col.text("Publisher"), col.text("Installed"), col.text("Update")],
                   lambda t: [t["name"], t.get("title"), t.get("version"), (t.get("publisher") or {}).get("name") or "-", (t.get("installed") or {}).get("version") or "-", "yes" if t.get("update") else "-"],
                   lambda t: f"site themes install {t['name']} --store")

    async def update_run(c: Ctx) -> None:
        theme_id = need(c, 0, "site themes update <theme>")
        done = await service.update_store_theme(theme_id, c.caller)
        if done.get("updated"):
            c.out.success(f'Theme "{theme_id}" updated from {done.get("previousVersion")} to {done.get("version")}.')
        else:
            c.out.info(f'Theme "{theme_id}" is up to date ({done.get("version")}).')

    async def trust_run(c: Ctx) -> None:
        theme_id = need(c, 0, "site themes trust <theme> on|off")
        mode = need(c, 1, "site themes trust <theme> on|off")
        if mode not in ("on", "off"):
            raise SiteError("site themes trust <theme> on|off")
        seen = await service.show_theme(theme_id)
        await service.set_theme_trust(theme_id, {"trusted": mode == "on", "version": str(seen["version"]), "integrity": str(seen["integrity"])}, c.caller)
        c.out.success(f'Scripts of the theme "{theme_id}" ' + ("are trusted: new builds run them without the sandbox" if mode == "on" else "are no longer trusted") + ".")

    async def download_run(c: Ctx) -> None:
        theme_id = need(c, 0, "site themes download <theme>")
        await service.download_theme(theme_id, c.caller)
        c.out.text(f"{SITE_PREFIX}/themes/{theme_id}/download")

    async def rm_run(c: Ctx) -> Optional[int]:
        theme_id = need(c, 0, "site themes rm <theme> --yes")
        if not confirmed(c, f"remove the theme {theme_id}"):
            return 1
        await service.remove_theme(theme_id, c.caller)
        c.out.success(f"Theme {theme_id} removed.")
        return None

    async def apply_run(c: Ctx) -> None:
        usage = "site themes apply <site> <theme>"
        site = await resolve_site(c, need(c, 0, usage))
        theme_id = need(c, 1, usage)
        scheme = arg(c, "scheme")
        body = {"themeId": theme_id, **({"scheme": scheme} if scheme else {}), "tokens": "keep" if _flag(c, "keep-tokens") else "theme",
                "chrome": "keep" if _flag(c, "keep-chrome") else "theme", **await _menu_ids(c, site["id"])}
        done = await service.apply_theme(site["id"], body, c.caller)
        c.out.success(f'Theme {done["site"]["themeId"]} is on "{done["site"]["name"]}" (revision {done["site"]["revision"]}); publish to put it live.')
        _note_warnings(c, done.get("warnings"))
        if arg(c, "pages") or arg(c, "sections"):
            await _add_content(c, site["id"], theme_id)

    async def add_run(c: Ctx) -> None:
        usage = "site themes add <site> <theme> [--pages a,b] [--sections a,b]"
        site = await resolve_site(c, need(c, 0, usage))
        await _add_content(c, site["id"], need(c, 1, usage))

    async def preview_run(c: Ctx) -> None:
        usage = "site themes preview <site> <page> [<theme>]"
        site = await resolve_site(c, need(c, 0, usage))
        ref = need(c, 1, usage)
        page = await service.find_page(site["id"], ref)
        if page is None:
            raise SiteError(f"page not found: {ref}", 404)
        theme_id = c.plain[2] if len(c.plain) > 2 else None
        scheme = arg(c, "scheme")
        # this server does not render: the service answers render_on_client (409) after its checks
        await service.preview_page(site["id"], {"pageId": page["id"], **({"themeId": theme_id} if theme_id else {}), **({"scheme": scheme} if scheme else {})}, c.caller)

    async def export_run(c: Ctx) -> None:
        usage = "site themes export <site> <id> --name <text>"
        site = await resolve_site(c, need(c, 0, usage))
        theme_id = need(c, 1, usage)
        name = arg(c, "name")
        if not name:
            raise SiteError(f"usage: {usage}", 400, None, "usage")
        pages: list[str] = []
        for ref in _list_of(c, "pages"):
            page = await service.find_page(site["id"], ref)
            if page is None:
                raise SiteError(f"page not found: {ref}", 404)
            pages.append(page["id"])
        sections: list[str] = []
        for ref in _list_of(c, "sections"):
            parts = (await service.list_parts(site["id"], {"kind": "shared", "size": "100"}))["items"]
            part = next((p for p in parts if p["id"] == ref or p["name"] == ref), None)
            if part is None:
                raise SiteError(f"shared part not found: {ref}", 404)
            sections.append(part["id"])
        description = arg(c, "description")
        theme, created = await service.export_theme(site["id"], {"id": theme_id, "name": name, "version": arg(c, "version") or "1.0.0", "author": arg(c, "author") or c.caller.name or "Unknown",
                                                                 **({"description": description} if description else {}), "pages": pages, "sections": sections,
                                                                 **({"replace": True} if _flag(c, "replace") else {})}, c.caller)
        c.out.success(f'Site "{site["name"]}" saved as the theme "{theme["name"]}" {theme["version"]} ({"installed" if created else "replaced"}); download it from {SITE_PREFIX}/themes/{theme_id}/download.')
        _note_warnings(c, theme.get("warnings"))

    return [
        command(service, command="list", description="Lists the installed themes (the looks a site can have): id, name, version, source, and the sites that use each", usage="site themes list [--q text] [--page n --size n] [--json]",
                example="site themes list", permission=SitePermissions.READ, parameters=[json_out_param, q_param("the id, name, author or description"), *paging_params], run=list_run),
        command(service, command="show", description="Shows a theme: its version, author, what it brings (pages, sections, parts, blocks, colour schemes) and the sites that use it",
                usage="site themes show <theme> [--json]", example="site themes show harbor", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="install", description="Installs a theme package (a zip of Files, needs files:read; needs site:themes). A bad package is refused with the reasons",
                usage="site themes install <file> [--replace] [--downgrade]  |  site themes install <name>[@version] --store [--replace] [--downgrade]",
                example="site themes install /data/themes/harbor-3.1.1.zip", permission=SitePermissions.THEMES,
                parameters=[_param("store", "Install the theme with this package name from the Plugin store (the argument is the name, `name@version` for one version)", "boolean"),
                            _param("replace", "Replace the theme when its id is installed", "boolean"), _param("downgrade", "With --replace: allow an older version", "boolean")], run=install_run),
        command(service, command="store", description="Lists the themes of the Plugin store (needs site:themes), with the installed version and whether an update is there",
                usage="site themes store [q] [--page <n>] [--size <n>]", example="site themes store harbor", permission=SitePermissions.THEMES,
                parameters=[json_out_param, q_param("the name, title or description"), *paging_params], run=store_run),
        command(service, command="update", description="Updates an installed Plugin store theme to the newest version (needs site:themes)", usage="site themes update <theme>",
                example="site themes update harbor", permission=SitePermissions.THEMES, run=update_run),
        command(service, command="trust",
                description="Lets the scripts of an installed theme run without the sandbox (on) or puts them back in it (off); needs site:admin. New builds of a site follow it",
                usage="site themes trust <theme> on|off", example="site themes trust harbor on", permission=SitePermissions.ADMIN, run=trust_run),
        command(service, command="download", description="Prints the address that downloads the package of a theme as a zip (needs site:themes)", usage="site themes download <theme>",
                example="site themes download harbor", permission=SitePermissions.THEMES, run=download_run),
        command(service, command="rm", description="Removes an installed theme (needs site:themes; refused for a bundled theme and while a site uses it)", usage="site themes rm <theme> --yes",
                example="site themes rm my-look --yes", permission=SitePermissions.THEMES, parameters=[yes_param], run=rm_run),
        command(service, command="apply",
                description="Puts an installed theme on a site (needs site:design): its colours and fonts and its header and footer; nothing is published. `base` is the built-in look",
                usage="site themes apply <site> <theme> [--scheme id] [--keep-tokens] [--keep-chrome] [--header-menu name] [--footer-menu name] [--pages a,b] [--sections a,b]",
                example="site themes apply shop harbor --scheme pine", permission=SitePermissions.READ,
                parameters=[_param("scheme", "A colour scheme of the theme"), _param("keep-tokens", "Keep the site's own colours and fonts", "boolean"),
                            _param("keep-chrome", "Keep the site's own header and footer", "boolean"),
                            _param("header-menu", "The menu (name or id) the theme's header menu block shows (default: the one the site's header uses, else its first menu)"),
                            _param("footer-menu", "The menu the theme's footer menu block shows (default: the one the site's footer uses, else the header's)"),
                            _param("pages", "Also add these ready pages of the theme (ids, separated by commas; needs site:edit)"),
                            _param("sections", "Also add these ready sections of the theme as shared parts (ids, separated by commas)")], run=apply_run),
        command(service, command="add", description="Adds ready pages and sections of an installed theme to a site (drafts and shared parts; needs site:edit); nothing is published",
                usage="site themes add <site> <theme> [--pages a,b] [--sections a,b]", example="site themes add shop harbor --pages pricing,contact --sections cta-band",
                permission=SitePermissions.READ, parameters=[_param("pages", "Ids of ready pages of the theme, separated by commas"), _param("sections", "Ids of ready sections of the theme, separated by commas")], run=add_run),
        command(service, command="preview",
                description="Renders a page as it would look with a theme, without changing the site; this server does not render, so it answers render_on_client: the Console shows the preview",
                usage="site themes preview <site> <page> [<theme>] [--scheme id] [--json] (a page is its id or a path such as /about)", example="site themes preview shop /about harbor",
                permission=SitePermissions.READ, parameters=[json_out_param, _param("scheme", "A colour scheme of the theme")], run=preview_run),
        command(service, command="export", description="Saves a site as a theme package: its colours and fonts, header and footer, and the pages and shared sections you choose (needs site:design and site:themes)",
                usage="site themes export <site> <id> --name <text> [--version 1.0.0] [--author <text>] [--description <text>] [--pages /,/about] [--sections a,b] [--replace]",
                example='site themes export shop my-look --name "My look" --pages /,/about', permission=SitePermissions.READ,
                parameters=[_param("name", "The name of the theme"), _param("version", "Its version (default 1.0.0)"), _param("author", "The author (default: you)"), _param("description", "A short description"),
                            _param("pages", "Pages to include (ids or paths such as /about), separated by commas"), _param("sections", "Shared parts to include as sections (ids or names), separated by commas"),
                            _param("replace", "Replace an installed theme with this id", "boolean")], run=export_run),
    ]


def themes_group(service: SiteService) -> ICliCommandProcessor:
    subs = themes_commands(service)
    return group("themes", "Installed themes (the looks of sites): list, show, install, store, update, trust, download, rm, apply, add, preview, export", subs, fallback=subs[0], example="site themes list")
