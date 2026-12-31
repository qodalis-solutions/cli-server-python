"""The flow steps of the site plugin, shared with the flows plugin as the service ``flows.steps:site`` (nothing reads it without the flows plugin):
``site.publish``, ``site.page.unpublish``, ``site.rebuild``, ``site.theme.apply``, ``site.submission.mark|get|set_status|update|delete``,
``site.page.create|update|duplicate|delete``, ``site.block.set``, ``site.menu.set_item``, ``site.media.add``, ``site.setting.set`` and
``site.maintenance.set``.  Each runs as the flow: the flow must grant the permission the step lists, and the service checks it again for the run's identity.

A flow scoped to a site (``scope: {plugin: 'site', id}``) works on that site only: a step that names something of another site fails with the code
``out_of_scope``.  The scope is the one the running version declares; it is a guard against mistakes, not a permission (site permissions are global).

Each step runs inside ``service.with_flow(...)``: the events its work raises are one hop deeper than its run and carry the run's correlation id, so the
flows plugin's loop guard stops a flow that changes what starts it.

This server never renders a site (``render="client"``), so the three steps that build a version (``site.publish``, ``site.page.unpublish`` and
``site.rebuild``) find the site and the pages, check the permission and then fail as the publish route does: 409 ``render_on_client``, a ``step_error``
(the client, the Console, builds and uploads versions)."""

from __future__ import annotations

import dataclasses
from typing import Any, Awaitable, Callable, Optional, TypeVar

from qodalis_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_qd_permission, is_flow_caller

from .model import SUBMISSION_STATUSES, SitePermissions, SiteError
from .service_base import SiteCaller

__all__ = ["create_site_flow_steps"]

T = TypeVar("T")

#: ``async (flow_id, version) -> {plugin, id} | None``: what a flow belongs to as the running version declares it.
ScopeOf = Callable[[str, Optional[int]], Awaitable[Optional[dict[str, str]]]]

_SITE_PROPERTY = {"type": "string", "title": "Site", "description": "The site (its id or exact name)"}
_NOTE = {"type": "string", "title": "Note", "description": "Kept with the version (at most 500 characters)"}
_SUBMISSION_PROPERTY = {"type": "string", "title": "Submission", "description": "The id of the submission (the event site:form-submitted has it as submissionId)"}
_PAGE_PROPERTY = {"type": "string", "title": "Page", "description": "The id of the page, or its path such as /about (then the site is needed)"}
_FILES_READ = "files:read"


def _s(value: Any) -> str:
    """``String(value ?? '')`` of a config value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _caller_of(ctx: Any) -> SiteCaller:
    """The run's identity as the site service knows it: what the flow grants (a flow lists the permissions it holds), nothing more."""
    return SiteCaller(name=ctx.caller.user_name, user_id=ctx.caller.user_id, signed_in=True, can=lambda permission: has_qd_permission(ctx.caller.permissions, permission))


def _failure(err: BaseException) -> FlowStepError:
    """A 4xx the config caused is a ``config_error`` (the flow is wrong, retrying does not help); a 403, a 409 and the rest are ``step_error``."""
    if isinstance(err, FlowStepError):
        return err
    if isinstance(err, SiteError):
        return FlowStepError("config_error" if 400 <= err.status < 500 and err.status not in (403, 409) else "step_error", err.message)
    return FlowStepError("step_error", str(err))


