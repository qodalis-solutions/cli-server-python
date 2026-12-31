"""MCP tools of the site plugin (``site_*``), registered on the server's MCP tool registry when the plugin is mounted.
Imported lazily (needs ``qodalis_server``).  The tools that change something are left out in read-only mode."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema

from .model import SiteError, SitePermissions
from .service import SiteService
from .service_base import SYSTEM_CALLER, SiteCaller, explorer_caller

READ_ONLY = {"readOnlyHint": True}
#: Makes the site public or runs code in visitors' browsers once published: asked every time, never granted for a conversation.
DESTRUCTIVE = {"destructiveHint": True}

Handler = Callable[[dict[str, Any], SiteCaller], Awaitable[McpToolResult]]

PAGING = {
    "page": {"type": "integer", "description": "Page, from 1", "default": 1},
    "size": {"type": "integer", "description": "Items per page (1-100)", "default": 20},
}


def caller_of(context: McpCallContext) -> SiteCaller:
    """The signed-in user with their permissions, or (a server without sign-in) the caller who may do everything."""
    auth = context.auth
    if auth is None:
        return SYSTEM_CALLER
    user = getattr(auth, "user", None)
    name = getattr(user, "name", None) if user is not None else getattr(auth, "user_name", None)
    user_id = getattr(user, "id", None) if user is not None else getattr(auth, "user_id", None)
    can = getattr(auth, "can", None)
    allow = (lambda permission: bool(can(permission))) if callable(can) else (lambda permission: False)
    return SiteCaller(name=name or None, user_id=str(user_id) if user_id else None, signed_in=True, can=allow,
                      explorer=explorer_caller(str(user_id) if user_id else None, name or None, allow))


def _guarded(service: SiteService, fn: Handler) -> Callable[[dict[str, Any], McpCallContext], Awaitable[McpToolResult]]:
    async def call(args: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            caller = caller_of(context)
            return await fn(args, caller)
        except SiteError as exc:
            # an unknown site names the sites the caller may read, so a model that guessed an id can pick one
            if exc.status == 404 and exc.message == "site not found" and isinstance(args.get("siteId"), str):
                return McpToolResult.error(await service.site_not_found_message(args["siteId"], caller))
            return McpToolResult.error(exc.message)
        except Exception as exc:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(exc))

    return call


def _json(value: Any, text: str | None = None) -> McpToolResult:
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=value)


def _paging(args: dict[str, Any]) -> dict[str, str]:
    """``page`` and ``size`` as the strings of a query string (the service reads them like the routes do)."""
    result: dict[str, str] = {}
    for key in ("page", "size"):
        value = args.get(key)
        if value is None:
            continue
        result[key] = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    return result


def _str_filters(args: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {k: args[k] for k in keys if isinstance(args.get(k), str) and args[k]}


def _ids(value: Any) -> list[str]:
    return [i for i in value if isinstance(i, str)] if isinstance(value, list) else []


class SiteMcpToolProvider:
    """``site_sites_list``, ``site_pages_list``, ``site_page_get``, ``site_blocks_catalog``, ``site_block_packs_list``, ``site_themes_list`` and ``site_scripts_list`` (``site:read``), ``site_themes_store_list`` (``site:themes``) and
    ``site_form_submissions_list`` (``site:forms``) are read-only; ``site_page_create`` and ``site_page_update``
    (``site:edit``), ``site_theme_apply`` (``site:design``), ``site_script_set`` (``site:scripts``) and ``site_publish`` (``site:publish``, an error where the server cannot render: always here)
    change data and are left out of a read-only server."""

    name = "site"

    def __init__(self, service: SiteService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        s = self.service

        async def data_collections(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = await s.list_collections(str(args.get("siteId") or ""), _paging(args), caller)
            def line(c: dict) -> str:
                fields = ",".join(f["name"] + ":" + f["type"] for f in c["fields"])
                return f"{c['id']} {'allowed' if c['allowed'] else 'not allowed'} key={c['keyField'] or '-'} fields={fields}"

            text = "\n".join(line(c) for c in result["items"]) or "No collections"
            return _json(result, text)

        async def datasets_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = await s.list_datasets(_paging(args), caller)
            text = "\n".join(f"{d['id']} {d['name']} source={d['source']} fields={','.join(f['name'] for f in d['fields'])}" for d in result["items"]) or "No data sets"
            return _json(result, text)

        async def sites_list(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            result = await s.list_sites(_paging(args))
            return _json(result, "\n".join(f"{x['id']} {x['name']} {x['url']}" for x in result["items"]) or "No sites")

        async def pages_list(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            query = {**_paging(args), **_str_filters(args, "state", "q")}
            result = await s.list_pages(str(args.get("siteId") or ""), query)
            return _json(result, "\n".join(f"{p['id']} {p['state'].ljust(9)} {p['path']}: {p['title']}" for p in result["items"]) or "No pages")

        async def page_get(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            return _json(await s.get_page(str(args.get("id") or "")))

        async def parts_list(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            query = {**_paging(args), **_str_filters(args, "kind", "q")}
            result = await s.list_parts(str(args.get("siteId") or ""), query)
            return _json(result, "\n".join(f"{p['id']} {p['kind'].ljust(8)} {p['name']} (revision {p['revision']})" for p in result["items"]) or "No parts")

        async def part_get(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            part_id = str(args.get("id") or "")
            return _json({**await s.get_part(part_id), "usage": await s.part_usage(part_id)})

        async def themes_list(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            result = await s.list_themes({**_paging(args), **_str_filters(args, "q")})
            return _json(result, "\n".join(f"{x['id']} {x['name']} {x['version']} ({x['source']}, used by {x['usedBy']})" for x in result["items"]) or "No themes")

        async def themes_store_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = await s.list_store_themes({**_paging(args), **_str_filters(args, "q")}, caller)

            def line(x: dict) -> str:
                have = x.get("installed")
                return f"{x['name']} {x.get('version') or ''}" + (f" (installed {have['version']}{', update' if x.get('update') else ''})" if have else "")

            return _json(result, "\n".join(line(x) for x in result["items"]) or "No themes in the store")

        async def theme_apply(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            body = {k: v for k, v in args.items() if k != "siteId"}
            done = await s.apply_theme(str(args.get("siteId") or ""), body, caller)
            return _json(done, f"Theme {done['site']['themeId']} is on the site (not published)")

        async def blocks_catalog(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            site = args.get("site")
            return _json(await s.catalog_of_site(site) if isinstance(site, str) and site else s.catalog())

        async def block_packs_list(args: dict[str, Any], _: SiteCaller) -> McpToolResult:
            result = s.list_block_packs(_paging(args))
            return _json(result, "\n".join(f"{p['id']}: {', '.join(b['type'] for b in p['blocks'])}" for p in result["items"]) or "No block packs")

        async def page_create(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            body = {k: v for k, v in args.items() if k != "siteId"}
            page = await s.create_page(str(args.get("siteId") or ""), body, caller)
            return _json(page, f"Created page {page['id']} ({page['path']})")

        async def page_update(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            body = {k: v for k, v in args.items() if k != "id"}
            page = await s.update_page(str(args.get("id") or ""), body, caller)
            return _json(page, f"Saved page {page['id']}: revision {page['revision']}")

        async def publish(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            body: dict[str, Any] = {"publish": _ids(args.get("publish")), "unpublish": _ids(args.get("unpublish"))}
            if isinstance(args.get("note"), str):
                body["note"] = args["note"]
            version = await s.publish(str(args.get("siteId") or ""), body, caller)
            return _json(version, f"Version {version['number']} is live ({version['fileCount']} files)")

        async def submissions_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            query = {**_paging(args), **_str_filters(args, "status")}
            result = await s.list_submissions(str(args.get("formId") or ""), query, caller)
            return _json(result, "\n".join(f"{x['id']} {x['status']} {x['createdAt']} {json.dumps(x['data'])}" for x in result["items"]) or "No submissions")

        async def actions_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = await s.actions.list(str(args.get("siteId") or ""), _paging(args), caller)
            text = "\n".join("{} {} ({}, flow {}, {} presses)".format(a["id"], a["name"], "on" if a["enabled"] else "off", a["flow"]["name"] or a["flow"]["state"], a["stats"]["total"])
                             for a in result["items"]) or "No actions"
            return _json(result, text)

        async def automations_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            query = {**_paging(args), **{k: args[k] for k in ("kind", "formId", "actionId") if isinstance(args.get(k), str) and args[k]}}
            result = await s.actions.automations(str(args.get("siteId") or ""), query, caller)
            text = "\n".join("{} {} ({}): {} -> {}".format(r["id"], r["kind"], "on" if r["enabled"] else "off", r["when"]["label"], r["then"]["text"]) for r in result["items"]) or "Nothing yet"
            return _json(result, text)

        async def scripts_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = await s.list_scripts(str(args.get("siteId") or ""), caller)
            text = "\n".join("{} {} ({}, {})".format(x["id"], x["name"], x["kind"], "on" if x["enabled"] else "off") for x in result["scripts"]) or "No scripts"
            return _json(result, text)

        async def script_presets_list(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            result = s.script_presets()
            text = "\n".join("{} {}".format(x["id"], x.get("name", "")) for x in result["items"]) or "No presets"
            return _json(result, text)

        async def script_set(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            site_id = str(args.get("siteId") or "")
            script = args.get("script")
            await s.list_scripts(site_id, caller)  # the permission to read and a missing site
            # the scripts and the revision come from one read, and the save sends that revision back: a change made in between (the Console, another client) is a conflict
            # (the error "the site was changed by someone else"), not a script lost without a word
            record = await s.require_site(site_id)
            current = record.get("scripts") or []
            same = script.get("id") if isinstance(script, dict) else None
            site = await s.update_site(site_id, {"scripts": [*[x for x in current if x["id"] != same], script], "revision": record["revision"]}, caller)
            return _json({"scripts": site["scripts"]}, f"Saved script {same}; {len(site['scripts'])} in all (not published)")

        async def maintenance_set(args: dict[str, Any], caller: SiteCaller) -> McpToolResult:
            body = {"on": args.get("on"), "message": args.get("message"), "retryAfter": args.get("retryAfter")}
            result = await s.set_maintenance(str(args.get("siteId") or ""), {k: x for k, x in body.items() if x is not None}, caller)
            return _json(result, "The site is in maintenance" if result["maintenance"] else "The site is out of maintenance")

        layouts = {"type": "string", "enum": ["default", "narrow", "landing"]}
        return [
            McpTool(
                "site_sites_list",
                "Lists the sites: id, name, address, hosts, page count and whether a version is live",
                object_schema({**PAGING}),
                _guarded(s, sites_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_pages_list",
                "Lists the pages of a site in tree order: id, path, title, state (draft, published, changed) and layout. Filter by state or a text in the title or path",
                object_schema({"siteId": {"type": "string", "description": "The site id"},
                               "state": {"type": "string", "description": "draft, published or changed"},
                               "q": {"type": "string", "description": "Text to search"}, **PAGING}, ["siteId"]),
                _guarded(s, pages_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_page_get",
                "One page with its block document, SEO fields, state and revision (send the revision back to update it)",
                object_schema({"id": {"type": "string", "description": "The page id"}}, ["id"]),
                _guarded(s, page_get), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_parts_list",
                "The parts of a site: headers, footers, shared sections (shown through the shared block), snippets (saved blocks) and templates (saved pages). Filter by kind or part of the name",
                object_schema({"siteId": {"type": "string", "description": "The site id"},
                               "kind": {"type": "string", "description": "header, footer, shared, snippet or template"},
                               "q": {"type": "string", "description": "Part of the name"}, **PAGING}, ["siteId"]),
                _guarded(s, parts_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_part_get",
                "One part with its block document and revision, and where it is used (the site header or footer, pages, other parts)",
                object_schema({"id": {"type": "string", "description": "The part id"}}, ["id"]),
                _guarded(s, part_get), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_themes_list",
                "Lists the installed themes (the looks a site can have): id, name, version, source, whether it brings scripts, and how many sites use it. `base` is the built-in look",
                object_schema({"q": {"type": "string", "description": "Text to search in the id, name, author and description"}, **PAGING}),
                _guarded(s, themes_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_themes_store_list",
                "Lists the themes of the Plugin store: package name, title, latest version, publisher (and whether it is verified), whether it brings scripts, the installed version and whether an update is there. Needs the store to be configured (otherwise `store_unavailable`)",
                object_schema({"q": {"type": "string", "description": "Text to search"}, **PAGING}),
                _guarded(s, themes_store_list), [SitePermissions.THEMES], dict(READ_ONLY),
            ),
            McpTool(
                "site_theme_apply",
                "Puts an installed theme on a site: its colours and fonts and its header and footer (each can be kept as it is). Nothing is published: publish the site afterwards. The answer has `undo`, which restores the earlier look when sent as `restore`",
                object_schema({
                    "siteId": {"type": "string", "description": "The site id"},
                    "themeId": {"type": "string", "description": "The id of an installed theme (base: the built-in look)"},
                    "scheme": {"type": "string", "description": "A colour scheme of the theme"},
                    "tokens": {"type": "string", "description": "theme (default) or keep", "enum": ["theme", "keep"]},
                    "chrome": {"type": "string", "description": "theme (default) or keep", "enum": ["theme", "keep"]},
                    "restore": {"type": "object", "description": "The `undo` of an earlier answer: puts that look back instead of applying a theme"},
                }, ["siteId"]),
                _guarded(s, theme_apply), [SitePermissions.DESIGN],
            ),
            McpTool(
                "site_scripts_list",
                "The owner's own scripts of a site (analytics presets, external scripts, own code), the consent banner texts and whether the theme's script runs. Nothing runs until the site is published",
                object_schema({"siteId": {"type": "string", "description": "The site id"}}, ["siteId"]),
                _guarded(s, scripts_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_script_presets_list",
                "The script presets the engine knows (analytics, tag managers and the like) with the values each one takes: what GET /script-presets answers. Use a preset's id and values in site_script_set",
                object_schema({}),
                _guarded(s, script_presets_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_script_set",
                "Adds a script to a site, or replaces the one with the same id (other scripts are kept). kind preset (id of a preset with its values), external (an https src) or code (JavaScript). Needs site:scripts; publish the site afterwards",
                object_schema({
                    "siteId": {"type": "string", "description": "The site id"},
                    "script": {"type": "object", "description": "The script: { id, name, enabled, kind, preset?, values?, src?, attributes?, code?, placement: head|bodyEnd, pages: all|{only:[ids]}|{except:[ids]}, consent: none|analytics|marketing|preferences }"},
                }, ["siteId", "script"]),
                _guarded(s, script_set), [SitePermissions.SCRIPTS], dict(DESTRUCTIVE),
            ),
            McpTool(
                "site_maintenance_set",
                "Puts one site in maintenance or takes it out (needs site:admin): while on, every address of the site answers 503 with the message and a Retry-After; forms and buttons of the site refuse posts too. Nothing is deleted or unpublished",
                object_schema({
                    "siteId": {"type": "string", "description": "The site id"},
                    "on": {"type": "boolean", "description": "true: in maintenance, false: out of it"},
                    "message": {"type": "string", "description": "The text of the maintenance page (up to 300 characters)"},
                    "retryAfter": {"type": "integer", "description": "Seconds the 503 asks clients to wait, 1 to 86400 (default 300)"},
                }, ["siteId", "on"]),
                _guarded(s, maintenance_set), [SitePermissions.ADMIN],
            ),
            McpTool(
                "site_blocks_catalog",
                "The block catalogue: every block type with its category, whether it holds other blocks, and its settings (name, type, required, limits, options). A page document is `{ version: 1, blocks: [{ id, type, settings, children? }] }`",
                object_schema({"site": {"type": "string", "description": "A site id: its catalogue also has the block styles of its theme and the blocks of the plugins (block packs); without it the engine's own catalogue"}}),
                _guarded(s, blocks_catalog), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_block_packs_list",
                "The block packs other plugins added to the builder (for example `weather`): each pack with its blocks (`<plugin>:<name>`), whether it has a script and the public routes the script may call. "
                "Use a pack block in a page like any block",
                object_schema({**PAGING}),
                _guarded(s, block_packs_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_page_create",
                "Creates a draft page: a title, optionally a parent page id, a slug, a layout (default, narrow, landing), a template (blank, landing, about, pricing, contact, faq) or a document",
                object_schema({
                    "siteId": {"type": "string", "description": "The site id"},
                    "title": {"type": "string"},
                    "parentId": {"type": "string", "description": "The parent page id; empty for the root"},
                    "slug": {"type": "string"},
                    "layout": dict(layouts),
                    "template": {"type": "string", "description": "blank, landing, about, pricing, contact or faq"},
                    "document": {"type": "object", "description": "A page document (see site_blocks_catalog); overrides the template"},
                }, ["siteId", "title"]),
                _guarded(s, page_create), [SitePermissions.EDIT],
            ),
            McpTool(
                "site_page_update",
                "Saves a page: the revision you read is required (a newer one is a conflict); send the fields to change: title, slug, layout, document, seo, inSitemap",
                object_schema({
                    "id": {"type": "string", "description": "The page id"},
                    "revision": {"type": "integer", "description": "The revision you read"},
                    "title": {"type": "string"},
                    "slug": {"type": "string"},
                    "layout": dict(layouts),
                    "document": {"type": "object", "description": "The whole page document"},
                    "seo": {"type": "object", "description": "{ title, description, ogImageMediaId, canonicalUrl, noindex }"},
                    "inSitemap": {"type": "boolean"},
                }, ["id", "revision"]),
                _guarded(s, page_update), [SitePermissions.EDIT],
            ),
            McpTool(
                "site_publish",
                "Publishes a site: builds the whole site and makes it the live version. Name the pages to publish and to unpublish (both may be empty to publish the site again). Not available where the server cannot render",
                object_schema({
                    "siteId": {"type": "string", "description": "The site id"},
                    "publish": {"type": "array", "items": {"type": "string"}, "description": "Page ids to publish at their current revision"},
                    "unpublish": {"type": "array", "items": {"type": "string"}, "description": "Page ids to take off the site"},
                    "note": {"type": "string", "description": "A note kept with the version"},
                }, ["siteId"]),
                _guarded(s, publish), [SitePermissions.PUBLISH], dict(DESTRUCTIVE),
            ),
            McpTool(
                "site_data_collections",
                "The collections of data the server offers a site (articles of the content plugin, data sets, forms with public fields, other plugins): id <source>/<collection>, key field, fields with types, and whether the site may use it (allowed). Only allowed collections work in data-list blocks and item pages",
                object_schema({"siteId": {"type": "string", "description": "The site id"}, **PAGING}, ["siteId"]),
                _guarded(s, data_collections), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_datasets_list",
                "The data sets: collections made of a query of the data explorer (id, name, source, key field, fields). A site uses one as datasets/<id> once its data collections allow it",
                object_schema({**PAGING}),
                _guarded(s, datasets_list), [SitePermissions.ADMIN], dict(READ_ONLY),
            ),
            McpTool(
                "site_actions_list",
                "The actions of a site (what its buttons start): the flow each runs, whether it is on, how often it was pressed and the last refusal",
                object_schema({"siteId": {"type": "string", "description": "The site id"}, **PAGING}, ["siteId"]),
                _guarded(s, actions_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_automations_list",
                "What a site does by itself: its buttons, forms, events and schedules, each with the flow it starts, whether it is on and how often it ran in the last 7 days. "
                "What a flow was given (addresses, project keys) is shown only to someone who may read flows. Filter by kind (action, form, event, schedule)",
                object_schema({"siteId": {"type": "string", "description": "The site id"}, "kind": {"type": "string", "description": "action, form, event or schedule"},
                               "formId": {"type": "string", "description": "Only what a form starts"}, "actionId": {"type": "string", "description": "Only what an action starts"}, **PAGING}, ["siteId"]),
                _guarded(s, automations_list), [SitePermissions.READ], dict(READ_ONLY),
            ),
            McpTool(
                "site_form_submissions_list",
                "The submissions of a form, newest first: time, status (new, read, approved, rejected, spam, done), page and the data. Filter by status",
                object_schema({"formId": {"type": "string", "description": "The form id"},
                               "status": {"type": "string", "description": "new, read, approved, rejected, spam or done"}, **PAGING}, ["formId"]),
                _guarded(s, submissions_list), [SitePermissions.FORMS], dict(READ_ONLY),
            ),
        ]
