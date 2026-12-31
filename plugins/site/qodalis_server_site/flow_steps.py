"""The flow steps of the site plugin, shared with the flows plugin as the service ``flows.steps:site`` (nothing reads it without the flows plugin):
``site.publish``, ``site.page.unpublish``, ``site.rebuild``, ``site.theme.apply`` and ``site.submission.mark``.  Each runs as the flow: the flow must grant the permission the
step lists, and the service checks it again for the run's identity.

This server never renders a site (``render="client"``), so the three steps that build a version (``site.publish``, ``site.page.unpublish`` and
``site.rebuild``) find the site and the pages, check the permission and then fail as the publish route does: 409 ``render_on_client``, a ``step_error``
(the client, the Console, builds and uploads versions).  ``site.submission.mark`` works as on the Node server."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, TypeVar

from qodalis_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_qd_permission

from .model import SitePermissions, SiteError, state_of
from .service_base import SiteCaller

__all__ = ["create_site_flow_steps"]

T = TypeVar("T")

_SITE_PROPERTY = {"type": "string", "title": "Site", "description": "The site (its id or exact name)"}
_NOTE = {"type": "string", "title": "Note", "description": "Kept with the version (at most 500 characters)"}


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


def create_site_flow_steps(service: Any) -> list[FlowStepType]:
    async def site_of(ctx: Any) -> dict[str, Any]:
        ref = str(ctx.config.get("site") or "").strip()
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

    async def publish(ctx: Any) -> Any:
        site = await site_of(ctx)

        async def work() -> Any:
            wanted = [str(p) for p in ctx.config.get("pages") or [] if str(p)] if isinstance(ctx.config.get("pages"), list) else []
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

        async def work() -> Any:
            ref = str(ctx.config.get("page") or "").strip()
            page = await service.find_page(site["id"], ref) if ref else None
            if page is None:
                raise FlowStepError("config_error", f"unknown page: {ref}")
            version = await service.publish(site["id"], {"publish": [], "unpublish": [page["id"]], "note": f"Unpublished {page['path']}"}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"versionId": version["id"], "number": version["number"], "pageId": page["id"]})

        return await run(work)

    async def theme_apply(ctx: Any) -> Any:
        site = await site_of(ctx)
        theme = str(ctx.config.get("theme") or "").strip()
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

        async def work() -> Any:
            note = ctx.config["note"][:500] if isinstance(ctx.config.get("note"), str) and ctx.config.get("note") else "Rebuilt"
            version = await service.publish(site["id"], {"publish": [], "unpublish": [], "note": note}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"versionId": version["id"], "number": version["number"]})

        return await run(work)

    async def mark(ctx: Any) -> Any:
        sub_id = str(ctx.config.get("submission") or "").strip()
        status = str(ctx.config.get("status") or "")
        if not sub_id:
            raise FlowStepError("config_error", "the submission is required")
        if status not in ("read", "spam"):
            raise FlowStepError("config_error", "status must be read or spam")

        async def work() -> Any:
            await service.update_submission(sub_id, {"status": status}, _caller_of(ctx))
            return FlowStepPort(port="out", output={"submissionId": sub_id, "status": status})

        return await run(work)

    return [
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
                "submission": {"type": "string", "title": "Submission", "description": "The id of the submission (the event site:form-submitted has it as submissionId)"},
                "status": {"type": "string", "title": "Mark as", "enum": ["read", "spam"], "default": "read"}}, "required": ["submission", "status"]},
            output_schema={"type": "object", "properties": {"submissionId": {"type": "string"}, "status": {"type": "string"}}},
            execute=mark),
    ]