def create_site_flow_steps(service: Any, scope_of: Optional[ScopeOf] = None) -> list[FlowStepType]:
    async def in_scope(ctx: Any, site_id: str) -> None:
        """A flow scoped to a site works on that site only: a step naming something of another site fails (``out_of_scope``)."""
        scope = await scope_of(ctx.flow["id"], ctx.flow.get("version")) if scope_of is not None else None
        if scope and scope.get("plugin") == "site" and scope.get("id") != site_id:
            raise FlowStepError("out_of_scope", "this flow belongs to another site")

    async def site_of(ctx: Any) -> dict[str, Any]:
        ref = _s(ctx.config.get("site")).strip()
        if not ref:
            raise FlowStepError("config_error", "the site is required")
        site = await service.find_site(ref)
        if site is None:
            raise FlowStepError("config_error", f"unknown site: {ref}")
        return site

    async def run(work: Callable[[], Awaitable[T]]) -> T:
        try:
            return await work()
        except Exception as err:  # noqa: BLE001
            raise _failure(err) from None

    def submission_of(ctx: Any) -> str:
        ident = _s(ctx.config.get("submission")).strip()
        if not ident:
            raise FlowStepError("config_error", "the submission is required")
        return ident

    async def submission_scope(ctx: Any, ident: str) -> None:
        await in_scope(ctx, await service.submission_site_id(ident))

    async def publish(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])

        async def work() -> Any:
            wanted = [_s(p) for p in ctx.config.get("pages") or [] if _s(p)] if isinstance(ctx.config.get("pages"), list) else []
            ids: list[str] = []
            for ref in wanted:
                page = await service.find_page(site["id"], ref)
                if page is None:
                    raise FlowStepError("config_error", f"unknown page: {ref}")
                ids.append(page["id"])
            chosen = ids if wanted else await service.pages_to_publish(site["id"])
            note = ctx.config["note"][:500] if isinstance(ctx.config.get("note"), str) else ""
            version = await service.publish(site["id"], {"publish": chosen, **({"note": note} if note else {})}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"versionId": version["id"], "number": version["number"], "pages": len(chosen)})

        return await run(work)

    async def unpublish(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])

        async def work() -> Any:
            ref = _s(ctx.config.get("page")).strip()
            page = await service.find_page(site["id"], ref) if ref else None
            if page is None:
                raise FlowStepError("config_error", f"unknown page: {ref}")
            version = await service.publish(site["id"], {"publish": [], "unpublish": [page["id"]], "note": f"Unpublished {page['path']}"}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"versionId": version["id"], "number": version["number"], "pageId": page["id"]})

        return await run(work)

    async def theme_apply(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        theme = _s(ctx.config.get("theme")).strip()
        if not theme:
            raise FlowStepError("config_error", "the theme is required")

        async def work() -> Any:
            body: dict[str, Any] = {"themeId": theme}
            for key in ("scheme", "tokens", "chrome"):
                if isinstance(ctx.config.get(key), str) and ctx.config[key]:
                    body[key] = ctx.config[key]
            done = await service.apply_theme(site["id"], body, _caller_of(ctx))
            return FlowStepPort(port="out", output={"themeId": str(done["site"]["themeId"]), "themeVersion": str(done["site"].get("themeVersion") or ""),
                                                    "tokens": done["changes"]["tokens"], "chrome": done["changes"]["chrome"]})

        return await run(work)

    async def rebuild(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])

        async def work() -> Any:
            note = ctx.config["note"][:500] if isinstance(ctx.config.get("note"), str) and ctx.config.get("note") else "Rebuilt"
            version = await service.publish(site["id"], {"publish": [], "unpublish": [], "note": note}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"versionId": version["id"], "number": version["number"]})

        return await run(work)

    async def mark(ctx: Any) -> Any:
        sub_id = _s(ctx.config.get("submission")).strip()
        status = _s(ctx.config.get("status"))
        if not sub_id:
            raise FlowStepError("config_error", "the submission is required")
        if status not in ("read", "spam", "approved") or status not in SUBMISSION_STATUSES:
            raise FlowStepError("config_error", "status must be read, spam or approved")

        async def work() -> Any:
            await submission_scope(ctx, sub_id)
            await service.update_submission(sub_id, {"status": status}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"submissionId": sub_id, "status": status})

        return await run(work)

    async def submission_get(ctx: Any) -> Any:
        ident = submission_of(ctx)

        async def work() -> Any:
            await submission_scope(ctx, ident)
            return FlowStepPort(port="out", output=await service.get_submission(ident, _caller_of(ctx)))

        return await run(work)

    async def submission_set_status(ctx: Any) -> Any:
        ident = submission_of(ctx)
        status = _s(ctx.config.get("status"))
        if status not in SUBMISSION_STATUSES:
            raise FlowStepError("config_error", f"status must be one of: {', '.join(SUBMISSION_STATUSES)}")

        async def work() -> Any:
            await submission_scope(ctx, ident)
            await service.update_submission(ident, {"status": status}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"submissionId": ident, "status": status})

        return await run(work)

    async def submission_update(ctx: Any) -> Any:
        ident = submission_of(ctx)

        async def work() -> Any:
            await submission_scope(ctx, ident)
            return FlowStepPort(port="out", output=await service.update_submission_values(ident, {"values": ctx.config.get("values")}, _caller_of(ctx)))

        return await run(work)

    async def submission_delete(ctx: Any) -> Any:
        ident = submission_of(ctx)

        async def work() -> Any:
            await submission_scope(ctx, ident)
            await service.delete_submission(ident, _caller_of(ctx))
            return FlowStepPort(port="out", output={"submissionId": ident})

        return await run(work)

    # -- pages and blocks

    async def page_id_of(ctx: Any) -> str:
        """The id of the page a step names, and the site it is in (a flow scoped to a site stays inside it)."""
        ref = _s(ctx.config.get("page")).strip()
        if not ref:
            raise FlowStepError("config_error", "the page is required")
        ident = ref
        if ref.startswith("/"):
            found = await service.find_page((await site_of(ctx))["id"], ref)
            if found is None:
                raise FlowStepError("config_error", f"the site has no page {ref}")
            ident = found["id"]
        try:
            owner = await service.owner_site_id("page", ident)
        except Exception as err:  # noqa: BLE001
            raise _failure(err) from None
        await in_scope(ctx, owner)
        return ident

    def blocks_of(value: Any) -> Optional[dict[str, dict[str, Any]]]:
        if value is None or value == "":
            return None
        if not isinstance(value, dict) or any(not isinstance(x, dict) for x in value.values()):
            raise FlowStepError("config_error", "blocks must be { <block id>: { <field>: <value> } }")
        return value

    async def page_create(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        c = ctx.config

        async def work() -> Any:
            body = {"title": c.get("title"), **({"slug": c["slug"]} if c.get("slug") else {}), **({"parentId": c["parent"]} if c.get("parent") else {}),
                    **({"document": c["document"]} if c.get("document") else {})}
            page = await service.create_page(site["id"], body, _caller_of(ctx))
            found = await service.find_page(site["id"], str(page["id"]))
            return FlowStepPort(port="out", output={"id": page["id"], "title": page["title"], "slug": page["slug"], "path": found["path"] if found else None})

        return await run(work)

    async def page_update(ctx: Any) -> Any:
        ident = await page_id_of(ctx)
        c = ctx.config
        blocks = blocks_of(c.get("blocks"))

        async def work() -> Any:
            seo: dict[str, Any] = {}
            if c.get("seoTitle") is not None and c.get("seoTitle") != "":
                seo["title"] = c["seoTitle"]
            if c.get("seoDescription") is not None and c.get("seoDescription") != "":
                seo["description"] = c["seoDescription"]
            current = (await service.get_page(ident))["revision"]
            body = {"revision": current, **({"title": c["title"]} if c.get("title") else {}), **({"slug": c["slug"]} if c.get("slug") is not None and c.get("slug") != "" else {}),
                    **({"seo": seo} if seo else {})}
            page = await service.update_page(ident, body, _caller_of(ctx))
            if blocks:
                page = await service.edit_blocks({"pageId": ident}, blocks, _caller_of(ctx))
            return FlowStepPort(port="out", output={"id": ident, "revision": page["revision"]})

        return await run(work)

    async def page_duplicate(ctx: Any) -> Any:
        ident = await page_id_of(ctx)

        async def work() -> Any:
            copy = await service.duplicate_page(ident, _caller_of(ctx))
            return FlowStepPort(port="out", output={"id": copy["id"], "title": copy["title"]})

        return await run(work)

    async def page_delete(ctx: Any) -> Any:
        ident = await page_id_of(ctx)

        async def work() -> Any:
            await service.delete_page(ident, _caller_of(ctx))
            return FlowStepPort(port="out", output={"id": ident})

        return await run(work)

    async def block_set(ctx: Any) -> Any:
        block = _s(ctx.config.get("block")).strip()
        if not block:
            raise FlowStepError("config_error", "the block is required")
        fields = ctx.config.get("fields")
        if not isinstance(fields, dict):
            raise FlowStepError("config_error", "fields must be an object")
        part = _s(ctx.config.get("part")).strip()
        if not part and not _s(ctx.config.get("page")).strip():
            raise FlowStepError("config_error", "name the page or the part that has the block")
        target = {"partId": part} if part else {"pageId": await page_id_of(ctx)}
        if part:
            try:
                owner = await service.owner_site_id("part", part)
            except Exception as err:  # noqa: BLE001
                raise _failure(err) from None
            await in_scope(ctx, owner)

        async def work() -> Any:
            await service.edit_blocks(target, {block: fields}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"block": block})

        return await run(work)

    # -- menus, media, texts, maintenance

    async def menu_set_item(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        c = ctx.config
        op = _s(c.get("op")) if c.get("op") is not None else "add"
        if op not in ("add", "set", "remove"):
            raise FlowStepError("config_error", "op must be add, set or remove")
        menu = await service.find_menu(site["id"], _s(c.get("menu")))
        if menu is None:
            raise FlowStepError("config_error", f'the site has no menu "{_s(c.get("menu"))}"')
        address = _s(c.get("url")).strip()
        link = ({"type": "page", "pageId": address} if address.startswith("/") else {"type": "url", "url": address}) if address else None
        if op == "add" and not link:
            raise FlowStepError("config_error", "an item to add needs an address")
        position: Optional[int] = None
        if c.get("position") is not None and c.get("position") != "":
            try:
                position = int(float(c["position"]))
            except (TypeError, ValueError):
                raise FlowStepError("config_error", "position must be a number") from None

        async def work() -> Any:
            change: dict[str, Any] = {"op": op, "label": _s(c.get("label")), **({"newLabel": _s(c["newLabel"])} if c.get("newLabel") else {}),
                                      **({"link": link} if link else {}), **({"position": position} if position is not None else {})}
            await service.set_menu_item(menu["id"], change, _caller_of(ctx))
            return FlowStepPort(port="out", output={"menuId": menu["id"]})

        return await run(work)

    async def media_add(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        c = ctx.config

        async def work() -> Any:
            item, created = await service.link_media(site["id"], {"path": c.get("path"), **({"alt": c["alt"]} if c.get("alt") else {}),
                                                                   **({"decorative": True} if c.get("decorative") is True else {})}, _caller_of(ctx))
            return FlowStepPort(port="out", output={**item, "created": created})

        return await run(work)

    async def setting_set(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        name = _s(ctx.config.get("name")).strip()
        if not name:
            raise FlowStepError("config_error", "the text name is required")

        async def work() -> Any:
            return FlowStepPort(port="out", output=await service.set_text(site["id"], name, {"value": _s(ctx.config.get("value"))}, _caller_of(ctx)))

        return await run(work)

    async def maintenance_set(ctx: Any) -> Any:
        site = await site_of(ctx)
        await in_scope(ctx, site["id"])
        on = ctx.config.get("on") is True or ctx.config.get("on") == "true"

        async def work() -> Any:
            body: dict[str, Any] = {"on": on, **({"message": ctx.config["message"]} if ctx.config.get("message") is not None else {}),
                                    **({"retryAfter": int(ctx.config["retryAfter"])} if ctx.config.get("retryAfter") else {})}
            return FlowStepPort(port="out", output=await service.set_maintenance(site["id"], body, _caller_of(ctx)))

        return await run(work)

    edit = SitePermissions.EDIT

    def page_site(description: str = "Needed when the page is given by its path") -> dict[str, Any]:
        return {**_SITE_PROPERTY, "description": description}

    steps = [
        FlowStepType(
            type="site.publish", title="Publish a site", group="Site", icon="🌐",
            description="Publishes a site: every draft and changed page, or the pages you choose. A new version goes live.",
            ports=["out"], required_permissions=[SitePermissions.PUBLISH],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "pages": {"type": "array", "title": "Pages", "description": "The pages to publish (ids or paths such as /about). Empty: every draft and changed page", "items": {"type": "string"}},
                "note": _NOTE}, "required": ["site"]},
            output_schema={"type": "object", "properties": {"versionId": {"type": "string"}, "number": {"type": "integer"}, "pages": {"type": "integer"}}},
            execute=publish),
        FlowStepType(
            type="site.page.unpublish", title="Unpublish a page", group="Site", icon="🌐",
            description="Takes a page of a site offline (it stays as a draft). A new version goes live without it.",
            ports=["out"], required_permissions=[SitePermissions.PUBLISH],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY, "page": {"type": "string", "title": "Page", "description": "The page (its id or path such as /about)"}}, "required": ["site", "page"]},
            output_schema={"type": "object", "properties": {"versionId": {"type": "string"}, "number": {"type": "integer"}, "pageId": {"type": "string"}}},
            execute=unpublish),
        FlowStepType(
            type="site.theme.apply", title="Apply a theme to a site", group="Site", icon="🎨",
            description="Puts an installed theme on a site (its colours and fonts, and its header and footer unless you keep them). Nothing is published: add a Publish step to make it live.",
            ports=["out"], required_permissions=[SitePermissions.DESIGN],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "theme": {"type": "string", "title": "Theme", "description": "The id of an installed theme (base is the built-in look)"},
                "scheme": {"type": "string", "title": "Colour scheme", "description": "A colour scheme of the theme; empty: the theme's own colours"},
                "tokens": {"type": "string", "title": "Colours and fonts", "description": "theme (default) takes the theme's, keep leaves the site's own", "enum": ["theme", "keep"]},
                "chrome": {"type": "string", "title": "Header and footer", "description": "theme (default) adds the theme's, keep leaves the site's own", "enum": ["theme", "keep"]}},
                "required": ["site", "theme"]},
            output_schema={"type": "object", "properties": {"themeId": {"type": "string"}, "themeVersion": {"type": "string"}, "tokens": {"type": "boolean"}, "chrome": {"type": "boolean"}}},
            execute=theme_apply),
        FlowStepType(
            type="site.rebuild", title="Rebuild a site", group="Site", icon="🌐",
            description="Builds the live site again from the pages as they were published (to pick up a new look, menu or data) and makes the new version live. No draft goes live.",
            ports=["out"], required_permissions=[SitePermissions.PUBLISH],
            config_schema={"type": "object", "properties": {"site": _SITE_PROPERTY, "note": _NOTE}, "required": ["site"]},
            output_schema={"type": "object", "properties": {"versionId": {"type": "string"}, "number": {"type": "integer"}}},
            execute=rebuild),
        FlowStepType(
            type="site.submission.mark", title="Mark a form submission", group="Site", icon="🌐",
            description="Marks a submission of a form of a site as read or as spam.",
            ports=["out"], required_permissions=[SitePermissions.FORMS],
            config_schema={"type": "object", "properties": {
                "submission": _SUBMISSION_PROPERTY,
                "status": {"type": "string", "title": "Mark as", "enum": ["read", "spam", "approved"], "default": "read"}}, "required": ["submission", "status"]},
            output_schema={"type": "object", "properties": {"submissionId": {"type": "string"}, "status": {"type": "string"}}},
            execute=mark),
        FlowStepType(
            type="site.submission.get", title="Read a form submission", group="Site", icon="🌐",
            description="Reads one submission of a form: its values, status and page.",
            ports=["out"], required_permissions=[SitePermissions.FORMS],
            config_schema={"type": "object", "properties": {"submission": _SUBMISSION_PROPERTY}, "required": ["submission"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "formId": {"type": "string"}, "status": {"type": "string"}, "data": {"type": "object"},
                                                            "pagePath": {"type": "string"}, "createdAt": {"type": "string"}}},
            execute=submission_get),
        FlowStepType(
            type="site.submission.set_status", title="Set the status of a form submission", group="Site", icon="🌐",
            description="new, read, approved, rejected, spam or done. Only approved ones show in a public list of a form with moderation on; the event site:submission-status-changed follows.",
            ports=["out"], required_permissions=[SitePermissions.FORMS],
            config_schema={"type": "object", "properties": {"submission": _SUBMISSION_PROPERTY, "status": {"type": "string", "title": "Status", "enum": list(SUBMISSION_STATUSES), "default": "approved"}},
                           "required": ["submission", "status"]},
            output_schema={"type": "object", "properties": {"submissionId": {"type": "string"}, "status": {"type": "string"}}},
            execute=submission_set_status),
        FlowStepType(
            type="site.submission.update", title="Set values of a form submission", group="Site", icon="🌐",
            description='Writes values into fields the form declares "set by a flow" (an estimate, a reply). Other fields cannot be written.',
            ports=["out"], required_permissions=[SitePermissions.FORMS],
            config_schema={"type": "object", "properties": {"submission": _SUBMISSION_PROPERTY, "values": {"type": "object", "title": "Values", "description": "Field name to value (text, number or boolean)"}},
                           "required": ["submission", "values"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "data": {"type": "object"}}},
            execute=submission_update),
        FlowStepType(
            type="site.submission.delete", title="Delete a form submission", group="Site", icon="🌐",
            description="Removes one submission for good.",
            ports=["out"], required_permissions=[SitePermissions.FORMS],
            config_schema={"type": "object", "properties": {"submission": _SUBMISSION_PROPERTY}, "required": ["submission"]},
            output_schema={"type": "object", "properties": {"submissionId": {"type": "string"}}},
            execute=submission_delete),
        FlowStepType(
            type="site.page.create", title="Create a page", group="Site", icon="🌐",
            description="Creates a page of a site as a draft (publish it with Publish a site). Without a document it is empty.",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "title": {"type": "string", "title": "Title"},
                "slug": {"type": "string", "title": "Address", "description": "The last part of the address; made from the title when empty"},
                "parent": {"type": "string", "title": "Under the page", "description": "The id of the parent page; empty: at the top"},
                "document": {"type": "object", "title": "Content", "description": "A page document: { version: 1, blocks: [...] }"}}, "required": ["site", "title"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}, "slug": {"type": "string"}, "path": {"type": "string"}}},
            execute=page_create),
        FlowStepType(
            type="site.page.update", title="Change a page", group="Site", icon="🌐",
            description="Changes the title, address or search text of a page, and fields of its blocks by block id (a draft until published).",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {
                "site": page_site(), "page": _PAGE_PROPERTY,
                "title": {"type": "string", "title": "Title"}, "slug": {"type": "string", "title": "Address"},
                "seoTitle": {"type": "string", "title": "Search title"}, "seoDescription": {"type": "string", "title": "Search description"},
                "blocks": {"type": "object", "title": "Blocks", "description": '{ "<block id>": { "<field>": "<value>" } }: the fields of those blocks are set'}}, "required": ["page"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "revision": {"type": "integer"}}},
            execute=page_update),
        FlowStepType(
            type="site.page.duplicate", title="Duplicate a page", group="Site", icon="🌐",
            description="Makes a copy of a page (a draft next to it).",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {"site": page_site(), "page": _PAGE_PROPERTY}, "required": ["page"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "title": {"type": "string"}}},
            execute=page_duplicate),
        FlowStepType(
            type="site.page.delete", title="Delete a page", group="Site", icon="🌐",
            description="Deletes a draft page (a published page must be taken offline first; the home page cannot be deleted).",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {"site": page_site(), "page": _PAGE_PROPERTY}, "required": ["page"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}}},
            execute=page_delete),
        FlowStepType(
            type="site.block.set", title="Set fields of a block", group="Site", icon="🌐",
            description="Sets fields of one block of a page or of a shared part (an announcement bar text, a banner link). The page is a draft until published.",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {
                "site": page_site(), "page": {**_PAGE_PROPERTY, "description": "The page that has the block; or leave it and name a part"},
                "part": {"type": "string", "title": "Part", "description": "The id of a shared, header or footer part that has the block"},
                "block": {"type": "string", "title": "Block id"},
                "fields": {"type": "object", "title": "Fields", "description": '{ "text": "Closed on Monday" }'}}, "required": ["block", "fields"]},
            output_schema={"type": "object", "properties": {"block": {"type": "string"}}},
            execute=block_set),
        FlowStepType(
            type="site.menu.set_item", title="Change a menu item", group="Site", icon="🌐",
            description="Adds, changes or removes an item of a menu (found by its label, at the top level). The site shows it after the next publish.",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "menu": {"type": "string", "title": "Menu", "description": "The name or id of a menu of the site"},
                "op": {"type": "string", "title": "Do", "enum": ["add", "set", "remove"], "default": "add"},
                "label": {"type": "string", "title": "Item label"},
                "newLabel": {"type": "string", "title": "New label", "description": "For set"},
                "url": {"type": "string", "title": "Address", "description": "An address or a path of a page such as /about"},
                "position": {"type": "integer", "title": "Position", "description": "For add: 0 is first; default last"}}, "required": ["site", "menu", "label"]},
            output_schema={"type": "object", "properties": {"menuId": {"type": "string"}}},
            execute=menu_set_item),
        FlowStepType(
            type="site.media.add", title="Add a file to the media of a site", group="Site", icon="🌐",
            description='Links a file of Files to the site\'s media (a picture a flow got from somewhere). A picture needs a description, or "decorative".',
            ports=["out"], required_permissions=[edit, _FILES_READ],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "path": {"type": "string", "title": "File", "description": "An absolute path in Files, like /data/photos/team.jpg"},
                "alt": {"type": "string", "title": "Description (alt text)"},
                "decorative": {"type": "boolean", "title": "Decorative picture"}}, "required": ["site", "path"]},
            output_schema={"type": "object", "properties": {"id": {"type": "string"}, "path": {"type": "string"}, "url": {"type": "string"}, "created": {"type": "boolean"}}},
            execute=media_add),
        FlowStepType(
            type="site.setting.set", title="Set a site text", group="Site", icon="🌐",
            description="Sets a named text of the site (an announcement, the opening hours) that blocks show through a binding. A live site shows the new value at once: the pages that use the text go live again.",
            ports=["out"], required_permissions=[edit],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY,
                "name": {"type": "string", "title": "Text name", "description": "a-z, 0-9 and _, starting with a letter (at most 40)"},
                "value": {"type": "string", "title": "Value", "description": "At most 2000 characters"}}, "required": ["site", "name", "value"]},
            output_schema={"type": "object", "properties": {"name": {"type": "string"}, "value": {"type": "string"}, "changed": {"type": "boolean"}, "rebuilt": {"type": "boolean"}}},
            execute=setting_set),
        FlowStepType(
            type="site.maintenance.set", title="Put a site in maintenance", group="Site", icon="🌐",
            description="Turns the maintenance page of one site on or off: while on, every address of the site answers 503 with the message.",
            ports=["out"], required_permissions=[SitePermissions.ADMIN],
            config_schema={"type": "object", "properties": {
                "site": _SITE_PROPERTY, "on": {"type": "boolean", "title": "On", "default": True},
                "message": {"type": "string", "title": "Message", "description": "Shown to visitors (at most 300 characters)"},
                "retryAfter": {"type": "integer", "title": "Retry after (seconds)", "description": "1 to 86400; 300 when empty"}}, "required": ["site", "on"]},
            output_schema={"type": "object", "properties": {"maintenance": {"type": "boolean"}}},
            execute=maintenance_set),
    ]

    def with_flow(step: FlowStepType) -> FlowStepType:
        """What a step raises goes one hop deeper than its run, with the run's correlation id (the flows plugin's loop guard)."""
        inner = step.execute

        async def execute(ctx: Any) -> Any:
            return await service.with_flow((ctx.caller.flow if is_flow_caller(ctx.caller) else None), lambda: inner(ctx))

        return dataclasses.replace(step, execute=execute)

    return [with_flow(step) for step in steps]
